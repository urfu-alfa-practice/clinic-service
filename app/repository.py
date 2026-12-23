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
    AssignmentCreate,
    Clinic,
    ClinicWorkingHours,
    Department,
    DepartmentCreate,
    DepartmentDetail,
    DepartmentRoom,
    Doctor,
    LabResult,
    Patient,
    PatientCreate,
    Room,
    RoomAssignment,
    RoomCreate,
    RoomDetail,
    ScheduleIntervalCreate,
    Slot,
    VisitComplete,
    WorkingHoursUpdate,
    local_today,
    slot_fits_working_hours,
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

DEPARTMENTS_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS departments (
        id INTEGER PRIMARY KEY,
        clinic_id INTEGER NOT NULL REFERENCES clinics(id),
        name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 120),
        UNIQUE (clinic_id, name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rooms (
        id INTEGER PRIMARY KEY,
        department_id INTEGER NOT NULL REFERENCES departments(id),
        number TEXT NOT NULL CHECK (length(trim(number)) BETWEEN 1 AND 30),
        specialty TEXT NOT NULL CHECK (length(trim(specialty)) BETWEEN 1 AND 120),
        UNIQUE (department_id, number)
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
    "CREATE INDEX IF NOT EXISTS departments_by_clinic ON departments (clinic_id)",
    "CREATE INDEX IF NOT EXISTS rooms_by_department ON rooms (department_id)",
    "CREATE INDEX IF NOT EXISTS room_assignments_by_room ON room_assignments (room_id)",
)

ROOM_ASSIGNMENT_SELECT = """
    SELECT ra.id, ra.room_id, r.department_id, dep.clinic_id,
           d.id AS doctor_id, d.full_name AS doctor_name, d.specialty AS doctor_specialty,
           ra.slot_id, s.starts_at, s.ends_at
    FROM room_assignments ra
    JOIN rooms r ON r.id = ra.room_id
    JOIN departments dep ON dep.id = r.department_id
    JOIN slots s ON s.id = ra.slot_id
    JOIN doctors d ON d.id = s.doctor_id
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
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version > 3:
                raise RuntimeError("Эта база создана более новой версией приложения.")
            if version == 0:
                # executescript завершает прежнюю транзакцию, поэтому BEGIN входит в скрипт.
                connection.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
            elif version < 3:
                connection.execute("BEGIN IMMEDIATE")
            if version < 2:
                connection.execute(SCHEDULE_INTERVALS_SCHEMA)
            if version < 3:
                columns = {row["name"] for row in connection.execute("PRAGMA table_info(clinics)")}
                if "opens_at" not in columns:
                    connection.execute(
                        "ALTER TABLE clinics ADD COLUMN opens_at TEXT NOT NULL DEFAULT '08:00'"
                    )
                if "closes_at" not in columns:
                    connection.execute(
                        "ALTER TABLE clinics ADD COLUMN closes_at TEXT NOT NULL DEFAULT '20:00'"
                    )
                for statement in DEPARTMENTS_STATEMENTS:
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

    def get_working_hours(self, clinic_id: int) -> ClinicWorkingHours:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id AS clinic_id, opens_at, closes_at FROM clinics WHERE id = ?",
                (clinic_id,),
            ).fetchone()
        if row is None:
            raise NotFoundError("Поликлиника не найдена.")
        return ClinicWorkingHours.model_validate(dict(row))

    def set_working_hours(self, clinic_id: int, data: WorkingHoursUpdate) -> ClinicWorkingHours:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            clinic = connection.execute(
                "SELECT 1 FROM clinics WHERE id = ?", (clinic_id,)
            ).fetchone()
            if clinic is None:
                raise NotFoundError("Поликлиника не найдена.")
            assignment_rows = connection.execute(
                """
                SELECT s.starts_at, s.ends_at
                FROM room_assignments ra
                JOIN rooms r ON r.id = ra.room_id
                JOIN departments dep ON dep.id = r.department_id
                JOIN slots s ON s.id = ra.slot_id
                WHERE dep.clinic_id = ?
                """,
                (clinic_id,),
            ).fetchall()
            for row in assignment_rows:
                starts_at = datetime.fromisoformat(row["starts_at"])
                ends_at = datetime.fromisoformat(row["ends_at"])
                if not slot_fits_working_hours(starts_at, ends_at, data.opens_at, data.closes_at):
                    raise ConflictError(
                        "Новые рабочие часы не вмещают существующие назначения врачей в кабинеты."
                    )
            connection.execute(
                "UPDATE clinics SET opens_at = ?, closes_at = ? WHERE id = ?",
                (data.opens_at, data.closes_at, clinic_id),
            )
        return self.get_working_hours(clinic_id)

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
            duplicate = connection.execute(
                "SELECT 1 FROM departments WHERE clinic_id = ? AND name = ?",
                (clinic_id, data.name),
            ).fetchone()
            if duplicate is not None:
                raise ConflictError("Отделение с таким названием уже есть в поликлинике.")
            cursor = connection.execute(
                "INSERT INTO departments (clinic_id, name) VALUES (?, ?)",
                (clinic_id, data.name),
            )
            department_id = cursor.lastrowid
            assert department_id is not None
            row = connection.execute(
                "SELECT id, clinic_id, name FROM departments WHERE id = ?",
                (department_id,),
            ).fetchone()
            assert row is not None
        return Department.model_validate(dict(row))

    def get_department(self, department_id: int) -> DepartmentDetail:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id, clinic_id, name FROM departments WHERE id = ?",
                (department_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError("Отделение не найдено.")
            department = Department.model_validate(dict(row))
            room_rows = connection.execute(
                "SELECT id, number, specialty FROM rooms WHERE department_id = ? ORDER BY id",
                (department_id,),
            ).fetchall()
            assignment_rows = connection.execute(
                ROOM_ASSIGNMENT_SELECT + " WHERE r.department_id = ? ORDER BY s.starts_at, ra.id",
                (department_id,),
            ).fetchall()
        by_room: dict[int, list[RoomAssignment]] = {}
        for assignment_row in assignment_rows:
            assignment = RoomAssignment.model_validate(dict(assignment_row))
            by_room.setdefault(assignment.room_id, []).append(assignment)
        rooms = [
            DepartmentRoom(
                id=room["id"],
                number=room["number"],
                specialty=room["specialty"],
                assignments=by_room.get(room["id"], []),
            )
            for room in room_rows
        ]
        return DepartmentDetail(
            id=department.id,
            clinic_id=department.clinic_id,
            name=department.name,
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
            duplicate = connection.execute(
                "SELECT 1 FROM rooms WHERE department_id = ? AND number = ?",
                (department_id, data.number),
            ).fetchone()
            if duplicate is not None:
                raise ConflictError("Кабинет с таким номером уже есть в отделении.")
            cursor = connection.execute(
                "INSERT INTO rooms (department_id, number, specialty) VALUES (?, ?, ?)",
                (department_id, data.number, data.specialty),
            )
            room_id = cursor.lastrowid
            assert room_id is not None
            row = connection.execute(
                "SELECT id, department_id, number, specialty FROM rooms WHERE id = ?",
                (room_id,),
            ).fetchone()
            assert row is not None
        return Room.model_validate(dict(row))

    def get_room(self, room_id: int) -> RoomDetail:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id, department_id, number, specialty FROM rooms WHERE id = ?",
                (room_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError("Кабинет не найден.")
            assignment_rows = connection.execute(
                ROOM_ASSIGNMENT_SELECT + " WHERE ra.room_id = ? ORDER BY s.starts_at, ra.id",
                (room_id,),
            ).fetchall()
        return RoomDetail.model_validate(
            {
                **dict(row),
                "assignments": [dict(assignment) for assignment in assignment_rows],
            }
        )

    def assign_doctor_to_room(self, room_id: int, data: AssignmentCreate) -> RoomAssignment:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            room = connection.execute(
                """
                SELECT r.id, r.department_id, dep.clinic_id
                FROM rooms r
                JOIN departments dep ON dep.id = r.department_id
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
                raise ConflictError("Кабинет относится к отделению другой поликлиники.")
            existing = connection.execute(
                "SELECT room_id FROM room_assignments WHERE slot_id = ?", (data.slot_id,)
            ).fetchone()
            if existing is not None and existing["room_id"] == room_id:
                raise ConflictError("Слот уже назначен в этот кабинет.")
            starts_at = datetime.fromisoformat(slot["starts_at"])
            ends_at = datetime.fromisoformat(slot["ends_at"])
            doctor_id = slot["doctor_id"]
            overlap_other_room = connection.execute(
                """
                SELECT 1
                FROM room_assignments ra
                JOIN slots s2 ON s2.id = ra.slot_id
                WHERE s2.doctor_id = ? AND ra.room_id != ?
                    AND s2.starts_at < ? AND s2.ends_at > ?
                LIMIT 1
                """,
                (doctor_id, room_id, timestamp(ends_at), timestamp(starts_at)),
            ).fetchone()
            if overlap_other_room is not None:
                raise ConflictError(
                    "Врач уже принимает в другом кабинете в пересекающееся время. "
                    "Выберите другое время или кабинет."
                )
            overlap_room = connection.execute(
                """
                SELECT 1
                FROM room_assignments ra
                JOIN slots s2 ON s2.id = ra.slot_id
                WHERE ra.room_id = ?
                    AND s2.starts_at < ? AND s2.ends_at > ?
                LIMIT 1
                """,
                (room_id, timestamp(ends_at), timestamp(starts_at)),
            ).fetchone()
            if overlap_room is not None:
                raise ConflictError(
                    "В кабинете уже принимает другой врач в это время. "
                    "Выберите другой кабинет или время."
                )
            local_day = starts_at.astimezone(LOCAL_TIMEZONE).date()
            other_days = connection.execute(
                """
                SELECT s2.starts_at
                FROM room_assignments ra
                JOIN slots s2 ON s2.id = ra.slot_id
                WHERE s2.doctor_id = ? AND ra.room_id != ?
                """,
                (doctor_id, room_id),
            ).fetchall()
            if any(
                datetime.fromisoformat(row["starts_at"]).astimezone(LOCAL_TIMEZONE).date()
                == local_day
                for row in other_days
            ):
                raise ConflictError(
                    "Врача уже назначили в другой кабинет на эту дату. "
                    "Один врач может принимать только в одном кабинете в течение "
                    "календарного дня."
                )
            clinic = connection.execute(
                "SELECT opens_at, closes_at FROM clinics WHERE id = ?", (room["clinic_id"],)
            ).fetchone()
            assert clinic is not None
            if not slot_fits_working_hours(
                starts_at, ends_at, clinic["opens_at"], clinic["closes_at"]
            ):
                raise ConflictError(
                    "Слот не укладывается в рабочие часы поликлиники. "
                    "Назначение возможно только на слот целиком внутри рабочих часов, "
                    "включая границы открытия и закрытия."
                )
            cursor = connection.execute(
                "INSERT INTO room_assignments (room_id, slot_id, created_at) VALUES (?, ?, ?)",
                (room_id, data.slot_id, timestamp(datetime.now(UTC))),
            )
            assignment_id = cursor.lastrowid
            assert assignment_id is not None
        return self.get_assignment(assignment_id)

    def get_assignment(self, assignment_id: int) -> RoomAssignment:
        with self._connect() as connection:
            row = connection.execute(
                ROOM_ASSIGNMENT_SELECT + " WHERE ra.id = ?", (assignment_id,)
            ).fetchone()
        if row is None:
            raise NotFoundError("Назначение не найдено.")
        return RoomAssignment.model_validate(dict(row))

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
