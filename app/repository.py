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
    Assignment,
    Clinic,
    Department,
    DepartmentSchedule,
    Doctor,
    DoctorVisit,
    Hours,
    HoursInput,
    LabResult,
    Patient,
    PatientCreate,
    Room,
    RoomInput,
    RoomSchedule,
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


DEPARTMENT_SCHEMA = (
    """CREATE TABLE departments (
        id INTEGER PRIMARY KEY,
        clinic_id INTEGER NOT NULL REFERENCES clinics(id),
        name TEXT NOT NULL, name_key TEXT NOT NULL,
        UNIQUE(clinic_id, name_key), UNIQUE(id, clinic_id)
    )""",
    """CREATE TABLE rooms (
        id INTEGER PRIMARY KEY, department_id INTEGER NOT NULL, clinic_id INTEGER NOT NULL,
        number TEXT NOT NULL, number_key TEXT NOT NULL,
        FOREIGN KEY(department_id, clinic_id) REFERENCES departments(id, clinic_id),
        UNIQUE(clinic_id, number_key)
    )""",
    """CREATE TABLE room_specialties (
        room_id INTEGER NOT NULL REFERENCES rooms(id),
        specialty TEXT NOT NULL, specialty_key TEXT NOT NULL,
        PRIMARY KEY(room_id, specialty_key)
    )""",
    """CREATE TABLE clinic_hours (
        clinic_id INTEGER NOT NULL REFERENCES clinics(id),
        weekday INTEGER NOT NULL CHECK(weekday BETWEEN 1 AND 7),
        opens_at TEXT NOT NULL, closes_at TEXT NOT NULL CHECK(closes_at > opens_at),
        PRIMARY KEY(clinic_id, weekday)
    )""",
    """CREATE TABLE room_assignments (
        slot_id INTEGER PRIMARY KEY REFERENCES slots(id),
        room_id INTEGER NOT NULL REFERENCES rooms(id)
    )""",
    "CREATE INDEX rooms_by_department ON rooms(department_id)",
    "CREATE INDEX assignments_by_room ON room_assignments(room_id, slot_id)",
)


def day_bounds(day: date) -> tuple[str, str]:
    start = datetime.combine(day, time.min, LOCAL_TIMEZONE)
    end = start + timedelta(days=1) if day < date.max else datetime.max.replace(tzinfo=UTC)
    start_utc = start.astimezone(UTC) if day > date.min else datetime.min.replace(tzinfo=UTC)
    return timestamp(start_utc), timestamp(end)


def local_bounds(slot: sqlite3.Row) -> tuple[datetime, datetime]:
    return (
        datetime.fromisoformat(slot["starts_at"]).astimezone(LOCAL_TIMEZONE),
        datetime.fromisoformat(slot["ends_at"]).astimezone(LOCAL_TIMEZONE),
    )


def fits(start: datetime, end: datetime, hours: HoursInput) -> bool:
    return start.date() == end.date() and time.fromisoformat(
        hours.opens_at
    ) <= start.time() < end.time() <= time.fromisoformat(hours.closes_at)


def require_clinic(db: sqlite3.Connection, clinic_id: int) -> None:
    if not db.execute("SELECT 1 FROM clinics WHERE id=?", (clinic_id,)).fetchone():
        raise NotFoundError("Поликлиника не найдена.")


def department_row(db: sqlite3.Connection, department_id: int) -> sqlite3.Row:
    row = db.execute(
        "SELECT id,clinic_id,name FROM departments WHERE id=?", (department_id,)
    ).fetchone()
    if row is None:
        raise NotFoundError("Отделение не найдено.")
    return row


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
                if connection.execute("PRAGMA foreign_key_check").fetchone():
                    raise RuntimeError("Нарушена целостность связей базы данных.")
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
        lower, upper = day_bounds(day)
        with self._connect() as connection:
            rows = connection.execute(
                SLOT_SELECT
                + " WHERE d.clinic_id = ? AND s.starts_at >= ? AND s.starts_at < ?"
                + " ORDER BY s.starts_at, d.full_name, s.id",
                (clinic_id, lower, upper),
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

    def list_hours(self, clinic_id: int) -> list[Hours]:
        with self._connect() as db:
            require_clinic(db, clinic_id)
            return [
                Hours(**row)
                for row in db.execute(
                    "SELECT * FROM clinic_hours WHERE clinic_id=? ORDER BY weekday", (clinic_id,)
                )
            ]

    def set_hours(self, clinic_id: int, weekday: int, data: HoursInput) -> Hours:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            require_clinic(db, clinic_id)
            # Учитываем и начавшиеся приёмы, и записи без назначенного кабинета.
            rows = db.execute(
                """
                SELECT s.starts_at,s.ends_at FROM slots s
                JOIN doctors d ON d.id=s.doctor_id
                WHERE d.clinic_id=? AND s.ends_at>?
                AND (EXISTS (SELECT 1 FROM room_assignments r WHERE r.slot_id=s.id)
                  OR EXISTS (SELECT 1 FROM appointments a WHERE a.slot_id=s.id AND a.status='scheduled'))
                """,
                (clinic_id, timestamp(datetime.now(UTC))),
            )
            for row in rows:
                start, end = local_bounds(row)
                if start.isoweekday() == weekday and not fits(start, end, data):
                    raise ConflictError("Новые часы исключают будущий приём.")
            db.execute(
                """INSERT INTO clinic_hours VALUES (?,?,?,?)
                ON CONFLICT(clinic_id,weekday) DO UPDATE SET
                opens_at=excluded.opens_at, closes_at=excluded.closes_at""",
                (clinic_id, weekday, data.opens_at, data.closes_at),
            )
            return Hours(clinic_id=clinic_id, weekday=weekday, **data.model_dump())

    def create_department(self, clinic_id: int, name: str) -> Department:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            require_clinic(db, clinic_id)
            row = db.execute(
                """INSERT INTO departments(clinic_id,name,name_key) VALUES (?,?,?)
                ON CONFLICT(clinic_id,name_key) DO NOTHING RETURNING id""",
                (clinic_id, name, name.casefold()),
            ).fetchone()
            if row is None:
                raise ConflictError("Название отделения уже занято.")
            return Department(id=row["id"], clinic_id=clinic_id, name=name)

    def list_departments(self, clinic_id: int) -> list[Department]:
        with self._connect() as db:
            require_clinic(db, clinic_id)
            return [
                Department(**row)
                for row in db.execute(
                    "SELECT id,clinic_id,name FROM departments WHERE clinic_id=? ORDER BY name_key",
                    (clinic_id,),
                )
            ]

    def create_room(self, department_id: int, data: RoomInput) -> Room:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            department = department_row(db, department_id)
            row = db.execute(
                """INSERT INTO rooms(department_id,clinic_id,number,number_key)
                VALUES (?,?,?,?) ON CONFLICT(clinic_id,number_key) DO NOTHING RETURNING id""",
                (department_id, department["clinic_id"], data.number, data.number.casefold()),
            ).fetchone()
            if row is None:
                raise ConflictError("Номер кабинета уже занят.")
            db.executemany(
                "INSERT INTO room_specialties VALUES (?,?,?)",
                [(row["id"], s, s.casefold()) for s in data.specialties],
            )
            return Room(id=row["id"], department_id=department_id, **data.model_dump())

    def assign_slot(self, room_id: int, slot_id: int) -> tuple[Assignment, bool]:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            room = db.execute("SELECT * FROM rooms WHERE id=?", (room_id,)).fetchone()
            if room is None:
                raise NotFoundError("Кабинет не найден.")
            department_row(db, room["department_id"])
            slot = db.execute(
                """SELECT s.*,d.clinic_id,d.specialty FROM slots s
                JOIN doctors d ON d.id=s.doctor_id WHERE s.id=?""",
                (slot_id,),
            ).fetchone()
            if slot is None:
                raise NotFoundError("Слот не найден.")
            if slot["clinic_id"] != room["clinic_id"]:
                raise ConflictError("Врач работает в другой поликлинике.")
            if not db.execute(
                "SELECT 1 FROM room_specialties WHERE room_id=? AND specialty_key=?",
                (room_id, slot["specialty"].strip().casefold()),
            ).fetchone():
                raise ConflictError("Кабинет не подходит по специальности.")
            assignment = Assignment(
                room_id=room_id,
                slot_id=slot_id,
                doctor_id=slot["doctor_id"],
                starts_at=slot["starts_at"],
                ends_at=slot["ends_at"],
            )
            if db.execute(
                "SELECT 1 FROM room_assignments WHERE slot_id=? AND room_id=?", (slot_id, room_id)
            ).fetchone():
                return assignment, False
            start, end = local_bounds(slot)
            self._check_conflicts(db, assignment, start.date())
            if (
                end - start != SLOT_DURATION
                or start.minute not in (0, 30)
                or start.second
                or start.microsecond
            ):
                raise ConflictError("Слот не соответствует шагу расписания.")
            hours = db.execute(
                "SELECT * FROM clinic_hours WHERE clinic_id=? AND weekday=?",
                (room["clinic_id"], start.isoweekday()),
            ).fetchone()
            if hours is None:
                raise ConflictError("П4. На этот день не указаны часы работы поликлиники.")
            if not fits(start, end, Hours(**hours)):
                raise ConflictError("П4. Приём выходит за часы работы поликлиники.")
            db.execute(
                "INSERT INTO room_assignments(slot_id,room_id) VALUES (?,?)", (slot_id, room_id)
            )
            return assignment, True

    @staticmethod
    def _check_conflicts(db: sqlite3.Connection, value: Assignment, day: date) -> None:
        # П1 имеет приоритет над П3, даже если повторно выбрали тот же слот.
        overlaps = db.execute(
            """SELECT s.doctor_id,r.room_id FROM room_assignments r
            JOIN slots s ON s.id=r.slot_id
            WHERE (s.doctor_id=? OR r.room_id=?) AND s.starts_at<? AND s.ends_at>?""",
            (value.doctor_id, value.room_id, timestamp(value.ends_at), timestamp(value.starts_at)),
        ).fetchall()
        if any(row["room_id"] != value.room_id for row in overlaps):
            raise ConflictError("П1. Врач уже принимает в другом кабинете в это время.")
        if any(row["doctor_id"] != value.doctor_id for row in overlaps):
            raise ConflictError("П2. В кабинете уже принимает другой врач.")
        if overlaps:
            raise ConflictError("У врача уже есть приём в этом кабинете в это время.")
        if db.execute(
            """SELECT 1 FROM slots s JOIN room_assignments r ON r.slot_id=s.id
            WHERE s.doctor_id=? AND r.room_id<>? AND s.starts_at>=? AND s.starts_at<?""",
            (value.doctor_id, value.room_id, *day_bounds(day)),
        ).fetchone():
            raise ConflictError("П3. На эту дату врачу уже назначен другой кабинет.")

    def get_department(self, department_id: int, day: date) -> DepartmentSchedule:
        with self._connect() as db:
            db.execute("BEGIN")
            department = department_row(db, department_id)
            rooms = {}
            for row in db.execute(
                """SELECT r.id,r.number,x.specialty FROM rooms r
                JOIN room_specialties x ON x.room_id=r.id
                WHERE r.department_id=? ORDER BY r.number_key,x.rowid""",
                (department_id,),
            ):
                rooms.setdefault(
                    row["id"],
                    {
                        "id": row["id"],
                        "number": row["number"],
                        "specialties": [],
                        "assignments": [],
                    },
                )["specialties"].append(row["specialty"])
            for row in db.execute(
                """SELECT a.room_id,a.slot_id,s.doctor_id,d.full_name AS doctor_name,
                s.starts_at,s.ends_at FROM rooms r JOIN room_assignments a ON a.room_id=r.id
                JOIN slots s ON s.id=a.slot_id JOIN doctors d ON d.id=s.doctor_id
                WHERE r.department_id=? AND s.starts_at>=? AND s.starts_at<? ORDER BY s.starts_at""",
                (department_id, *day_bounds(day)),
            ):
                rooms[row["room_id"]]["assignments"].append(DoctorVisit(**dict(row)))
            return DepartmentSchedule(
                **department, rooms=[RoomSchedule(**room) for room in rooms.values()]
            )
