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
    SLOT_DURATION,
    Appointment,
    AppointmentCreate,
    AppointmentStatus,
    AssignedDoctor,
    Clinic,
    Department,
    DepartmentCreate,
    DepartmentDetail,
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
    WorkingDay,
    WorkingHours,
    label_key,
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

ROOM_ASSIGNMENT_SELECT = """
    SELECT a.slot_id, a.room_id, s.starts_at, s.ends_at,
           d.id AS doctor_id, d.full_name, d.specialty
    FROM room_assignments a
    JOIN slots s ON s.id = a.slot_id
    JOIN doctors d ON d.id = s.doctor_id
"""

ASSIGNED_SLOTS = """
    SELECT 1 FROM room_assignments a JOIN slots s ON s.id = a.slot_id
"""

ROOM_NOT_FOUND = "Кабинет не найден в указанном отделении."
DEPARTMENT_NOT_FOUND = "Отделение не найдено в указанной поликлинике."
SLOT_NOT_FOUND = "Время приёма не найдено."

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

WEEKDAYS = "(VALUES (1), (2), (3), (4), (5), (6), (7))"
DEPARTMENT_SCHEMA = (
    """
    CREATE TABLE departments (
        id INTEGER PRIMARY KEY,
        clinic_id INTEGER NOT NULL REFERENCES clinics(id),
        name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 120),
        name_key TEXT NOT NULL,
        UNIQUE (clinic_id, name_key)
    )
    """,
    """
    CREATE TABLE rooms (
        id INTEGER PRIMARY KEY,
        department_id INTEGER NOT NULL REFERENCES departments(id),
        number TEXT NOT NULL CHECK (length(number) BETWEEN 1 AND 32),
        number_key TEXT NOT NULL,
        UNIQUE (department_id, number_key)
    )
    """,
    """
    CREATE TABLE room_specialties (
        room_id INTEGER NOT NULL REFERENCES rooms(id),
        specialty TEXT NOT NULL CHECK (length(specialty) BETWEEN 1 AND 120),
        specialty_key TEXT NOT NULL,
        PRIMARY KEY (room_id, specialty_key)
    )
    """,
    """
    CREATE TABLE room_assignments (
        slot_id INTEGER PRIMARY KEY REFERENCES slots(id),
        room_id INTEGER NOT NULL REFERENCES rooms(id)
    )
    """,
    "CREATE INDEX room_assignments_by_room ON room_assignments (room_id)",
    """
    CREATE TABLE clinic_working_hours (
        clinic_id INTEGER NOT NULL REFERENCES clinics(id),
        weekday INTEGER NOT NULL CHECK (weekday BETWEEN 1 AND 7),
        opens_minute INTEGER NOT NULL
            CHECK (opens_minute BETWEEN 0 AND 1410 AND opens_minute % 30 = 0),
        closes_minute INTEGER NOT NULL
            CHECK (closes_minute BETWEEN 0 AND 1410 AND closes_minute % 30 = 0),
        CHECK (opens_minute < closes_minute),
        PRIMARY KEY (clinic_id, weekday)
    )
    """,
    f"""
    CREATE TRIGGER clinic_initial_working_hours AFTER INSERT ON clinics
    BEGIN
        INSERT INTO clinic_working_hours
        SELECT NEW.id, column1, 480, 1200 FROM {WEEKDAYS};
    END
    """,
)


def timestamp(value: datetime) -> str:
    """Единый формат UTC нужен в том числе для сравнения дат в SQLite."""
    return value.astimezone(UTC).isoformat(timespec="seconds")


def moscow_day_bounds(day: date) -> tuple[str, str]:
    start = datetime.combine(day, time.min, LOCAL_TIMEZONE)
    end = start + timedelta(days=1) if day < date.max else datetime.max.replace(tzinfo=UTC)
    # Московская полночь 01.01.0001 выходит за нижнюю границу datetime в UTC.
    start_utc = start.astimezone(UTC) if day > date.min else datetime.min.replace(tzinfo=UTC)
    return timestamp(start_utc), timestamp(end)


def minutes_from_clock(value: str) -> int:
    boundary = time.fromisoformat(value)
    return boundary.hour * 60 + boundary.minute


def clock_from_minutes(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def slot_fits_hours(starts_at: datetime, ends_at: datetime, hours: WorkingDay | None) -> bool:
    if hours is None:
        return False
    start = starts_at.astimezone(LOCAL_TIMEZONE).strftime("%H:%M")
    end = ends_at.astimezone(LOCAL_TIMEZONE).strftime("%H:%M")
    return hours.opens_at <= start and end <= hours.closes_at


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
                for statement in DEPARTMENT_SCHEMA:
                    connection.execute(statement)
                connection.execute(
                    f"""
                    INSERT INTO clinic_working_hours
                    SELECT clinics.id, column1, 480, 1200 FROM clinics CROSS JOIN {WEEKDAYS}
                    """
                )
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
        with self._connect() as connection:
            rows = connection.execute(
                SLOT_SELECT
                + " WHERE d.clinic_id = ? AND s.starts_at >= ? AND s.starts_at < ?"
                + " ORDER BY s.starts_at, d.full_name, s.id",
                (clinic_id, *moscow_day_bounds(day)),
            ).fetchall()
        return [Slot.model_validate(dict(row)) for row in rows]

    def get_slot(self, slot_id: int) -> Slot:
        with self._connect() as connection:
            row = connection.execute(SLOT_SELECT + " WHERE s.id = ?", (slot_id,)).fetchone()
        if row is None:
            raise NotFoundError(SLOT_NOT_FOUND)
        return Slot.model_validate(dict(row))

    @staticmethod
    def _require_clinic(connection: sqlite3.Connection, clinic_id: int) -> None:
        if (
            connection.execute("SELECT 1 FROM clinics WHERE id = ?", (clinic_id,)).fetchone()
            is None
        ):
            raise NotFoundError("Поликлиника не найдена.")

    @staticmethod
    def _working_hours(connection: sqlite3.Connection, clinic_id: int) -> dict[int, WorkingDay]:
        rows = connection.execute(
            """
            SELECT weekday, opens_minute, closes_minute FROM clinic_working_hours
            WHERE clinic_id = ? ORDER BY weekday
            """,
            (clinic_id,),
        )
        return {
            row["weekday"]: WorkingDay(
                weekday=row["weekday"],
                opens_at=clock_from_minutes(row["opens_minute"]),
                closes_at=clock_from_minutes(row["closes_minute"]),
            )
            for row in rows
        }

    def get_working_hours(self, clinic_id: int) -> WorkingHours:
        with self._connect() as connection:
            connection.execute("BEGIN")
            self._require_clinic(connection, clinic_id)
            return WorkingHours(days=list(self._working_hours(connection, clinic_id).values()))

    def replace_working_hours(self, clinic_id: int, data: WorkingHours) -> WorkingHours:
        days = sorted(data.days, key=lambda day: day.weekday)
        hours_by_day = {day.weekday: day for day in days}
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_clinic(connection, clinic_id)
            rows = connection.execute(
                """
                SELECT s.starts_at, s.ends_at FROM room_assignments a
                JOIN slots s ON s.id = a.slot_id
                JOIN rooms r ON r.id = a.room_id
                JOIN departments d ON d.id = r.department_id
                WHERE d.clinic_id = ? AND s.ends_at > ?
                """,
                (clinic_id, timestamp(datetime.now(UTC))),
            )
            for row in rows:
                start = datetime.fromisoformat(row["starts_at"])
                end = datetime.fromisoformat(row["ends_at"])
                weekday = start.astimezone(LOCAL_TIMEZONE).isoweekday()
                if not slot_fits_hours(start, end, hours_by_day.get(weekday)):
                    raise ConflictError("Новые часы не покрывают действующие назначения.")
            connection.execute("DELETE FROM clinic_working_hours WHERE clinic_id = ?", (clinic_id,))
            connection.executemany(
                "INSERT INTO clinic_working_hours VALUES (?, ?, ?, ?)",
                [
                    (
                        clinic_id,
                        day.weekday,
                        minutes_from_clock(day.opens_at),
                        minutes_from_clock(day.closes_at),
                    )
                    for day in days
                ],
            )
        return WorkingHours(days=days)

    @staticmethod
    def _department(
        connection: sqlite3.Connection, clinic_id: int, department_id: int
    ) -> Department:
        row = connection.execute(
            "SELECT id, clinic_id, name FROM departments WHERE id = ? AND clinic_id = ?",
            (department_id, clinic_id),
        ).fetchone()
        if row is None:
            raise NotFoundError(DEPARTMENT_NOT_FOUND)
        return Department.model_validate(dict(row))

    def list_departments(self, clinic_id: int) -> list[Department]:
        with self._connect() as connection:
            connection.execute("BEGIN")
            self._require_clinic(connection, clinic_id)
            rows = connection.execute(
                "SELECT id, clinic_id, name FROM departments WHERE clinic_id = ? ORDER BY id",
                (clinic_id,),
            ).fetchall()
        return [Department.model_validate(dict(row)) for row in rows]

    def create_department(self, clinic_id: int, data: DepartmentCreate) -> Department:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_clinic(connection, clinic_id)
            cursor = connection.execute(
                """
                INSERT INTO departments (clinic_id, name, name_key) VALUES (?, ?, ?)
                ON CONFLICT (clinic_id, name_key) DO NOTHING
                """,
                (clinic_id, data.name, label_key(data.name)),
            )
            if cursor.rowcount == 0:
                raise ConflictError("Отделение с таким названием уже существует.")
            assert cursor.lastrowid is not None
            return Department(id=cursor.lastrowid, clinic_id=clinic_id, name=data.name)

    @staticmethod
    def _room_row(
        connection: sqlite3.Connection, clinic_id: int, department_id: int, room_id: int
    ) -> sqlite3.Row:
        row = connection.execute(
            """
            SELECT r.id, r.department_id, r.number FROM rooms r
            JOIN departments d ON d.id = r.department_id
            WHERE r.id = ? AND r.department_id = ? AND d.clinic_id = ?
            """,
            (room_id, department_id, clinic_id),
        ).fetchone()
        if row is None:
            raise NotFoundError(ROOM_NOT_FOUND)
        return row

    @staticmethod
    def _assignment(row: sqlite3.Row) -> RoomAssignment:
        return RoomAssignment.model_validate(
            {
                "slot_id": row["slot_id"],
                "room_id": row["room_id"],
                "starts_at": row["starts_at"],
                "ends_at": row["ends_at"],
                "doctor": AssignedDoctor(
                    id=row["doctor_id"], full_name=row["full_name"], specialty=row["specialty"]
                ),
            }
        )

    def get_department(self, clinic_id: int, department_id: int, day: date) -> DepartmentDetail:
        with self._connect() as connection:
            connection.execute("BEGIN")
            department = self._department(connection, clinic_id, department_id)
            rooms = {
                row["id"]: RoomWithAssignments(**dict(row), specialties=[], assignments=[])
                for row in connection.execute(
                    "SELECT id, department_id, number FROM rooms WHERE department_id = ? ORDER BY id",
                    (department_id,),
                )
            }
            for row in connection.execute(
                """
                SELECT rs.room_id, rs.specialty FROM room_specialties rs
                JOIN rooms r ON r.id = rs.room_id
                WHERE r.department_id = ? ORDER BY rs.specialty_key
                """,
                (department_id,),
            ):
                rooms[row["room_id"]].specialties.append(row["specialty"])
            for row in connection.execute(
                ROOM_ASSIGNMENT_SELECT
                + """
                JOIN rooms r ON r.id = a.room_id
                WHERE r.department_id = ? AND s.starts_at >= ? AND s.starts_at < ?
                ORDER BY s.starts_at, s.id
                """,
                (department_id, *moscow_day_bounds(day)),
            ):
                rooms[row["room_id"]].assignments.append(self._assignment(row))
            return DepartmentDetail(**department.model_dump(), date=day, rooms=list(rooms.values()))

    def create_room(self, clinic_id: int, department_id: int, data: RoomCreate) -> Room:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._department(connection, clinic_id, department_id)
            cursor = connection.execute(
                """
                INSERT INTO rooms (department_id, number, number_key) VALUES (?, ?, ?)
                ON CONFLICT (department_id, number_key) DO NOTHING
                """,
                (department_id, data.number, label_key(data.number)),
            )
            if cursor.rowcount == 0:
                raise ConflictError("Кабинет с таким номером уже существует в отделении.")
            room_id = cursor.lastrowid
            assert room_id is not None
            specialties = sorted(data.specialties, key=label_key)
            connection.executemany(
                "INSERT INTO room_specialties (room_id, specialty, specialty_key) VALUES (?, ?, ?)",
                [(room_id, specialty, label_key(specialty)) for specialty in specialties],
            )
            return Room(
                id=room_id, department_id=department_id, number=data.number, specialties=specialties
            )

    def get_room(self, clinic_id: int, department_id: int, room_id: int) -> Room:
        with self._connect() as connection:
            connection.execute("BEGIN")
            room = self._room_row(connection, clinic_id, department_id, room_id)
            specialties = connection.execute(
                "SELECT specialty FROM room_specialties WHERE room_id = ? ORDER BY specialty_key",
                (room_id,),
            )
            return Room(**dict(room), specialties=[row["specialty"] for row in specialties])

    def get_room_assignment(
        self, clinic_id: int, department_id: int, room_id: int, slot_id: int
    ) -> RoomAssignment:
        with self._connect() as connection:
            row = connection.execute(
                ROOM_ASSIGNMENT_SELECT
                + """
                JOIN rooms r ON r.id = a.room_id JOIN departments dep ON dep.id = r.department_id
                WHERE a.room_id = ? AND a.slot_id = ? AND dep.id = ? AND dep.clinic_id = ?
                """,
                (room_id, slot_id, department_id, clinic_id),
            ).fetchone()
            if row is None:
                raise NotFoundError("Назначение слота в указанном кабинете не найдено.")
            return self._assignment(row)

    def assign_room_slot(
        self, clinic_id: int, department_id: int, room_id: int, slot_id: int
    ) -> RoomAssignment:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._room_row(connection, clinic_id, department_id, room_id)
            row = connection.execute(
                SLOT_SELECT + " WHERE s.id = ? AND d.clinic_id = ?", (slot_id, clinic_id)
            ).fetchone()
            if row is None:
                raise NotFoundError(SLOT_NOT_FOUND)
            slot = Slot.model_validate(dict(row))
            specialty = connection.execute(
                "SELECT 1 FROM room_specialties WHERE room_id = ? AND specialty_key = ?",
                (room_id, label_key(slot.specialty)),
            ).fetchone()
            if specialty is None:
                raise ConflictError("Специальность врача не входит в специализации кабинета.")
            if slot.starts_at <= datetime.now(UTC):
                raise ConflictError("Назначение возможно только до начала приёма.")

            local_start = slot.starts_at.astimezone(LOCAL_TIMEZONE)
            local_end = slot.ends_at.astimezone(LOCAL_TIMEZONE)
            day = local_start.date()
            if (
                slot.ends_at - slot.starts_at != SLOT_DURATION
                or local_start.minute % 30
                or local_start.second
                or local_start.microsecond
                or local_end.date() != day
            ):
                raise ConflictError(
                    "Назначить можно только получасовой слот в пределах одной даты по МСК."
                )
            self._check_room_assignment_conflicts(connection, room_id, slot, day)
            hours = self._working_hours(connection, clinic_id).get(day.isoweekday())
            if not slot_fits_hours(slot.starts_at, slot.ends_at, hours):
                raise ConflictError(
                    "Приём должен полностью укладываться в рабочие часы поликлиники."
                )
            connection.execute(
                "INSERT INTO room_assignments (slot_id, room_id) VALUES (?, ?)", (slot_id, room_id)
            )
            return RoomAssignment(
                slot_id=slot.id,
                room_id=room_id,
                doctor=AssignedDoctor(
                    id=slot.doctor_id, full_name=slot.doctor_name, specialty=slot.specialty
                ),
                starts_at=slot.starts_at.astimezone(UTC),
                ends_at=slot.ends_at.astimezone(UTC),
            )

    @staticmethod
    def _check_room_assignment_conflicts(
        connection: sqlite3.Connection, room_id: int, slot: Slot, day: date
    ) -> None:
        if connection.execute(
            "SELECT 1 FROM room_assignments WHERE slot_id = ? AND room_id = ?",
            (slot.id, room_id),
        ).fetchone():
            raise ConflictError("Слот уже назначен в этот кабинет.")
        start, end = timestamp(slot.starts_at), timestamp(slot.ends_at)
        overlap = " AND s.starts_at < ? AND s.ends_at > ? LIMIT 1"
        if connection.execute(
            ASSIGNED_SLOTS + " WHERE s.doctor_id = ? AND a.room_id <> ?" + overlap,
            (slot.doctor_id, room_id, end, start),
        ).fetchone():
            raise ConflictError("Врач уже принимает в другом кабинете в это время.")
        if connection.execute(
            ASSIGNED_SLOTS + " WHERE s.doctor_id <> ? AND a.room_id = ?" + overlap,
            (slot.doctor_id, room_id, end, start),
        ).fetchone():
            raise ConflictError("Кабинет уже занят другим врачом в это время.")
        if connection.execute(
            ASSIGNED_SLOTS
            + """
            WHERE s.doctor_id = ? AND a.room_id <> ? AND s.starts_at >= ? AND s.starts_at < ?
            LIMIT 1
            """,
            (slot.doctor_id, room_id, *moscow_day_bounds(day)),
        ).fetchone():
            raise ConflictError("Врач уже назначен в другой кабинет на эту дату.")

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
                "appointments",
                "lab_results",
            ):
                if connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                    return False
            populate_demo(connection, today=local_today())
        return True
