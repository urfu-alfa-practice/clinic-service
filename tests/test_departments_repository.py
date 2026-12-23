import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from pathlib import Path
from threading import Barrier

import pytest

from app.demo import populate_demo
from app.errors import ConflictError
from app.models import (
    LOCAL_TIMEZONE,
    DepartmentCreate,
    RoomAssignmentCreate,
    RoomCreate,
    WorkingHoursUpdate,
    local_today,
)
from app.repository import (
    SCHEDULE_INTERVALS_SCHEMA,
    SCHEMA,
    ClinicRepository,
    timestamp,
)

P1_DETAIL = "Врач не может принимать в разных кабинетах в пересекающееся время."
P2_DETAIL = "В кабинете уже принимает другой врач в это время."
P3_DETAIL = "В течение одной календарной даты врача можно назначить только в один кабинет."


def insert_slot(
    repository: ClinicRepository,
    doctor_id: int,
    day,
    hour: int,
    minute: int = 0,
    duration_minutes: int = 30,
) -> int:
    start = datetime.combine(day, time(hour, minute), LOCAL_TIMEZONE)
    with repository._connect() as connection:
        cursor = connection.execute(
            "INSERT INTO slots (doctor_id, starts_at, ends_at) VALUES (?, ?, ?)",
            (
                doctor_id,
                timestamp(start),
                timestamp(start + timedelta(minutes=duration_minutes)),
            ),
        )
        slot_id = cursor.lastrowid
    assert slot_id is not None
    return slot_id


def create_rooms(repository: ClinicRepository) -> tuple[int, int]:
    department = repository.create_department(1, DepartmentCreate(name="Отделение"))
    first = repository.create_room(
        department.id, RoomCreate(name="Кабинет 101", specializations=["Терапевт"])
    )
    second = repository.create_room(
        department.id, RoomCreate(name="Кабинет 102", specializations=["Терапевт"])
    )
    return first.id, second.id


def run_concurrently(function, calls: list[tuple[int, int]]) -> list[str]:
    barrier = Barrier(len(calls))

    def worker(arguments: tuple[int, int]) -> str:
        room_id, slot_id = arguments
        barrier.wait(timeout=5)
        try:
            function(room_id, slot_id)
        except ConflictError as error:
            return str(error)
        return "assigned"

    with ThreadPoolExecutor(max_workers=len(calls)) as pool:
        return list(pool.map(worker, calls))


def count_assignments(repository: ClinicRepository) -> int:
    with repository._connect() as connection:
        row = connection.execute("SELECT COUNT(*) FROM room_assignments").fetchone()
    assert row is not None
    return int(row[0])


def test_concurrent_p1_assignments_to_different_rooms(repository: ClinicRepository) -> None:
    day = local_today() + timedelta(days=10)
    first_room, second_room = create_rooms(repository)
    first_slot = insert_slot(repository, 1, day, 9, 0)
    overlapping_slot = insert_slot(repository, 1, day, 9, 15)

    def assign(room_id: int, slot_id: int) -> None:
        repository.assign_doctor_to_room(room_id, RoomAssignmentCreate(slot_id=slot_id))

    results = run_concurrently(assign, [(first_room, first_slot), (second_room, overlapping_slot)])
    assert sorted(results) == sorted(["assigned", P1_DETAIL])
    assert count_assignments(repository) == 1


def test_concurrent_p2_assignments_to_same_room(repository: ClinicRepository) -> None:
    day = local_today() + timedelta(days=10)
    room_id, _ = create_rooms(repository)
    first_slot = insert_slot(repository, 1, day, 9, 0)
    second_slot = insert_slot(repository, 2, day, 9, 0)

    def assign(target_room_id: int, slot_id: int) -> None:
        repository.assign_doctor_to_room(target_room_id, RoomAssignmentCreate(slot_id=slot_id))

    results = run_concurrently(assign, [(room_id, first_slot), (room_id, second_slot)])
    assert sorted(results) == sorted(["assigned", P2_DETAIL])
    assert count_assignments(repository) == 1


def test_concurrent_p3_assignments_to_different_rooms(repository: ClinicRepository) -> None:
    day = local_today() + timedelta(days=10)
    first_room, second_room = create_rooms(repository)
    first_slot = insert_slot(repository, 1, day, 9, 0)
    second_slot = insert_slot(repository, 1, day, 10, 0)

    def assign(room_id: int, slot_id: int) -> None:
        repository.assign_doctor_to_room(room_id, RoomAssignmentCreate(slot_id=slot_id))

    results = run_concurrently(assign, [(first_room, first_slot), (second_room, second_slot)])
    assert sorted(results) == sorted(["assigned", P3_DETAIL])
    assert count_assignments(repository) == 1


def test_migration_from_version_two_preserves_data_and_keeps_changes(
    tmp_path: Path,
) -> None:
    repository = ClinicRepository(tmp_path / "legacy-v2.sqlite3")
    today = local_today()
    day = today + timedelta(days=1)
    with repository._connect() as connection:
        connection.executescript(SCHEMA + SCHEDULE_INTERVALS_SCHEMA + "PRAGMA user_version = 2;")
        populate_demo(connection, today=today)
    clinics_before = repository.list_clinics()
    doctors_before = repository.list_doctors(1)
    patients_before = repository.list_patients()
    slots_before = repository.list_slots(1, day)
    appointments_before = repository.list_appointments()

    with repository._connect() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'departments'"
            ).fetchone()[0]
            == 0
        )

    repository.initialize()
    with repository._connect() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 3
        hours = connection.execute(
            "SELECT DISTINCT opens_at_minute, closes_at_minute FROM clinics"
        ).fetchall()
    assert [tuple(row) for row in hours] == [(540, 1080)]
    assert repository.list_clinics() == clinics_before
    assert repository.list_doctors(1) == doctors_before
    assert repository.list_patients() == patients_before
    assert repository.list_slots(1, day) == slots_before
    assert repository.list_appointments() == appointments_before

    updated = repository.set_clinic_working_hours(
        1, WorkingHoursUpdate(opens_at="10:00", closes_at="16:00")
    )
    assert updated.model_dump() == {
        "clinic_id": 1,
        "opens_at": "10:00",
        "closes_at": "16:00",
    }
    department = repository.create_department(1, DepartmentCreate(name="Отделение"))
    room = repository.create_room(
        department.id, RoomCreate(name="Кабинет", specializations=["Терапевт"])
    )
    slot_at_ten = next(
        slot
        for slot in repository.list_slots(1, day)
        if slot.starts_at.astimezone(LOCAL_TIMEZONE).strftime("%H:%M") == "10:00"
    )
    assignment = repository.assign_doctor_to_room(
        room.id, RoomAssignmentCreate(slot_id=slot_at_ten.id)
    )
    details = repository.get_department(department.id)
    assert details.rooms[0].doctors[0].slots[0].assignment_id == assignment.id
    assert len(repository.list_appointments()) == len(appointments_before)

    assert not repository.seed_demo()
    repository.initialize()
    with repository._connect() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 3
        assert connection.execute(
            "SELECT opens_at_minute, closes_at_minute FROM clinics WHERE id = 1"
        ).fetchone()[:] == (600, 960)
        for table in ("departments", "rooms", "room_specializations", "room_assignments"):
            assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 1
    assert repository.get_department(department.id) == details


def test_schema_enforces_working_hours_constraints(repository: ClinicRepository) -> None:
    with pytest.raises(sqlite3.IntegrityError), repository._connect() as connection:
        connection.execute("UPDATE clinics SET opens_at_minute = 555 WHERE id = 1")
    with pytest.raises(sqlite3.IntegrityError), repository._connect() as connection:
        connection.execute(
            "UPDATE clinics SET opens_at_minute = 600, closes_at_minute = 600 WHERE id = 1"
        )
    with repository._connect() as connection:
        row = connection.execute(
            "SELECT opens_at_minute, closes_at_minute FROM clinics WHERE id = 1"
        ).fetchone()
    assert row is not None and (row["opens_at_minute"], row["closes_at_minute"]) == (540, 1080)


def test_newer_schema_version_is_rejected(tmp_path: Path) -> None:
    repository = ClinicRepository(tmp_path / "future.sqlite3")
    with repository._connect() as connection:
        connection.executescript(SCHEMA + "PRAGMA user_version = 4;")
    with pytest.raises(RuntimeError, match="более новой"):
        repository.initialize()
