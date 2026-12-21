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
    AssignmentCreate,
    AssignmentView,
    Clinic,
    ClinicHours,
    ClinicHoursView,
    Department,
    DepartmentCreate,
    DepartmentView,
    Doctor,
    LabResult,
    Patient,
    PatientCreate,
    Room,
    RoomCreate,
    RoomView,
    ScheduleIntervalCreate,
    Slot,
    VisitComplete,
    local_time,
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

# Версия 3: отделения, кабинеты, назначения и рабочие часы поликлиник.
# По одному выражению: executescript завершает транзакцию, а миграция должна быть атомарной.
DEPARTMENTS_MIGRATION = (
    "ALTER TABLE clinics ADD COLUMN opens_at TEXT",
    "ALTER TABLE clinics ADD COLUMN closes_at TEXT",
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
        UNIQUE (department_id, number)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS room_specializations (
        room_id INTEGER NOT NULL REFERENCES rooms(id),
        specialty TEXT NOT NULL CHECK (length(trim(specialty)) BETWEEN 1 AND 120),
        PRIMARY KEY (room_id, specialty)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS assignments (
        id INTEGER PRIMARY KEY,
        doctor_id INTEGER NOT NULL REFERENCES doctors(id),
        room_id INTEGER NOT NULL REFERENCES rooms(id),
        starts_at TEXT NOT NULL,
        ends_at TEXT NOT NULL CHECK (ends_at > starts_at)
    )
    """,
    "CREATE INDEX IF NOT EXISTS assignments_by_room ON assignments (room_id)",
    "CREATE INDEX IF NOT EXISTS assignments_by_doctor ON assignments (doctor_id)",
)

ROOM_SELECT = """
    SELECT r.id, r.department_id, r.number, a.id AS assignment_id, a.doctor_id,
           d.full_name AS doctor_name, a.starts_at, a.ends_at
    FROM rooms r
    LEFT JOIN assignments a ON a.room_id = r.id AND a.starts_at >= ? AND a.starts_at < ?
    LEFT JOIN doctors d ON d.id = a.doctor_id
    WHERE r.department_id = ?
"""

ASSIGNMENT_SELECT = """
    SELECT a.id, a.doctor_id, a.room_id, d.full_name AS doctor_name, a.starts_at, a.ends_at
    FROM assignments a
    JOIN doctors d ON d.id = a.doctor_id
"""


def timestamp(value: datetime) -> str:
    """Единый формат UTC нужен в том числе для сравнения дат в SQLite."""
    return value.astimezone(UTC).isoformat(timespec="seconds")


def day_bounds(day: date) -> tuple[str, str]:
    """Границы суток по МСК в UTC: назначение относится к дню по началу в МСК."""
    start = datetime.combine(day, time.min, LOCAL_TIMEZONE)
    end = start + timedelta(days=1) if day < date.max else datetime.max.replace(tzinfo=UTC)
    # Московская полночь 01.01.0001 выходит за нижнюю границу datetime в UTC.
    start_utc = start.astimezone(UTC) if day > date.min else datetime.min.replace(tzinfo=UTC)
    return timestamp(start_utc), timestamp(end)


def stored_time(value: str) -> time:
    """Время из базы (UTC) — в МСК."""
    return datetime.fromisoformat(value).astimezone(LOCAL_TIMEZONE).time()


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
                for statement in DEPARTMENTS_MIGRATION:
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
            hours = connection.execute(
                "SELECT opens_at, closes_at FROM clinics WHERE id = ?", (data.clinic_id,)
            ).fetchone()
            # П4: пока часы поликлиники не заданы, ограничения нет.
            if hours["opens_at"] is not None and (
                data.start_time < time.fromisoformat(hours["opens_at"])
                or data.end_time > time.fromisoformat(hours["closes_at"])
            ):
                raise ConflictError("Рабочий интервал выходит за рабочие часы поликлиники.")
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

    # --- Отделения -------------------------------------------------------------------------------

    def set_clinic_hours(self, clinic_id: int, data: ClinicHours) -> ClinicHoursView:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            clinic = connection.execute(
                "SELECT * FROM clinics WHERE id = ?", (clinic_id,)
            ).fetchone()
            if clinic is None:
                raise NotFoundError("Поликлиника не найдена.")
            opens, closes = local_time(data.opens_at), local_time(data.closes_at)
            connection.execute(
                "UPDATE clinics SET opens_at = ?, closes_at = ? WHERE id = ?",
                (opens, closes, clinic_id),
            )
        return ClinicHoursView(
            id=clinic["id"],
            name=clinic["name"],
            address=clinic["address"],
            opens_at=opens,
            closes_at=closes,
        )

    def create_department(self, clinic_id: int, data: DepartmentCreate) -> Department:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            clinic = connection.execute(
                "SELECT 1 FROM clinics WHERE id = ?", (clinic_id,)
            ).fetchone()
            if clinic is None:
                raise NotFoundError("Поликлиника не найдена.")
            try:
                cursor = connection.execute(
                    "INSERT INTO departments (clinic_id, name) VALUES (?, ?)",
                    (clinic_id, data.name),
                )
            except sqlite3.IntegrityError as error:
                # Поликлиника проверена выше, значит нарушена уникальность названия.
                raise ConflictError("Отделение с таким названием уже есть.") from error
            department_id = cursor.lastrowid
            assert department_id is not None
        return self.get_department(department_id)

    def get_department(self, department_id: int) -> Department:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM departments WHERE id = ?", (department_id,)
            ).fetchone()
        if row is None:
            raise NotFoundError("Отделение не найдено.")
        return Department.model_validate(dict(row))

    def list_departments(self, clinic_id: int) -> list[Department]:
        self.get_clinic(clinic_id)
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM departments WHERE clinic_id = ? ORDER BY name, id", (clinic_id,)
            ).fetchall()
        return [Department.model_validate(dict(row)) for row in rows]

    def get_department_view(self, department_id: int, day: date) -> DepartmentView:
        """Отделение с кабинетами и назначениями врачей на день по МСК."""
        start, end = day_bounds(day)
        with self._connect() as connection:
            department = connection.execute(
                "SELECT * FROM departments WHERE id = ?", (department_id,)
            ).fetchone()
            if department is None:
                raise NotFoundError("Отделение не найдено.")
            specializations: dict[int, list[str]] = {}
            for row in connection.execute(
                "SELECT rs.room_id, rs.specialty FROM room_specializations rs"
                " JOIN rooms r ON r.id = rs.room_id WHERE r.department_id = ?"
                " ORDER BY rs.room_id, rs.specialty",
                (department_id,),
            ):
                specializations.setdefault(row["room_id"], []).append(row["specialty"])
            rows = connection.execute(ROOM_SELECT, (start, end, department_id)).fetchall()
        rooms: dict[int, RoomView] = {}
        for row in rows:
            view = rooms.setdefault(
                row["id"],
                RoomView(
                    id=row["id"],
                    number=row["number"],
                    specializations=specializations.get(row["id"], []),
                    assignments=[],
                ),
            )
            if row["assignment_id"] is not None:
                view.assignments.append(
                    AssignmentView(
                        id=row["assignment_id"],
                        doctor_id=row["doctor_id"],
                        full_name=row["doctor_name"],
                        start_time=stored_time(row["starts_at"]),
                        end_time=stored_time(row["ends_at"]),
                    )
                )
        return DepartmentView(
            id=department["id"],
            clinic_id=department["clinic_id"],
            name=department["name"],
            rooms=list(rooms.values()),
        )

    def add_room(self, department_id: int, data: RoomCreate) -> Room:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            department = connection.execute(
                "SELECT 1 FROM departments WHERE id = ?", (department_id,)
            ).fetchone()
            if department is None:
                raise NotFoundError("Отделение не найдено.")
            try:
                cursor = connection.execute(
                    "INSERT INTO rooms (department_id, number) VALUES (?, ?)",
                    (department_id, data.number),
                )
                room_id = cursor.lastrowid
                assert room_id is not None
                connection.executemany(
                    "INSERT INTO room_specializations (room_id, specialty) VALUES (?, ?)",
                    [(room_id, specialty) for specialty in data.specializations],
                )
            except sqlite3.IntegrityError as error:
                raise ConflictError("Кабинет с таким номером уже есть.") from error
        return self.get_room(room_id)

    def get_room(self, room_id: int) -> Room:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
            if row is None:
                raise NotFoundError("Кабинет не найден.")
            specializations = [
                item["specialty"]
                for item in connection.execute(
                    "SELECT specialty FROM room_specializations WHERE room_id = ?"
                    " ORDER BY specialty",
                    (room_id,),
                )
            ]
        return Room(
            id=row["id"],
            department_id=row["department_id"],
            number=row["number"],
            specializations=specializations,
        )

    def list_room_assignments(self, room_id: int, day: date) -> list[AssignmentView]:
        self.get_room(room_id)
        start, end = day_bounds(day)
        with self._connect() as connection:
            rows = connection.execute(
                ASSIGNMENT_SELECT + " WHERE a.room_id = ? AND a.starts_at >= ? AND a.starts_at < ?"
                " ORDER BY a.starts_at, a.id",
                (room_id, start, end),
            ).fetchall()
        return [
            AssignmentView(
                id=row["id"],
                doctor_id=row["doctor_id"],
                full_name=row["doctor_name"],
                start_time=stored_time(row["starts_at"]),
                end_time=stored_time(row["ends_at"]),
            )
            for row in rows
        ]

    def get_assignment(self, assignment_id: int) -> Assignment:
        with self._connect() as connection:
            row = connection.execute(
                ASSIGNMENT_SELECT + " WHERE a.id = ?", (assignment_id,)
            ).fetchone()
        if row is None:
            raise NotFoundError("Назначение не найдено.")
        starts_at = datetime.fromisoformat(row["starts_at"]).astimezone(LOCAL_TIMEZONE)
        return Assignment(
            id=row["id"],
            room_id=row["room_id"],
            doctor_id=row["doctor_id"],
            date=starts_at.date(),
            start_time=starts_at.time(),
            end_time=stored_time(row["ends_at"]),
        )

    def assign_doctor(self, room_id: int, data: AssignmentCreate) -> Assignment:
        with self._connect() as connection:
            # Все проверки и вставка под одной блокировкой: два запроса не займут одно время.
            connection.execute("BEGIN IMMEDIATE")
            room = connection.execute(
                """
                SELECT dep.clinic_id, c.opens_at, c.closes_at
                FROM rooms r
                JOIN departments dep ON dep.id = r.department_id
                JOIN clinics c ON c.id = dep.clinic_id
                WHERE r.id = ?
                """,
                (room_id,),
            ).fetchone()
            if room is None:
                raise NotFoundError("Кабинет не найден.")
            doctor = connection.execute(
                "SELECT clinic_id FROM doctors WHERE id = ?", (data.doctor_id,)
            ).fetchone()
            if doctor is None:
                raise NotFoundError("Врач не найден.")
            # Как и при создании рабочего интервала: врач должен работать в этой поликлинике.
            if doctor["clinic_id"] != room["clinic_id"]:
                raise NotFoundError("Врач работает в другой поликлинике.")
            start, end = timestamp(data.starts_at), timestamp(data.ends_at)
            day_start, day_end = day_bounds(data.day)
            # Отказы проверяются в порядке П1, П2, П3, П4 — называется первое нарушенное правило.
            if connection.execute(
                "SELECT 1 FROM assignments WHERE doctor_id = ? AND starts_at < ? AND ends_at > ?"
                " LIMIT 1",
                (data.doctor_id, end, start),
            ).fetchone():
                raise ConflictError("У врача уже есть назначение на это время.")
            if connection.execute(
                "SELECT 1 FROM assignments WHERE room_id = ? AND starts_at < ? AND ends_at > ?"
                " LIMIT 1",
                (room_id, end, start),
            ).fetchone():
                raise ConflictError("Кабинет занят на это время.")
            if connection.execute(
                "SELECT 1 FROM assignments WHERE doctor_id = ? AND room_id != ?"
                " AND starts_at >= ? AND starts_at < ? LIMIT 1",
                (data.doctor_id, room_id, day_start, day_end),
            ).fetchone():
                raise ConflictError("Врач уже принимает в этот день в другом кабинете.")
            if room["opens_at"] is not None and (
                data.start_time < time.fromisoformat(room["opens_at"])
                or data.end_time > time.fromisoformat(room["closes_at"])
            ):
                raise ConflictError("Время назначения выходит за рабочие часы поликлиники.")
            cursor = connection.execute(
                "INSERT INTO assignments (doctor_id, room_id, starts_at, ends_at) VALUES (?, ?, ?, ?)",
                (data.doctor_id, room_id, start, end),
            )
            assignment_id = cursor.lastrowid
            assert assignment_id is not None
        return self.get_assignment(assignment_id)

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
