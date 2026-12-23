import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from app.demo import populate_demo
from app.errors import ConflictError
from app.main import create_app
from app.models import (
    LOCAL_TIMEZONE,
    AppointmentCreate,
    PatientCreate,
    ScheduleIntervalCreate,
    VisitComplete,
    local_today,
)
from app.repository import SCHEDULE_INTERVALS_SCHEMA, SCHEMA, ClinicRepository, timestamp


def test_concurrent_bookings_for_one_slot(repository: ClinicRepository) -> None:
    barrier = Barrier(2)

    def book(patient_id: int) -> str:
        barrier.wait(timeout=5)
        try:
            repository.book(AppointmentCreate(slot_id=1, patient_id=patient_id))
        except ConflictError:
            return "conflict"
        return "booked"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(book, (1, 2)))
    assert sorted(results) == ["booked", "conflict"]
    assert len(repository.list_appointments()) == 1


def test_concurrent_overlapping_bookings_for_one_patient(repository: ClinicRepository) -> None:
    barrier = Barrier(2)

    def book(slot_id: int) -> str:
        barrier.wait(timeout=5)
        try:
            repository.book(AppointmentCreate(slot_id=slot_id, patient_id=1))
        except ConflictError:
            return "conflict"
        return "booked"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(book, (1, 2)))
    assert sorted(results) == ["booked", "conflict"]
    assert len(repository.list_appointments()) == 1


def test_cancellation_releases_patient_time(repository: ClinicRepository) -> None:
    first = repository.book(AppointmentCreate(slot_id=1, patient_id=1))
    repository.cancel(first.id)
    second = repository.book(AppointmentCreate(slot_id=2, patient_id=1))
    assert second.slot_id == 2
    assert repository.get_slot(1).is_available


def test_restart_preserves_all_data(repository: ClinicRepository, past_appointment: int) -> None:
    patient = repository.create_patient(
        PatientCreate(full_name="Новый пациент", birth_date="2001-01-01")
    )
    booking = repository.book(AppointmentCreate(slot_id=1, patient_id=patient.id))
    completed = repository.complete(
        past_appointment, VisitComplete(note="Не терять после перезапуска")
    )
    with TestClient(
        create_app(repository.database_path, demo=True), base_url="http://127.0.0.1"
    ) as client:
        assert client.get(f"/api/appointments/{booking.id}").json()["patient_id"] == patient.id
        assert client.get(f"/api/appointments/{completed.id}").json()["note"] == completed.note
        assert len(client.get("/api/clinics").json()) == 2
        assert len(client.get("/api/patients").json()) == 3


def test_database_enforces_foreign_keys_and_unique_slot(repository: ClinicRepository) -> None:
    repository.book(AppointmentCreate(slot_id=1, patient_id=1))
    with pytest.raises(sqlite3.IntegrityError), repository._connect() as connection:
        connection.execute(
            "INSERT INTO appointments (slot_id, patient_id, created_at) VALUES (1, 2, ?)",
            (timestamp(datetime.now(UTC)),),
        )
    with pytest.raises(sqlite3.IntegrityError), repository._connect() as connection:
        connection.execute(
            "INSERT INTO appointments (slot_id, patient_id, created_at) VALUES (4, 999, ?)",
            (timestamp(datetime.now(UTC)),),
        )
    assert len(repository.list_appointments()) == 1


def test_schedule_day_uses_moscow_time(repository: ClinicRepository) -> None:
    day = local_today() + timedelta(days=4)
    before_midnight = datetime.combine(day, time(23, 30), LOCAL_TIMEZONE)
    after_midnight = before_midnight + timedelta(minutes=30)
    with repository._connect() as connection:
        connection.executemany(
            "INSERT INTO slots (doctor_id, starts_at, ends_at) VALUES (1, ?, ?)",
            [
                (timestamp(start), timestamp(start + timedelta(minutes=30)))
                for start in (before_midnight, after_midnight)
            ],
        )
    assert [slot.starts_at for slot in repository.list_slots(1, day)] == [before_midnight]
    assert [slot.starts_at for slot in repository.list_slots(1, day + timedelta(days=1))] == [
        after_midnight
    ]


def test_schedule_intervals_reserve_break_and_allow_adjacency(repository: ClinicRepository) -> None:
    day = local_today() + timedelta(days=4)
    values = {"clinic_id": 1, "doctor_id": 1, "date": day}
    original = ScheduleIntervalCreate(
        **values, start_time="09:00", end_time="11:00", break_start="10:00", break_end="10:30"
    )
    repository.create_schedule_interval(original)
    with pytest.raises(ConflictError, match="пересекается"):
        repository.create_schedule_interval(
            ScheduleIntervalCreate(**values, start_time="10:00", end_time="10:30")
        )
    repository.create_schedule_interval(
        ScheduleIntervalCreate(**values, start_time="11:00", end_time="13:00")
    )
    slots = repository.list_slots(1, day)
    assert [slot.starts_at.astimezone(LOCAL_TIMEZONE).strftime("%H:%M") for slot in slots] == [
        "09:00",
        "09:30",
        "10:30",
        "11:00",
        "11:30",
        "12:00",
        "12:30",
    ]
    assert all(slot.ends_at - slot.starts_at == timedelta(minutes=30) for slot in slots)


def test_concurrent_schedule_intervals_do_not_overlap(repository: ClinicRepository) -> None:
    day = local_today() + timedelta(days=4)
    values = {"clinic_id": 1, "doctor_id": 1, "date": day}
    intervals = (
        ScheduleIntervalCreate(
            **values, start_time="09:00", end_time="11:00", break_start="10:00", break_end="10:30"
        ),
        ScheduleIntervalCreate(**values, start_time="10:00", end_time="10:30"),
    )
    barrier = Barrier(2)

    def create(interval: ScheduleIntervalCreate) -> str:
        barrier.wait(timeout=5)
        try:
            repository.create_schedule_interval(interval)
        except ConflictError:
            return "conflict"
        return "created"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(create, intervals))
    assert sorted(results) == ["conflict", "created"]
    winner = intervals[results.index("created")]
    assert [(slot.starts_at, slot.ends_at) for slot in repository.list_slots(1, day)] == (
        winner.slot_bounds()
    )


def test_migration_preserves_existing_data_and_schedule_booking(tmp_path: Path) -> None:
    repository = ClinicRepository(tmp_path / "legacy.sqlite3")
    today = local_today()
    day = today + timedelta(days=1)
    with repository._connect() as connection:
        connection.executescript(SCHEMA + "PRAGMA user_version = 1;")
        populate_demo(connection, today=today)
    previous_slots = repository.list_slots(1, day)
    previous_appointments = repository.list_appointments()

    with TestClient(create_app(repository.database_path, demo=True)):
        with repository._connect() as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == 3
        assert repository.list_slots(1, day) == previous_slots
        assert repository.list_appointments() == previous_appointments
        repository.create_schedule_interval(
            ScheduleIntervalCreate(
                clinic_id=1, doctor_id=1, date=day, start_time="11:00", end_time="12:00"
            )
        )

    repository.initialize()
    current_slots = repository.list_slots(1, day)
    new_slots = [slot for slot in current_slots if slot not in previous_slots]
    assert len(new_slots) == 2
    assert all(slot in current_slots for slot in previous_slots)
    assert repository.list_appointments() == previous_appointments
    slot = new_slots[0]
    assert repository.book(AppointmentCreate(slot_id=slot.id, patient_id=1)).slot_id == slot.id


def test_v2_migration_preserves_data_and_respects_intentionally_empty_hours(tmp_path: Path) -> None:
    path = tmp_path / "v2.sqlite3"
    repository = ClinicRepository(path)
    today = local_today()
    with repository._connect() as connection:
        connection.executescript(SCHEMA + SCHEDULE_INTERVALS_SCHEMA + "PRAGMA user_version = 2;")
        populate_demo(connection, today=today)
    tomorrow = today + timedelta(days=1)
    repository.create_schedule_interval(
        ScheduleIntervalCreate(
            clinic_id=1, doctor_id=1, date=tomorrow, start_time="11:00", end_time="11:30"
        )
    )
    legacy_tables = (
        "clinics",
        "doctors",
        "patients",
        "slots",
        "appointments",
        "schedule_intervals",
        "lab_results",
    )

    def legacy_data() -> dict:
        with repository._connect() as connection:
            return {
                table: [
                    tuple(row)
                    for row in connection.execute(f"SELECT * FROM {table} ORDER BY rowid")
                ]
                for table in legacy_tables
            }

    before = legacy_data()
    with TestClient(create_app(path, demo=True), base_url="http://127.0.0.1") as client:
        with repository._connect() as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == 3
            assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert legacy_data() == before
        expected = {
            "days": [
                {"weekday": day, "opens_at": "08:00", "closes_at": "20:00"} for day in range(1, 8)
            ]
        }
        for clinic in before["clinics"]:
            hours = client.get(f"/api/clinics/{clinic[0]}/working-hours")
            assert hours.status_code == 200
            assert hours.json() == expected
        assert client.put("/api/clinics/1/working-hours", json={"days": []}).status_code == 200
        department = client.post("/api/clinics/1/departments", json={"name": "Терапия"})
        assert department.status_code == 201
        room = client.post(
            department.headers["Location"] + "/rooms",
            json={"number": "101", "specialties": ["Терапевт"]},
        )
        assert room.status_code == 201

    with TestClient(create_app(path, demo=True), base_url="http://127.0.0.1") as client:
        assert client.get("/api/clinics/1/working-hours").json() == {"days": []}
        assert client.get("/api/clinics/2/working-hours").json() == expected
        assert client.get("/api/clinics/1/departments").json() == [department.json()]
        assert client.get(room.headers["Location"]).json() == room.json()
    assert legacy_data() == before


def test_app_factory_does_not_create_files(tmp_path: Path) -> None:
    path = tmp_path / "not-created" / "clinic.sqlite3"
    create_app(path, demo=True)
    assert not path.parent.exists()
