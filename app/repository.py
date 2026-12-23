"""SQLite и атомарные операции записи. Одно короткое соединение на операцию."""

import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from app.errors import ConflictError, NotFoundError
from app.models import (
    LOCAL_TIMEZONE,
    SCHEDULE_START_IN_PAST,
    SLOT_DURATION,
    Appointment,
    AppointmentCreate,
    AppointmentStatus,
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
    RoomCreate,
    RoomWithAssignments,
    ScheduleIntervalCreate,
    Slot,
    VisitComplete,
    WorkingHours,
    WorkingHoursInput,
    local_today,
    specialty_key,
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

ASSIGNMENT_SELECT = """
    SELECT a.slot_id, a.room_id, s.doctor_id, d.full_name AS doctor_name, d.specialty,
           s.starts_at, s.ends_at
    FROM room_assignments a
    JOIN slots s ON s.id = a.slot_id
    JOIN doctors d ON d.id = s.doctor_id
"""

OUTSIDE_WORKING_HOURS = "Слот должен целиком укладываться в рабочие часы поликлиники."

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

DEPARTMENT_MIGRATION = (
    """
    ALTER TABLE clinics ADD COLUMN opens_at_utc INTEGER NOT NULL DEFAULT 300
        CHECK (opens_at_utc BETWEEN 0 AND 1439)
    """,
    """
    ALTER TABLE clinics ADD COLUMN closes_at_utc INTEGER NOT NULL DEFAULT 1020
        CHECK (
            closes_at_utc BETWEEN 0 AND 1439
            AND (opens_at_utc + 180) % 1440 < (closes_at_utc + 180) % 1440
        )
    """,
    """
    CREATE TABLE departments (
        id INTEGER PRIMARY KEY,
        clinic_id INTEGER NOT NULL REFERENCES clinics(id),
        name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 120),
        UNIQUE (clinic_id, name)
    )
    """,
    """
    CREATE TABLE rooms (
        id INTEGER PRIMARY KEY,
        department_id INTEGER NOT NULL REFERENCES departments(id),
        number TEXT NOT NULL CHECK (length(trim(number)) BETWEEN 1 AND 30),
        UNIQUE (department_id, number)
    )
    """,
    """
    CREATE TABLE room_specialties (
        room_id INTEGER NOT NULL REFERENCES rooms(id),
        specialty TEXT NOT NULL CHECK (length(trim(specialty)) BETWEEN 1 AND 120),
        PRIMARY KEY (room_id, specialty)
    )
    """,
    """
    CREATE TABLE room_assignments (
        slot_id INTEGER PRIMARY KEY REFERENCES slots(id),
        room_id INTEGER NOT NULL REFERENCES rooms(id)
    )
    """,
    "CREATE INDEX room_assignments_by_room ON room_assignments (room_id)",
)


def timestamp(value: datetime) -> str:
    """Единый формат UTC нужен в том числе для сравнения дат в SQLite."""
    return value.astimezone(UTC).isoformat(timespec="seconds")


def day_bounds(day: date) -> tuple[str, str]:
    start = datetime.combine(day, time.min, LOCAL_TIMEZONE)
    end = start + timedelta(days=1) if day < date.max else datetime.max.replace(tzinfo=UTC)
    # Московская полночь 01.01.0001 выходит за нижнюю границу datetime в UTC.
    start_utc = start.astimezone(UTC) if day > date.min else datetime.min.replace(tzinfo=UTC)
    return timestamp(start_utc), timestamp(end)


def local_clock(utc_minutes: int) -> str:
    hour, minute = divmod((utc_minutes + 180) % 1440, 60)
    return f"{hour:02d}:{minute:02d}"


def utc_clock_minutes(value: str) -> int:
    clock = time.fromisoformat(value)
    return (clock.hour * 60 + clock.minute - 180) % 1440


def fits_working_hours(starts_at: datetime, ends_at: datetime, hours: WorkingHours) -> bool:
    try:
        day = starts_at.astimezone(LOCAL_TIMEZONE).date()
    except OverflowError:
        return False
    opening = datetime.combine(day, time.fromisoformat(hours.opens_at), LOCAL_TIMEZONE)
    closing = datetime.combine(day, time.fromisoformat(hours.closes_at), LOCAL_TIMEZONE)
    return opening <= starts_at and ends_at <= closing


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
            if connection.execute("PRAGMA user_version").fetchone()[0] == 0:
                # executescript завершает прежнюю транзакцию, поэтому BEGIN входит в скрипт.
                connection.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
            else:
                connection.execute("BEGIN IMMEDIATE")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version > 3:
                raise RuntimeError("Эта база создана более новой версией приложения.")
            if version < 2:
                connection.execute(SCHEDULE_INTERVALS_SCHEMA)
                connection.execute("PRAGMA user_version = 2")
            if version < 3:
                for statement in DEPARTMENT_MIGRATION:
                    connection.execute(statement)
                connection.execute("PRAGMA user_version = 3")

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
        start, end = day_bounds(day)
        with self._connect() as connection:
            rows = connection.execute(
                SLOT_SELECT
                + " WHERE d.clinic_id = ? AND s.starts_at >= ? AND s.starts_at < ?"
                + " ORDER BY s.starts_at, d.full_name, s.id",
                (clinic_id, start, end),
            ).fetchall()
        return [Slot.model_validate(dict(row)) for row in rows]

    def get_slot(self, slot_id: int) -> Slot:
        with self._connect() as connection:
            return self._get_slot(connection, slot_id)

    @staticmethod
    def _get_slot(connection: sqlite3.Connection, slot_id: int) -> Slot:
        row = connection.execute(SLOT_SELECT + " WHERE s.id = ?", (slot_id,)).fetchone()
        if row is None:
            raise NotFoundError("Время приёма не найдено.")
        return Slot.model_validate(dict(row))

    @staticmethod
    def _working_hours(connection: sqlite3.Connection, clinic_id: int) -> WorkingHours:
        row = connection.execute(
            "SELECT opens_at_utc, closes_at_utc FROM clinics WHERE id = ?", (clinic_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError("Поликлиника не найдена.")
        return WorkingHours(
            opens_at=local_clock(row["opens_at_utc"]),
            closes_at=local_clock(row["closes_at_utc"]),
            timezone="+03:00",
        )

    def get_working_hours(self, clinic_id: int) -> WorkingHours:
        with self._connect() as connection:
            return self._working_hours(connection, clinic_id)

    def set_working_hours(self, clinic_id: int, data: WorkingHoursInput) -> WorkingHours:
        hours = WorkingHours(**data.model_dump(), timezone="+03:00")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._working_hours(connection, clinic_id)
            assigned_slots = connection.execute(
                """
                SELECT s.starts_at, s.ends_at
                FROM doctors d
                JOIN slots s ON s.doctor_id = d.id
                JOIN room_assignments a ON a.slot_id = s.id
                WHERE d.clinic_id = ? AND s.ends_at > ?
                """,
                (clinic_id, timestamp(datetime.now(UTC))),
            )
            for slot in assigned_slots:
                if not fits_working_hours(
                    datetime.fromisoformat(slot["starts_at"]),
                    datetime.fromisoformat(slot["ends_at"]),
                    hours,
                ):
                    raise ConflictError("Новые часы работы исключают уже назначенный приём.")
            connection.execute(
                "UPDATE clinics SET opens_at_utc = ?, closes_at_utc = ? WHERE id = ?",
                (utc_clock_minutes(data.opens_at), utc_clock_minutes(data.closes_at), clinic_id),
            )
        return hours

    def list_departments(self, clinic_id: int) -> list[Department]:
        self.get_clinic(clinic_id)
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id, clinic_id, name FROM departments WHERE clinic_id = ? ORDER BY id",
                (clinic_id,),
            ).fetchall()
        return [Department.model_validate(dict(row)) for row in rows]

    def create_department(self, clinic_id: int, data: DepartmentCreate) -> Department:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._working_hours(connection, clinic_id)
            cursor = connection.execute(
                """
                INSERT INTO departments (clinic_id, name) VALUES (?, ?)
                ON CONFLICT (clinic_id, name) DO NOTHING
                """,
                (clinic_id, data.name),
            )
            if not cursor.rowcount:
                raise ConflictError("Отделение с таким названием уже есть в поликлинике.")
            department_id = cursor.lastrowid
            assert department_id is not None
            return Department(id=department_id, clinic_id=clinic_id, name=data.name)

    @staticmethod
    def _department(connection: sqlite3.Connection, department_id: int) -> Department:
        row = connection.execute(
            "SELECT id, clinic_id, name FROM departments WHERE id = ?", (department_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError("Отделение не найдено.")
        return Department.model_validate(dict(row))

    def get_department(self, department_id: int, day: date) -> DepartmentDetails:
        start, end = day_bounds(day)
        with self._connect() as connection:
            connection.execute("BEGIN")
            department = self._department(connection, department_id)
            hours = self._working_hours(connection, department.clinic_id)
            room_rows = connection.execute(
                "SELECT id, department_id, number FROM rooms WHERE department_id = ? ORDER BY id",
                (department_id,),
            ).fetchall()
            specialties = defaultdict(list)
            for row in connection.execute(
                """
                SELECT rs.room_id, rs.specialty
                FROM rooms r JOIN room_specialties rs ON rs.room_id = r.id
                WHERE r.department_id = ?
                ORDER BY rs.rowid
                """,
                (department_id,),
            ):
                specialties[row["room_id"]].append(row["specialty"])
            assignments = defaultdict(list)
            for row in connection.execute(
                ASSIGNMENT_SELECT
                + """
                JOIN rooms r ON r.id = a.room_id
                WHERE r.department_id = ? AND s.starts_at >= ? AND s.starts_at < ?
                ORDER BY s.starts_at, s.id
                """,
                (department_id, start, end),
            ):
                assignments[row["room_id"]].append(RoomAssignment.model_validate(dict(row)))
        return DepartmentDetails(
            **department.model_dump(),
            day=day,
            working_hours=hours,
            rooms=[
                RoomWithAssignments(
                    **dict(row),
                    specialties=specialties[row["id"]],
                    assignments=assignments[row["id"]],
                )
                for row in room_rows
            ],
        )

    def create_room(self, department_id: int, data: RoomCreate) -> Room:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            department = self._department(connection, department_id)
            allowed = {
                specialty_key(row["specialty"])
                for row in connection.execute(
                    "SELECT specialty FROM doctors WHERE clinic_id = ?", (department.clinic_id,)
                )
            }
            if any(specialty_key(specialty) not in allowed for specialty in data.specialties):
                raise ConflictError("У врачей поликлиники нет указанной специализации.")
            cursor = connection.execute(
                """
                INSERT INTO rooms (department_id, number) VALUES (?, ?)
                ON CONFLICT (department_id, number) DO NOTHING
                """,
                (department_id, data.number),
            )
            if not cursor.rowcount:
                raise ConflictError("Кабинет с таким номером уже есть в отделении.")
            room_id = cursor.lastrowid
            assert room_id is not None
            connection.executemany(
                "INSERT INTO room_specialties (room_id, specialty) VALUES (?, ?)",
                [(room_id, specialty) for specialty in data.specialties],
            )
            return Room(
                id=room_id,
                department_id=department_id,
                number=data.number,
                specialties=data.specialties,
            )

    @staticmethod
    def _room(connection: sqlite3.Connection, department_id: int, room_id: int) -> Room:
        row = connection.execute(
            "SELECT id, department_id, number FROM rooms WHERE id = ? AND department_id = ?",
            (room_id, department_id),
        ).fetchone()
        if row is None:
            raise NotFoundError("Кабинет не найден в этом отделении.")
        specialties = [
            item["specialty"]
            for item in connection.execute(
                "SELECT specialty FROM room_specialties WHERE room_id = ? ORDER BY rowid",
                (room_id,),
            )
        ]
        return Room(**dict(row), specialties=specialties)

    def get_room(self, department_id: int, room_id: int) -> Room:
        with self._connect() as connection:
            return self._room(connection, department_id, room_id)

    def get_room_assignment(self, department_id: int, room_id: int, slot_id: int) -> RoomAssignment:
        with self._connect() as connection:
            self._room(connection, department_id, room_id)
            row = connection.execute(
                ASSIGNMENT_SELECT + " WHERE a.room_id = ? AND a.slot_id = ?", (room_id, slot_id)
            ).fetchone()
        if row is None:
            raise NotFoundError("Назначение слота в этом кабинете не найдено.")
        return RoomAssignment.model_validate(dict(row))

    def assign_room_slot(self, department_id: int, room_id: int, slot_id: int) -> RoomAssignment:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            department = self._department(connection, department_id)
            room = self._room(connection, department_id, room_id)
            slot = self._get_slot(connection, slot_id)
            if slot.clinic_id != department.clinic_id:
                raise ConflictError("Врач работает в другой поликлинике.")
            if specialty_key(slot.specialty) not in {specialty_key(s) for s in room.specialties}:
                raise ConflictError("Специализация врача не предусмотрена для этого кабинета.")
            if slot.ends_at - slot.starts_at != SLOT_DURATION:
                raise ConflictError("Для назначения требуется получасовой слот.")
            if connection.execute(
                "SELECT 1 FROM room_assignments WHERE slot_id = ? AND room_id = ?",
                (slot_id, room_id),
            ).fetchone():
                raise ConflictError("Этот слот уже назначен в выбранный кабинет.")
            self._check_room_assignment(connection, room_id, slot)
            hours = self._working_hours(connection, department.clinic_id)
            if not fits_working_hours(slot.starts_at, slot.ends_at, hours):
                raise ConflictError(OUTSIDE_WORKING_HOURS)
            connection.execute(
                "INSERT INTO room_assignments (slot_id, room_id) VALUES (?, ?)", (slot_id, room_id)
            )
            return RoomAssignment(
                slot_id=slot.id,
                room_id=room_id,
                doctor_id=slot.doctor_id,
                doctor_name=slot.doctor_name,
                specialty=slot.specialty,
                starts_at=slot.starts_at,
                ends_at=slot.ends_at,
            )

    @staticmethod
    def _check_room_assignment(connection: sqlite3.Connection, room_id: int, slot: Slot) -> None:
        starts_at, ends_at = timestamp(slot.starts_at), timestamp(slot.ends_at)
        other_room = """
            SELECT 1 FROM slots s JOIN room_assignments a ON a.slot_id = s.id
            WHERE s.doctor_id = ? AND a.room_id != ?
        """
        if connection.execute(
            other_room + " AND s.starts_at < ? AND s.ends_at > ? LIMIT 1",
            (slot.doctor_id, room_id, ends_at, starts_at),
        ).fetchone():
            raise ConflictError("У врача уже есть приём в другом кабинете в пересекающееся время.")
        if connection.execute(
            """
            SELECT 1 FROM room_assignments a JOIN slots s ON s.id = a.slot_id
            WHERE a.room_id = ? AND s.starts_at < ? AND s.ends_at > ? LIMIT 1
            """,
            (room_id, ends_at, starts_at),
        ).fetchone():
            raise ConflictError("Кабинет уже занят в пересекающееся время.")
        try:
            day = slot.starts_at.astimezone(LOCAL_TIMEZONE).date()
        except OverflowError as error:
            raise ConflictError(OUTSIDE_WORKING_HOURS) from error
        start, end = day_bounds(day)
        if connection.execute(
            other_room + " AND s.starts_at >= ? AND s.starts_at < ? LIMIT 1",
            (slot.doctor_id, room_id, start, end),
        ).fetchone():
            raise ConflictError("На эту дату врач уже назначен в другой кабинет.")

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
                "departments",
                "rooms",
                "room_specialties",
                "room_assignments",
                "appointments",
                "lab_results",
            ):
                if connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                    return False
            populate_demo(connection, today=local_today())
        return True
