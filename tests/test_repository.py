import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.errors import ConflictError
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


def test_app_factory_does_not_create_files(tmp_path: Path) -> None:
    path = tmp_path / "not-created" / "clinic.sqlite3"
    create_app(path, demo=True)
    assert not path.parent.exists()


def schedule_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "clinic_id": 1,
        "doctor_id": 1,
        "date": (local_today() + timedelta(days=7)).isoformat(),
        "work_start": "09:00",
        "work_end": "11:00",
        "break_start": "",
        "break_end": "",
    }
    payload.update(overrides)
    return payload


def test_create_schedule_generates_half_hour_slots(repository: ClinicRepository) -> None:
    data = ScheduleCreate.model_validate(schedule_payload())
    before = len(repository.list_slots(1, data.date))
    slots = repository.create_schedule(data)
    assert [slot.starts_at.astimezone(LOCAL_TIMEZONE).strftime("%H:%M") for slot in slots] == [
        "09:00",
        "09:30",
        "10:00",
        "10:30",
    ]
    assert all((slot.ends_at - slot.starts_at).total_seconds() == 30 * 60 for slot in slots)
    assert all(slot.doctor_id == 1 and slot.clinic_id == 1 for slot in slots)
    assert len(repository.list_slots(1, data.date)) == before + 4


def test_create_schedule_skips_break(repository: ClinicRepository) -> None:
    data = ScheduleCreate.model_validate(
        schedule_payload(
            work_start="09:00", work_end="12:00", break_start="10:00", break_end="10:30"
        )
    )
    slots = repository.create_schedule(data)
    assert [slot.starts_at.astimezone(LOCAL_TIMEZONE).strftime("%H:%M") for slot in slots] == [
        "09:00",
        "09:30",
        "10:30",
        "11:00",
        "11:30",
    ]
    assert "10:00" not in [
        slot.starts_at.astimezone(LOCAL_TIMEZONE).strftime("%H:%M") for slot in slots
    ]


def test_create_schedule_allows_adjacent_intervals(repository: ClinicRepository) -> None:
    first = ScheduleCreate.model_validate(schedule_payload(work_end="10:00"))
    second = ScheduleCreate.model_validate(schedule_payload(work_start="10:00", work_end="11:00"))
    assert len(repository.create_schedule(first)) == 2
    assert len(repository.create_schedule(second)) == 2
    assert len(repository.list_slots(1, first.date)) == 4


def test_create_schedule_rejects_overlap_atomically(repository: ClinicRepository) -> None:
    day = local_today() + timedelta(days=8)
    repository.create_schedule(
        ScheduleCreate.model_validate(schedule_payload(date=day.isoformat(), work_end="10:00"))
    )
    with pytest.raises(ConflictError, match="пересекается"):
        repository.create_schedule(
            ScheduleCreate.model_validate(
                schedule_payload(date=day.isoformat(), work_start="09:30", work_end="10:30")
            )
        )
    assert len(repository.list_slots(1, day)) == 2


def test_create_schedule_preserves_existing_appointment(repository: ClinicRepository) -> None:
    appointment = repository.book(AppointmentCreate(slot_id=1, patient_id=1))
    day = local_today() + timedelta(days=9)
    repository.create_schedule(
        ScheduleCreate.model_validate(schedule_payload(date=day.isoformat()))
    )
    assert repository.get_appointment(appointment.id) == appointment
    assert repository.get_slot(1).appointment_id == appointment.id


def test_create_schedule_rejects_doctor_from_another_clinic(repository: ClinicRepository) -> None:
    day = local_today() + timedelta(days=10)
    data = ScheduleCreate.model_validate(schedule_payload(date=day.isoformat(), doctor_id=3))
    with pytest.raises(ConflictError, match="не работает"):
        repository.create_schedule(data)
    assert repository.list_slots(1, day) == []
    assert repository.list_slots(2, day) == []


def test_concurrent_schedule_creation_does_not_duplicate_slots(
    repository: ClinicRepository,
) -> None:
    day = local_today() + timedelta(days=11)
    data = ScheduleCreate.model_validate(schedule_payload(date=day.isoformat()))
    barrier = Barrier(2)

    def create() -> str:
        barrier.wait(timeout=5)
        try:
            repository.create_schedule(data)
        except ConflictError:
            return "conflict"
        return "created"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: create(), range(2)))
    assert sorted(results) == ["conflict", "created"]
    assert len(repository.list_slots(1, day)) == 4


@pytest.mark.parametrize(
    "overrides,message",
    [
        ({"work_start": "09:15"}, "кратно 30 минутам"),
        ({"work_end": "11:15"}, "кратно 30 минутам"),
        ({"break_start": "10:15", "break_end": "10:45"}, "кратно 30 минутам"),
        ({"work_start": "11:00", "work_end": "09:00"}, "раньше окончания"),
        ({"break_start": "10:00"}, "оба поля перерыва"),
        ({"break_end": "10:30"}, "оба поля перерыва"),
        ({"break_start": "08:30", "break_end": "09:30"}, "внутри рабочего интервала"),
        ({"break_start": "10:30", "break_end": "10:00"}, "раньше окончания"),
        ({"break_start": "09:00", "break_end": "09:30"}, "внутри рабочего интервала"),
        ({"break_start": "10:30", "break_end": "11:00"}, "внутри рабочего интервала"),
        (
            {"date": (local_today() - timedelta(days=1)).isoformat()},
            "не может быть в прошлом",
        ),
        ({"date": "не дата"}, "valid date"),
        ({"work_start": "не время"}, "valid time"),
        ({"extra": "поле"}, "Extra inputs"),
    ],
)
def test_invalid_schedule_input(overrides: dict[str, object], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        ScheduleCreate.model_validate(schedule_payload(**overrides))
