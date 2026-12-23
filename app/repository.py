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
    Appointment,
    AppointmentCreate,
    AppointmentStatus,
    Assignment,
    Clinic,
    Department,
    DepartmentCreate,
    DepartmentView,
    Doctor,
    Hours,
    LabResult,
    Patient,
    PatientCreate,
    Room,
    RoomCreate,
    RoomView,
    ScheduleIntervalCreate,
    Slot,
    VisitComplete,
    local_today,
    valid_room_slot,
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


# Отдельные execute сохраняют транзакцию миграции, в отличие от executescript.
DEPARTMENT_SCHEMA = (
    """
    CREATE TABLE clinic_hours (
        clinic_id INTEGER PRIMARY KEY REFERENCES clinics(id),
        opens_at TEXT NOT NULL,
        closes_at TEXT NOT NULL,
        CHECK (opens_at GLOB '[0-2][0-9]:[0-5][0-9]'),
        CHECK (closes_at GLOB '[0-2][0-9]:[0-5][0-9]'),
        CHECK (opens_at < closes_at AND closes_at < '24:00')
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
        number TEXT NOT NULL CHECK (length(trim(number)) BETWEEN 1 AND 20),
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
    "CREATE INDEX assignments_by_room ON room_assignments(room_id)",
)

ASSIGNMENT_SELECT = """
    SELECT a.slot_id, a.room_id, s.doctor_id, d.full_name, d.specialty, s.starts_at, s.ends_at
    FROM room_assignments a
    JOIN slots s ON s.id = a.slot_id
    JOIN doctors d ON d.id = s.doctor_id
"""


def timestamp(value: datetime) -> str:
    """Единый формат UTC нужен в том числе для сравнения дат в SQLite."""
    return value.astimezone(UTC).isoformat(timespec="seconds")


def day_bounds(day: date) -> tuple[str, str]:
    """Границы московской даты в том же формате UTC, что и slots.starts_at."""
    start = datetime.combine(day, time.min, LOCAL_TIMEZONE)
    end = start + timedelta(days=1) if day < date.max else datetime.max.replace(tzinfo=UTC)
    # Московская полночь 01.01.0001 выходит за нижнюю границу datetime в UTC.
    if day == date.min:
        start = datetime.min.replace(tzinfo=UTC)
    return timestamp(start), timestamp(end)


def _clinic(connection: sqlite3.Connection, clinic_id: int) -> Clinic:
    row = connection.execute("SELECT * FROM clinics WHERE id = ?", (clinic_id,)).fetchone()
    if row is None:
        raise NotFoundError("Поликлиника не найдена.")
    return Clinic.model_validate(dict(row))


def _hours(connection: sqlite3.Connection, clinic_id: int) -> Hours:
    row = connection.execute(
        """
        SELECT COALESCE(h.opens_at, '08:00') AS opens_at, COALESCE(h.closes_at, '20:00') AS closes_at
        FROM clinics c LEFT JOIN clinic_hours h ON h.clinic_id = c.id WHERE c.id = ?
        """,
        (clinic_id,),
    ).fetchone()
    if row is None:
        raise NotFoundError("Поликлиника не найдена.")
    return Hours.model_validate(dict(row))


def _department(connection: sqlite3.Connection, department_id: int) -> Department:
    row = connection.execute("SELECT * FROM departments WHERE id = ?", (department_id,)).fetchone()
    if row is None:
        raise NotFoundError("Отделение не найдено.")
    return Department.model_validate(dict(row))


def _room(connection: sqlite3.Connection, room_id: int) -> Room:
    row = connection.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
    if row is None:
        raise NotFoundError("Кабинет не найден.")
    specialties = connection.execute(
        "SELECT specialty FROM room_specialties WHERE room_id = ? ORDER BY specialty", (room_id,)
    )
    return Room(**dict(row), specialties=[item["specialty"] for item in specialties])


def _slot(connection: sqlite3.Connection, slot_id: int) -> Slot:
    row = connection.execute(SLOT_SELECT + " WHERE s.id = ?", (slot_id,)).fetchone()
    if row is None:
        raise NotFoundError("Время приёма не найдено.")
    return Slot.model_validate(dict(row))


def _assignment(connection: sqlite3.Connection, slot_id: int) -> Assignment:
    row = connection.execute(ASSIGNMENT_SELECT + " WHERE a.slot_id = ?", (slot_id,)).fetchone()
    if row is None:
        raise NotFoundError("Назначение не найдено.")
    return Assignment.model_validate(dict(row))


def _check_assignment(connection: sqlite3.Connection, room: Room, slot: Slot) -> None:
    start, end = timestamp(slot.starts_at), timestamp(slot.ends_at)
    day = slot.starts_at.astimezone(LOCAL_TIMEZONE).date()
    # Все назначенные слоты лежат в одних сутках МСК. Включаем и прошедшие
    # приёмы врача, и назначения в других отделениях.
    doctor_assignments = connection.execute(
        """
        SELECT a.slot_id, a.room_id, s.starts_at, s.ends_at
        FROM slots s JOIN room_assignments a ON a.slot_id = s.id
        WHERE s.doctor_id = ? AND s.starts_at >= ? AND s.starts_at < ?
        """,
        (slot.doctor_id, *day_bounds(day)),
    ).fetchall()
    other_rooms = [row for row in doctor_assignments if row["room_id"] != room.id]
    # П1 имеет приоритет над П3, даже при повторной передаче того же slot_id.
    if any(row["starts_at"] < end and start < row["ends_at"] for row in other_rooms):
        raise ConflictError("Врач уже принимает в другом кабинете в это время")

    if _department(connection, room.department_id).clinic_id != slot.clinic_id:
        raise ConflictError("Врач из другой поликлиники.")
    if slot.specialty not in room.specialties:
        raise ConflictError("Специальность врача не подходит кабинету.")
    if not valid_room_slot(slot.starts_at, slot.ends_at):
        raise ConflictError("Слот не подходит для назначения.")
    if slot.starts_at <= datetime.now(UTC):
        raise ConflictError("Слот уже начался.")
    if any(row["slot_id"] == slot.id for row in doctor_assignments):
        raise ConflictError("Слот уже назначен в этот кабинет.")

    # П2. Общая граница допустима.
    occupied = connection.execute(
        """
        SELECT 1 FROM room_assignments a JOIN slots s ON s.id = a.slot_id
        WHERE a.room_id = ? AND s.doctor_id != ? AND s.starts_at < ? AND s.ends_at > ?
        LIMIT 1
        """,
        (room.id, slot.doctor_id, end, start),
    ).fetchone()
    if occupied:
        raise ConflictError("Кабинет занят другим врачом")
    if other_rooms:  # П3
        raise ConflictError("Врач уже назначен в другой кабинет на эту дату")
    if not _hours(connection, slot.clinic_id).covers(slot.starts_at, slot.ends_at):  # П4
        raise ConflictError("Слот выходит за рабочие часы поликлиники")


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
            if version < 3:
                for statement in DEPARTMENT_SCHEMA:
                    connection.execute(statement)
                if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise RuntimeError("Нарушены связи в базе данных.")
                connection.execute("PRAGMA user_version = 3")

    def list_clinics(self) -> list[Clinic]:
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM clinics ORDER BY id").fetchall()
        return [Clinic.model_validate(dict(row)) for row in rows]

    def get_clinic(self, clinic_id: int) -> Clinic:
        with self._connect() as connection:
            return _clinic(connection, clinic_id)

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
            return _slot(connection, slot_id)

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

    def get_hours(self, clinic_id: int) -> Hours:
        with self._connect() as connection:
            return _hours(connection, clinic_id)

    def set_hours(self, clinic_id: int, data: Hours) -> Hours:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            _clinic(connection, clinic_id)
            active = connection.execute(
                """
                SELECT s.starts_at, s.ends_at
                FROM departments d JOIN rooms r ON r.department_id = d.id
                JOIN room_assignments a ON a.room_id = r.id
                JOIN slots s ON s.id = a.slot_id
                WHERE d.clinic_id = ? AND s.ends_at > ?
                """,
                (clinic_id, timestamp(datetime.now(UTC))),
            )
            for row in active:
                start = datetime.fromisoformat(row["starts_at"])
                end = datetime.fromisoformat(row["ends_at"])
                if not data.covers(start, end):
                    raise ConflictError("Новые часы нарушают существующие назначения")
            connection.execute(
                """
                INSERT INTO clinic_hours (clinic_id, opens_at, closes_at) VALUES (?, ?, ?)
                ON CONFLICT(clinic_id) DO UPDATE SET
                    opens_at = excluded.opens_at, closes_at = excluded.closes_at
                """,
                (clinic_id, data.opens_at, data.closes_at),
            )
            return data

    def list_departments(self, clinic_id: int) -> list[Department]:
        with self._connect() as connection:
            _clinic(connection, clinic_id)
            rows = connection.execute(
                "SELECT * FROM departments WHERE clinic_id = ? ORDER BY id", (clinic_id,)
            )
            return [Department.model_validate(dict(row)) for row in rows]

    def create_department(self, clinic_id: int, data: DepartmentCreate) -> Department:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            _clinic(connection, clinic_id)
            cursor = connection.execute(
                """
                INSERT INTO departments (clinic_id, name) VALUES (?, ?)
                ON CONFLICT(clinic_id, name) DO NOTHING
                """,
                (clinic_id, data.name),
            )
            if cursor.rowcount == 0:
                raise ConflictError("Отделение с таким названием уже есть.")
            assert cursor.lastrowid is not None
            return Department(id=cursor.lastrowid, clinic_id=clinic_id, name=data.name)

    def get_department(self, department_id: int, day: date) -> DepartmentView:
        with self._connect() as connection:
            # Единый снимок. Раздельные выборки не размножают назначения по числу специализаций.
            connection.execute("BEGIN")
            department = _department(connection, department_id)
            specialties: dict[int, list[str]] = defaultdict(list)
            for row in connection.execute(
                """
                SELECT rs.room_id, rs.specialty FROM room_specialties rs
                JOIN rooms r ON r.id = rs.room_id WHERE r.department_id = ?
                ORDER BY rs.room_id, rs.specialty
                """,
                (department_id,),
            ):
                specialties[row["room_id"]].append(row["specialty"])
            assignments: dict[int, list[Assignment]] = defaultdict(list)
            for row in connection.execute(
                ASSIGNMENT_SELECT
                + """
                JOIN rooms r ON r.id = a.room_id
                WHERE r.department_id = ? AND s.starts_at >= ? AND s.starts_at < ?
                ORDER BY s.starts_at, a.slot_id
                """,
                (department_id, *day_bounds(day)),
            ):
                assignments[row["room_id"]].append(Assignment.model_validate(dict(row)))
            rooms = [
                RoomView(
                    **dict(row),
                    specialties=specialties[row["id"]],
                    assignments=assignments[row["id"]],
                )
                for row in connection.execute(
                    "SELECT * FROM rooms WHERE department_id = ? ORDER BY id", (department_id,)
                )
            ]
            return DepartmentView(**department.model_dump(), date=day, rooms=rooms)

    def create_room(self, department_id: int, data: RoomCreate) -> Room:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            _department(connection, department_id)
            cursor = connection.execute(
                """
                INSERT INTO rooms (department_id, number) VALUES (?, ?)
                ON CONFLICT(department_id, number) DO NOTHING
                """,
                (department_id, data.number),
            )
            if cursor.rowcount == 0:
                raise ConflictError("Номер занят в этом отделении.")
            room_id = cursor.lastrowid
            assert room_id is not None
            connection.executemany(
                "INSERT INTO room_specialties (room_id, specialty) VALUES (?, ?)",
                [(room_id, specialty) for specialty in data.specialties],
            )
            return Room(id=room_id, department_id=department_id, **data.model_dump())

    def get_room(self, room_id: int) -> Room:
        with self._connect() as connection:
            return _room(connection, room_id)

    def assign_slot(self, room_id: int, slot_id: int) -> Assignment:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            room = _room(connection, room_id)
            slot = _slot(connection, slot_id)
            _check_assignment(connection, room, slot)
            connection.execute(
                "INSERT INTO room_assignments (slot_id, room_id) VALUES (?, ?)", (slot_id, room_id)
            )
            return _assignment(connection, slot_id)

    def get_assignment(self, slot_id: int) -> Assignment:
        with self._connect() as connection:
            return _assignment(connection, slot_id)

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
            slot = _slot(connection, data.slot_id)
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
                "clinic_hours",
                "departments",
                "rooms",
                "room_specialties",
                "room_assignments",
            ):
                if connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                    return False
            populate_demo(connection, today=local_today())
        return True
