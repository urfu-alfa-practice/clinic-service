import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from app.errors import ConflictError, NotFoundError
from app.main import create_app
from app.models import (
    LOCAL_TIMEZONE,
    AppointmentCreate,
    PatientCreate,
    ScheduleCreate,
    VisitComplete,
    local_today,
)
from app.repository import ClinicRepository, timestamp


def schedule_data(
    day: date,
    *,
    doctor_id: int = 1,
    clinic_id: int = 1,
    starts_at: str = "09:00",
    ends_at: str = "11:00",
    break_starts_at: str = "",
    break_ends_at: str = "",
) -> ScheduleCreate:
    return ScheduleCreate.model_validate(
        {
            "clinic_id": clinic_id,
            "doctor_id": doctor_id,
            "date": day.isoformat(),
            "starts_at": starts_at,
            "ends_at": ends_at,
            "break_starts_at": break_starts_at or None,
            "break_ends_at": break_ends_at or None,
        }
    )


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


def test_create_schedule_builds_slots_in_utc_and_skips_break(
    repository: ClinicRepository,
) -> None:
    day = local_today() + timedelta(days=6)
    slots = repository.create_schedule(
        schedule_data(day, break_starts_at="10:00", break_ends_at="10:30")
    )
    assert [slot.starts_at.astimezone(LOCAL_TIMEZONE).strftime("%H:%M") for slot in slots] == [
        "09:00",
        "09:30",
        "10:30",
    ]
    assert all(slot.ends_at - slot.starts_at == timedelta(minutes=30) for slot in slots)
    assert all(slot.starts_at.utcoffset() == timedelta(0) for slot in slots)


def test_overlapping_schedule_is_rejected_atomically(repository: ClinicRepository) -> None:
    day = local_today() + timedelta(days=7)
    created = repository.create_schedule(schedule_data(day, ends_at="10:00"))
    appointment = repository.book(AppointmentCreate(slot_id=created[0].id, patient_id=1))
    with pytest.raises(ConflictError, match="пересекается с расписанием"):
        repository.create_schedule(schedule_data(day, starts_at="09:30", ends_at="11:00"))
    assert len(repository.list_slots(1, day)) == 2
    assert repository.get_appointment(appointment.id).slot_id == created[0].id
    # Соседний интервал разрешён и не считается пересечением.
    adjacent = repository.create_schedule(schedule_data(day, starts_at="10:00"))
    assert len(adjacent) == 2


def test_repeated_identical_schedule_is_rejected(repository: ClinicRepository) -> None:
    day = local_today() + timedelta(days=8)
    repository.create_schedule(schedule_data(day))
    with pytest.raises(ConflictError, match="уже создано расписание"):
        repository.create_schedule(schedule_data(day))
    assert len(repository.list_slots(1, day)) == 4


def test_concurrent_schedule_saves_create_no_duplicates(repository: ClinicRepository) -> None:
    day = local_today() + timedelta(days=9)
    barrier = Barrier(2)

    def save(_: int) -> str:
        barrier.wait(timeout=5)
        try:
            repository.create_schedule(schedule_data(day))
        except ConflictError:
            return "conflict"
        return "created"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, range(2)))
    assert sorted(results) == ["conflict", "created"]
    assert len(repository.list_slots(1, day)) == 4


def test_schedule_requires_doctor_of_selected_clinic(repository: ClinicRepository) -> None:
    day = local_today() + timedelta(days=8)
    with pytest.raises(NotFoundError, match="Врач не найден"):
        repository.create_schedule(schedule_data(day, doctor_id=3))
    assert repository.list_slots(1, day) == []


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


def test_app_factory_does_not_create_files(tmp_path: Path) -> None:
    path = tmp_path / "not-created" / "clinic.sqlite3"
    create_app(path, demo=True)
    assert not path.parent.exists()
