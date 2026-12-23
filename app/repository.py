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
    Clinic,
    ClinicStructure,
    Department,
    DepartmentCreate,
    Doctor,
    LabResult,
    OpeningDay,
    OpeningHours,
    OpeningHoursUpdate,
    Patient,
    PatientCreate,
    Room,
    RoomAssignment,
    RoomAssignmentCreate,
    RoomAssignmentRemoved,
    RoomCreate,
    ScheduleIntervalCreate,
    Slot,
    VisitComplete,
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

DEPARTMENTS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS departments (
        id INTEGER PRIMARY KEY,
        clinic_id INTEGER NOT NULL REFERENCES clinics(id),
        name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 120),
        UNIQUE (clinic_id, name)
    );
    CREATE TABLE IF NOT EXISTS rooms (
        id INTEGER PRIMARY KEY,
        department_id INTEGER NOT NULL REFERENCES departments(id),
        name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 80),
        UNIQUE (department_id, name)
    );
    CREATE TABLE IF NOT EXISTS room_specialties (
        room_id INTEGER NOT NULL REFERENCES rooms(id),
        specialty TEXT NOT NULL CHECK (length(trim(specialty)) BETWEEN 1 AND 120),
        PRIMARY KEY (room_id, specialty)
    );
    CREATE TABLE IF NOT EXISTS clinic_opening_hours (
        clinic_id INTEGER NOT NULL REFERENCES clinics(id),
        weekday INTEGER NOT NULL CHECK (weekday BETWEEN 0 AND 6),
        opens_at TEXT NOT NULL,
        closes_at TEXT NOT NULL CHECK (closes_at > opens_at),
        PRIMARY KEY (clinic_id, weekday, opens_at)
    );
    CREATE TABLE IF NOT EXISTS room_assignments (
        slot_id INTEGER PRIMARY KEY REFERENCES slots(id),
        room_id INTEGER NOT NULL REFERENCES rooms(id)
    );
    CREATE INDEX IF NOT EXISTS departments_by_clinic ON departments (clinic_id);
    CREATE INDEX IF NOT EXISTS rooms_by_department ON rooms (department_id);
    CREATE INDEX IF NOT EXISTS room_assignments_by_room ON room_assignments (room_id);
"""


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
                for statement in DEPARTMENTS_SCHEMA.split(";"):
                    if statement.strip():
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

    @staticmethod
    def _opening_days(connection: sqlite3.Connection, clinic_id: int) -> list[OpeningDay]:
        rows = connection.execute(
            """
            SELECT weekday, opens_at, closes_at
            FROM clinic_opening_hours
            WHERE clinic_id = ?
            ORDER BY weekday, opens_at
            """,
            (clinic_id,),
        ).fetchall()
        intervals_by_day: dict[int, list[dict[str, str]]] = {weekday: [] for weekday in range(7)}
        for row in rows:
            intervals_by_day[row["weekday"]].append(
                {"opens_at": row["opens_at"], "closes_at": row["closes_at"]}
            )
        return [
            OpeningDay(weekday=weekday, intervals=intervals)
            for weekday, intervals in intervals_by_day.items()
        ]

    def get_clinic_structure(self, clinic_id: int) -> ClinicStructure:
        with self._connect() as connection:
            clinic = connection.execute(
                "SELECT id FROM clinics WHERE id = ?", (clinic_id,)
            ).fetchone()
            if clinic is None:
                raise NotFoundError("Поликлиника не найдена.")
            rows = connection.execute(
                """
                SELECT d.id AS department_id, d.name AS department_name,
                       r.id AS room_id, r.name AS room_name, rs.specialty
                FROM departments d
                LEFT JOIN rooms r ON r.department_id = d.id
                LEFT JOIN room_specialties rs ON rs.room_id = r.id
                WHERE d.clinic_id = ?
                ORDER BY d.id, r.id, rs.specialty
                """,
                (clinic_id,),
            ).fetchall()
            departments: dict[int, dict[str, object]] = {}
            for row in rows:
                department = departments.setdefault(
                    row["department_id"],
                    {"id": row["department_id"], "name": row["department_name"], "rooms": {}},
                )
                if row["room_id"] is not None:
                    rooms = department["rooms"]
                    assert isinstance(rooms, dict)
                    room = rooms.setdefault(
                        row["room_id"],
                        {"id": row["room_id"], "name": row["room_name"], "specialties": []},
                    )
                    if row["specialty"] is not None:
                        specialties = room["specialties"]
                        assert isinstance(specialties, list)
                        specialties.append(row["specialty"])
            department_items = []
            for department in departments.values():
                rooms = department["rooms"]
                assert isinstance(rooms, dict)
                department_items.append(
                    {
                        "id": department["id"],
                        "name": department["name"],
                        "rooms": list(rooms.values()),
                    }
                )
            return ClinicStructure(
                clinic_id=clinic_id,
                opening_hours=self._opening_days(connection, clinic_id),
                departments=department_items,
            )

    def create_department(self, clinic_id: int, data: DepartmentCreate) -> Department:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if (
                connection.execute("SELECT 1 FROM clinics WHERE id = ?", (clinic_id,)).fetchone()
                is None
            ):
                raise NotFoundError("Поликлиника не найдена.")
            if connection.execute(
                "SELECT 1 FROM departments WHERE clinic_id = ? AND name = ?",
                (clinic_id, data.name),
            ).fetchone():
                raise ConflictError("Отделение с таким именем уже существует в этой поликлинике.")
            cursor = connection.execute(
                "INSERT INTO departments (clinic_id, name) VALUES (?, ?)",
                (clinic_id, data.name),
            )
            department_id = cursor.lastrowid
            assert department_id is not None
        return Department(id=department_id, clinic_id=clinic_id, name=data.name)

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
            if connection.execute(
                "SELECT 1 FROM rooms WHERE department_id = ? AND name = ?",
                (department_id, data.name),
            ).fetchone():
                raise ConflictError("Кабинет с таким именем уже существует в этом отделении.")
            cursor = connection.execute(
                "INSERT INTO rooms (department_id, name) VALUES (?, ?)",
                (department_id, data.name),
            )
            room_id = cursor.lastrowid
            assert room_id is not None
            connection.executemany(
                "INSERT INTO room_specialties (room_id, specialty) VALUES (?, ?)",
                [(room_id, specialty) for specialty in data.specialties],
            )
        return Room(
            id=room_id,
            department_id=department_id,
            name=data.name,
            specialties=data.specialties,
        )

    def set_clinic_opening_hours(self, clinic_id: int, data: OpeningHoursUpdate) -> OpeningHours:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if (
                connection.execute("SELECT 1 FROM clinics WHERE id = ?", (clinic_id,)).fetchone()
                is None
            ):
                raise NotFoundError("Поликлиника не найдена.")
            connection.execute("DELETE FROM clinic_opening_hours WHERE clinic_id = ?", (clinic_id,))
            connection.executemany(
                """
                INSERT INTO clinic_opening_hours (clinic_id, weekday, opens_at, closes_at)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (clinic_id, day.weekday, interval.opens_at, interval.closes_at)
                    for day in data.days
                    for interval in day.intervals
                ],
            )
            days = self._opening_days(connection, clinic_id)
        return OpeningHours(clinic_id=clinic_id, days=days)

    def list_room_assignments(self, room_id: int) -> list[RoomAssignment]:
        with self._connect() as connection:
            if (
                connection.execute("SELECT 1 FROM rooms WHERE id = ?", (room_id,)).fetchone()
                is None
            ):
                raise NotFoundError("Кабинет не найден.")
            rows = connection.execute(
                """
                SELECT a.slot_id AS id, a.room_id, a.slot_id, s.doctor_id,
                       d.full_name AS doctor_name, s.starts_at, s.ends_at
                FROM room_assignments a
                JOIN slots s ON s.id = a.slot_id
                JOIN doctors d ON d.id = s.doctor_id
                WHERE a.room_id = ?
                ORDER BY s.starts_at, a.slot_id
                """,
                (room_id,),
            ).fetchall()
        return [RoomAssignment.model_validate(dict(row)) for row in rows]

    def assign_room_slot(self, room_id: int, data: RoomAssignmentCreate) -> RoomAssignment:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            room = connection.execute(
                """
                SELECT r.id, d.clinic_id
                FROM rooms r JOIN departments d ON d.id = r.department_id
                WHERE r.id = ?
                """,
                (room_id,),
            ).fetchone()
            if room is None:
                raise NotFoundError("Кабинет не найден.")
            slot = connection.execute(
                """
                SELECT s.id, s.doctor_id, s.starts_at, s.ends_at, d.clinic_id, d.full_name
                FROM slots s JOIN doctors d ON d.id = s.doctor_id
                WHERE s.id = ?
                """,
                (data.slot_id,),
            ).fetchone()
            if slot is None:
                raise NotFoundError("Слот расписания не найден.")
            if slot["clinic_id"] != room["clinic_id"]:
                raise ConflictError("Врач слота и кабинет должны принадлежать одной поликлинике.")

            start = datetime.fromisoformat(slot["starts_at"])
            end = datetime.fromisoformat(slot["ends_at"])
            local_start = start.astimezone(LOCAL_TIMEZONE)
            local_end = end.astimezone(LOCAL_TIMEZONE)
            configured = connection.execute(
                "SELECT 1 FROM clinic_opening_hours WHERE clinic_id = ? LIMIT 1",
                (room["clinic_id"],),
            ).fetchone()
            if configured is None:
                raise ConflictError("Сначала настройте часы работы поликлиники.")
            opening_intervals = connection.execute(
                """
                SELECT opens_at, closes_at
                FROM clinic_opening_hours
                WHERE clinic_id = ? AND weekday = ?
                """,
                (room["clinic_id"], local_start.weekday()),
            ).fetchall()
            starts_at = local_start.strftime("%H:%M")
            ends_at = local_end.strftime("%H:%M")
            if local_end.date() != local_start.date() or not any(
                item["opens_at"] <= starts_at and ends_at <= item["closes_at"]
                for item in opening_intervals
            ):
                raise ConflictError("Слот целиком должен находиться в часах работы поликлиники.")

            room_overlap = connection.execute(
                """
                SELECT 1
                FROM room_assignments a
                JOIN slots s ON s.id = a.slot_id
                WHERE a.room_id = ? AND a.slot_id != ?
                    AND s.doctor_id != ? AND s.starts_at < ? AND s.ends_at > ?
                LIMIT 1
                """,
                (room_id, data.slot_id, slot["doctor_id"], slot["ends_at"], slot["starts_at"]),
            ).fetchone()
            if room_overlap:
                raise ConflictError("Кабинет уже занят в это время.")

            doctor_overlap = connection.execute(
                """
                SELECT 1
                FROM room_assignments a
                JOIN slots s ON s.id = a.slot_id
                WHERE s.doctor_id = ? AND a.room_id != ?
                    AND s.starts_at < ? AND s.ends_at > ?
                LIMIT 1
                """,
                (slot["doctor_id"], room_id, slot["ends_at"], slot["starts_at"]),
            ).fetchone()
            if doctor_overlap:
                raise ConflictError("Врач уже назначен в другой кабинет на пересекающееся время.")

            day_start = datetime.combine(local_start.date(), time.min, LOCAL_TIMEZONE)
            next_day_start = day_start + timedelta(days=1)
            doctor_other_room_same_day = connection.execute(
                """
                SELECT 1
                FROM room_assignments a
                JOIN slots s ON s.id = a.slot_id
                WHERE s.doctor_id = ? AND a.room_id != ?
                    AND s.starts_at >= ? AND s.starts_at < ?
                LIMIT 1
                """,
                (
                    slot["doctor_id"],
                    room_id,
                    timestamp(day_start),
                    timestamp(next_day_start),
                ),
            ).fetchone()
            if doctor_other_room_same_day:
                raise ConflictError("Врач уже назначен в другой кабинет в эту дату.")

            if connection.execute(
                "SELECT 1 FROM room_assignments WHERE slot_id = ?", (data.slot_id,)
            ).fetchone():
                raise ConflictError("Слот уже назначен в этот кабинет.")
            connection.execute(
                "INSERT INTO room_assignments (slot_id, room_id) VALUES (?, ?)",
                (data.slot_id, room_id),
            )
        return RoomAssignment(
            id=data.slot_id,
            room_id=room_id,
            slot_id=data.slot_id,
            doctor_id=slot["doctor_id"],
            doctor_name=slot["full_name"],
            starts_at=start,
            ends_at=end,
        )

    def remove_room_assignment(self, slot_id: int) -> RoomAssignmentRemoved:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if (
                connection.execute(
                    "SELECT 1 FROM room_assignments WHERE slot_id = ?", (slot_id,)
                ).fetchone()
                is None
            ):
                raise NotFoundError("Назначение слота не найдено.")
            connection.execute("DELETE FROM room_assignments WHERE slot_id = ?", (slot_id,))
        return RoomAssignmentRemoved(slot_id=slot_id, removed=True)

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
                "room_specialties",
                "clinic_opening_hours",
                "room_assignments",
            ):
                if connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                    return False
            populate_demo(connection, today=local_today())
        return True
