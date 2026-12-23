import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from pathlib import Path
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from app import repository as storage
from app.demo import populate_demo
from app.main import create_app
from app.models import LOCAL_TIMEZONE, local_today
from app.repository import SCHEDULE_INTERVALS_SCHEMA, SCHEMA, ClinicRepository, timestamp

HOURS = "/api/clinics/1/working-hours"
DEPARTMENTS = "/api/clinics/1/departments"
P1 = "У врача уже есть приём в другом кабинете в пересекающееся время."
P2 = "Кабинет уже занят в пересекающееся время."
P3 = "На эту дату врач уже назначен в другой кабинет."
P4 = "Слот должен целиком укладываться в рабочие часы поликлиники."


@pytest.fixture
def day(repository: ClinicRepository) -> date:
    return repository.get_slot(1).starts_at.astimezone(LOCAL_TIMEZONE).date()


def create_room(client: TestClient, department: str, number: str) -> tuple[str, str]:
    created = client.post(DEPARTMENTS, json={"name": department})
    assert created.status_code == 201, created.text
    department_url = created.headers["location"]
    room = client.post(
        f"{department_url}/rooms", json={"number": number, "specialties": ["Терапевт", "Кардиолог"]}
    )
    assert room.status_code == 201, room.text
    return department_url, room.headers["location"]


def add_slot(
    repository: ClinicRepository, day: date, start: str, doctor_id: int = 1, duration: int = 30
) -> int:
    starts_at = datetime.combine(day, time.fromisoformat(start), LOCAL_TIMEZONE)
    ends_at = starts_at + timedelta(minutes=duration)
    with repository._connect() as connection:
        cursor = connection.execute(
            "INSERT INTO slots (doctor_id, starts_at, ends_at) VALUES (?, ?, ?)",
            (doctor_id, timestamp(starts_at), timestamp(ends_at)),
        )
        assert cursor.lastrowid is not None
        return cursor.lastrowid


def assign(client: TestClient, room: str, slot_id: int) -> str:
    response = client.post(f"{room}/assignments", json={"slot_id": slot_id})
    assert response.status_code == 201, response.text
    return response.headers["location"]


def card(client: TestClient, department: str, day: date) -> dict:
    response = client.get(department, params={"date": day.isoformat()})
    assert response.status_code == 200, response.text
    return response.json()


def assert_assignment_rejected(
    client: TestClient, room: str, slot_id: int, reason: str, day: date, *departments: str
) -> None:
    before = [card(client, department, day) for department in departments]
    response = client.post(f"{room}/assignments", json={"slot_id": slot_id})
    assert response.status_code == 409
    assert response.json() == {"detail": reason}
    assert [card(client, department, day) for department in departments] == before


def test_s1_department_management_through_api(client: TestClient, day: date) -> None:
    clinics = client.get("/api/clinics")
    assert clinics.status_code == 200
    assert clinics.json()[0]["id"] == 1
    assert client.get(DEPARTMENTS).json() == []
    hours = {"opens_at": "09:00", "closes_at": "17:00"}
    updated = client.put(HOURS, json=hours)
    assert updated.status_code == 200
    expected_hours = {**hours, "timezone": "+03:00"}
    assert updated.json() == client.get(HOURS).json() == expected_hours

    department, room = create_room(client, "Терапевтическое", "101А")
    expected_department = {"id": 1, "clinic_id": 1, "name": "Терапевтическое"}
    assert client.get(DEPARTMENTS).json() == [expected_department]
    assert client.get("/api/clinics/2/departments").json() == []
    room_info = client.get(room).json()
    assert room_info == {
        "id": 1,
        "department_id": 1,
        "number": "101А",
        "specialties": ["Терапевт", "Кардиолог"],
    }

    slots = client.get("/api/slots", params={"clinic_id": 1, "date": day.isoformat()})
    assert slots.status_code == 200
    slot = next(item for item in slots.json() if item["id"] == 1)
    assignment_url = assign(client, room, slot["id"])
    assignment = client.get(assignment_url)
    assert assignment.status_code == 200
    assert assignment.json() == {
        "room_id": room_info["id"],
        "slot_id": slot["id"],
        **{
            key: slot[key]
            for key in ("doctor_id", "doctor_name", "specialty", "starts_at", "ends_at")
        },
    }
    assert card(client, department, day) == {
        **expected_department,
        "date": day.isoformat(),
        "working_hours": expected_hours,
        "rooms": [{**room_info, "assignments": [assignment.json()]}],
    }
    assert card(client, department, day + timedelta(days=1))["rooms"] == [
        {**room_info, "assignments": []}
    ]
    assert client.get(department).json()["date"] == local_today().isoformat()


def test_s2_working_hour_boundaries_and_next_day(
    client: TestClient, repository: ClinicRepository, day: date
) -> None:
    department, room = create_room(client, "Терапия", "101")
    other, other_room = create_room(client, "Диагностика", "201")
    assert client.get(HOURS).json() == {
        "opens_at": "08:00",
        "closes_at": "20:00",
        "timezone": "+03:00",
    }
    slots = [add_slot(repository, day, value) for value in ("08:00", "08:30", "19:30")]
    for slot_id in reversed(slots):
        assign(client, room, slot_id)
    assert [
        item["slot_id"] for item in card(client, department, day)["rooms"][0]["assignments"]
    ] == slots
    next_day = day + timedelta(days=1)
    next_slot = add_slot(repository, next_day, "08:00")
    assign(client, other_room, next_slot)
    assert card(client, other, next_day)["rooms"][0]["assignments"][0]["slot_id"] == next_slot


def test_n1_overlap_in_another_room_has_priority_over_same_day(
    client: TestClient, repository: ClinicRepository, day: date
) -> None:
    department, room = create_room(client, "Первое", "101")
    other, other_room = create_room(client, "Второе", "201")
    assign(client, room, 1)
    overlap = add_slot(repository, day, "10:15")
    for slot_id in (1, overlap):
        assert_assignment_rejected(client, other_room, slot_id, P1, day, department, other)
        assert client.get(f"{other_room}/assignments/{slot_id}").status_code == 404


def test_n2_room_is_busy_for_another_doctor(
    client: TestClient, repository: ClinicRepository, day: date
) -> None:
    department, room = create_room(client, "Терапия", "101")
    assign(client, room, 1)
    overlapping_slots = [2, add_slot(repository, day, "10:15", doctor_id=2)]
    for slot_id in overlapping_slots:
        assert_assignment_rejected(client, room, slot_id, P2, day, department)
        assert client.get(f"{room}/assignments/{slot_id}").status_code == 404
    assert_assignment_rejected(
        client, room, add_slot(repository, day, "10:15"), P2, day, department
    )


def test_n3_only_one_room_per_moscow_day(
    client: TestClient, repository: ClinicRepository, day: date
) -> None:
    department, room = create_room(client, "Первое", "101")
    other, other_room = create_room(client, "Второе", "201")
    assign(client, room, 1)
    assert_assignment_rejected(client, other_room, 4, P3, day, department, other)
    assert client.get(f"{other_room}/assignments/4").status_code == 404

    # Эти два слота находятся в разных датах UTC, но в одной дате МСК.
    next_day = day + timedelta(days=1)
    early = add_slot(repository, next_day, "00:30")
    later = add_slot(repository, next_day, "03:00")
    next_department, next_room = create_room(client, "Утреннее", "102")
    assert client.put(HOURS, json={"opens_at": "00:00", "closes_at": "20:00"}).status_code == 200
    assign(client, next_room, early)
    assert_assignment_rejected(client, other_room, later, P3, next_day, next_department, other)
    assign(client, next_room, later)
    assert [
        item["slot_id"]
        for item in card(client, next_department, next_day)["rooms"][0]["assignments"]
    ] == [early, later]


def test_n4_slot_must_fit_entirely_in_working_hours(
    client: TestClient, repository: ClinicRepository, day: date
) -> None:
    department, room = create_room(client, "Терапия", "101")
    assign(client, room, 1)
    for boundary in ("07:30", "07:45", "19:45", "20:00", "23:45"):
        slot = add_slot(repository, day, boundary)
        assert_assignment_rejected(client, room, slot, P4, day, department)
        assert client.get(f"{room}/assignments/{slot}").status_code == 404


def test_n5_working_hours_cannot_invalidate_future_assignment(
    client: TestClient, repository: ClinicRepository, day: date
) -> None:
    department, room = create_room(client, "Терапия", "101")
    opening_slot = add_slot(repository, day, "08:00")
    assignment = assign(client, room, opening_slot)
    before = card(client, department, day)
    response = client.put(HOURS, json={"opens_at": "09:00", "closes_at": "20:00"})
    assert response.status_code == 409
    assert response.json() == {"detail": "Новые часы работы исключают уже назначенный приём."}
    assert client.get(HOURS).json() == before["working_hours"]
    assert client.get(assignment).json() == before["rooms"][0]["assignments"][0]
    assert card(client, department, day) == before

    # Историческое назначение и будущий слот без кабинета не мешают изменить режим.
    past_day = local_today() - timedelta(days=2)
    historical = add_slot(repository, past_day, "19:30")
    historical_assignment = assign(client, room, historical)
    add_slot(repository, day, "19:30")
    response = client.put(HOURS, json={"opens_at": "08:00", "closes_at": "18:00"})
    assert response.status_code == 200
    assert client.get(historical_assignment).status_code == 200


def test_e1_invalid_requests_do_not_change_data(
    client: TestClient, repository: ClinicRepository, day: date
) -> None:
    department, room = create_room(client, "Терапия", "101")
    other, _ = create_room(client, "Другое", "201")
    assign(client, room, 1)
    before = card(client, department, day)
    departments = client.get(DEPARTMENTS).json()

    assert client.post(DEPARTMENTS, json={"name": "   "}).status_code == 422
    assert client.post(DEPARTMENTS, json={"name": " Терапия "}).status_code == 409
    assert client.post("/api/clinics/999/departments", json={"name": "Новое"}).status_code == 404
    for bad_date in ("2027-02-29", "0", "20270125"):
        assert client.get(department, params={"date": bad_date}).status_code == 422
    for hours in (("9:00", "20:00"), ("08:00:00", "20:00"), ("20:00", "08:00")):
        response = client.put(HOURS, json={"opens_at": hours[0], "closes_at": hours[1]})
        assert response.status_code == 422
    for specialties in ([], [" "], ["Терапевт", " терапевт "], ["Терапевт\x00"]):
        response = client.post(
            f"{department}/rooms", json={"number": "102", "specialties": specialties}
        )
        assert response.status_code == 422
    for number, specialty in (("102", "Неизвестная"), ("101", "Терапевт")):
        response = client.post(
            f"{department}/rooms", json={"number": number, "specialties": [specialty]}
        )
        assert response.status_code == 409
    for payload in ({}, {"slot_id": 0}, {"slot_id": True}, {"slot_id": 2, "doctor_id": 2}):
        assert client.post(f"{room}/assignments", json=payload).status_code == 422
    invalid_duration = add_slot(repository, day, "12:00", duration=45)
    for slot_id, status_code in ((999, 404), (3, 409), (1, 409), (invalid_duration, 409)):
        assert (
            client.post(f"{room}/assignments", json={"slot_id": slot_id}).status_code == status_code
        )
    assert client.get(f"{other}/rooms/{before['rooms'][0]['id']}").status_code == 404
    limited = client.post(f"{other}/rooms", json={"number": "202", "specialties": [" терапевт "]})
    assert limited.status_code == 201
    assert limited.json()["specialties"] == ["терапевт"]
    assert_assignment_rejected(
        client,
        limited.headers["location"],
        2,
        "Специализация врача не предусмотрена для этого кабинета.",
        day,
        department,
        other,
    )
    assert card(client, department, day) == before
    assert client.get(DEPARTMENTS).json() == departments


@pytest.mark.parametrize(
    ("slot_ids", "same_room", "reason"), [((1, 2), True, P2), ((1, 4), False, P3)]
)
def test_e2_parallel_assignments_are_atomic(
    client: TestClient, day: date, slot_ids: tuple[int, int], same_room: bool, reason: str
) -> None:
    department, room = create_room(client, "Первое", "101")
    other, other_room = create_room(client, "Второе", "201")
    barrier = Barrier(2, timeout=5)

    def submit(request: tuple[str, int]) -> tuple[int, dict]:
        path, slot_id = request
        barrier.wait()
        response = client.post(f"{path}/assignments", json={"slot_id": slot_id})
        return response.status_code, response.json()

    targets = (room, room if same_room else other_room)
    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(submit, zip(targets, slot_ids, strict=True)))
    assert sorted(status for status, _ in outcomes) == [201, 409]
    assert next(value for status, value in outcomes if status == 409) == {"detail": reason}
    saved = next(value for status, value in outcomes if status == 201)
    assert [
        assignment
        for path in (department, other)
        for entry in card(client, path, day)["rooms"]
        for assignment in entry["assignments"]
    ] == [saved]


@pytest.mark.parametrize("version", [1, 2])
def test_e3_upgrade_preserves_legacy_data(tmp_path: Path, version: int) -> None:
    repository = ClinicRepository(tmp_path / "legacy.sqlite3")
    today = local_today()
    tables = ["doctors", "patients", "slots", "appointments", "lab_results"]
    with repository._connect() as connection:
        connection.executescript(SCHEMA)
        populate_demo(connection, today=today)
        if version == 2:
            connection.execute(SCHEDULE_INTERVALS_SCHEMA)
            connection.execute(
                "INSERT INTO schedule_intervals VALUES (?, ?, ?)",
                (1, "2035-01-01T04:30:00+00:00", "2035-01-01T05:30:00+00:00"),
            )
            tables.append("schedule_intervals")
        connection.execute("PRAGMA user_version = 1" if version == 1 else "PRAGMA user_version = 2")
        old_data = {
            table: connection.execute(f"SELECT * FROM {table}").fetchall() for table in tables
        }
        old_clinics = connection.execute("SELECT id, name, address FROM clinics").fetchall()
    add_slot(repository, today, "07:00")
    with repository._connect() as connection:
        old_data["slots"] = connection.execute("SELECT * FROM slots").fetchall()

    for _ in range(2):
        with TestClient(
            create_app(repository.database_path, demo=True), base_url="http://localhost"
        ) as client:
            assert client.get(HOURS).json() == {
                "opens_at": "08:00",
                "closes_at": "20:00",
                "timezone": "+03:00",
            }
            assert client.get(DEPARTMENTS).json() == []
            with repository._connect() as connection:
                assert connection.execute("PRAGMA user_version").fetchone()[0] == 3
                assert (
                    connection.execute("SELECT id, name, address FROM clinics").fetchall()
                    == old_clinics
                )
                assert {
                    table: connection.execute(f"SELECT * FROM {table}").fetchall()
                    for table in tables
                } == old_data


def test_migration_rolls_back_partial_ddl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository = ClinicRepository(tmp_path / "rollback.sqlite3")
    with repository._connect() as connection:
        connection.executescript(SCHEMA + SCHEDULE_INTERVALS_SCHEMA + "PRAGMA user_version = 2;")
        connection.execute("INSERT INTO clinics VALUES (1, 'Поликлиника', 'ул. Учебная')")
    with monkeypatch.context() as patch:
        patch.setattr(
            storage,
            "DEPARTMENT_MIGRATION",
            (*storage.DEPARTMENT_MIGRATION, "CREATE TABLE clinics (id INTEGER)"),
        )
        with pytest.raises(sqlite3.OperationalError, match="already exists"):
            repository.initialize()
    with repository._connect() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
        assert [row["name"] for row in connection.execute("PRAGMA table_info(clinics)")] == [
            "id",
            "name",
            "address",
        ]
        assert not connection.execute(
            "SELECT name FROM sqlite_master WHERE name IN ('departments', 'room_assignments')"
        ).fetchall()
    repository.initialize()


def test_e4_assignment_is_independent_of_patient_booking(client: TestClient, day: date) -> None:
    booked = client.post("/api/appointments", json={"patient_id": 1, "slot_id": 1})
    assert booked.status_code == 201
    department, room = create_room(client, "Терапия", "101")
    assignment = assign(client, room, 1)
    before = card(client, department, day)
    assert client.post(f"{booked.headers['location']}/cancel").status_code == 200
    assert client.get(assignment).status_code == 200
    assert card(client, department, day) == before
    assert client.post("/api/appointments", json={"patient_id": 1, "slot_id": 4}).status_code == 201
    assert client.post("/api/appointments", json={"patient_id": 2, "slot_id": 4}).status_code == 409
    assert client.post("/api/appointments", json={"patient_id": 1, "slot_id": 2}).status_code == 201
    assert client.post("/api/appointments", json={"patient_id": 1, "slot_id": 1}).status_code == 409
