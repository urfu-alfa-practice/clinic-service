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
    AssignDoctor,
    Assignment,
    Clinic,
    Department,
    DepartmentCreate,
    DepartmentDetail,
    Doctor,
    LabResult,
    Patient,
    PatientCreate,
    Room,
    RoomCreate,
    RoomDetail,
    ScheduleIntervalCreate,
    Slot,
    VisitComplete,
    WorkingDay,
    WorkingHours,
    WorkingHoursUpdate,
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

DEFAULT_WORKING_HOURS = (
    (1, "08:00", "20:00"),
    (2, "08:00", "20:00"),
    (3, "08:00", "20:00"),
    (4, "08:00", "20:00"),
    (5, "08:00", "20:00"),
    (6, "09:00", "15:00"),
)

DEPARTMENTS_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS clinic_working_hours (
        clinic_id INTEGER NOT NULL REFERENCES clinics(id),
        weekday INTEGER NOT NULL CHECK (weekday BETWEEN 1 AND 7),
        opens_at TEXT NOT NULL,
        closes_at TEXT NOT NULL,
        PRIMARY KEY (clinic_id, weekday),
        CHECK (
            opens_at GLOB '[0-2][0-9]:[03]0'
            AND closes_at GLOB '[0-2][0-9]:[03]0'
            AND opens_at <= '23:30'
            AND closes_at <= '23:30'
            AND opens_at < closes_at
        )
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS departments (
        id INTEGER PRIMARY KEY,
        clinic_id INTEGER NOT NULL REFERENCES clinics(id),
        name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 120),
        name_key TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (clinic_id, name_key),
        UNIQUE (id, clinic_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS departments_by_clinic ON departments (clinic_id)",
    """
    CREATE TABLE IF NOT EXISTS rooms (
        id INTEGER PRIMARY KEY,
        department_id INTEGER NOT NULL,
        clinic_id INTEGER NOT NULL,
        number TEXT NOT NULL CHECK (length(trim(number)) BETWEEN 1 AND 20),
        number_key TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (id, clinic_id),
        UNIQUE (clinic_id, number_key),
        FOREIGN KEY (department_id, clinic_id) REFERENCES departments(id, clinic_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS rooms_by_department ON rooms (department_id)",
    """
    CREATE TABLE IF NOT EXISTS room_specialties (
        room_id INTEGER NOT NULL REFERENCES rooms(id),
        specialty TEXT NOT NULL CHECK (length(trim(specialty)) BETWEEN 1 AND 120),
        specialty_key TEXT NOT NULL,
        PRIMARY KEY (room_id, specialty_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS room_assignments (
        id INTEGER PRIMARY KEY,
        room_id INTEGER NOT NULL REFERENCES rooms(id),
        doctor_id INTEGER NOT NULL REFERENCES doctors(id),
        slot_id INTEGER NOT NULL UNIQUE REFERENCES slots(id),
        local_date TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS assignments_by_room ON room_assignments (room_id)",
    "CREATE INDEX IF NOT EXISTS assignments_by_doctor_date"
    " ON room_assignments (doctor_id, local_date)",
)

ASSIGNMENT_SELECT = """
    SELECT ra.id, ra.room_id, ra.slot_id, ra.doctor_id,
           d.full_name AS doctor_name, d.specialty AS doctor_specialty,
           s.starts_at, s.ends_at, ra.local_date, ra.created_at
    FROM room_assignments ra
    JOIN doctors d ON d.id = ra.doctor_id
    JOIN slots s ON s.id = ra.slot_id
"""


def timestamp(value: datetime) -> str:
    """Единый формат UTC нужен в том числе для сравнения дат в SQLite."""
    return value.astimezone(UTC).isoformat(timespec="seconds")


def insert_default_working_hours(connection: sqlite3.Connection) -> None:
    """Добавляет недельный график по умолчанию поликлиникам, у которых нет часов."""
    clinic_ids = [
        row[0]
        for row in connection.execute(
            "SELECT c.id FROM clinics c WHERE NOT EXISTS ("
            "SELECT 1 FROM clinic_working_hours h WHERE h.clinic_id = c.id"
            ") ORDER BY c.id"
        )
    ]
    connection.executemany(
        "INSERT OR IGNORE INTO clinic_working_hours"
        " (clinic_id, weekday, opens_at, closes_at) VALUES (?, ?, ?, ?)",
        [
            (clinic_id, weekday, opens_at, closes_at)
            for clinic_id in clinic_ids
            for weekday, opens_at, closes_at in DEFAULT_WORKING_HOURS
        ],
    )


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
                version = 2
            if version < 3:
                for statement in DEPARTMENTS_SCHEMA:
                    connection.execute(statement)
                insert_default_working_hours(connection)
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

    def get_clinic_working_hours(self, clinic_id: int) -> WorkingHours:
        with self._connect() as connection:
            if (
                connection.execute("SELECT 1 FROM clinics WHERE id = ?", (clinic_id,)).fetchone()
                is None
            ):
                raise NotFoundError("Поликлиника не найдена.")
            rows = connection.execute(
                "SELECT weekday, opens_at, closes_at FROM clinic_working_hours"
                " WHERE clinic_id = ? ORDER BY weekday",
                (clinic_id,),
            ).fetchall()
        return WorkingHours(
            clinic_id=clinic_id,
            days=[WorkingDay.model_validate(dict(row)) for row in rows],
        )

    def set_clinic_working_hours(self, clinic_id: int, data: WorkingHoursUpdate) -> WorkingHours:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if (
                connection.execute("SELECT 1 FROM clinics WHERE id = ?", (clinic_id,)).fetchone()
                is None
            ):
                raise NotFoundError("Поликлиника не найдена.")
            connection.execute("DELETE FROM clinic_working_hours WHERE clinic_id = ?", (clinic_id,))
            connection.executemany(
                "INSERT INTO clinic_working_hours"
                " (clinic_id, weekday, opens_at, closes_at) VALUES (?, ?, ?, ?)",
                [(clinic_id, day.weekday, day.opens_at, day.closes_at) for day in data.days],
            )
            rows = connection.execute(
                "SELECT weekday, opens_at, closes_at FROM clinic_working_hours"
                " WHERE clinic_id = ? ORDER BY weekday",
                (clinic_id,),
            ).fetchall()
        return WorkingHours(
            clinic_id=clinic_id,
            days=[WorkingDay.model_validate(dict(row)) for row in rows],
        )

    def create_department(self, clinic_id: int, data: DepartmentCreate) -> Department:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if (
                connection.execute("SELECT 1 FROM clinics WHERE id = ?", (clinic_id,)).fetchone()
                is None
            ):
                raise NotFoundError("Поликлиника не найдена.")
            name_key = data.name.casefold()
            if connection.execute(
                "SELECT 1 FROM departments WHERE clinic_id = ? AND name_key = ?",
                (clinic_id, name_key),
            ).fetchone():
                raise ConflictError("Отделение с таким названием уже есть в поликлинике.")
            cursor = connection.execute(
                "INSERT INTO departments (clinic_id, name, name_key, created_at)"
                " VALUES (?, ?, ?, ?)",
                (clinic_id, data.name, name_key, timestamp(datetime.now(UTC))),
            )
            department_id = cursor.lastrowid
            assert department_id is not None
            row = connection.execute(
                "SELECT id, clinic_id, name, created_at FROM departments WHERE id = ?",
                (department_id,),
            ).fetchone()
        return Department.model_validate(dict(row))

    def list_departments(self, clinic_id: int) -> list[Department]:
        with self._connect() as connection:
            if (
                connection.execute("SELECT 1 FROM clinics WHERE id = ?", (clinic_id,)).fetchone()
                is None
            ):
                raise NotFoundError("Поликлиника не найдена.")
            rows = connection.execute(
                "SELECT id, clinic_id, name, created_at FROM departments"
                " WHERE clinic_id = ? ORDER BY id",
                (clinic_id,),
            ).fetchall()
        return [Department.model_validate(dict(row)) for row in rows]

    @staticmethod
    def _room_specialties(connection: sqlite3.Connection, room_id: int) -> list[str]:
        rows = connection.execute(
            "SELECT specialty FROM room_specialties WHERE room_id = ? ORDER BY rowid",
            (room_id,),
        ).fetchall()
        return [str(row[0]) for row in rows]

    @classmethod
    def _room_detail(cls, connection: sqlite3.Connection, row: sqlite3.Row) -> RoomDetail:
        assignments = connection.execute(
            ASSIGNMENT_SELECT + " WHERE ra.room_id = ? ORDER BY s.starts_at, ra.id",
            (row["id"],),
        ).fetchall()
        return RoomDetail(
            id=row["id"],
            department_id=row["department_id"],
            number=row["number"],
            specialties=cls._room_specialties(connection, row["id"]),
            created_at=row["created_at"],
            assignments=[Assignment.model_validate(dict(item)) for item in assignments],
        )

    def create_room(self, department_id: int, data: RoomCreate) -> Room:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            department = connection.execute(
                "SELECT id, clinic_id FROM departments WHERE id = ?", (department_id,)
            ).fetchone()
            if department is None:
                raise NotFoundError("Отделение не найдено.")
            clinic_id = int(department["clinic_id"])
            number_key = data.number.casefold()
            if connection.execute(
                "SELECT 1 FROM rooms WHERE clinic_id = ? AND number_key = ?",
                (clinic_id, number_key),
            ).fetchone():
                raise ConflictError("Кабинет с таким номером уже есть в поликлинике.")
            cursor = connection.execute(
                "INSERT INTO rooms"
                " (department_id, clinic_id, number, number_key, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    department_id,
                    clinic_id,
                    data.number,
                    number_key,
                    timestamp(datetime.now(UTC)),
                ),
            )
            room_id = cursor.lastrowid
            assert room_id is not None
            connection.executemany(
                "INSERT INTO room_specialties (room_id, specialty, specialty_key) VALUES (?, ?, ?)",
                [(room_id, specialty, specialty.casefold()) for specialty in data.specialties],
            )
            row = connection.execute(
                "SELECT id, department_id, number, created_at FROM rooms WHERE id = ?",
                (room_id,),
            ).fetchone()
            return Room(
                id=row["id"],
                department_id=row["department_id"],
                number=row["number"],
                specialties=self._room_specialties(connection, room_id),
                created_at=row["created_at"],
            )

    def get_department(self, department_id: int) -> DepartmentDetail:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id, clinic_id, name, created_at FROM departments WHERE id = ?",
                (department_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError("Отделение не найдено.")
            room_rows = connection.execute(
                "SELECT id, department_id, number, created_at FROM rooms"
                " WHERE department_id = ? ORDER BY id",
                (department_id,),
            ).fetchall()
            rooms = [self._room_detail(connection, room_row) for room_row in room_rows]
            return DepartmentDetail(
                id=row["id"],
                clinic_id=row["clinic_id"],
                name=row["name"],
                created_at=row["created_at"],
                rooms=rooms,
            )

    def get_room(self, room_id: int) -> RoomDetail:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id, department_id, number, created_at FROM rooms WHERE id = ?",
                (room_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError("Кабинет не найден.")
            return self._room_detail(connection, row)

    def assign_doctor_to_room(self, room_id: int, data: AssignDoctor) -> Assignment:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            room = connection.execute(
                "SELECT id, clinic_id FROM rooms WHERE id = ?", (room_id,)
            ).fetchone()
            if room is None:
                raise NotFoundError("Кабинет не найден.")
            doctor = connection.execute(
                "SELECT id, clinic_id, full_name, specialty FROM doctors WHERE id = ?",
                (data.doctor_id,),
            ).fetchone()
            if doctor is None:
                raise NotFoundError("Врач не найден.")
            slot = connection.execute(
                "SELECT id, doctor_id, starts_at, ends_at FROM slots WHERE id = ?",
                (data.slot_id,),
            ).fetchone()
            if slot is None:
                raise NotFoundError("Время приёма не найдено.")
            if doctor["clinic_id"] != room["clinic_id"]:
                raise ConflictError("Врач и кабинет относятся к разным поликлиникам.")
            if slot["doctor_id"] != data.doctor_id:
                raise ConflictError("Выбранный слот принадлежит другому врачу.")
            specialty_keys = {
                str(row[0])
                for row in connection.execute(
                    "SELECT specialty_key FROM room_specialties WHERE room_id = ?",
                    (room_id,),
                )
            }
            if doctor["specialty"].strip().casefold() not in specialty_keys:
                raise ConflictError("Специализация врача не входит в специализации кабинета.")
            duplicate = connection.execute(
                "SELECT room_id FROM room_assignments WHERE slot_id = ?", (data.slot_id,)
            ).fetchone()
            if duplicate is not None and duplicate["room_id"] == room_id:
                raise ConflictError("Слот врача уже назначен в этот кабинет.")
            # П1: тот же врач не может принимать в другом кабинете в пересекающееся время.
            if connection.execute(
                """
                SELECT 1 FROM room_assignments ra
                JOIN slots s ON s.id = ra.slot_id
                WHERE ra.doctor_id = ? AND ra.room_id != ?
                  AND s.starts_at < ? AND s.ends_at > ?
                LIMIT 1
                """,
                (data.doctor_id, room_id, slot["ends_at"], slot["starts_at"]),
            ).fetchone():
                raise ConflictError(
                    "Врач не может принимать в разных кабинетах в пересекающееся время."
                )
            # П2: в целевом кабинете не должно быть другого врача в пересекающееся время.
            if connection.execute(
                """
                SELECT 1 FROM room_assignments ra
                JOIN slots s ON s.id = ra.slot_id
                WHERE ra.room_id = ? AND ra.doctor_id != ?
                  AND s.starts_at < ? AND s.ends_at > ?
                LIMIT 1
                """,
                (room_id, data.doctor_id, slot["ends_at"], slot["starts_at"]),
            ).fetchone():
                raise ConflictError("В кабинете уже принимает другой врач в пересекающееся время.")
            slot_starts_at = datetime.fromisoformat(str(slot["starts_at"]))
            slot_ends_at = datetime.fromisoformat(str(slot["ends_at"]))
            local_date = slot_starts_at.astimezone(LOCAL_TIMEZONE).date()
            local_date_text = local_date.isoformat()
            # П3: в течение одного дня по МСК врач принимает только в одном кабинете.
            if connection.execute(
                "SELECT 1 FROM room_assignments"
                " WHERE doctor_id = ? AND local_date = ? AND room_id != ? LIMIT 1",
                (data.doctor_id, local_date_text, room_id),
            ).fetchone():
                raise ConflictError(
                    "В течение одного дня врач может принимать только в одном кабинете."
                )
            # П4: слот целиком укладывается в рабочие часы поликлиники на дату по МСК.
            hours = connection.execute(
                "SELECT opens_at, closes_at FROM clinic_working_hours"
                " WHERE clinic_id = ? AND weekday = ?",
                (room["clinic_id"], local_date.isoweekday()),
            ).fetchone()
            if hours is None:
                raise ConflictError(
                    "Приём должен полностью укладываться в рабочие часы поликлиники."
                )
            opens_at = datetime.combine(
                local_date, time.fromisoformat(hours["opens_at"]), LOCAL_TIMEZONE
            )
            closes_at = datetime.combine(
                local_date, time.fromisoformat(hours["closes_at"]), LOCAL_TIMEZONE
            )
            if not (opens_at <= slot_starts_at and slot_ends_at <= closes_at):
                raise ConflictError(
                    "Приём должен полностью укладываться в рабочие часы поликлиники."
                )
            cursor = connection.execute(
                "INSERT INTO room_assignments"
                " (room_id, doctor_id, slot_id, local_date, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    room_id,
                    data.doctor_id,
                    data.slot_id,
                    local_date_text,
                    timestamp(datetime.now(UTC)),
                ),
            )
            assignment_id = cursor.lastrowid
            assert assignment_id is not None
            row = connection.execute(
                ASSIGNMENT_SELECT + " WHERE ra.id = ?", (assignment_id,)
            ).fetchone()
            return Assignment.model_validate(dict(row))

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
            insert_default_working_hours(connection)
        return True
