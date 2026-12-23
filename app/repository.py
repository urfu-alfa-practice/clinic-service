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
    Assignment,
    AssignmentCreate,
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
    WorkHours,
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

DEPARTMENT_SCHEMA = (
    """
    CREATE TABLE clinic_work_hours (
        clinic_id INTEGER PRIMARY KEY REFERENCES clinics(id),
        opens_at TEXT NOT NULL,
        closes_at TEXT NOT NULL CHECK (opens_at < closes_at)
    )
    """,
    """
    CREATE TABLE departments (
        id INTEGER PRIMARY KEY,
        clinic_id INTEGER NOT NULL REFERENCES clinics(id),
        name TEXT NOT NULL,
        name_key TEXT NOT NULL,
        UNIQUE (clinic_id, name_key)
    )
    """,
    """
    CREATE TABLE rooms (
        id INTEGER PRIMARY KEY,
        department_id INTEGER NOT NULL REFERENCES departments(id),
        number TEXT NOT NULL,
        number_key TEXT NOT NULL,
        UNIQUE (department_id, number_key)
    )
    """,
    """
    CREATE TABLE room_specialties (
        room_id INTEGER NOT NULL REFERENCES rooms(id),
        specialty TEXT NOT NULL,
        specialty_key TEXT NOT NULL,
        PRIMARY KEY (room_id, specialty_key)
    )
    """,
    """
    CREATE TABLE room_assignments (
        id INTEGER PRIMARY KEY,
        room_id INTEGER NOT NULL REFERENCES rooms(id),
        slot_id INTEGER NOT NULL UNIQUE REFERENCES slots(id)
    )
    """,
    "CREATE INDEX room_assignments_by_room ON room_assignments (room_id)",
)
ASSIGNMENT_SELECT = """
    SELECT assignment.*, slot.doctor_id, doctor.full_name AS doctor_name, doctor.specialty,
           slot.starts_at, slot.ends_at
    FROM room_assignments assignment
    JOIN slots slot ON slot.id = assignment.slot_id
    JOIN doctors doctor ON doctor.id = slot.doctor_id
"""
DEPARTMENT_ENTITY_NOT_FOUND = "Запрошенная сущность не найдена."


def timestamp(value: datetime) -> str:
    """Единый формат UTC нужен в том числе для сравнения дат в SQLite."""
    return value.astimezone(UTC).isoformat(timespec="seconds")


def moscow_day_bounds(day: date) -> tuple[str, str]:
    start = datetime.combine(day, time.min, LOCAL_TIMEZONE)
    end = start + timedelta(days=1) if day < date.max else datetime.max.replace(tzinfo=UTC)
    # Московская полночь 01.01.0001 выходит за нижнюю границу datetime в UTC.
    start_utc = start.astimezone(UTC) if day > date.min else datetime.min.replace(tzinfo=UTC)
    return timestamp(start_utc), timestamp(end)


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

    @staticmethod
    def _require_clinic(connection: sqlite3.Connection, clinic_id: int) -> None:
        if (
            connection.execute("SELECT id FROM clinics WHERE id = ?", (clinic_id,)).fetchone()
            is None
        ):
            raise NotFoundError(DEPARTMENT_ENTITY_NOT_FOUND)

    @staticmethod
    def _get_work_hours(connection: sqlite3.Connection, clinic_id: int) -> WorkHours:
        row = connection.execute(
            "SELECT opens_at, closes_at FROM clinic_work_hours WHERE clinic_id = ?", (clinic_id,)
        ).fetchone()
        if row is None:
            return WorkHours(opens_at="08:00", closes_at="18:00")
        return WorkHours.model_validate(dict(row))

    def get_clinic_work_hours(self, clinic_id: int) -> WorkHours:
        with self._connect() as connection:
            self._require_clinic(connection, clinic_id)
            return self._get_work_hours(connection, clinic_id)

    def set_clinic_work_hours(self, clinic_id: int, data: WorkHours) -> WorkHours:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_clinic(connection, clinic_id)
            rows = connection.execute(
                """
                SELECT slot.starts_at, slot.ends_at
                FROM room_assignments assignment
                JOIN rooms room ON room.id = assignment.room_id
                JOIN departments department ON department.id = room.department_id
                JOIN slots slot ON slot.id = assignment.slot_id
                WHERE department.clinic_id = ? AND slot.ends_at > ?
                """,
                (clinic_id, timestamp(datetime.now(UTC))),
            )
            for row in rows:
                if not data.contains(
                    datetime.fromisoformat(row["starts_at"]), datetime.fromisoformat(row["ends_at"])
                ):
                    raise ConflictError("Новые часы исключают уже назначенный слот.")
            connection.execute(
                """
                INSERT INTO clinic_work_hours (clinic_id, opens_at, closes_at) VALUES (?, ?, ?)
                ON CONFLICT(clinic_id) DO UPDATE SET
                    opens_at = excluded.opens_at, closes_at = excluded.closes_at
                """,
                (clinic_id, data.opens_at, data.closes_at),
            )
        return data

    def list_departments(self, clinic_id: int) -> list[Department]:
        with self._connect() as connection:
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
                ON CONFLICT(clinic_id, name_key) DO NOTHING
                """,
                (clinic_id, data.name, data.name.casefold()),
            )
            if not cursor.rowcount:
                raise ConflictError("Отделение с таким названием уже есть в поликлинике.")
            return Department(id=cursor.lastrowid, clinic_id=clinic_id, name=data.name)

    @staticmethod
    def _get_department(connection: sqlite3.Connection, department_id: int) -> Department:
        row = connection.execute(
            "SELECT id, clinic_id, name FROM departments WHERE id = ?", (department_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(DEPARTMENT_ENTITY_NOT_FOUND)
        return Department.model_validate(dict(row))

    def create_room(self, department_id: int, data: RoomCreate) -> Room:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._get_department(connection, department_id)
            cursor = connection.execute(
                """
                INSERT INTO rooms (department_id, number, number_key) VALUES (?, ?, ?)
                ON CONFLICT(department_id, number_key) DO NOTHING
                """,
                (department_id, data.number, data.number.casefold()),
            )
            if not cursor.rowcount:
                raise ConflictError("Кабинет с таким номером уже есть в отделении.")
            room_id = cursor.lastrowid
            connection.executemany(
                "INSERT INTO room_specialties (room_id, specialty, specialty_key) VALUES (?, ?, ?)",
                [(room_id, value, value.casefold()) for value in data.specialties],
            )
            return Room(
                id=room_id,
                department_id=department_id,
                number=data.number,
                specialties=data.specialties,
            )

    def get_department(self, department_id: int, day: date) -> DepartmentDetail:
        start, end = moscow_day_bounds(day)
        with self._connect() as connection:
            connection.execute("BEGIN")
            department = self._get_department(connection, department_id)
            rooms = connection.execute(
                "SELECT id, number FROM rooms WHERE department_id = ? ORDER BY id", (department_id,)
            ).fetchall()
            specialties = defaultdict(list)
            for row in connection.execute(
                """
                SELECT specialty.room_id, specialty.specialty
                FROM room_specialties specialty JOIN rooms room ON room.id = specialty.room_id
                WHERE room.department_id = ?
                ORDER BY specialty.rowid
                """,
                (department_id,),
            ):
                specialties[row["room_id"]].append(row["specialty"])
            assignments = defaultdict(list)
            for row in connection.execute(
                ASSIGNMENT_SELECT
                + """
                JOIN rooms room ON room.id = assignment.room_id
                WHERE room.department_id = ? AND slot.starts_at >= ? AND slot.starts_at < ?
                ORDER BY slot.starts_at, assignment.id
                """,
                (department_id, start, end),
            ):
                assignments[row["room_id"]].append(Assignment.model_validate(dict(row)))
        return DepartmentDetail(
            **department.model_dump(),
            date=day,
            rooms=[
                RoomDetail(
                    **dict(room),
                    department_id=department_id,
                    specialties=specialties[room["id"]],
                    assignments=assignments[room["id"]],
                )
                for room in rooms
            ],
        )

    @staticmethod
    def _check_assignment_conflicts(
        connection: sqlite3.Connection, room_id: int, slot: Slot
    ) -> None:
        day_start, day_end = moscow_day_bounds(slot.starts_at.astimezone(LOCAL_TIMEZONE).date())
        assignments = connection.execute(
            """
            SELECT assignment.room_id, slot.id, slot.doctor_id, slot.starts_at, slot.ends_at
            FROM room_assignments assignment JOIN slots slot ON slot.id = assignment.slot_id
            WHERE slot.starts_at < :day_end AND slot.ends_at > :day_start
                AND (slot.doctor_id = :doctor_id OR assignment.room_id = :room_id)
            """,
            {
                "doctor_id": slot.doctor_id,
                "room_id": room_id,
                "day_start": day_start,
                "day_end": day_end,
            },
        ).fetchall()
        start, end = timestamp(slot.starts_at), timestamp(slot.ends_at)
        if any(
            row["room_id"] != room_id and row["starts_at"] < end and start < row["ends_at"]
            for row in assignments
        ):
            raise ConflictError("Врач уже принимает в другом кабинете в это время.")
        if any(
            row["room_id"] == room_id
            and row["doctor_id"] != slot.doctor_id
            and row["starts_at"] < end
            and start < row["ends_at"]
            for row in assignments
        ):
            raise ConflictError("Кабинет уже занят другим врачом в это время.")
        if any(row["room_id"] != room_id and row["starts_at"] >= day_start for row in assignments):
            raise ConflictError("На эту дату врач уже назначен в другой кабинет.")
        if any(row["id"] == slot.id for row in assignments):
            raise ConflictError("Слот уже назначен в этот кабинет.")

    def create_room_assignment(self, room_id: int, data: AssignmentCreate) -> Assignment:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            room = connection.execute(
                """
                SELECT department.clinic_id FROM rooms room
                JOIN departments department ON department.id = room.department_id WHERE room.id = ?
                """,
                (room_id,),
            ).fetchone()
            row = connection.execute(SLOT_SELECT + " WHERE s.id = ?", (data.slot_id,)).fetchone()
            if room is None or row is None:
                raise NotFoundError(DEPARTMENT_ENTITY_NOT_FOUND)
            slot = Slot.model_validate(dict(row))
            if room["clinic_id"] != slot.clinic_id:
                raise ConflictError("Врач и кабинет относятся к разным поликлиникам.")
            starts_at = slot.starts_at.astimezone(LOCAL_TIMEZONE)
            ends_at = slot.ends_at.astimezone(LOCAL_TIMEZONE)
            if (
                starts_at <= datetime.now(LOCAL_TIMEZONE)
                or ends_at - starts_at != SLOT_DURATION
                or starts_at.date() != ends_at.date()
            ):
                raise ConflictError(
                    "Для назначения выберите будущий получасовой слот в пределах одной даты по МСК."
                )
            if (
                connection.execute(
                    "SELECT 1 FROM room_specialties WHERE room_id = ? AND specialty_key = ?",
                    (room_id, slot.specialty.strip().casefold()),
                ).fetchone()
                is None
            ):
                raise ConflictError("Специальность врача не входит в специализации кабинета.")
            self._check_assignment_conflicts(connection, room_id, slot)
            if not self._get_work_hours(connection, slot.clinic_id).contains(starts_at, ends_at):
                raise ConflictError("Слот выходит за рабочие часы поликлиники.")
            cursor = connection.execute(
                "INSERT INTO room_assignments (room_id, slot_id) VALUES (?, ?)", (room_id, slot.id)
            )
            return Assignment(
                id=cursor.lastrowid,
                room_id=room_id,
                slot_id=slot.id,
                doctor_id=slot.doctor_id,
                doctor_name=slot.doctor_name,
                specialty=slot.specialty,
                starts_at=slot.starts_at.astimezone(UTC),
                ends_at=slot.ends_at.astimezone(UTC),
            )

    def list_slots(self, clinic_id: int, day: date) -> list[Slot]:
        self.get_clinic(clinic_id)
        start, end = moscow_day_bounds(day)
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
            ):
                if connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                    return False
            populate_demo(connection, today=local_today())
        return True
