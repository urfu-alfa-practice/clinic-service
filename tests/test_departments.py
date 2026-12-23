"""Сквозные проверки JSON API на независимой демо-базе SQLite."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.models import LOCAL_TIMEZONE, local_today

LIST = "/api/clinics/1/departments"
HOURS = "/api/clinics/1/hours"
SPECIALTIES = ["Терапевт", "Кардиолог"]
OUTSIDE = "Слот выходит за часы работы поликлиники."
BUSY = "Кабинет в это время занят другим врачом."


@pytest.fixture
def api(tmp_path):
    with TestClient(
        create_app(tmp_path / "round3.sqlite3", demo=True), base_url="http://127.0.0.1"
    ) as client:
        yield client


@pytest.fixture
def day():
    return local_today() + timedelta(days=10)


def get(api, url):
    result = api.get(url)
    assert result.status_code == 200, result.text
    return result.json()


def create(api, url, **data):
    result = api.post(url, json=data)
    assert result.status_code == 201, result.text
    assert result.headers["location"].startswith("/api/")
    return result.json()


def hours(api, opens="09:00", closes="15:00"):
    body = {"opens_at": opens, "closes_at": closes}
    result = api.put(HOURS, json=body)
    assert result.status_code == 200 and result.json() == body
    return body


def setup_rooms(api, separate=False):
    first = create(api, LIST, name="Первое")["id"]
    second = create(api, LIST, name="Второе")["id"] if separate else first
    return [
        create(api, f"/api/departments/{dept}/rooms", number=str(n), specialties=SPECIALTIES)
        for n, dept in enumerate([first, second], 101)
    ]


def slot(api, day, doctor=1, at="09:00", clinic=1):
    slots = get(api, f"/api/slots?clinic_id={clinic}&date={day}")
    return next(
        s["id"]
        for s in slots
        if s["doctor_id"] == doctor
        and datetime.fromisoformat(s["starts_at"]).astimezone(LOCAL_TIMEZONE).strftime("%H:%M")
        == at
    )


def path(room):
    return f"/api/rooms/{room['id']}/assignments"


def view(api, room, day):
    return get(api, f"/api/departments/{room['department_id']}?date={day}")


def snapshot(api, day):
    listing = get(api, LIST)
    return (
        listing,
        [get(api, f"/api/departments/{d['id']}?date={day}") for d in listing["departments"]],
        get(api, f"/api/slots?clinic_id=1&date={day}"),
        get(api, "/api/appointments"),
    )


def reject(api, day, room, slot_id, message):
    before = snapshot(api, day)
    response = api.post(path(room), json={"slot_id": slot_id})
    assert response.status_code == 409
    assert response.json() == {"detail": message}
    assert snapshot(api, day) == before


def test_S1_full_path(api, day):
    assert get(api, "/api/clinics")[0]["id"] == 1
    expected = hours(api)
    a, b = setup_rooms(api)
    sid = slot(api, day)
    assert create(api, path(a), slot_id=sid) == {"slot_id": sid, "room_id": a["id"]}
    listing = get(api, LIST)
    assert listing["hours"] == expected
    card = view(api, a, day)
    assert (
        listing["departments"]
        == [card["department"]]
        == [{"id": a["department_id"], "name": "Первое", "clinic_id": 1}]
    )
    first, second = card["rooms"]
    assert second == {**b, "assignments": []}
    assert first["specialties"] == SPECIALTIES and first["number"] == "101"
    (appointment,) = first["assignments"]
    assert appointment["doctor_name"] == "Соколова Анна Сергеевна"
    assert appointment["doctor_id"] == 1 and appointment["slot_id"] == sid
    assert appointment["starts_at"] == f"{day}T06:00:00Z"
    assert appointment["ends_at"] == f"{day}T06:30:00Z"


def test_S2_boundaries(api, day):
    hours(api)
    a, _ = setup_rooms(api)
    ids = [slot(api, day), slot(api, day, 2, "09:30"), slot(api, day, 1, "14:30")]
    for sid in reversed(ids):
        create(api, path(a), slot_id=sid)
    assert [s["slot_id"] for s in view(api, a, day)["rooms"][0]["assignments"]] == ids


def test_S3_booked_next_day(api, day):
    a, b = setup_rooms(api)
    create(api, path(a), slot_id=slot(api, day))
    tomorrow = day + timedelta(days=1)
    sid = slot(api, tomorrow)
    booking = create(api, "/api/appointments", slot_id=sid, patient_id=1)
    create(api, path(b), slot_id=sid)
    first, second = view(api, b, tomorrow)["rooms"]
    assert not first["assignments"] and second["assignments"][0]["slot_id"] == sid
    assert get(api, f"/api/appointments/{booking['id']}") == booking


def test_N1_priority(api, day):
    a, b = setup_rooms(api)
    sid = slot(api, day)
    create(api, path(a), slot_id=sid)
    reject(api, day, b, sid, "Врач в это время принимает в другом кабинете.")


def test_N2_busy(api, day):
    a, _ = setup_rooms(api)
    create(api, path(a), slot_id=slot(api, day))
    reject(api, day, a, slot(api, day, 2), BUSY)


def test_N3_different_department(api, day):
    a, b = setup_rooms(api, separate=True)
    create(api, path(a), slot_id=slot(api, day))
    reject(
        api, day, b, slot(api, day, 1, "14:00"), "Врач уже назначен в другой кабинет на эту дату."
    )


def test_N4_early(api, day):
    hours(api, opens="09:15")
    a, _ = setup_rooms(api)
    reject(api, day, a, slot(api, day), OUTSIDE)


def test_N5_late(api, day):
    hours(api, closes="14:45")
    a, _ = setup_rooms(api)
    reject(api, day, a, slot(api, day, 1, "14:30"), OUTSIDE)


def test_N6_shrink(api, day):
    hours(api)
    a, _ = setup_rooms(api)
    create(api, path(a), slot_id=slot(api, day, 1, "14:30"))
    before = snapshot(api, day)
    response = api.put(HOURS, json={"opens_at": "09:00", "closes_at": "14:45"})
    assert response.status_code == 409 and response.json() == {"detail": OUTSIDE}
    assert snapshot(api, day) == before


def test_N7_race(api, day):
    a, _ = setup_rooms(api)
    barrier = Barrier(2)

    def assign(sid):
        barrier.wait(timeout=5)
        return api.post(path(a), json={"slot_id": sid})

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(assign, [slot(api, day, d, "10:00") for d in (1, 2)]))
    ok, bad = sorted(results, key=lambda r: r.status_code)
    assert (ok.status_code, bad.status_code) == (201, 409)
    assert bad.json() == {"detail": BUSY}
    (saved,) = view(api, a, day)["rooms"][0]["assignments"]
    assert saved["slot_id"] == ok.json()["slot_id"]


def test_invalid_input(api, day):
    a, _ = setup_rooms(api)
    before = snapshot(api, day)
    for payload in ({"slot_id": 0}, {"slot_id": 1, "doctor_id": 2}):
        response = api.post(path(a), json=payload)
        assert response.status_code == 422 and isinstance(response.json()["detail"], str)
    assert api.put(HOURS, json={"opens_at": "12:00", "closes_at": "11:00"}).status_code == 422
    assert api.post(LIST, json={"name": " первое "}).status_code == 409
    assert api.post(path(a), json={"slot_id": 99999}).status_code == 404
    assert snapshot(api, day) == before
    reject(api, day, a, slot(api, day, 3, clinic=2), "Врач из другой поликлиники.")
    room = create(
        api, f"/api/departments/{a['department_id']}/rooms", number="103", specialties=["Терапевт"]
    )
    reject(api, day, room, slot(api, day, 2), "Специальность врача не подходит кабинету.")


def test_restart(tmp_path, day):
    db = tmp_path / "restart.sqlite3"
    with TestClient(create_app(db, demo=True), base_url="http://127.0.0.1") as client:
        hours(client)
        a, _ = setup_rooms(client)
        create(client, path(a), slot_id=slot(client, day))
        before = snapshot(client, day)
    with TestClient(create_app(db, demo=True), base_url="http://127.0.0.1") as client:
        assert snapshot(client, day) == before
