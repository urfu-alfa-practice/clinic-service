"""Пользовательские сценарии через HTTP с отдельной SQLite-базой на каждый тест."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from app.demo import populate_demo
from app.main import create_app
from app.models import LOCAL_TIMEZONE, ScheduleIntervalCreate, local_today
from app.repository import SCHEDULE_INTERVALS_SCHEMA, SCHEMA, ClinicRepository, timestamp

HOURS = "/api/clinics/1/working-hours"
DEPARTMENTS = "/api/clinics/1/departments"
DEFAULT_HOURS = {"opens_at": "08:00", "closes_at": "20:00"}
P2 = "В кабинете уже принимает другой врач в это время."
P3 = "Врач уже назначен в другой кабинет на эту дату."
P4 = "Слот выходит за рабочие часы поликлиники."


def demo_client(path):
    return TestClient(create_app(path, demo=True), base_url="http://127.0.0.1")


@pytest.fixture
def api(tmp_path: Path):
    with demo_client(tmp_path / "departments.sqlite3") as client:
        yield client


def get(client, url, **params):
    response = client.get(url, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def day(offset=1):
    return (local_today() + timedelta(days=offset)).isoformat()


def schedule(client, offset=1):
    return get(client, "/api/slots", clinic_id=1, date=day(offset))


def slot(client, doctor=1, at="09:00", offset=1):
    matches = [
        s
        for s in schedule(client, offset)
        if s["doctor_id"] == doctor
        and datetime.fromisoformat(s["starts_at"]).astimezone(LOCAL_TIMEZONE).strftime("%H:%M")
        == at
    ]
    assert len(matches) == 1
    return matches[0]["id"]


def hours(client, opening, closing):
    data = {"opens_at": opening, "closes_at": closing}
    response = client.put(HOURS, json=data)
    assert response.status_code == 200, response.text
    assert response.json() == get(client, HOURS) == data


def department(client, name="Консультативное", clinic=1):
    response = client.post(f"/api/clinics/{clinic}/departments", json={"name": name})
    assert response.status_code == 201, response.text
    key = response.json()["id"]
    assert response.json() == {"id": key, "clinic_id": clinic, "name": name}
    assert response.headers["location"] == f"/api/departments/{key}"
    return key


def room(client, dep, number="101", specialties=("Терапевт", "Кардиолог")):
    response = client.post(
        f"/api/departments/{dep}/rooms", json={"number": number, "specialties": list(specialties)}
    )
    assert response.status_code == 201, response.text
    key = response.json()["id"]
    assert response.json() == {
        "id": key,
        "department_id": dep,
        "number": number,
        "specialties": list(specialties),
    }
    assert response.headers["location"] == f"/api/rooms/{key}"
    return key


def view(client, dep, offset=1):
    result = get(client, f"/api/departments/{dep}", date=day(offset))
    assert result["id"] == dep and result["date"] == day(offset)
    return result["rooms"]


def assign(client, cabinet, slot_id):
    return client.post(f"/api/rooms/{cabinet}/assignments", json={"slot_id": slot_id})


def accepted(client, cabinet, slot_id):
    response = assign(client, cabinet, slot_id)
    assert response.status_code == 201, response.text
    assert response.headers["location"] == f"/api/rooms/{cabinet}/assignments/{slot_id}"
    assert (response.json()["slot_id"], response.json()["room_id"]) == (slot_id, cabinet)
    return response.json()


def rejected(client, cabinet, slot_id, message, *departments, status=409, offset=1):
    def snapshot():
        return (
            [view(client, dep, offset) for dep in departments],
            schedule(client, offset),
            get(client, "/api/appointments"),
        )

    before = snapshot()
    response = assign(client, cabinet, slot_id)
    assert response.status_code == status, response.text
    assert response.json() == {"detail": message}
    assert snapshot() == before


def test_S1_admin_path(api):
    assert get(api, DEPARTMENTS) == []
    hours(api, "09:00", "18:00")
    dep = department(api)
    cabinet = room(api, dep)
    booked = slot(api)
    before = schedule(api)
    assert next(s for s in before if s["id"] == booked)["appointment_id"] is not None
    expected = {
        "room_id": cabinet,
        "slot_id": booked,
        "doctor_id": 1,
        "doctor_name": "Соколова Анна Сергеевна",
        "specialty": "Терапевт",
        "starts_at": f"{day()}T09:00:00+03:00",
        "ends_at": f"{day()}T09:30:00+03:00",
    }
    assert accepted(api, cabinet, booked) == expected
    info = {"id": dep, "clinic_id": 1, "name": "Консультативное"}
    assert get(api, DEPARTMENTS) == [info]
    assert get(api, f"/api/departments/{dep}") == {
        **info,
        "date": day(),
        "rooms": [
            {
                "id": cabinet,
                "department_id": dep,
                "number": "101",
                "specialties": ["Терапевт", "Кардиолог"],
                "assignments": [expected],
            }
        ],
    }
    assert schedule(api) == before


def test_S2_adjacent_and_inclusive_hours(api):
    hours(api, "09:00", "10:00")
    dep = department(api)
    first = room(api, dep)
    second = room(api, dep, "102")
    later = accepted(api, first, slot(api, 2, "09:30"))
    earlier = accepted(api, first, slot(api))
    rooms = view(api, dep)
    assert [r["id"] for r in rooms] == [first, second]
    assert rooms[0]["assignments"] == [earlier, later]
    assert rooms[1]["assignments"] == []


def test_S3_same_room_and_next_day(api):
    dep = department(api)
    first = room(api, dep)
    second = room(api, dep, "102")
    morning = accepted(api, first, slot(api))
    afternoon = accepted(api, first, slot(api, at="14:00"))
    following = accepted(api, second, slot(api, offset=2))
    assert [r["assignments"] for r in view(api, dep)] == [[morning, afternoon], []]
    assert [r["assignments"] for r in view(api, dep, 2)] == [[], [following]]


def test_S4_migrate_and_reopen(tmp_path):
    path = tmp_path / "v2.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(SCHEMA + SCHEDULE_INTERVALS_SCHEMA + "PRAGMA user_version=2;")
        populate_demo(db, today=local_today())
    ClinicRepository(path).create_schedule_interval(
        ScheduleIntervalCreate(
            clinic_id=1, doctor_id=1, date=day(), start_time="16:00", end_time="17:00"
        )
    )

    def snapshot():
        with closing(sqlite3.connect(path)) as db:
            return {
                table: db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                for table in (
                    "doctors",
                    "schedule_intervals",
                    "slots",
                    "patients",
                    "appointments",
                    "lab_results",
                )
            }

    before = snapshot()
    assert len(before["schedule_intervals"]) == 1
    for _ in range(2):
        with demo_client(path) as client:
            with closing(sqlite3.connect(path)) as db:
                assert db.execute("PRAGMA user_version").fetchone()[0] == 3
            for clinic in range(1, 6):
                assert get(client, f"/api/clinics/{clinic}/working-hours") == DEFAULT_HOURS
                assert get(client, f"/api/clinics/{clinic}/departments") == []
            assert snapshot() == before
    with demo_client(path) as client:
        dep = department(client)
        cabinet = room(client, dep)
        booked = slot(client)
        result = accepted(client, cabinet, booked)
        assert view(client, dep)[0]["assignments"] == [result]
        assert snapshot() == before


def test_N1_doctor_overlap_precedes_daily_limit(api):
    dep = department(api)
    first = room(api, dep)
    second = room(api, dep, "102")
    accepted(api, first, slot(api))
    rejected(api, second, slot(api), "Врач уже принимает в другом кабинете в это время.", dep)
    accepted(api, first, slot(api, at="14:00"))
    rejected(
        api, second, slot(api, at="14:00"), "Врач уже принимает в другом кабинете в это время.", dep
    )


def test_N2_room_occupied(api):
    dep = department(api)
    cabinet = room(api, dep)
    accepted(api, cabinet, slot(api))
    rejected(api, cabinet, slot(api, 2), P2, dep)


def test_N3_different_department_same_day(api):
    one, two = department(api), department(api, "Второе")
    accepted(api, room(api, one), slot(api))
    rejected(api, room(api, two, "102"), slot(api, at="14:00"), P3, one, two)


def test_N4_before_opening(api):
    hours(api, "09:30", "18:00")
    dep = department(api)
    rejected(api, room(api, dep), slot(api), P4, dep)


def test_N5_after_closing(api):
    hours(api, "08:00", "14:00")
    dep = department(api)
    rejected(api, room(api, dep), slot(api, at="14:00"), P4, dep)


def test_N6_hours_conflict(api):
    dep = department(api)
    result = accepted(api, room(api, dep), slot(api))
    response = api.put(HOURS, json={"opens_at": "09:30", "closes_at": "20:00"})
    assert response.status_code == 409
    assert response.json() == {"detail": "Новые часы исключают существующие будущие назначения."}
    assert get(api, HOURS) == DEFAULT_HOURS
    assert view(api, dep)[0]["assignments"] == [result]


def test_N7_other_clinic(api):
    dep = department(api, clinic=2)
    rejected(api, room(api, dep), slot(api), "Врач и кабинет относятся к разным поликлиникам.", dep)


def test_N8_wrong_specialty(api):
    dep = department(api)
    cabinet = room(api, dep, specialties=["Кардиолог"])
    rejected(api, cabinet, slot(api), "Специальность врача не подходит для кабинета.", dep)


def test_N9_duplicate_assignment(api):
    dep = department(api)
    cabinet = room(api, dep)
    accepted(api, cabinet, slot(api))
    rejected(api, cabinet, slot(api), "Слот уже назначен в этот кабинет.", dep)


def test_N10_concurrent_assignments(api):
    dep = department(api)
    cabinet = room(api, dep)
    slots = [slot(api), slot(api, 2)]
    before = schedule(api)
    barrier = Barrier(2, timeout=5)

    def submit(key):
        barrier.wait()
        return assign(api, cabinet, key)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(submit, slots))
    winner, loser = sorted(responses, key=lambda r: r.status_code)
    assert (winner.status_code, loser.status_code) == (201, 409)
    assert loser.json() == {"detail": P2}
    assert winner.json()["slot_id"] == slots[responses.index(winner)]
    assert view(api, dep)[0]["assignments"] == [winner.json()]
    assert schedule(api) == before


def test_N11_invalid_hours(api):
    response = api.put(HOURS, json={"opens_at": "08:15", "closes_at": "20:00"})
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "opens_at"]
    assert get(api, HOURS) == DEFAULT_HOURS


def test_N12_missing_slot(api):
    dep = department(api)
    rejected(api, room(api, dep), 99999, "Слот не найден.", dep, status=404)


def test_N13_past_slot(api):
    dep = department(api)
    rejected(api, room(api, dep), slot(api, offset=-1), "Слот уже начался.", dep, offset=-1)


def test_N14_moscow_midnight(api):
    hours(api, "00:00", "20:00")
    dep = department(api)
    first, second = room(api, dep), room(api, dep, "102")
    response = api.post(
        "/schedule/manage",
        data={
            "clinic_id": 1,
            "doctor_id": 1,
            "date": day(),
            "start_time": "00:30",
            "end_time": "01:00",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    early = accepted(api, first, slot(api, at="00:30"))
    assert early["starts_at"] == f"{day()}T00:30:00+03:00"
    assert view(api, dep)[0]["assignments"] == [early]
    assert view(api, dep, 0)[0]["assignments"] == []
    rejected(api, second, slot(api), P3, dep)


def test_N15_legacy_overlapping_slots(tmp_path):
    path = tmp_path / "overlap.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(SCHEMA + SCHEDULE_INTERVALS_SCHEMA + "PRAGMA user_version=2;")
        populate_demo(db, today=local_today())
        start = datetime.fromisoformat(f"{day()}T09:15:00+03:00")
        db.execute(
            "INSERT INTO slots (doctor_id, starts_at, ends_at) VALUES (1, ?, ?)",
            (timestamp(start), timestamp(start + timedelta(minutes=30))),
        )
    with demo_client(path) as client:
        dep = department(client)
        cabinet = room(client, dep)
        accepted(client, cabinet, slot(client))
        rejected(
            client,
            cabinet,
            slot(client, at="09:15"),
            "Врач уже принимает в этом кабинете в это время.",
            dep,
        )


def test_normalized_keys_and_distinct_scopes(api):
    dep = department(api)
    response = api.post(DEPARTMENTS, json={"name": "  КОНСУЛЬТАТИВНОЕ "})
    assert response.status_code == 409
    assert response.json() == {"detail": "В поликлинике уже есть отделение с таким названием."}
    assert len(get(api, DEPARTMENTS)) == 1
    other = department(api, clinic=2)
    first = room(api, dep, "101А", ["тЕрАпЕвТ"])
    room(api, other, "101А")
    repeat = api.post(
        f"/api/departments/{dep}/rooms", json={"number": " 101а ", "specialties": ["Терапевт"]}
    )
    assert repeat.status_code == 409
    assert repeat.json() == {"detail": "В отделении уже есть кабинет с таким номером."}
    assert len(view(api, dep)) == 1
    accepted(api, first, slot(api))


@pytest.mark.parametrize("values", [[], [" "], ["Терапевт", " терапевт "], ["Терапевт", "А\x00Б"]])
def test_invalid_specialties_do_not_create_room(api, values):
    dep = department(api)
    response = api.post(
        f"/api/departments/{dep}/rooms", json={"number": "101", "specialties": values}
    )
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"][:2] == ["body", "specialties"]
    assert view(api, dep) == []


@pytest.mark.parametrize("closing", ["08:00", "07:30", "25:00", "17:15", "18:00:00"])
def test_invalid_closing_does_not_change_hours(api, closing):
    response = api.put(HOURS, json={"opens_at": "08:00", "closes_at": closing})
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)
    assert get(api, HOURS) == DEFAULT_HOURS


def test_cancellation_preserves_assignment(api):
    dep = department(api)
    cabinet = room(api, dep)
    key = slot(api)
    booking = next(s["appointment_id"] for s in schedule(api) if s["id"] == key)
    assignment = accepted(api, cabinet, key)
    cancelled = api.post(f"/api/appointments/{booking}/cancel")
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
    assert view(api, dep)[0]["assignments"] == [assignment]


def test_rolled_back_migration(tmp_path):
    path = tmp_path / "partial.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(
            SCHEMA
            + SCHEDULE_INTERVALS_SCHEMA
            + "PRAGMA user_version=2; CREATE TABLE rooms (id INTEGER);"
        )
    with pytest.raises(sqlite3.OperationalError, match="rooms already exists"):
        ClinicRepository(path).initialize()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert [r[1] for r in db.execute("PRAGMA table_info(clinics)")] == ["id", "name", "address"]
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='departments'").fetchone()
