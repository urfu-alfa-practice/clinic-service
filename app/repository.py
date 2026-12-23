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
    Assignment,
    Clinic,
    Department,
    DepartmentCreate,
    DepartmentList,
    DepartmentView,
    Doctor,
    Hours,
    LabResult,
    Patient,
    PatientCreate,
    Room,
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


def timestamp(value: datetime) -> str:
    """Единый формат UTC нужен в том числе для сравнения дат в SQLite."""
    return value.astimezone(UTC).isoformat(timespec="seconds")


DEPARTMENT_SCHEMA = (
    """CREATE TABLE clinic_hours (
        clinic_id INTEGER PRIMARY KEY REFERENCES clinics(id),
        opens_at TEXT NOT NULL DEFAULT '08:00',
        closes_at TEXT NOT NULL DEFAULT '20:00' CHECK(opens_at < closes_at))""",
    "INSERT INTO clinic_hours(clinic_id) SELECT id FROM clinics",
    """CREATE TRIGGER init_hours AFTER INSERT ON clinics BEGIN
        INSERT INTO clinic_hours(clinic_id) VALUES (NEW.id); END""",
    """CREATE TABLE departments (
        id INTEGER PRIMARY KEY, clinic_id INTEGER NOT NULL REFERENCES clinics(id),
        name TEXT NOT NULL, name_key TEXT NOT NULL,
        UNIQUE(clinic_id,name_key), UNIQUE(id,clinic_id))""",
    """CREATE TABLE rooms (
        id INTEGER PRIMARY KEY, department_id INTEGER NOT NULL, clinic_id INTEGER NOT NULL,
        number TEXT NOT NULL, number_key TEXT NOT NULL, UNIQUE(clinic_id,number_key),
        FOREIGN KEY(department_id,clinic_id) REFERENCES departments(id,clinic_id))""",
    """CREATE TABLE room_specialties (
        room_id INTEGER NOT NULL REFERENCES rooms(id), specialty TEXT NOT NULL,
        specialty_key TEXT NOT NULL, PRIMARY KEY(room_id,specialty_key))""",
    """CREATE TABLE room_assignments (
        slot_id INTEGER PRIMARY KEY REFERENCES slots(id), room_id INTEGER NOT NULL REFERENCES rooms(id))""",
    "CREATE INDEX assignments_by_room ON room_assignments(room_id)",
)

BUSY_DOCTOR = "Врач в это время принимает в другом кабинете."
BUSY_ROOM = "Кабинет в это время занят другим врачом."
OTHER_ROOM = "Врач уже назначен в другой кабинет на эту дату."
OUTSIDE = "Слот выходит за часы работы поликлиники."


def required_row(db, query, params):
    row = db.execute(query, params).fetchone()
    if row is None:
        raise NotFoundError("Объект не найден.")
    return row


def local_bounds(slot):
    return tuple(
        datetime.fromisoformat(slot[k]).astimezone(LOCAL_TIMEZONE) for k in ("starts_at", "ends_at")
    )


def check_hours(slot, hours: Hours):
    start, end = local_bounds(slot)
    if (
        start.date() != end.date()
        or start.time() < time.fromisoformat(hours.opens_at)
        or end.time() > time.fromisoformat(hours.closes_at)
    ):
        raise ConflictError(OUTSIDE)


def clinic_hours(db, clinic_id):
    return Hours(
        **required_row(
            db, "SELECT opens_at,closes_at FROM clinic_hours WHERE clinic_id=?", (clinic_id,)
        )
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

            if version < 3:
                for statement in DEPARTMENT_SCHEMA:
                    connection.execute(statement)
                connection.execute("PRAGMA user_version = 3")

    def list_departments(self, clinic_id: int):
        with self._connect() as db:
            db.execute("BEGIN")
            hours = clinic_hours(db, clinic_id)
            rows = db.execute(
                "SELECT id,name,clinic_id FROM departments WHERE clinic_id=? ORDER BY name_key",
                (clinic_id,),
            )
            return DepartmentList(hours=hours, departments=[Department(**r) for r in rows])

    def set_hours(self, clinic_id: int, hours: Hours):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            clinic_hours(db, clinic_id)
            for slot in db.execute(
                """SELECT s.starts_at,s.ends_at FROM room_assignments a
                JOIN rooms r ON r.id=a.room_id JOIN slots s ON s.id=a.slot_id
                WHERE r.clinic_id=? AND s.ends_at>?""",
                (clinic_id, timestamp(datetime.now(UTC))),
            ):
                check_hours(slot, hours)
            db.execute(
                "UPDATE clinic_hours SET opens_at=?,closes_at=? WHERE clinic_id=?",
                (hours.opens_at, hours.closes_at, clinic_id),
            )
        return hours

    def create_department(self, clinic_id: int, data: DepartmentCreate):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            clinic_hours(db, clinic_id)
            cur = db.execute(
                """INSERT INTO departments(clinic_id,name,name_key) VALUES(?,?,?)
                ON CONFLICT(clinic_id,name_key) DO NOTHING""",
                (clinic_id, data.name, data.name.casefold()),
            )
            if not cur.rowcount:
                raise ConflictError("Отделение с таким названием уже существует.")
            return Department(id=cur.lastrowid, clinic_id=clinic_id, name=data.name)

    def create_room(self, department_id: int, data: RoomCreate):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            clinic = required_row(
                db, "SELECT clinic_id FROM departments WHERE id=?", (department_id,)
            )[0]
            available = {
                r[0].strip().casefold(): r[0].strip()
                for r in db.execute("SELECT specialty FROM doctors WHERE clinic_id=?", (clinic,))
            }
            keys = [s.casefold() for s in data.specialties]
            if not available.keys() >= set(keys):
                raise ConflictError("В поликлинике нет такой специальности.")
            cur = db.execute(
                """INSERT INTO rooms(department_id,clinic_id,number,number_key) VALUES(?,?,?,?)
                ON CONFLICT(clinic_id,number_key) DO NOTHING""",
                (department_id, clinic, data.number, data.number.casefold()),
            )
            if not cur.rowcount:
                raise ConflictError("Номер кабинета уже занят.")
            db.executemany(
                "INSERT INTO room_specialties(room_id,specialty,specialty_key) VALUES(?,?,?)",
                [(cur.lastrowid, available[k], k) for k in keys],
            )
            return Room(
                id=cur.lastrowid,
                department_id=department_id,
                number=data.number,
                specialties=[available[k] for k in keys],
            )

    def assign_slot(self, room_id: int, slot_id: int):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            clinic = required_row(db, "SELECT clinic_id FROM rooms WHERE id=?", (room_id,))[0]
            slot = required_row(db, SLOT_SELECT + " WHERE s.id=?", (slot_id,))
            if slot["clinic_id"] != clinic:
                raise ConflictError("Врач из другой поликлиники.")
            if not db.execute(
                "SELECT 1 FROM room_specialties WHERE room_id=? AND specialty_key=?",
                (room_id, slot["specialty"].strip().casefold()),
            ).fetchone():
                raise ConflictError("Специальность врача не подходит кабинету.")
            start, end = local_bounds(slot)
            if start <= datetime.now(UTC):
                raise ConflictError("Слот уже начался.")
            # Сначала собираем все конфликты, чтобы порядок строк не влиял на приоритет П1.
            conflicts = set()
            midnight = start.replace(hour=0, minute=0, second=0, microsecond=0)
            rows = db.execute(
                """SELECT a.*,s.doctor_id,s.starts_at,s.ends_at FROM room_assignments a
                JOIN slots s ON s.id=a.slot_id WHERE (a.room_id=? OR s.doctor_id=?)
                AND s.ends_at>? AND s.starts_at<?""",
                (
                    room_id,
                    slot["doctor_id"],
                    timestamp(midnight),
                    timestamp(max(end, midnight + timedelta(days=1))),
                ),
            )
            for row in rows:
                other_start, other_end = local_bounds(row)
                overlaps = other_start < end and start < other_end
                if row["room_id"] == room_id:
                    if row["slot_id"] == slot_id:
                        raise ConflictError("Слот уже назначен в этот кабинет.")
                    if overlaps:
                        conflicts.add(BUSY_ROOM)
                elif overlaps:
                    conflicts.add(BUSY_DOCTOR)
                elif start.date() == other_start.date():
                    conflicts.add(OTHER_ROOM)
            for reason in (BUSY_DOCTOR, BUSY_ROOM, OTHER_ROOM):
                if reason in conflicts:
                    raise ConflictError(reason)
            check_hours(slot, clinic_hours(db, clinic))
            db.execute(
                "INSERT INTO room_assignments(slot_id,room_id) VALUES(?,?)", (slot_id, room_id)
            )
        return Assignment(room_id=room_id, slot_id=slot_id)

    def get_department(self, department_id: int, day: date):
        with self._connect() as db:
            db.execute("BEGIN")
            department = required_row(
                db, "SELECT id,clinic_id,name FROM departments WHERE id=?", (department_id,)
            )
            rooms = {}
            for r in db.execute(
                """SELECT r.id,r.number,rs.specialty FROM rooms r
                JOIN room_specialties rs ON r.id=rs.room_id WHERE r.department_id=? ORDER BY r.number_key,rs.rowid""",
                (department_id,),
            ):
                room = rooms.setdefault(
                    r["id"],
                    dict(
                        id=r["id"],
                        number=r["number"],
                        department_id=department_id,
                        specialties=[],
                        assignments=[],
                    ),
                )
                room["specialties"].append(r["specialty"])
            for row in db.execute(
                """SELECT a.room_id,a.slot_id,s.doctor_id,d.full_name AS doctor_name,
                d.specialty,s.starts_at,s.ends_at FROM rooms r JOIN room_assignments a ON r.id=a.room_id
                JOIN slots s ON s.id=a.slot_id JOIN doctors d ON d.id=s.doctor_id
                WHERE r.department_id=? AND date(s.starts_at,'+3 hours')=? ORDER BY s.starts_at""",
                (department_id, day.isoformat()),
            ):
                rooms[row["room_id"]]["assignments"].append(dict(row))
            return DepartmentView(department=dict(department), date=day, rooms=list(rooms.values()))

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
