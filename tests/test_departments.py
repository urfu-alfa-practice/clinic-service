from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from app.demo import populate_demo
from app.main import create_app
from app.models import LOCAL_TIMEZONE, local_today
from app.repository import SCHEDULE_INTERVALS_SCHEMA, SCHEMA, ClinicRepository, timestamp

HOURS = "/api/clinics/1/hours"
DEPS = "/api/clinics/1/departments"
DETAIL = "/api/departments/1"
WORK = {"opens_at": "09:00", "closes_at": "15:00"}
SPECIALTIES = ["Терапевт", "Кардиолог"]


@pytest.fixture
def day():
    return local_today() + timedelta(days=1)


@pytest.fixture
def db(tmp_path, day):
    repo = ClinicRepository(tmp_path / "departments.sqlite3")
    repo.initialize()
    repo.seed_demo()
    with repo._connect() as con:
        for i, (offset, hour, minute) in enumerate(
            [(0, 8, 30), (0, 15, 0), (0, 23, 30), (1, 0, 0)], 10001
        ):
            start = datetime.combine(
                day + timedelta(days=offset), time(hour, minute), LOCAL_TIMEZONE
            )
            con.execute(
                "INSERT INTO slots VALUES (?,1,?,?)",
                (i, timestamp(start), timestamp(start + timedelta(minutes=30))),
            )
    return repo


@pytest.fixture
def api(db):
    with TestClient(create_app(db.database_path), base_url="http://127.0.0.1") as client:
        yield client


def create(api, path, body):
    response = api.post(path, json=body)
    assert response.status_code == 201, response.text
    assert response.headers["Location"].startswith(DETAIL)
    return response.json()


def setup_rooms(api):
    assert api.put(HOURS, json=WORK).status_code == 200
    assert api.get(HOURS).json() == WORK
    dep = create(api, DEPS, {"name": "Общая практика"})
    assert api.get(DEPS).json() == [dep]
    for number in ("101", "102"):
        create(api, DETAIL + "/rooms", {"number": number, "specialties": SPECIALTIES})


@pytest.fixture
def ready(api):
    setup_rooms(api)
    return api


def view(api, day):
    res = api.get(DETAIL, params={"date": day.isoformat()})
    assert res.status_code == 200
    return res.json()["rooms"]


def slot(api, day, doctor, hour):
    slots = api.get("/api/slots", params={"clinic_id": 1, "date": day.isoformat()}).json()
    return next(
        s["id"]
        for s in slots
        if s["doctor_id"] == doctor
        and datetime.fromisoformat(s["starts_at"]).astimezone(LOCAL_TIMEZONE).strftime("%H:%M")
        == hour
    )


def path(room):
    return f"/api/rooms/{room}/assignments"


def assign(api, room, slot_id):
    return create(api, path(room), {"slot_id": slot_id})


def snapshot(db):
    with db._connect() as con:
        return list(con.iterdump())


def reject(api, db, room, slot_id, message, status=409):
    before = snapshot(db)
    res = api.post(path(room), json={"slot_id": slot_id})
    assert res.status_code == status
    assert res.json() == {"detail": message}
    assert snapshot(db) == before


def test_S1_admin_flow(api, day):
    setup_rooms(api)
    item = assign(api, 1, slot(api, day, 1, "09:00"))
    a, b = view(api, day)
    assert a["number"] == "101" and a["assignments"] == [item]
    assert item["full_name"] == "Соколова Анна Сергеевна"
    assert item["starts_at"] == f"{day}T09:00:00+03:00"
    assert item["ends_at"] == f"{day}T09:30:00+03:00"
    assert b["assignments"] == [] and b["specialties"] == SPECIALTIES
    assert view(api, day + timedelta(days=1))[0]["assignments"] == []


def test_S2_touching_and_boundaries(ready, day):
    items = [
        assign(ready, 1, slot(ready, day, d, h))
        for d, h in [(1, "09:00"), (2, "09:30"), (1, "14:30")]
    ]
    assert view(ready, day)[0]["assignments"] == items


def test_S3_midnight(ready, day):
    assert ready.put(HOURS, json={"opens_at": "00:00", "closes_at": "24:00"}).status_code == 200
    a = assign(ready, 1, 10003)
    b = assign(ready, 2, 10004)
    assert view(ready, day)[0]["assignments"] == [a]
    assert view(ready, day + timedelta(days=1))[1]["assignments"] == [b]


def test_S4_upgrade(tmp_path, day):
    repo = ClinicRepository(tmp_path / "old.sqlite3")
    with repo._connect() as con:
        con.executescript(SCHEMA + SCHEDULE_INTERVALS_SCHEMA + "PRAGMA user_version=2;")
        populate_demo(con, today=day - timedelta(days=1))
    old = repo.list_appointments()
    booked = next(
        a
        for a in old
        if a.doctor_name == "Соколова Анна Сергеевна"
        and a.starts_at.astimezone(LOCAL_TIMEZONE).date() == day
    )
    repo.initialize()
    with TestClient(create_app(repo.database_path, demo=True), base_url="http://127.0.0.1") as api:
        assert api.get(HOURS).json() == {"opens_at": "00:00", "closes_at": "24:00"}
        assert api.get(DEPS).json() == []
        setup_rooms(api)
        assert assign(api, 1, booked.slot_id)["slot_id"] == booked.slot_id
        assert repo.list_appointments() == old
        with repo._connect() as con:
            assert con.execute("PRAGMA user_version").fetchone()[0] == 3
            assert not con.execute("PRAGMA foreign_key_check").fetchall()


def test_N1_priority(ready, db, day):
    sid = slot(ready, day, 1, "09:00")
    assign(ready, 1, sid)
    reject(ready, db, 2, sid, "Врач уже принимает в другом кабинете в это время.")


def test_N2_busy(ready, db, day):
    assign(ready, 1, slot(ready, day, 1, "09:00"))
    reject(ready, db, 1, slot(ready, day, 2, "09:00"), "Кабинет занят другим врачом в это время.")


def test_N3_same_date(ready, db, day):
    assign(ready, 1, slot(ready, day, 1, "09:00"))
    reject(
        ready, db, 2, slot(ready, day, 1, "14:00"), "На эту дату врачу уже назначен другой кабинет."
    )


@pytest.mark.parametrize("sid", [10001, 10002])
def test_N4_outside(ready, db, sid):
    reject(ready, db, 1, sid, "Слот выходит за рабочие часы поликлиники.")


def test_N5_shrink(ready, db, day):
    assign(ready, 1, slot(ready, day, 1, "14:30"))
    before = snapshot(db)
    response = ready.put(HOURS, json={**WORK, "closes_at": "14:30"})
    assert response.status_code == 409
    assert response.json() == {"detail": "Новые часы исключают существующее назначение."}
    assert ready.get(HOURS).json() == WORK and snapshot(db) == before


def test_N6_race(ready, day):
    barrier = Barrier(2, timeout=10)
    ids = [slot(ready, day, d, "10:00") for d in (1, 2)]

    def post(sid):
        barrier.wait()
        return ready.post(path(1), json={"slot_id": sid})

    with ThreadPoolExecutor(2) as pool:
        winner, loser = sorted(pool.map(post, ids), key=lambda r: r.status_code)
    assert (winner.status_code, loser.status_code) == (201, 409)
    assert loser.json() == {"detail": "Кабинет занят другим врачом в это время."}
    assert view(ready, day)[0]["assignments"] == [winner.json()]


def test_invalid_requests(ready, db, day):
    before = snapshot(db)
    for opening in ["09:15", "15:00", "24:00"]:
        assert ready.put(HOURS, json={**WORK, "opens_at": opening}).status_code == 422
    for specs in [[], [" "], ["Терапевт", " терапевт "], ["a\x00"]]:
        assert (
            ready.post(DETAIL + "/rooms", json={"number": "103", "specialties": specs}).status_code
            == 422
        )
    assert ready.post(DEPS, json={"name": " общая ПРАКТИКА "}).status_code == 409
    assert (
        ready.post(
            DETAIL + "/rooms", json={"number": "101", "specialties": SPECIALTIES}
        ).status_code
        == 409
    )
    assert snapshot(db) == before
    reject(ready, db, 1, 999999, "Слот не найден.", 404)
    foreign = ready.get("/api/slots", params={"clinic_id": 2, "date": day.isoformat()}).json()[0]
    reject(ready, db, 1, foreign["id"], "Врач работает в другой поликлинике.")
    create(ready, DETAIL + "/rooms", {"number": "103", "specialties": ["Кардиолог"]})
    sid = slot(ready, day, 1, "09:00")
    reject(ready, db, 3, sid, "Специальность врача не подходит кабинету.")
    assign(ready, 1, sid)
    reject(ready, db, 1, sid, "Слот уже назначен в этот кабинет.")
