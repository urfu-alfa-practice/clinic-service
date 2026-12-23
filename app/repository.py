"""SQLite и атомарные операции записи. Одно короткое соединение на операцию."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from app.errors import ConflictError, NotFoundError
from app.models import (
    LOCAL_TIMEZONE,
    SCHEDULE_START_IN_PAST,
    Appointment,
    AppointmentCreate,
    AppointmentStatus,
    AssignedSlot,
    Clinic,
    Department,
    DepartmentCreate,
    DepartmentDetails,
    Doctor,
    LabResult,
    Patient,
    PatientCreate,
    Room,
    RoomAssignment,
    RoomAssignmentCreate,
    RoomCreate,
    RoomDoctor,
    RoomInDepartment,
    ScheduleIntervalCreate,
    Slot,
    VisitComplete,
    WorkingHours,
    WorkingHoursUpdate,
    format_working_minutes,
    local_today,
)

SLOT_SELECT = """
    SELECT s.id, s.doctor_id, d.full_name AS doctor_name, d.specialty,
           d.clinic_id, c.name AS clinic_name, s.starts_at, s.ends_at,
           a.id AS appointment_id
    FROM slots s
    JOIN doctors d ON d.id = s.doctor_id
    JOIN clinics c ON c.id = d.clinic_id
    LEFT JOIN appointments a ON a.slot_id = s.id AND a.status != 'cancelled'
"""

APPOINTMENT_SELECT = """
    SELECT a.*, p.full_name AS patient_name, d.full_name AS doctor_name,
           d.specialty, d.clinic_id, c.name AS clinic_name, s.starts_at, s.ends_at
    FROM appointments a
    JOIN patients p ON p.id = a.patient_id
    JOIN slots s ON s.id = a.slot_id
    JOIN doctors d ON d.id = s.doctor_id
    JOIN clinics c ON c.id = d.clinic_id
"""

SCHEMA = """
    CREATE TABLE IF NOT EXISTS clinics (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL UNIQUE CHECK (length(trim(name)) BETWEEN 1 AND 120),
        address TEXT NOT NULL CHECK (length(trim(address)) BETWEEN 1 AND 240)
    );
    CREATE TABLE IF NOT EXISTS doctors (
        id INTEGER PRIMARY KEY,
        clinic_id INTEGER NOT NULL REFERENCES clinics(id),
        full_name TEXT NOT NULL CHECK (length(trim(full_name)) BETWEEN 1 AND 120),
        specialty TEXT NOT NULL CHECK (length(trim(specialty)) BETWEEN 1 AND 120)
    );
    CREATE TABLE IF NOT EXISTS patients (
        id INTEGER PRIMARY KEY,
        full_name TEXT NOT NULL CHECK (length(trim(full_name)) BETWEEN 1 AND 120),
        birth_date TEXT NOT NULL,
        phone TEXT NOT NULL DEFAULT '' CHECK (length(phone) <= 30),
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS slots (
        id INTEGER PRIMARY KEY,
        doctor_id INTEGER NOT NULL REFERENCES doctors(id),
        starts_at TEXT NOT NULL,
        ends_at TEXT NOT NULL CHECK (ends_at > starts_at),
        UNIQUE (doctor_id, starts_at)
    );
    CREATE TABLE IF NOT EXISTS appointments (
        id INTEGER PRIMARY KEY,
        slot_id INTEGER NOT NULL REFERENCES slots(id),
        patient_id INTEGER NOT NULL REFERENCES patients(id),
        status TEXT NOT NULL DEFAULT 'scheduled'
            CHECK (status IN ('scheduled', 'completed', 'cancelled')),
        note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 4000),
        created_at TEXT NOT NULL,
        completed_at TEXT,
        CHECK (
            (status = 'completed' AND length(trim(note)) >= 1 AND completed_at IS NOT NULL)
            OR (status != 'completed' AND note = '' AND completed_at IS NULL)
        )
    );
    CREATE UNIQUE INDEX IF NOT EXISTS one_active_appointment_per_slot
        ON appointments (slot_id) WHERE status != 'cancelled';
    CREATE INDEX IF NOT EXISTS appointments_by_patient ON appointments (patient_id);
    CREATE INDEX IF NOT EXISTS doctors_by_clinic ON doctors (clinic_id);
    CREATE TABLE IF NOT EXISTS lab_results (
        id INTEGER PRIMARY KEY,
        patient_id INTEGER NOT NULL REFERENCES patients(id),
        study_name TEXT NOT NULL CHECK (length(trim(study_name)) BETWEEN 1 AND 120),
        result TEXT NOT NULL CHECK (length(trim(result)) BETWEEN 1 AND 4000),
        received_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS lab_results_by_patient ON lab_results (patient_id);
"""

SCHEDULE_INTERVALS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS schedule_intervals (
        doctor_id INTEGER NOT NULL REFERENCES doctors(id),
        starts_at TEXT NOT NULL,
        ends_at TEXT NOT NULL CHECK (ends_at > starts_at),
        PRIMARY KEY (doctor_id, starts_at)
    );
"""

DEPARTMENTS_SCHEMA = (
    """
    ALTER TABLE clinics ADD COLUMN opens_at_minute INTEGER NOT NULL DEFAULT 540
        CHECK (opens_at_minute >= 0 AND opens_at_minute < 1440
            AND opens_at_minute % 30 = 0)
    """,
    """
    ALTER TABLE clinics ADD COLUMN closes_at_minute INTEGER NOT NULL DEFAULT 1080
        CHECK (closes_at_minute > 0 AND closes_at_minute < 1440
            AND closes_at_minute % 30 = 0)
    """,
    """
    CREATE TRIGGER IF NOT EXISTS clinics_working_hours_insert
    BEFORE INSERT ON clinics
    WHEN NEW.opens_at_minute >= NEW.closes_at_minute
    BEGIN
        SELECT RAISE(ABORT, 'Начало рабочих часов должно быть раньше окончания.');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS clinics_working_hours_update
    BEFORE UPDATE OF opens_at_minute, closes_at_minute ON clinics
    WHEN NEW.opens_at_minute >= NEW.closes_at_minute
    BEGIN
        SELECT RAISE(ABORT, 'Начало рабочих часов должно быть раньше окончания.');
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS departments (
        id INTEGER PRIMARY KEY,
        clinic_id INTEGER NOT NULL REFERENCES clinics(id),
        name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 120),
        UNIQUE (clinic_id, name)
    )
    """,
    "CREATE INDEX IF NOT EXISTS departments_by_clinic ON departments (clinic_id)",
    """
    CREATE TABLE IF NOT EXISTS rooms (
        id INTEGER PRIMARY KEY,
        department_id INTEGER NOT NULL REFERENCES departments(id),
        name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 120),
        UNIQUE (department_id, name)
    )
    """,
    "CREATE INDEX IF NOT EXISTS rooms_by_department ON rooms (department_id)",
    """
    CREATE TABLE IF NOT EXISTS room_specializations (
        room_id INTEGER NOT NULL REFERENCES rooms(id),
        specialization TEXT NOT NULL CHECK (length(trim(specialization)) BETWEEN 1 AND 120),
        PRIMARY KEY (room_id, specialization)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS room_assignments (
        id INTEGER PRIMARY KEY,
        room_id INTEGER NOT NULL REFERENCES rooms(id),
        slot_id INTEGER NOT NULL UNIQUE REFERENCES slots(id),
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS assignments_by_room ON room_assignments (room_id)",
)


def timestamp(value: datetime) -> str:
    """Единый формат UTC нужен в том числе для сравнения дат в SQLite."""
    return value.astimezone(UTC).isoformat(timespec="seconds")


class ClinicRepository:
    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.database_path, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version > 3:
                raise RuntimeError("Эта база создана более новой версией приложения.")
            if version == 0:
                # executescript завершает прежнюю транзакцию, поэтому BEGIN входит в скрипт.
                connection.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
                version = 1
            else:
                connection.execute("BEGIN IMMEDIATE")
            if version < 2:
                connection.execute(SCHEDULE_INTERVALS_SCHEMA)
                version = 2
            if version < 3:
                for statement in DEPARTMENTS_SCHEMA:
                    connection.execute(statement)
                version = 3
            connection.execute(f"PRAGMA user_version = {version}")

    def list_clinics(self) -> list[Clinic]:
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM clinics ORDER BY id").fetchall()
        return [Clinic.model_validate(dict(row)) for row in rows]

    def get_clinic(self, clinic_id: int) -> Clinic:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM clinics WHERE id = ?", (clinic_id,)).fetchone()
        if row is None:
            raise NotFoundError("Поликлиника не найдена.")
        return Clinic.model_validate(dict(row))

    def list_doctors(self, clinic_id: int) -> list[Doctor]:
        self.get_clinic(clinic_id)
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM doctors WHERE clinic_id = ? ORDER BY full_name, id", (clinic_id,)
            ).fetchall()
        return [Doctor.model_validate(dict(row)) for row in rows]

    def list_slots(self, clinic_id: int, day: date) -> list[Slot]:
        self.get_clinic(clinic_id)
        start = datetime.combine(day, time.min, LOCAL_TIMEZONE)
        end = start + timedelta(days=1) if day < date.max else datetime.max.replace(tzinfo=UTC)
        # Московская полночь 01.01.0001 выходит за нижнюю границу datetime в UTC.
        start_utc = start.astimezone(UTC) if day > date.min else datetime.min.replace(tzinfo=UTC)
        with self._connect() as connection:
            rows = connection.execute(
                SLOT_SELECT
                + " WHERE d.clinic_id = ? AND s.starts_at >= ? AND s.starts_at < ?"
                + " ORDER BY s.starts_at, d.full_name, s.id",
                (clinic_id, timestamp(start_utc), timestamp(end)),
            ).fetchall()
        return [Slot.model_validate(dict(row)) for row in rows]

    def get_slot(self, slot_id: int) -> Slot:
        with self._connect() as connection:
            row = connection.execute(SLOT_SELECT + " WHERE s.id = ?", (slot_id,)).fetchone()
        if row is None:
            raise NotFoundError("Время приёма не найдено.")
        return Slot.model_validate(dict(row))

    def create_schedule_interval(self, data: ScheduleIntervalCreate) -> None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            doctor = connection.execute(
                "SELECT 1 FROM doctors WHERE id = ? AND clinic_id = ?",
                (data.doctor_id, data.clinic_id),
            ).fetchone()
            if doctor is None:
                raise NotFoundError("Врач не найден в выбранной поликлинике.")
            if data.starts_at <= datetime.now(LOCAL_TIMEZONE):
                raise ConflictError(SCHEDULE_START_IN_PAST)
            start, end = timestamp(data.starts_at), timestamp(data.ends_at)
            overlap = connection.execute(
                """
                SELECT 1 FROM slots WHERE doctor_id = ?1 AND starts_at < ?2 AND ends_at > ?3
                UNION ALL
                SELECT 1 FROM schedule_intervals
                WHERE doctor_id = ?1 AND starts_at < ?2 AND ends_at > ?3
                LIMIT 1
                """,
                (data.doctor_id, end, start),
            ).fetchone()
            if overlap:
                raise ConflictError(
                    "Рабочий интервал пересекается с расписанием врача. "
                    "Выберите другое время с учётом перерыва."
                )
            connection.execute(
                "INSERT INTO schedule_intervals (doctor_id, starts_at, ends_at) VALUES (?, ?, ?)",
                (data.doctor_id, start, end),
            )
            connection.executemany(
                "INSERT INTO slots (doctor_id, starts_at, ends_at) VALUES (?, ?, ?)",
                [
                    (data.doctor_id, timestamp(start), timestamp(end))
                    for start, end in data.slot_bounds()
                ],
            )

    def list_patients(self) -> list[Patient]:
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM patients ORDER BY full_name, id").fetchall()
        return [Patient.model_validate(dict(row)) for row in rows]

    def set_clinic_working_hours(self, clinic_id: int, data: WorkingHoursUpdate) -> WorkingHours:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if (
                connection.execute("SELECT 1 FROM clinics WHERE id = ?", (clinic_id,)).fetchone()
                is None
            ):
                raise NotFoundError("Поликлиника не найдена.")
            connection.execute(
                "UPDATE clinics SET opens_at_minute = ?, closes_at_minute = ? WHERE id = ?",
                (data.opens_at_minute, data.closes_at_minute, clinic_id),
            )
            row = connection.execute(
                "SELECT id, opens_at_minute, closes_at_minute FROM clinics WHERE id = ?",
                (clinic_id,),
            ).fetchone()
            assert row is not None
            return WorkingHours(
                clinic_id=row["id"],
                opens_at=format_working_minutes(row["opens_at_minute"]),
                closes_at=format_working_minutes(row["closes_at_minute"]),
            )

    def list_departments(self, clinic_id: int) -> list[Department]:
        with self._connect() as connection:
            if (
                connection.execute("SELECT 1 FROM clinics WHERE id = ?", (clinic_id,)).fetchone()
                is None
            ):
                raise NotFoundError("Поликлиника не найдена.")
            rows = connection.execute(
                "SELECT id, clinic_id, name FROM departments WHERE clinic_id = ? ORDER BY id",
                (clinic_id,),
            ).fetchall()
        return [Department.model_validate(dict(row)) for row in rows]

    def create_department(self, clinic_id: int, data: DepartmentCreate) -> Department:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if (
                connection.execute("SELECT 1 FROM clinics WHERE id = ?", (clinic_id,)).fetchone()
                is None
            ):
                raise NotFoundError("Поликлиника не найдена.")
            if (
                connection.execute(
                    "SELECT 1 FROM departments WHERE clinic_id = ? AND name = ?",
                    (clinic_id, data.name),
                ).fetchone()
                is not None
            ):
                raise ConflictError("Отделение с таким названием уже есть в поликлинике.")
            cursor = connection.execute(
                "INSERT INTO departments (clinic_id, name) VALUES (?, ?)",
                (clinic_id, data.name),
            )
            department_id = cursor.lastrowid
            assert department_id is not None
            return Department(id=department_id, clinic_id=clinic_id, name=data.name)

    def get_department(self, department_id: int) -> DepartmentDetails:
        with self._connect() as connection:
            department = connection.execute(
                "SELECT id, clinic_id, name FROM departments WHERE id = ?", (department_id,)
            ).fetchone()
            if department is None:
                raise NotFoundError("Отделение не найдено.")
            room_rows = connection.execute(
                "SELECT id, name FROM rooms WHERE department_id = ? ORDER BY id",
                (department_id,),
            ).fetchall()
            rooms: list[RoomInDepartment] = []
            for room_row in room_rows:
                specialization_rows = connection.execute(
                    "SELECT specialization FROM room_specializations"
                    " WHERE room_id = ? ORDER BY rowid",
                    (room_row["id"],),
                ).fetchall()
                assignment_rows = connection.execute(
                    """
                    SELECT d.id AS doctor_id, d.full_name, d.specialty,
                           ra.id AS assignment_id, ra.slot_id, s.starts_at, s.ends_at
                    FROM room_assignments ra
                    JOIN slots s ON s.id = ra.slot_id
                    JOIN doctors d ON d.id = s.doctor_id
                    WHERE ra.room_id = ?
                    ORDER BY d.full_name, d.id, s.starts_at, ra.id
                    """,
                    (room_row["id"],),
                ).fetchall()
                doctors: list[RoomDoctor] = []
                for row in assignment_rows:
                    assigned_slot = AssignedSlot(
                        assignment_id=row["assignment_id"],
                        slot_id=row["slot_id"],
                        starts_at=row["starts_at"],
                        ends_at=row["ends_at"],
                    )
                    if doctors and doctors[-1].id == row["doctor_id"]:
                        doctors[-1].slots.append(assigned_slot)
                    else:
                        doctors.append(
                            RoomDoctor(
                                id=row["doctor_id"],
                                full_name=row["full_name"],
                                specialty=row["specialty"],
                                slots=[assigned_slot],
                            )
                        )
                rooms.append(
                    RoomInDepartment(
                        id=room_row["id"],
                        name=room_row["name"],
                        specializations=[row["specialization"] for row in specialization_rows],
                        doctors=doctors,
                    )
                )
            return DepartmentDetails(
                id=department["id"],
                clinic_id=department["clinic_id"],
                name=department["name"],
                rooms=rooms,
            )

    def create_room(self, department_id: int, data: RoomCreate) -> Room:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if (
                connection.execute(
                    "SELECT 1 FROM departments WHERE id = ?", (department_id,)
                ).fetchone()
                is None
            ):
                raise NotFoundError("Отделение не найдено.")
            if (
                connection.execute(
                    "SELECT 1 FROM rooms WHERE department_id = ? AND name = ?",
                    (department_id, data.name),
                ).fetchone()
                is not None
            ):
                raise ConflictError("Кабинет с таким названием уже есть в отделении.")
            cursor = connection.execute(
                "INSERT INTO rooms (department_id, name) VALUES (?, ?)",
                (department_id, data.name),
            )
            room_id = cursor.lastrowid
            assert room_id is not None
            connection.executemany(
                "INSERT INTO room_specializations (room_id, specialization) VALUES (?, ?)",
                [(room_id, specialization) for specialization in data.specializations],
            )
            return Room(
                id=room_id,
                department_id=department_id,
                name=data.name,
                specializations=list(data.specializations),
            )

    def assign_doctor_to_room(self, room_id: int, data: RoomAssignmentCreate) -> RoomAssignment:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            room = connection.execute(
                """
                SELECT r.id, r.department_id, d.clinic_id
                FROM rooms r
                JOIN departments d ON d.id = r.department_id
                WHERE r.id = ?
                """,
                (room_id,),
            ).fetchone()
            if room is None:
                raise NotFoundError("Кабинет не найден.")
            slot = connection.execute(
                """
                SELECT s.id, s.doctor_id, s.starts_at, s.ends_at, d.clinic_id
                FROM slots s
                JOIN doctors d ON d.id = s.doctor_id
                WHERE s.id = ?
                """,
                (data.slot_id,),
            ).fetchone()
            if slot is None:
                raise NotFoundError("Время приёма не найдено.")
            if slot["clinic_id"] != room["clinic_id"]:
                raise ConflictError("Врач может быть назначен только в кабинет своей поликлиники.")
            starts_at = datetime.fromisoformat(slot["starts_at"])
            ends_at = datetime.fromisoformat(slot["ends_at"])
            if starts_at.tzinfo is None:
                starts_at = starts_at.replace(tzinfo=UTC)
            if ends_at.tzinfo is None:
                ends_at = ends_at.replace(tzinfo=UTC)
            start_key, end_key = timestamp(starts_at), timestamp(ends_at)
            if (
                connection.execute(
                    "SELECT 1 FROM room_assignments WHERE room_id = ? AND slot_id = ?",
                    (room_id, data.slot_id),
                ).fetchone()
                is not None
            ):
                raise ConflictError("Слот уже назначен в этот кабинет.")
            if (
                connection.execute(
                    """
                    SELECT 1 FROM room_assignments ra
                    JOIN slots s ON s.id = ra.slot_id
                    WHERE ra.room_id != ? AND s.doctor_id = ?
                        AND s.starts_at < ? AND s.ends_at > ?
                    LIMIT 1
                    """,
                    (room_id, slot["doctor_id"], end_key, start_key),
                ).fetchone()
                is not None
            ):
                raise ConflictError(
                    "Врач не может принимать в разных кабинетах в пересекающееся время."
                )
            if (
                connection.execute(
                    """
                    SELECT 1 FROM room_assignments ra
                    JOIN slots s ON s.id = ra.slot_id
                    WHERE ra.room_id = ? AND s.doctor_id != ?
                        AND s.starts_at < ? AND s.ends_at > ?
                    LIMIT 1
                    """,
                    (room_id, slot["doctor_id"], end_key, start_key),
                ).fetchone()
                is not None
            ):
                raise ConflictError("В кабинете уже принимает другой врач в это время.")
            msk_day = starts_at.astimezone(LOCAL_TIMEZONE).date()
            day_start = datetime.combine(msk_day, time.min, LOCAL_TIMEZONE).astimezone(UTC)
            day_end = day_start + timedelta(days=1)
            if (
                connection.execute(
                    """
                    SELECT 1 FROM room_assignments ra
                    JOIN slots s ON s.id = ra.slot_id
                    WHERE ra.room_id != ? AND s.doctor_id = ?
                        AND s.starts_at >= ? AND s.starts_at < ?
                    LIMIT 1
                    """,
                    (
                        room_id,
                        slot["doctor_id"],
                        timestamp(day_start),
                        timestamp(day_end),
                    ),
                ).fetchone()
                is not None
            ):
                raise ConflictError(
                    "В течение одной календарной даты врача можно назначить только в один кабинет."
                )
            working_hours = connection.execute(
                "SELECT opens_at_minute, closes_at_minute FROM clinics WHERE id = ?",
                (room["clinic_id"],),
            ).fetchone()
            assert working_hours is not None
            local_start = starts_at.astimezone(LOCAL_TIMEZONE)
            local_end = ends_at.astimezone(LOCAL_TIMEZONE)
            opens_at_minute = working_hours["opens_at_minute"]
            closes_at_minute = working_hours["closes_at_minute"]
            opens_at = local_start.replace(
                hour=opens_at_minute // 60,
                minute=opens_at_minute % 60,
                second=0,
                microsecond=0,
            )
            closes_at = local_start.replace(
                hour=closes_at_minute // 60,
                minute=closes_at_minute % 60,
                second=0,
                microsecond=0,
            )
            if local_start < opens_at or local_end > closes_at:
                raise ConflictError("Слот не укладывается в рабочие часы поликлиники.")
            cursor = connection.execute(
                "INSERT INTO room_assignments (room_id, slot_id, created_at) VALUES (?, ?, ?)",
                (room_id, data.slot_id, timestamp(datetime.now(UTC))),
            )
            assignment_id = cursor.lastrowid
            assert assignment_id is not None
            return RoomAssignment(
                id=assignment_id,
                room_id=room_id,
                doctor_id=slot["doctor_id"],
                slot_id=data.slot_id,
                starts_at=starts_at,
                ends_at=ends_at,
            )

    def get_room_department_id(self, room_id: int) -> int:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT department_id FROM rooms WHERE id = ?", (room_id,)
            ).fetchone()
        if row is None:
            raise NotFoundError("Кабинет не найден.")
        return int(row["department_id"])

    def get_patient(self, patient_id: int) -> Patient:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM patients WHERE id = ?", (patient_id,)
            ).fetchone()
        if row is None:
            raise NotFoundError("Пациент не найден.")
        return Patient.model_validate(dict(row))

    def create_patient(self, data: PatientCreate) -> Patient:
        with self._connect() as connection:
            cursor = connection.execute(
                "INSERT INTO patients (full_name, birth_date, phone, created_at) VALUES (?, ?, ?, ?)",
                (
                    data.full_name,
                    data.birth_date.isoformat(),
                    data.phone,
                    timestamp(datetime.now(UTC)),
                ),
            )
            patient_id = cursor.lastrowid
            assert patient_id is not None
        return self.get_patient(patient_id)

    def list_appointments(self, *, patient_id: int | None = None) -> list[Appointment]:
        query = APPOINTMENT_SELECT
        parameters: tuple[int, ...] = ()
        if patient_id is not None:
            query += " WHERE a.patient_id = ?"
            parameters = (patient_id,)
        query += " ORDER BY s.starts_at DESC, a.id DESC"
        with self._connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [Appointment.model_validate(dict(row)) for row in rows]

    def get_appointment(self, appointment_id: int) -> Appointment:
        with self._connect() as connection:
            row = connection.execute(
                APPOINTMENT_SELECT + " WHERE a.id = ?", (appointment_id,)
            ).fetchone()
        if row is None:
            raise NotFoundError("Запись на приём не найдена.")
        return Appointment.model_validate(dict(row))

    def book(self, data: AppointmentCreate) -> Appointment:
        with self._connect() as connection:
            # Все проверки и вставка под одной блокировкой: два запроса не займут одно время.
            connection.execute("BEGIN IMMEDIATE")
            if (
                connection.execute(
                    "SELECT 1 FROM patients WHERE id = ?", (data.patient_id,)
                ).fetchone()
                is None
            ):
                raise NotFoundError("Пациент не найден.")
            row = connection.execute(SLOT_SELECT + " WHERE s.id = ?", (data.slot_id,)).fetchone()
            if row is None:
                raise NotFoundError("Время приёма не найдено.")
            slot = Slot.model_validate(dict(row))
            if slot.starts_at <= datetime.now(UTC):
                raise ConflictError("Нельзя записаться на приём в прошлом или после его начала.")
            if slot.appointment_id is not None:
                raise ConflictError("Это время уже занято. Выберите другой приём.")
            overlap = connection.execute(
                """
                SELECT 1 FROM appointments a JOIN slots s ON s.id = a.slot_id
                WHERE a.patient_id = ? AND a.status != 'cancelled'
                    AND s.starts_at < ? AND s.ends_at > ? LIMIT 1
                """,
                (data.patient_id, timestamp(slot.ends_at), timestamp(slot.starts_at)),
            ).fetchone()
            if overlap:
                raise ConflictError("У пациента уже есть запись на пересекающееся время.")
            cursor = connection.execute(
                "INSERT INTO appointments (slot_id, patient_id, created_at) VALUES (?, ?, ?)",
                (data.slot_id, data.patient_id, timestamp(datetime.now(UTC))),
            )
            appointment_id = cursor.lastrowid
            assert appointment_id is not None
        return self.get_appointment(appointment_id)

    def cancel(self, appointment_id: int) -> Appointment:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT status FROM appointments WHERE id = ?", (appointment_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError("Запись на приём не найдена.")
            if row["status"] == AppointmentStatus.COMPLETED:
                raise ConflictError("Завершённый приём нельзя отменить.")
            connection.execute(
                "UPDATE appointments SET status = 'cancelled' WHERE id = ?", (appointment_id,)
            )
        return self.get_appointment(appointment_id)

    def complete(self, appointment_id: int, data: VisitComplete) -> Appointment:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                APPOINTMENT_SELECT + " WHERE a.id = ?", (appointment_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError("Запись на приём не найдена.")
            appointment = Appointment.model_validate(dict(row))
            if appointment.status != AppointmentStatus.SCHEDULED:
                raise ConflictError("Завершить можно только запланированный приём.")
            if appointment.starts_at > datetime.now(UTC):
                raise ConflictError("Завершить приём можно только после его начала.")
            connection.execute(
                "UPDATE appointments SET status = 'completed', note = ?, completed_at = ?"
                " WHERE id = ?",
                (data.note, timestamp(datetime.now(UTC)), appointment_id),
            )
        return self.get_appointment(appointment_id)

    def list_lab_results(self, patient_id: int) -> list[LabResult]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM lab_results WHERE patient_id = ? ORDER BY received_at DESC, id DESC",
                (patient_id,),
            ).fetchall()
        return [LabResult.model_validate(dict(row)) for row in rows]

    def seed_demo(self) -> bool:
        from app.demo import populate_demo

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            # Не дополняем даже частично заполненную базу: пользовательские данные важнее примеров.
            for table in (
                "clinics",
                "doctors",
                "patients",
                "slots",
                "schedule_intervals",
                "appointments",
                "lab_results",
                "departments",
                "rooms",
                "room_specializations",
                "room_assignments",
            ):
                if connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                    return False
            populate_demo(connection, today=local_today())
        return True
