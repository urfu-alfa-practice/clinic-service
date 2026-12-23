"""Полный цикл HTTP-запросов на отдельной SQLite-базе для каждого теста."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier

import pytest

from app.models import LOCAL_TIMEZONE
from app.repository import timestamp

DEPARTMENTS = "/api/clinics/1/departments"
HOURS = "/api/clinics/1/hours"
ROOMS = "/api/departments/1/rooms"
SPECIALTIES = ["Терапевт", "Кардиолог"]


def prepare(repository):
    # Слоты 1 и 2 из conftest начинаются в 10:00 МСК, слот 4 в 10:30.
    with repository._connect() as db:
        start = datetime.fromisoformat(
            db.execute("SELECT starts_at FROM slots WHERE id=1").fetchone()[0]
        )
        db.execute("INSERT INTO doctors VALUES (4,1,'Врач Четвёртый','Терапевт')")
        db.executemany(
            "INSERT INTO slots VALUES (?,?,?,?)",
            [
                (
                    sid,
                    doc,
                    timestamp(start + timedelta(minutes=offset)),
                    timestamp(start + timedelta(minutes=offset + 30)),
                )
                for sid, doc, offset in [
                    (7, 1, 60),
                    (8, 1, -30),
                    (9, 1, 120),
                    (10, 1, 870),
                    (11, 2, 120),
                    (12, 4, 120),
                    (13, 2, 30),
                    (14, 1, 15),
                    (15, 2, 15),
                    (16, 1, 90),
                ]
            ],
        )
    return start.astimezone(LOCAL_TIMEZONE).date()


def hours(client, day, opens="10:00", closes="12:00"):
    return client.put(f"{HOURS}/{day.isoweekday()}", json={"opens_at": opens, "closes_at": closes})


def assign(client, room, slot):
    return client.post(f"/api/rooms/{room}/assignments", json={"slot_id": slot})


def view(client, day):
    response = client.get("/api/departments/1", params={"date": day.isoformat()})
    assert response.status_code == 200
    return response.json()


def setup_day(client, repository):
    day = prepare(repository)
    assert hours(client, day).status_code == 200
    dep = client.post(DEPARTMENTS, json={"name": "Терапия"})
    assert dep.status_code == 201
    assert dep.headers["location"].startswith("/api/departments/1?")
    for number in ("101", "102"):
        room = client.post(ROOMS, json={"number": number, "specialties": SPECIALTIES})
        assert room.status_code == 201
        assert room.headers["location"] == f"/api/rooms/{room.json()['id']}"
        assert room.json()["specialties"] == SPECIALTIES
    response = assign(client, 1, 1)
    assert response.status_code == 201
    assert response.headers["location"] == "/api/rooms/1/assignments/1"
    return day


def snapshot(repository):
    with repository._connect() as db:
        return list(db.iterdump())


def refused(client, repository, day, room, slot, reason, status=409):
    before = view(client, day)
    stored = snapshot(repository)
    result = assign(client, room, slot)
    assert result.status_code == status
    assert result.json()["detail"].startswith(reason)
    assert view(client, day) == before
    assert snapshot(repository) == stored


def test_s1_department_workflow(client, repository):
    appointment = client.post("/api/appointments", json={"slot_id": 1, "patient_id": 1})
    assert appointment.status_code == 201
    day = setup_day(client, repository)
    assert client.get(HOURS).json() == [
        {"clinic_id": 1, "weekday": day.isoweekday(), "opens_at": "10:00", "closes_at": "12:00"}
    ]
    result = view(client, day)
    assert client.get(DEPARTMENTS).json() == [{"id": 1, "clinic_id": 1, "name": "Терапия"}]
    assert client.get("/api/clinics/2/departments").json() == []
    assert result["name"] == "Терапия"
    a, b = result["rooms"]
    assert [a["number"], b["number"]] == ["101", "102"]
    assert a["specialties"] == SPECIALTIES
    assert b["assignments"] == []
    (visit,) = a["assignments"]
    assert (visit["doctor_id"], visit["slot_id"], visit["doctor_name"]) == (
        1,
        1,
        "Соколова Анна Сергеевна",
    )
    assert datetime.fromisoformat(visit["starts_at"]).astimezone(LOCAL_TIMEZONE).hour == 10
    assert client.get(appointment.headers["location"]).json() == appointment.json()
    assert client.post(appointment.headers["location"] + "/cancel").status_code == 200
    assert view(client, day) == result


def test_s2_p1_before_p3(client, repository):
    day = setup_day(client, repository)
    refused(client, repository, day, 2, 1, "П1.")
    refused(client, repository, day, 2, 14, "П1.")


def test_s3_p2_busy_room(client, repository):
    day = setup_day(client, repository)
    for slot in (2, 15):
        refused(client, repository, day, 1, slot, "П2.")


def test_s4_p3_same_day(client, repository):
    day = setup_day(client, repository)
    refused(client, repository, day, 2, 7, "П3.")


def test_s5_p4_boundaries(client, repository):
    day = setup_day(client, repository)
    assert assign(client, 1, 16).status_code == 201
    assert [a["slot_id"] for a in view(client, day)["rooms"][0]["assignments"]] == [1, 16]


def test_s6_p4_outside(client, repository):
    day = setup_day(client, repository)
    for slot in (8, 9):
        refused(client, repository, day, 1, slot, "П4.")


def test_s7_p4_partial(client, repository):
    day = setup_day(client, repository)
    assert hours(client, day, "09:45", "11:45").status_code == 200
    for slot in (8, 16):
        refused(client, repository, day, 1, slot, "П4.")


def test_s8_adjacent(client, repository):
    day = setup_day(client, repository)
    for slot in (13, 7):
        assert assign(client, 1, slot).status_code == 201
    assert [a["doctor_id"] for a in view(client, day)["rooms"][0]["assignments"]] == [1, 2, 1]


def test_s9_moscow_midnight(client, repository):
    day = setup_day(client, repository)
    tomorrow = day + timedelta(days=1)
    assert hours(client, tomorrow, "00:00").status_code == 200
    assert assign(client, 2, 10).status_code == 201
    assert view(client, day)["rooms"][1]["assignments"] == []
    assert view(client, tomorrow)["rooms"][1]["assignments"][0]["slot_id"] == 10


def test_s10_repeat(client, repository):
    day = setup_day(client, repository)
    before = view(client, day)
    response = assign(client, 1, 1)
    assert response.status_code == 200 and response.json()["slot_id"] == 1
    assert view(client, day) == before


def test_s11_missing_hours(client, repository):
    day = setup_day(client, repository) + timedelta(days=1)
    refused(client, repository, day, 2, 10, "П4.")


def test_s12_hours_change(client, repository):
    day = setup_day(client, repository)
    before = snapshot(repository)
    assert hours(client, day, "10:30").status_code == 409
    assert client.get(HOURS).json()[0]["opens_at"] == "10:00"
    assert snapshot(repository) == before


def race(action, values):
    barrier = Barrier(2)

    def run(value):
        barrier.wait(timeout=5)
        return action(value)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(run, values))
    assert sorted(r.status_code for r in responses) == [201, 409]
    return next(r for r in responses if r.status_code == 409)


def test_s13_concurrent_assignments(client, repository):
    day = setup_day(client, repository)
    assert hours(client, day, "10:00", "13:00").status_code == 200
    error = race(lambda slot: assign(client, 2, slot), [11, 12])
    assert error.json()["detail"].startswith("П2.")
    (visit,) = view(client, day)["rooms"][1]["assignments"]
    assert visit["doctor_id"] in (2, 4)


def test_s14_clinic_and_specialty(client, repository):
    day = setup_day(client, repository)
    refused(client, repository, day, 2, 3, "Врач работает")
    assert client.post(ROOMS, json={"number": "103", "specialties": ["Хирург"]}).status_code == 201
    refused(client, repository, day, 3, 2, "Кабинет не подходит")


def test_s15_duplicate_names_and_numbers(client, repository):
    setup_day(client, repository)
    assert client.post(DEPARTMENTS, json={"name": " терапия "}).status_code == 409
    race(lambda name: client.post(DEPARTMENTS, json={"name": name}), ["Осмотр", "осмотр"])
    rooms = "/api/departments/2/rooms"

    def create(number):
        return client.post(rooms, json={"number": number, "specialties": SPECIALTIES})

    assert create("101").status_code == 409
    race(create, ["104А", "104а"])
    assert len(client.get(DEPARTMENTS).json()) == 2
    with repository._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM rooms").fetchone()[0] == 3
        assert db.execute("SELECT COUNT(*) FROM room_specialties").fetchone()[0] == 6


def test_s16_invalid_input(client, repository):
    day = setup_day(client, repository)
    before = snapshot(repository)
    for values in ([], [" "], ["ЛОР", " лор "]):
        assert client.post(ROOMS, json={"number": "103", "specialties": values}).status_code == 422
    assert hours(client, day, "12:00", "10:00").status_code == 422
    assert snapshot(repository) == before
    refused(client, repository, day, 1, 999, "Слот не найден", 404)
    refused(client, repository, day, 999, 1, "Кабинет не найден", 404)


def test_booking_without_room_protected(client, repository):
    day = setup_day(client, repository)
    assert client.post("/api/appointments", json={"patient_id": 1, "slot_id": 7}).status_code == 201
    before = snapshot(repository)
    assert hours(client, day, "10:00", "11:00").status_code == 409
    assert snapshot(repository) == before


def test_overlapping_slots_same_doctor_room(client, repository):
    day = setup_day(client, repository)
    refused(client, repository, day, 1, 14, "У врача уже есть")


def test_upgrade_v2_with_existing_bookings(tmp_path):
    import sqlite3

    from app.repository import SCHEDULE_INTERVALS_SCHEMA, SCHEMA, ClinicRepository

    path = tmp_path / "existing.sqlite3"
    repo = ClinicRepository(path)
    with repo._connect() as db:
        db.executescript(SCHEMA)
        db.execute(SCHEDULE_INTERVALS_SCHEMA)
        db.execute("PRAGMA user_version=2")
        db.execute("INSERT INTO clinics VALUES(1,'Поликлиника','Улица')")
        db.execute("INSERT INTO doctors VALUES(1,1,'Врач','Терапевт')")
        db.execute(
            "INSERT INTO patients VALUES(1,'Пациент','1990-01-01','','2026-01-01T00:00:00+00:00')"
        )
        db.execute(
            "INSERT INTO slots VALUES(1,1,'2027-01-11T06:00:00+00:00','2027-01-11T06:30:00+00:00')"
        )
        db.execute(
            "INSERT INTO appointments(id,slot_id,patient_id,created_at) VALUES(1,1,1,'2026-01-01T00:00:00+00:00')"
        )
    old = repo.list_appointments()
    for _ in range(2):
        repo.initialize()
        assert repo.list_appointments() == old
        with repo._connect() as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 3
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("INSERT INTO room_assignments VALUES (1,999)")
