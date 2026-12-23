"""SQLite и атомарные операции записи. Одно короткое соединение на операцию."""

import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from itertools import groupby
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
    ClinicDepartments,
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
    clock_time,
    local_today,
    minutes_since_midnight,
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

# Отдельные execute сохраняют транзакцию миграции, начатую в initialize().
DEPARTMENT_SCHEMA = (
    """
    CREATE TABLE clinic_hours (
        clinic_id INTEGER PRIMARY KEY REFERENCES clinics(id),
        opens_minute INTEGER NOT NULL,
        closes_minute INTEGER NOT NULL,
        CHECK (0 <= opens_minute AND opens_minute < closes_minute AND closes_minute < 1440)
    )
    """,
    """
    CREATE TABLE departments (
        id INTEGER PRIMARY KEY,
        clinic_id INTEGER NOT NULL REFERENCES clinics(id),
        name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 120),
        name_key TEXT NOT NULL,
        UNIQUE (clinic_id, name_key),
        UNIQUE (clinic_id, id)
    )
    """,
    """
    CREATE TABLE rooms (
        id INTEGER PRIMARY KEY,
        clinic_id INTEGER NOT NULL,
        department_id INTEGER NOT NULL,
        number TEXT NOT NULL CHECK (length(trim(number)) BETWEEN 1 AND 20),
        number_key TEXT NOT NULL,
        FOREIGN KEY (clinic_id, department_id) REFERENCES departments(clinic_id, id),
        UNIQUE (clinic_id, number_key)
    )
    """,
    """
    CREATE TABLE room_specialties (
        room_id INTEGER NOT NULL REFERENCES rooms(id),
        specialty TEXT NOT NULL CHECK (length(trim(specialty)) BETWEEN 1 AND 120),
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
    "CREATE INDEX assignments_by_room ON room_assignments (room_id)",
)


def timestamp(value: datetime) -> str:
    """Единый формат UTC нужен в том числе для сравнения дат в SQLite."""
    return value.astimezone(UTC).isoformat(timespec="seconds")


def day_bounds(day: date) -> tuple[str, str]:
    """Границы московского дня для запросов к слотам в UTC."""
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
            return self._get_clinic(connection, clinic_id)

    @staticmethod
    def _get_clinic(connection: sqlite3.Connection, clinic_id: int) -> Clinic:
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
                (clinic_id, *day_bounds(day)),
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

    @staticmethod
    def _clinic_hours(connection: sqlite3.Connection, clinic_id: int) -> Hours:
        row = connection.execute(
            "SELECT opens_minute, closes_minute FROM clinic_hours WHERE clinic_id = ?",
            (clinic_id,),
        ).fetchone()
        if row is None:
            return Hours(opens_at="08:00", closes_at="20:00")
        return Hours(
            opens_at=clock_time(row["opens_minute"]), closes_at=clock_time(row["closes_minute"])
        )

    def set_clinic_hours(self, clinic_id: int, hours: Hours) -> Hours:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._get_clinic(connection, clinic_id)
            active = connection.execute(
                """
                SELECT s.starts_at, s.ends_at FROM room_assignments a
                JOIN rooms r ON r.id = a.room_id
                JOIN slots s ON s.id = a.slot_id
                WHERE r.clinic_id = ? AND s.ends_at > ?
                """,
                (clinic_id, timestamp(datetime.now(UTC))),
            )
            for row in active:
                start = datetime.fromisoformat(row["starts_at"])
                end = datetime.fromisoformat(row["ends_at"])
                if not hours.covers(start, end):
                    raise ConflictError("Новые часы не покрывают существующие назначения.")
            connection.execute(
                """
                INSERT INTO clinic_hours (clinic_id, opens_minute, closes_minute) VALUES (?, ?, ?)
                ON CONFLICT (clinic_id) DO UPDATE SET
                    opens_minute = excluded.opens_minute, closes_minute = excluded.closes_minute
                """,
                (
                    clinic_id,
                    minutes_since_midnight(hours.opens_at),
                    minutes_since_midnight(hours.closes_at),
                ),
            )
        return hours

    def create_department(self, clinic_id: int, data: DepartmentCreate) -> Department:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._get_clinic(connection, clinic_id)
            cursor = connection.execute(
                """
                INSERT INTO departments (clinic_id, name, name_key) VALUES (?, ?, ?)
                ON CONFLICT (clinic_id, name_key) DO NOTHING
                """,
                (clinic_id, data.name, data.name.casefold()),
            )
            if not cursor.rowcount:
                raise ConflictError("В поликлинике уже есть отделение с таким названием.")
            assert cursor.lastrowid is not None
            return Department(id=cursor.lastrowid, clinic_id=clinic_id, name=data.name)

    def list_departments(self, clinic_id: int) -> ClinicDepartments:
        with self._connect() as connection:
            connection.execute("BEGIN")
            self._get_clinic(connection, clinic_id)
            rows = connection.execute(
                "SELECT id, clinic_id, name FROM departments WHERE clinic_id = ? ORDER BY id",
                (clinic_id,),
            )
            return ClinicDepartments(
                clinic_id=clinic_id,
                hours=self._clinic_hours(connection, clinic_id),
                departments=[Department.model_validate(dict(row)) for row in rows],
            )

    @staticmethod
    def _get_department(connection: sqlite3.Connection, department_id: int) -> Department:
        row = connection.execute(
            "SELECT id, clinic_id, name FROM departments WHERE id = ?", (department_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError("Отделение не найдено.")
        return Department.model_validate(dict(row))

    def create_room(self, department_id: int, data: RoomCreate) -> Room:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            department = self._get_department(connection, department_id)
            cursor = connection.execute(
                """
                INSERT INTO rooms (clinic_id, department_id, number, number_key) VALUES (?, ?, ?, ?)
                ON CONFLICT (clinic_id, number_key) DO NOTHING
                """,
                (department.clinic_id, department_id, data.number, data.number.casefold()),
            )
            if not cursor.rowcount:
                raise ConflictError("В поликлинике уже есть кабинет с таким номером.")
            room_id = cursor.lastrowid
            assert room_id is not None
            connection.executemany(
                """
                INSERT INTO room_specialties (room_id, specialty, specialty_key) VALUES (?, ?, ?)
                """,
                [(room_id, name, name.casefold()) for name in data.specialties],
            )
            return Room(id=room_id, department_id=department_id, **data.model_dump())

    @staticmethod
    def _check_assignment_conflicts(
        connection: sqlite3.Connection, room_id: int, slot: Slot, hours: Hours
    ) -> None:
        day = slot.starts_at.astimezone(LOCAL_TIMEZONE).date()
        start, end = timestamp(slot.starts_at), timestamp(slot.ends_at)
        # Один запрос на П1 и П3. Пересечение важнее смены кабинета в тот же день.
        other_rooms = connection.execute(
            """
            SELECT s.starts_at < ? AND s.ends_at > ? AS overlaps
            FROM slots s JOIN room_assignments a ON a.slot_id = s.id
            WHERE s.doctor_id = ? AND a.room_id != ?
                AND s.starts_at >= ? AND s.starts_at < ?
            """,
            (end, start, slot.doctor_id, room_id, *day_bounds(day)),
        ).fetchall()
        if any(row["overlaps"] for row in other_rooms):
            raise ConflictError("Врач уже принимает в другом кабинете в это время.")
        occupied = connection.execute(
            """
            SELECT 1 FROM room_assignments a JOIN slots s ON s.id = a.slot_id
            WHERE a.room_id = ? AND s.doctor_id != ?
                AND s.starts_at < ? AND s.ends_at > ? LIMIT 1
            """,
            (room_id, slot.doctor_id, end, start),
        ).fetchone()
        if occupied:
            raise ConflictError("В это время в кабинете принимает другой врач.")
        if other_rooms:
            raise ConflictError("На эту дату врач уже назначен в другой кабинет.")
        if not hours.covers(slot.starts_at, slot.ends_at):
            raise ConflictError("Слот выходит за рабочие часы поликлиники.")

    def assign_slot_to_room(self, room_id: int, slot_id: int) -> tuple[int, Assignment]:
        """Возвращает отделение для ссылки на карточку и само назначение."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            room = connection.execute(
                "SELECT department_id, clinic_id FROM rooms WHERE id = ?", (room_id,)
            ).fetchone()
            if room is None:
                raise NotFoundError("Кабинет не найден.")
            slot = self._get_slot(connection, slot_id)
            if slot.clinic_id != room["clinic_id"]:
                raise ConflictError("Врач и кабинет относятся к разным поликлиникам.")
            specialty = connection.execute(
                "SELECT 1 FROM room_specialties WHERE room_id = ? AND specialty_key = ?",
                (room_id, slot.specialty.strip().casefold()),
            ).fetchone()
            if specialty is None:
                raise ConflictError("Специальность врача не входит в специализации кабинета.")
            if slot.starts_at <= datetime.now(UTC):
                raise ConflictError("Приём уже начался или завершился.")
            if not slot.fits_schedule_grid():
                raise ConflictError("Слот не соответствует получасовой сетке одной даты по МСК.")

            hours = self._clinic_hours(connection, slot.clinic_id)
            self._check_assignment_conflicts(connection, room_id, slot, hours)
            cursor = connection.execute(
                """
                INSERT INTO room_assignments (slot_id, room_id) VALUES (?, ?)
                ON CONFLICT (slot_id) DO NOTHING
                """,
                (slot_id, room_id),
            )
            if not cursor.rowcount:
                raise ConflictError("Этот слот уже назначен в данный кабинет.")
            return room["department_id"], Assignment(
                slot_id=slot.id,
                room_id=room_id,
                doctor_id=slot.doctor_id,
                doctor_name=slot.doctor_name,
                specialty=slot.specialty,
                starts_at=slot.starts_at,
                ends_at=slot.ends_at,
            )

    def get_department(self, department_id: int, day: date) -> DepartmentView:
        with self._connect() as connection:
            # Один снимок данных для всех кабинетов, включая кабинеты без назначений.
            connection.execute("BEGIN")
            department = self._get_department(connection, department_id)
            rows = connection.execute(
                """
                SELECT a.room_id, a.slot_id, s.doctor_id, s.starts_at, s.ends_at,
                       d.full_name AS doctor_name, d.specialty
                FROM rooms r
                JOIN room_assignments a ON a.room_id = r.id
                JOIN slots s ON s.id = a.slot_id
                JOIN doctors d ON d.id = s.doctor_id
                WHERE r.department_id = ? AND s.starts_at >= ? AND s.starts_at < ?
                ORDER BY s.starts_at, s.id
                """,
                (department_id, *day_bounds(day)),
            )
            assignments: dict[int, list[Assignment]] = defaultdict(list)
            for row in rows:
                assignments[row["room_id"]].append(Assignment.model_validate(dict(row)))

            specialties = connection.execute(
                """
                SELECT r.id, r.number, rs.specialty FROM rooms r
                JOIN room_specialties rs ON rs.room_id = r.id
                WHERE r.department_id = ? ORDER BY r.id, rs.rowid
                """,
                (department_id,),
            )
            rooms = [
                RoomView(
                    id=room_id,
                    department_id=department_id,
                    number=number,
                    specialties=[row["specialty"] for row in group],
                    assignments=assignments[room_id],
                )
                for (room_id, number), group in groupby(
                    specialties, key=lambda row: (row["id"], row["number"])
                )
            ]
            return DepartmentView(**department.model_dump(), date=day, rooms=rooms)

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
            slot = self._get_slot(connection, data.slot_id)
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
