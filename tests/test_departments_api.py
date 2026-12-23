"""Сценарии документа проектирования. Каждый тест работает с отдельной базой SQLite."""

import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from threading import Barrier
from typing import NamedTuple

import pytest
from fastapi.testclient import TestClient

from app.demo import populate_demo
from app.main import create_app
from app.models import LOCAL_TIMEZONE, local_today
from app.repository import SCHEDULE_INTERVALS_SCHEMA, SCHEMA, timestamp

BASE_URL = "http://127.0.0.1"
DEPARTMENTS = "/api/clinics/1/departments"
HOURS = "/api/clinics/1/hours"
SPECIALTIES = ["Терапевт", "Кардиолог"]


@pytest.fixture
def api(tmp_path: Path) -> Iterator[TestClient]:
    app = create_app(tmp_path / "clinic.sqlite3", demo=True)
    with TestClient(app, base_url=BASE_URL) as client:
        yield client


@pytest.fixture
def day() -> date:
    return local_today() + timedelta(days=1)


def get(api: TestClient, path: str):
    response = api.get(path)
    assert response.status_code == 200, response.text
    return response.json()


def schedule(api: TestClient, day: date, clinic: int = 1) -> dict:
    slots = get(api, f"/api/slots?clinic_id={clinic}&date={day}")
    return {
        (
            s["doctor_id"],
            datetime.fromisoformat(s["starts_at"]).astimezone(LOCAL_TIMEZONE).strftime("%H:%M"),
        ): s
        for s in slots
    }


def set_hours(api: TestClient, opens: str = "09:00", closes: str = "15:00") -> dict:
    hours = {"opens_at": opens, "closes_at": closes}
    response = api.put(HOURS, json=hours)
    assert response.status_code == 200, response.text
    assert response.json() == hours
    return hours


def create_department(api: TestClient, name: str = "Консультативное", clinic: int = 1) -> dict:
    response = api.post(f"/api/clinics/{clinic}/departments", json={"name": name})
    assert response.status_code == 201, response.text
    department = response.json()
    assert department == {"id": department["id"], "name": name.strip(), "clinic_id": clinic}
    assert response.headers["Location"] == f"/api/departments/{department['id']}"
    return department


def create_room(
    api: TestClient, department: int, number: str, specialties: list[str] | None = None
) -> dict:
    values = SPECIALTIES if specialties is None else specialties
    response = api.post(
        f"/api/departments/{department}/rooms", json={"number": number, "specialties": values}
    )
    assert response.status_code == 201, response.text
    room = response.json()
    assert room == {
        "id": room["id"],
        "department_id": department,
        "number": number.strip(),
        "specialties": [s.strip() for s in values],
    }
    assert response.headers["Location"] == f"/api/departments/{department}#room-{room['id']}"
    return room


def assign(api: TestClient, room: dict, slot: dict) -> dict:
    response = api.post(f"/api/rooms/{room['id']}/assignments", json={"slot_id": slot["id"]})
    assert response.status_code == 201, response.text
    day = datetime.fromisoformat(slot["starts_at"]).astimezone(LOCAL_TIMEZONE).date()
    assert response.headers["Location"] == (
        f"/api/departments/{room['department_id']}?date={day}#slot-{slot['id']}"
    )
    expected = {
        "room_id": room["id"],
        "slot_id": slot["id"],
        "doctor_id": slot["doctor_id"],
        "doctor_name": slot["doctor_name"],
        "specialty": slot["specialty"],
        "starts_at": slot["starts_at"],
        "ends_at": slot["ends_at"],
    }
    assert response.json() == expected
    return expected


class Rooms(NamedTuple):
    department: int
    first: dict
    second: dict

    def view(self, api: TestClient, day: date) -> list[dict]:
        return get(api, f"/api/departments/{self.department}?date={day}")["rooms"]


def prepare_rooms(api: TestClient) -> Rooms:
    set_hours(api)
    department = create_department(api)["id"]
    return Rooms(
        department, create_room(api, department, "101"), create_room(api, department, "102")
    )


def test_s1_department_and_booked_slot(api: TestClient, day: date) -> None:
    assert get(api, DEPARTMENTS) == {
        "clinic_id": 1,
        "hours": {"opens_at": "08:00", "closes_at": "20:00"},
        "departments": [],
    }
    hours = set_hours(api)
    department = create_department(api)
    assert get(api, DEPARTMENTS) == {"clinic_id": 1, "hours": hours, "departments": [department]}
    path = f"/api/departments/{department['id']}"
    assert get(api, path) == {**department, "date": day.isoformat(), "rooms": []}
    room = create_room(api, department["id"], "101")
    before = schedule(api, day)
    slot = before[1, "09:00"]
    assert slot["appointment_id"] is not None
    appointment = f"/api/appointments/{slot['appointment_id']}"
    booking = get(api, appointment)
    assignment = assign(api, room, slot)

    expected = {
        **department,
        "date": day.isoformat(),
        "rooms": [{**room, "assignments": [assignment]}],
    }
    assert get(api, f"{path}?date={day}") == get(api, path) == expected
    assert schedule(api, day) == before
    assert get(api, appointment) == booking
    assert api.post(f"{appointment}/cancel").status_code == 200
    assert get(api, path) == expected


def test_s2_adjacent_slots_at_both_boundaries(api: TestClient, day: date) -> None:
    rooms = prepare_rooms(api)
    set_hours(api, "09:00", "10:00")
    slots = schedule(api, day)
    # Обратный порядок вставки позволяет проверить сортировку при чтении.
    second = assign(api, rooms.first, slots[2, "09:30"])
    first = assign(api, rooms.first, slots[1, "09:00"])
    assert rooms.view(api, day) == [
        {**rooms.first, "assignments": [first, second]},
        {**rooms.second, "assignments": []},
    ]


def test_s3_separated_slots_in_same_room(api: TestClient, day: date) -> None:
    rooms = prepare_rooms(api)
    slots = schedule(api, day)
    morning = assign(api, rooms.first, slots[1, "09:00"])
    afternoon = assign(api, rooms.first, slots[1, "14:00"])
    assert rooms.view(api, day)[0]["assignments"] == [morning, afternoon]
    between = assign(api, rooms.first, slots[2, "10:00"])
    assert rooms.view(api, day)[0]["assignments"] == [morning, between, afternoon]


def test_s4_room_can_change_at_moscow_midnight(api: TestClient, day: date) -> None:
    rooms = prepare_rooms(api)
    set_hours(api, "00:00", "23:30")
    tomorrow = day + timedelta(days=1)
    for when, start, end in [(day, "23:00", "23:30"), (tomorrow, "00:00", "00:30")]:
        response = api.post(
            "/schedule/manage",
            data={
                "clinic_id": 1,
                "doctor_id": 1,
                "date": when.isoformat(),
                "start_time": start,
                "end_time": end,
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
    evening = assign(api, rooms.first, schedule(api, day)[1, "23:00"])
    midnight = assign(api, rooms.second, schedule(api, tomorrow)[1, "00:00"])
    assert evening["starts_at"][:10] == midnight["starts_at"][:10]
    assert [r["assignments"] for r in rooms.view(api, day)] == [[evening], []]
    assert [r["assignments"] for r in rooms.view(api, tomorrow)] == [[], [midnight]]

    # В 00:00 и 09:00 по МСК дата одна, хотя в UTC она уже сменилась.
    morning = schedule(api, tomorrow)[1, "09:00"]
    assert morning["starts_at"][:10] != midnight["starts_at"][:10]
    assert_refused(
        api,
        rooms,
        tomorrow,
        rooms.first,
        morning,
        "На эту дату врач уже назначен в другой кабинет.",
    )


def test_s5_migrate_v2_and_restart_with_demo(tmp_path: Path, day: date) -> None:
    database = tmp_path / "legacy.sqlite3"

    def snapshot() -> dict:
        with closing(sqlite3.connect(database)) as db:
            return {
                table: db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                for table in (
                    "clinics",
                    "doctors",
                    "patients",
                    "slots",
                    "appointments",
                    "schedule_intervals",
                    "lab_results",
                )
            }

    with closing(sqlite3.connect(database)) as db, db:
        db.executescript(SCHEMA + SCHEDULE_INTERVALS_SCHEMA + "PRAGMA user_version = 2;")
        populate_demo(db, today=day - timedelta(days=1))
        start = datetime.combine(day, time(16), LOCAL_TIMEZONE)
        bounds = (1, timestamp(start), timestamp(start + timedelta(minutes=30)))
        db.execute("INSERT INTO schedule_intervals VALUES (?, ?, ?)", bounds)
        db.execute("INSERT INTO slots (doctor_id, starts_at, ends_at) VALUES (?, ?, ?)", bounds)
    before = snapshot()
    for demo in (False, True):
        with TestClient(create_app(database, demo=demo), base_url=BASE_URL) as api:
            assert get(api, DEPARTMENTS) == {
                "clinic_id": 1,
                "hours": {"opens_at": "08:00", "closes_at": "20:00"},
                "departments": [],
            }
            assert schedule(api, day)[1, "09:00"]["appointment_id"] is not None
            assert snapshot() == before
            with closing(sqlite3.connect(database)) as db:
                assert db.execute("PRAGMA user_version").fetchone()[0] == 3
                assert not db.execute("PRAGMA foreign_key_check").fetchall()


def state(api: TestClient, rooms: Rooms, day: date) -> tuple:
    return (
        get(api, DEPARTMENTS),
        rooms.view(api, day),
        schedule(api, day),
        get(api, "/api/appointments"),
    )


def assert_refused(
    api: TestClient,
    rooms: Rooms,
    day: date,
    room: dict,
    slot: dict,
    message: str,
    status: int = 409,
) -> None:
    before = state(api, rooms, day)
    response = api.post(f"/api/rooms/{room['id']}/assignments", json={"slot_id": slot["id"]})
    assert response.status_code == status
    assert response.json() == {"detail": message}
    assert state(api, rooms, day) == before


def test_n1_doctor_overlap_precedes_same_day_rule(api: TestClient, day: date) -> None:
    rooms = prepare_rooms(api)
    slot = schedule(api, day)[1, "09:00"]
    assign(api, rooms.first, slot)
    assert_refused(
        api, rooms, day, rooms.second, slot, "Врач уже принимает в другом кабинете в это время."
    )


def test_n2_room_occupied_by_another_doctor(api: TestClient, day: date) -> None:
    rooms = prepare_rooms(api)
    slots = schedule(api, day)
    assign(api, rooms.first, slots[1, "09:00"])
    assert_refused(
        api,
        rooms,
        day,
        rooms.first,
        slots[2, "09:00"],
        "В это время в кабинете принимает другой врач.",
    )


def test_n3_different_room_later_that_day(api: TestClient, day: date) -> None:
    rooms = prepare_rooms(api)
    slots = schedule(api, day)
    assign(api, rooms.first, slots[1, "09:00"])
    assert_refused(
        api,
        rooms,
        day,
        rooms.second,
        slots[1, "14:00"],
        "На эту дату врач уже назначен в другой кабинет.",
    )


def test_n4_slot_starts_before_opening(api: TestClient, day: date) -> None:
    rooms = prepare_rooms(api)
    set_hours(api, opens="09:15")
    slot = schedule(api, day)[1, "09:00"]
    assert_refused(api, rooms, day, rooms.first, slot, "Слот выходит за рабочие часы поликлиники.")


def test_n5_slot_ends_after_closing(api: TestClient, day: date) -> None:
    rooms = prepare_rooms(api)
    set_hours(api, closes="14:15")
    slot = schedule(api, day)[1, "14:00"]
    assert_refused(api, rooms, day, rooms.first, slot, "Слот выходит за рабочие часы поликлиники.")


def test_n6_narrowing_hours_preserves_appointments(api: TestClient, day: date) -> None:
    rooms = prepare_rooms(api)
    assign(api, rooms.first, schedule(api, day)[1, "14:00"])
    before = state(api, rooms, day)
    response = api.put(HOURS, json={"opens_at": "09:00", "closes_at": "14:15"})
    assert response.status_code == 409
    assert response.json() == {"detail": "Новые часы не покрывают существующие назначения."}
    assert state(api, rooms, day) == before


def test_n7_concurrent_assignments(api: TestClient, day: date) -> None:
    rooms = prepare_rooms(api)
    barrier = Barrier(2)
    slots = schedule(api, day)

    def try_assign(doctor: int):
        slot_id = slots[doctor, "09:00"]["id"]
        barrier.wait(timeout=5)
        return api.post(f"/api/rooms/{rooms.first['id']}/assignments", json={"slot_id": slot_id})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(try_assign, [1, 2]))
    assert sorted(r.status_code for r in results) == [201, 409]
    winner, loser = sorted(results, key=lambda r: r.status_code)
    assert loser.json() == {"detail": "В это время в кабинете принимает другой врач."}
    doctor = results.index(winner) + 1
    assert winner.json()["slot_id"] == slots[doctor, "09:00"]["id"]
    assert rooms.view(api, day) == [
        {**rooms.first, "assignments": [winner.json()]},
        {**rooms.second, "assignments": []},
    ]
    assert schedule(api, day) == slots


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        (DEPARTMENTS, {"name": "  "}),
        (DEPARTMENTS, {"name": "а" * 121}),
        (DEPARTMENTS, {"name": "ЛОР", "clinic_id": 2}),
        ("/api/departments/1/rooms", {"number": " ", "specialties": SPECIALTIES}),
        ("/api/departments/1/rooms", {"number": "103", "specialties": []}),
        ("/api/departments/1/rooms", {"number": "103", "specialties": [" "]}),
        ("/api/departments/1/rooms", {"number": "103", "specialties": ["А\x00Б"]}),
        ("/api/departments/1/rooms", {"number": "103", "specialties": ["Терапевт", " терапевт "]}),
        ("/api/rooms/1/assignments", {"slot_id": 0}),
        ("/api/rooms/1/assignments", {"slot_id": True}),
        ("/api/rooms/1/assignments", {"slot_id": 2**63}),
        ("/api/rooms/1/assignments", {"slot_id": 13, "doctor_id": 2}),
    ],
)
def test_invalid_create_input(api: TestClient, day: date, path: str, payload: dict) -> None:
    rooms = prepare_rooms(api)
    before = state(api, rooms, day)
    response = api.post(path, json=payload)
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)
    assert state(api, rooms, day) == before


@pytest.mark.parametrize(
    ("opens", "closes"),
    [
        ("8:00", "12:00"),
        ("08:00", "24:00"),
        ("09:00", "09:00"),
        ("20:30", "08:00"),
        ("08:00:00", "12:00"),
    ],
)
def test_invalid_clinic_hours(api: TestClient, opens: str, closes: str) -> None:
    before = get(api, DEPARTMENTS)
    response = api.put(HOURS, json={"opens_at": opens, "closes_at": closes})
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)
    assert get(api, DEPARTMENTS) == before


def test_nonexistent_calendar_date_error(api: TestClient) -> None:
    response = api.get("/api/departments/1?date=2027-02-29")
    assert response.status_code == 422
    error = response.json()["detail"][0]
    assert error["loc"] == ["query", "date"]
    assert error["type"] == "date_from_datetime_parsing"
    assert error["input"] == "2027-02-29"


@pytest.mark.parametrize("query", ["20270101", "0", "", "2027-01-01T00:00:00"])
def test_invalid_moscow_date(api: TestClient, query: str) -> None:
    rooms = prepare_rooms(api)
    response = api.get(f"/api/departments/{rooms.department}?date={query}")
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["query", "date"]


def test_unknown_parents(api: TestClient) -> None:
    for method, path, body, detail in [
        ("GET", "/api/clinics/999/departments", None, "Поликлиника не найдена."),
        (
            "PUT",
            "/api/clinics/999/hours",
            {"opens_at": "08:00", "closes_at": "12:00"},
            "Поликлиника не найдена.",
        ),
        ("POST", "/api/clinics/999/departments", {"name": "ЛОР"}, "Поликлиника не найдена."),
        ("GET", "/api/departments/999", None, "Отделение не найдено."),
        (
            "POST",
            "/api/departments/999/rooms",
            {"number": "101", "specialties": SPECIALTIES},
            "Отделение не найдено.",
        ),
    ]:
        response = api.request(method, path, json=body)
        assert response.status_code == 404
        assert response.json() == {"detail": detail}
    assert get(api, DEPARTMENTS)["departments"] == []


def test_missing_room_and_slot(api: TestClient, day: date) -> None:
    rooms = prepare_rooms(api)
    assert_refused(api, rooms, day, rooms.first, {"id": 9999}, "Время приёма не найдено.", 404)
    assert_refused(
        api, rooms, day, {"id": 9999}, schedule(api, day)[1, "09:00"], "Кабинет не найден.", 404
    )


def test_wrong_clinic_or_specialty(api: TestClient, day: date) -> None:
    rooms = prepare_rooms(api)
    foreign = schedule(api, day, clinic=2)[3, "09:00"]
    assert_refused(
        api, rooms, day, rooms.first, foreign, "Врач и кабинет относятся к разным поликлиникам."
    )
    cardiology = create_room(api, rooms.department, "103", [" кардиолог "])
    slots = schedule(api, day)
    assert_refused(
        api,
        rooms,
        day,
        cardiology,
        slots[1, "09:00"],
        "Специальность врача не входит в специализации кабинета.",
    )
    assign(api, cardiology, slots[2, "09:00"])


def test_duplicate_assignment_and_past_slot(api: TestClient, day: date) -> None:
    rooms = prepare_rooms(api)
    slot = schedule(api, day)[1, "09:00"]
    assign(api, rooms.first, slot)
    assert_refused(api, rooms, day, rooms.first, slot, "Этот слот уже назначен в данный кабинет.")
    past = day - timedelta(days=2)
    assert_refused(
        api,
        rooms,
        past,
        rooms.first,
        schedule(api, past)[1, "09:00"],
        "Приём уже начался или завершился.",
    )


def test_names_and_room_numbers_are_unique_per_clinic(api: TestClient, day: date) -> None:
    first = create_department(api, " ЛОР ")["id"]
    second = create_department(api, "Диагностика")["id"]
    room = create_room(api, first, " 15А ")
    before = get(api, DEPARTMENTS)
    response = api.post(DEPARTMENTS, json={"name": "лор "})
    assert response.status_code == 409
    assert response.json() == {"detail": "В поликлинике уже есть отделение с таким названием."}
    assert get(api, DEPARTMENTS) == before
    response = api.post(
        f"/api/departments/{second}/rooms", json={"number": "15а", "specialties": SPECIALTIES}
    )
    assert response.status_code == 409
    assert response.json() == {"detail": "В поликлинике уже есть кабинет с таким номером."}
    assert get(api, f"/api/departments/{second}")["rooms"] == []
    assert get(api, f"/api/departments/{first}")["rooms"] == [{**room, "assignments": []}]

    foreign = create_department(api, "ЛОР", clinic=2)
    other_room = create_room(api, foreign["id"], "15А")
    assign(api, other_room, schedule(api, day, clinic=2)[3, "09:00"])
    set_hours(api, opens="10:00")
    assert get(api, DEPARTMENTS)["departments"] == before["departments"]
    assert get(api, "/api/clinics/2/departments") == {
        "clinic_id": 2,
        "hours": {"opens_at": "08:00", "closes_at": "20:00"},
        "departments": [foreign],
    }


def test_schedule_in_another_department_counts_for_the_whole_day(
    api: TestClient, day: date
) -> None:
    rooms = prepare_rooms(api)
    another = create_department(api, "Диагностика")["id"]
    room = create_room(api, another, "201")
    slots = schedule(api, day)
    assign(api, rooms.first, slots[1, "09:00"])
    assert_refused(
        api, rooms, day, room, slots[1, "14:00"], "На эту дату врач уже назначен в другой кабинет."
    )
    assert get(api, f"/api/departments/{another}")["rooms"] == [{**room, "assignments": []}]


def test_assignment_and_hours_update_are_atomic(api: TestClient, day: date) -> None:
    rooms = prepare_rooms(api)
    barrier = Barrier(2)
    slot = schedule(api, day)[1, "14:00"]
    narrower = {"opens_at": "09:00", "closes_at": "14:15"}

    def change_hours():
        barrier.wait(timeout=5)
        return api.put(HOURS, json=narrower)

    def book_room():
        barrier.wait(timeout=5)
        return api.post(f"/api/rooms/{rooms.first['id']}/assignments", json={"slot_id": slot["id"]})

    with ThreadPoolExecutor(max_workers=2) as pool:
        future = pool.submit(change_hours)
        booking = pool.submit(book_room).result()
        update = future.result()
    hours = get(api, DEPARTMENTS)["hours"]
    assignments = rooms.view(api, day)[0]["assignments"]
    if booking.status_code == 201:
        assert update.status_code == 409
        assert update.json() == {"detail": "Новые часы не покрывают существующие назначения."}
        assert hours == {"opens_at": "09:00", "closes_at": "15:00"}
        assert assignments == [booking.json()]
    else:
        assert booking.status_code == 409
        assert booking.json() == {"detail": "Слот выходит за рабочие часы поликлиники."}
        assert update.status_code == 200
        assert hours == narrower
        assert assignments == []


def test_old_slot_off_half_hour_grid(client: TestClient) -> None:
    # Фикстура client создаёт расписание через два дня от текущей даты UTC.
    day = datetime.now(UTC).date() + timedelta(days=2)
    slot = schedule(client, day, clinic=2)[3, "10:15"]
    department = create_department(client, clinic=2)
    room = create_room(client, department["id"], "201")
    path = f"/api/departments/{department['id']}?date={day}"
    before = get(client, path)
    response = client.post(f"/api/rooms/{room['id']}/assignments", json={"slot_id": slot["id"]})
    assert response.status_code == 409
    assert response.json() == {
        "detail": "Слот не соответствует получасовой сетке одной даты по МСК."
    }
    assert get(client, path) == before


@pytest.mark.parametrize(("minute", "expected"), [(15, 409), (30, 200)])
def test_changing_hours_during_and_after_an_assigned_slot(
    api: TestClient, day: date, monkeypatch: pytest.MonkeyPatch, minute: int, expected: int
) -> None:
    rooms = prepare_rooms(api)
    assign(api, rooms.first, schedule(api, day)[1, "09:00"])
    before = rooms.view(api, day)
    now = datetime.combine(day, time(9, minute), LOCAL_TIMEZONE)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr("app.repository.datetime", Clock)
    narrower = {"opens_at": "10:00", "closes_at": "15:00"}
    response = api.put(HOURS, json=narrower)
    assert response.status_code == expected
    if expected == 409:
        assert response.json() == {"detail": "Новые часы не покрывают существующие назначения."}
        assert get(api, DEPARTMENTS)["hours"]["opens_at"] == "09:00"
    else:
        assert response.json() == get(api, DEPARTMENTS)["hours"] == narrower
    assert rooms.view(api, day) == before


def test_restart_preserves_department_hours_and_assignments(tmp_path: Path, day: date) -> None:
    database = tmp_path / "restart.sqlite3"
    with TestClient(create_app(database, demo=True), base_url=BASE_URL) as api:
        rooms = prepare_rooms(api)
        assign(api, rooms.first, schedule(api, day)[1, "14:00"])
        before = state(api, rooms, day)
    with TestClient(create_app(database, demo=True), base_url=BASE_URL) as api:
        assert state(api, rooms, day) == before
