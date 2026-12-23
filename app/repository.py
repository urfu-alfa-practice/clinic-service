"""SQLite и атомарные операции записи. Одно короткое соединение на операцию."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from app import models as m
from app.errors import ConflictError, NotFoundError
from app.models import (
    LOCAL_TIMEZONE,
    SCHEDULE_START_IN_PAST,
    Appointment,
    AppointmentCreate,
    AppointmentStatus,
    Clinic,
    Doctor,
    LabResult,
    Patient,
    PatientCreate,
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


def timestamp(value: datetime) -> str:
    """Единый формат UTC нужен в том числе для сравнения дат в SQLite."""
    return value.astimezone(UTC).isoformat(timespec="seconds")


DEPARTMENT_MIGRATION = (
    """ALTER TABLE clinics ADD COLUMN opens_min INTEGER NOT NULL DEFAULT 0
       CHECK (opens_min >= 0 AND opens_min % 30 = 0)""",
    """ALTER TABLE clinics ADD COLUMN closes_min INTEGER NOT NULL DEFAULT 1440
       CHECK (closes_min <= 1440 AND closes_min % 30 = 0 AND opens_min < closes_min)""",
    """CREATE TABLE departments (
        id INTEGER PRIMARY KEY, clinic_id INTEGER NOT NULL REFERENCES clinics(id),
        name TEXT NOT NULL, name_key TEXT NOT NULL, UNIQUE(clinic_id,name_key))""",
    """CREATE TABLE rooms (
        id INTEGER PRIMARY KEY, department_id INTEGER NOT NULL REFERENCES departments(id),
        number TEXT NOT NULL, number_key TEXT NOT NULL, UNIQUE(department_id,number_key))""",
    """CREATE TABLE room_specialties (
        room_id INTEGER NOT NULL REFERENCES rooms(id), specialty TEXT NOT NULL,
        specialty_key TEXT NOT NULL, PRIMARY KEY(room_id,specialty_key))""",
    """CREATE TABLE room_assignments (
        slot_id INTEGER PRIMARY KEY REFERENCES slots(id), room_id INTEGER NOT NULL REFERENCES rooms(id))""",
    "CREATE INDEX assignments_by_room ON room_assignments(room_id)",
)


def day_bounds(day: date) -> tuple[str, str]:
    start = datetime.combine(day, time.min, LOCAL_TIMEZONE)
    return timestamp(start), timestamp(start + timedelta(days=1))


def assignment_from(row: sqlite3.Row, room_id: int) -> m.Assignment:
    return m.Assignment(
        slot_id=row["slot_id"],
        room_id=room_id,
        doctor_id=row["doctor_id"],
        full_name=row["full_name"],
        specialty=row["specialty"],
        starts_at=datetime.fromisoformat(row["starts_at"]).astimezone(LOCAL_TIMEZONE),
        ends_at=datetime.fromisoformat(row["ends_at"]).astimezone(LOCAL_TIMEZONE),
    )


def clinic_hours(db: sqlite3.Connection, clinic_id: int) -> m.Hours:
    row = db.execute(
        "SELECT opens_min, closes_min FROM clinics WHERE id=?", (clinic_id,)
    ).fetchone()
    if row is None:
        raise NotFoundError("Поликлиника не найдена.")
    return m.Hours.from_minutes(*row)


def find_department(db: sqlite3.Connection, department_id: int) -> m.Department:
    row = db.execute(
        "SELECT id,clinic_id,name FROM departments WHERE id=?", (department_id,)
    ).fetchone()
    if row is None:
        raise NotFoundError("Отделение не найдено.")
    return m.Department(**dict(row))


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
            ):
                if connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                    return False
            populate_demo(connection, today=local_today())
        return True

    def get_hours(self, clinic_id: int) -> m.Hours:
        with self._connect() as db:
            return clinic_hours(db, clinic_id)

    def set_hours(self, clinic_id: int, data: m.Hours) -> m.Hours:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            clinic_hours(db, clinic_id)
            active = db.execute(
                """SELECT s.starts_at,s.ends_at FROM room_assignments a
                JOIN slots s ON s.id=a.slot_id JOIN doctors d ON d.id=s.doctor_id
                WHERE d.clinic_id=? AND s.ends_at>?""",
                (clinic_id, timestamp(datetime.now(UTC))),
            )
            for start, end in active:
                if not data.contains(datetime.fromisoformat(start), datetime.fromisoformat(end)):
                    raise ConflictError("Новые часы исключают существующее назначение.")
            db.execute(
                "UPDATE clinics SET opens_min=?,closes_min=? WHERE id=?",
                (data.minutes(data.opens_at), data.minutes(data.closes_at), clinic_id),
            )
        return data

    def list_departments(self, clinic_id: int) -> list[m.Department]:
        with self._connect() as db:
            clinic_hours(db, clinic_id)
            return [
                m.Department(**dict(row))
                for row in db.execute(
                    "SELECT id,clinic_id,name FROM departments WHERE clinic_id=? ORDER BY id",
                    (clinic_id,),
                )
            ]

    def create_department(self, clinic_id: int, data: m.DepartmentInput) -> m.Department:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            clinic_hours(db, clinic_id)
            row = db.execute(
                """INSERT INTO departments(clinic_id,name,name_key) VALUES (?,?,?)
                ON CONFLICT(clinic_id,name_key) DO NOTHING RETURNING id""",
                (clinic_id, data.name, data.name.casefold()),
            ).fetchone()
            if row is None:
                raise ConflictError("Отделение с таким названием уже существует.")
            return m.Department(id=row[0], clinic_id=clinic_id, name=data.name)

    def create_room(self, department_id: int, data: m.RoomInput) -> m.Room:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            find_department(db, department_id)
            row = db.execute(
                """INSERT INTO rooms(department_id,number,number_key) VALUES(?,?,?)
                ON CONFLICT(department_id,number_key) DO NOTHING RETURNING id""",
                (department_id, data.number, data.number.casefold()),
            ).fetchone()
            if row is None:
                raise ConflictError("В отделении уже есть кабинет с таким номером.")
            db.executemany(
                "INSERT INTO room_specialties(room_id,specialty,specialty_key) VALUES(?,?,?)",
                [(row[0], v, v.casefold()) for v in data.specialties],
            )
            return m.Room(id=row[0], department_id=department_id, **data.model_dump())

    def get_department(self, department_id: int, day: date) -> m.DepartmentView:
        with self._connect() as db:
            db.execute("BEGIN")
            department = find_department(db, department_id)
            rooms = {}
            for row in db.execute(
                """SELECT r.id,r.number,rs.specialty FROM rooms r
                JOIN room_specialties rs ON rs.room_id=r.id
                WHERE r.department_id=? ORDER BY r.id,rs.rowid""",
                (department_id,),
            ):
                key = row["id"]
                if key not in rooms:
                    rooms[key] = dict(
                        id=key,
                        number=row["number"],
                        department_id=department_id,
                        specialties=[],
                        assignments=[],
                    )
                rooms[key]["specialties"].append(row["specialty"])
            for row in db.execute(
                """SELECT a.room_id,a.slot_id,s.doctor_id,s.starts_at,s.ends_at,
                d.full_name,d.specialty FROM rooms r JOIN room_assignments a ON a.room_id=r.id
                JOIN slots s ON s.id=a.slot_id JOIN doctors d ON d.id=s.doctor_id
                WHERE r.department_id=? AND s.starts_at>=? AND s.starts_at<? ORDER BY s.starts_at""",
                (department_id, *day_bounds(day)),
            ):
                key = row["room_id"]
                rooms[key]["assignments"].append(assignment_from(row, key))
            return m.DepartmentView(**department.model_dump(), date=day, rooms=list(rooms.values()))

    def assign_slot(self, room_id: int, slot_id: int) -> tuple[int, m.Assignment]:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            room = db.execute(
                """SELECT r.department_id,p.clinic_id FROM rooms r
                JOIN departments p ON p.id=r.department_id WHERE r.id=?""",
                (room_id,),
            ).fetchone()
            if room is None:
                raise NotFoundError("Кабинет не найден.")
            slot = db.execute(
                """SELECT s.id AS slot_id,s.doctor_id,s.starts_at,s.ends_at,
                d.clinic_id,d.full_name,d.specialty FROM slots s
                JOIN doctors d ON d.id=s.doctor_id WHERE s.id=?""",
                (slot_id,),
            ).fetchone()
            if slot is None:
                raise NotFoundError("Слот не найден.")
            if room["clinic_id"] != slot["clinic_id"]:
                raise ConflictError("Врач работает в другой поликлинике.")
            if not db.execute(
                "SELECT 1 FROM room_specialties WHERE room_id=? AND specialty_key=?",
                (room_id, slot["specialty"].strip().casefold()),
            ).fetchone():
                raise ConflictError("Специальность врача не подходит кабинету.")
            item = assignment_from(slot, room_id)
            start, end = item.starts_at, item.ends_at
            if (
                start <= datetime.now(UTC)
                or end - start != m.SLOT_DURATION
                or start.minute % 30
                or start.second
                or start.microsecond
            ):
                raise ConflictError("Нужен будущий получасовой слот на границе получаса.")
            self._check_assignment(db, item)
            if not clinic_hours(db, room["clinic_id"]).contains(start, end):
                raise ConflictError("Слот выходит за рабочие часы поликлиники.")
            db.execute(
                "INSERT INTO room_assignments(slot_id,room_id) VALUES(?,?)", (slot_id, room_id)
            )
            return room["department_id"], item

    @staticmethod
    def _check_assignment(db: sqlite3.Connection, item: m.Assignment) -> None:
        if db.execute(
            "SELECT 1 FROM room_assignments WHERE slot_id=? AND room_id=?",
            (item.slot_id, item.room_id),
        ).fetchone():
            raise ConflictError("Слот уже назначен в этот кабинет.")
        # Check overlap before the daily restriction to preserve P1 precedence.
        bounds = timestamp(item.ends_at), timestamp(item.starts_at)
        if db.execute(
            """SELECT 1 FROM slots s JOIN room_assignments a ON a.slot_id=s.id
            WHERE s.doctor_id=? AND a.room_id<>? AND s.starts_at<? AND s.ends_at>?""",
            (item.doctor_id, item.room_id, *bounds),
        ).fetchone():
            raise ConflictError("Врач уже принимает в другом кабинете в это время.")
        if db.execute(
            """SELECT 1 FROM room_assignments a JOIN slots s ON s.id=a.slot_id
            WHERE a.room_id=? AND s.doctor_id<>? AND s.starts_at<? AND s.ends_at>?""",
            (item.room_id, item.doctor_id, *bounds),
        ).fetchone():
            raise ConflictError("Кабинет занят другим врачом в это время.")
        if db.execute(
            """SELECT 1 FROM slots s JOIN room_assignments a ON a.slot_id=s.id
            WHERE s.doctor_id=? AND a.room_id<>? AND s.starts_at>=? AND s.starts_at<?""",
            (item.doctor_id, item.room_id, *day_bounds(item.starts_at.date())),
        ).fetchone():
            raise ConflictError("На эту дату врачу уже назначен другой кабинет.")
