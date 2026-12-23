"""Хранилище отделений: миграция схемы и атомарность назначений."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

from app.errors import ConflictError
from app.models import (
    LOCAL_TIMEZONE,
    AssignmentCreate,
    ClinicWorkingHours,
    DepartmentCreate,
    RoomCreate,
    slot_fits_working_hours,
)
from app.repository import (
    SCHEDULE_INTERVALS_SCHEMA,
    SCHEMA,
    ClinicRepository,
    timestamp,
)


def test_migration_from_v2_preserves_data_and_adds_departments(tmp_path: Path) -> None:
    repository = ClinicRepository(tmp_path / "legacy-v2.sqlite3")
    now = datetime.now(UTC)
    start = (now + timedelta(days=2)).replace(hour=6, minute=0, second=0, microsecond=0)
    with repository._connect() as connection:
        connection.executescript(SCHEMA + SCHEDULE_INTERVALS_SCHEMA + "PRAGMA user_version = 2;")
        connection.execute(
            "INSERT INTO clinics (id, name, address) "
            "VALUES (1, 'Поликлиника №01', 'ул. Учебная, д. 1')"
        )
        connection.execute(
            "INSERT INTO doctors (id, clinic_id, full_name, specialty) "
            "VALUES (1, 1, 'Соколова Анна Сергеевна', 'Терапевт')"
        )
        connection.execute(
            "INSERT INTO patients (id, full_name, birth_date, phone, created_at) "
            "VALUES (1, 'Иванов Иван', '1990-01-01', '', ?)",
            (timestamp(now),),
        )
        connection.execute(
            "INSERT INTO slots (id, doctor_id, starts_at, ends_at) VALUES (1, 1, ?, ?)",
            (timestamp(start), timestamp(start + timedelta(minutes=30))),
        )
        connection.execute(
            "INSERT INTO schedule_intervals (doctor_id, starts_at, ends_at) VALUES (1, ?, ?)",
            (timestamp(start), timestamp(start + timedelta(minutes=30))),
        )
        connection.execute(
            "INSERT INTO appointments (id, slot_id, patient_id, created_at) VALUES (1, 1, 1, ?)",
            (timestamp(now),),
        )
    with repository._connect() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(clinics)")}
        assert columns == {"id", "name", "address"}
        assert (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'departments'"
            ).fetchone()
            is None
        )

    repository.initialize()

    with repository._connect() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 3
    assert repository.get_clinic(1).name == "Поликлиника №01"
    assert repository.get_slot(1).doctor_name == "Соколова Анна Сергеевна"
    assert len(repository.list_appointments()) == 1
    assert repository.get_working_hours(1) == ClinicWorkingHours(
        clinic_id=1, opens_at="08:00", closes_at="20:00"
    )
    assert repository.list_departments(1) == []
    department = repository.create_department(1, DepartmentCreate(name="Терапевтическое отделение"))
    room = repository.create_room(department.id, RoomCreate(number="101", specialty="Терапевт"))
    assignment = repository.assign_doctor_to_room(room.id, AssignmentCreate(slot_id=1))
    assert assignment.doctor_id == 1
    assert assignment.slot_id == 1


def test_concurrent_assignments_do_not_share_a_room(repository: ClinicRepository) -> None:
    department = repository.create_department(1, DepartmentCreate(name="Терапевтическое отделение"))
    room = repository.create_room(department.id, RoomCreate(number="101", specialty="Терапевт"))
    barrier = Barrier(2)

    def assign(slot_id: int) -> str:
        barrier.wait(timeout=5)
        try:
            repository.assign_doctor_to_room(room.id, AssignmentCreate(slot_id=slot_id))
        except ConflictError as error:
            return str(error)
        return "created"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(assign, (1, 2)))

    assert results.count("created") == 1
    conflicts = [result for result in results if result != "created"]
    assert conflicts == [
        "В кабинете уже принимает другой врач в это время. Выберите другой кабинет или время."
    ]
    assert len(repository.get_room(room.id).assignments) == 1


def test_slot_fits_working_hours_boundaries() -> None:
    opening = datetime(2027, 1, 15, 9, 0, tzinfo=LOCAL_TIMEZONE)
    half_hour = timedelta(minutes=30)
    assert slot_fits_working_hours(opening, opening + half_hour, "09:00", "15:00")
    closing = datetime(2027, 1, 15, 14, 30, tzinfo=LOCAL_TIMEZONE)
    assert slot_fits_working_hours(closing, closing + half_hour, "09:00", "15:00")
    assert not slot_fits_working_hours(opening, opening + half_hour, "09:30", "15:00")
    late = datetime(2027, 1, 15, 15, 0, tzinfo=LOCAL_TIMEZONE)
    assert not slot_fits_working_hours(late, late + half_hour, "09:00", "15:00")
    over_close = datetime(2027, 1, 15, 14, 30, tzinfo=LOCAL_TIMEZONE)
    assert not slot_fits_working_hours(
        over_close, over_close + timedelta(hours=1), "09:00", "15:00"
    )
    midnight = datetime(2027, 1, 15, 23, 30, tzinfo=LOCAL_TIMEZONE)
    assert not slot_fits_working_hours(midnight, midnight + half_hour, "08:00", "23:30")
