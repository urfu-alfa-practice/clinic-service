"""SQLite и атомарные операции записи. Одно короткое соединение на операцию."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from app.errors import ConflictError, InvalidDataError, NotFoundError
from app.models import (
    LOCAL_TIMEZONE,
    SCHEDULE_START_IN_PAST,
    Appointment,
    AppointmentCreate,
    AppointmentStatus,
    AssignedSlot,
    AssignmentCreate,
    Clinic,
    Department,
    DepartmentCreate,
    DepartmentDetails,
    Doctor,
    LabResult,
    Patient,
    PatientCreate,
    Room,
    RoomAssignment,
    RoomCreate,
    RoomDetails,
    RoomDoctor,
    ScheduleIntervalCreate,
    Slot,
    VisitComplete,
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

DEPARTMENTS_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS clinic_working_hours (
        clinic_id INTEGER PRIMARY KEY REFERENCES clinics(id),
        opens_at TEXT NOT NULL,
        closes_at TEXT NOT NULL,
        CHECK (opens_at < closes_at)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS departments (
        id INTEGER PRIMARY KEY,
        clinic_id INTEGER NOT NULL REFERENCES clinics(id),
        name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 120),
        UNIQUE (clinic_id, name)
    );
    """,
    "CREATE INDEX IF NOT EXISTS departments_by_clinic ON departments (clinic_id);",
    """
    CREATE TABLE IF NOT EXISTS rooms (
        id INTEGER PRIMARY KEY,
        department_id INTEGER NOT NULL REFERENCES departments(id),
        name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 120),
        UNIQUE (department_id, name)
    );
    """,
    "CREATE INDEX IF NOT EXISTS rooms_by_department ON rooms (department_id);",
    """
    CREATE TABLE IF NOT EXISTS room_specialties (
        room_id INTEGER NOT NULL REFERENCES rooms(id),
        specialty TEXT NOT NULL CHECK (length(trim(specialty)) BETWEEN 1 AND 120),
        PRIMARY KEY (room_id, specialty)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS doctor_room_assignments (
        id INTEGER PRIMARY KEY,
        slot_id INTEGER NOT NULL UNIQUE REFERENCES slots(id),
        room_id INTEGER NOT NULL REFERENCES rooms(id),
        created_at TEXT NOT NULL
    );
    """,
    "CREATE INDEX IF NOT EXISTS assignments_by_room ON doctor_room_assignments (room_id);",
    """
    INSERT OR IGNORE INTO clinic_working_hours (clinic_id, opens_at, closes_at)
    SELECT id, '09:00', '18:00' FROM clinics;
    """,
)

WORKING_HOURS_OVERLAP = (
    "Новые рабочие часы не охватывают уже назначенные слоты. Назначения и слоты не изменены."
)
DOCTOR_OVERLAP = "Врач уже назначен в другой кабинет на пересекающееся время."
ROOM_OVERLAP = "В кабинете уже принимает другой врач в это же время."
DOCTOR_TWO_ROOMS = "В течение одной календарной даты врача можно назначить только в один кабинет."


def timestamp(value: datetime) -> str:
    """Единый формат UTC нужен в том числе для сравнения дат в SQLite."""
    return value.astimezone(UTC).isoformat(timespec="seconds")


def parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def fits_working_hours(
    starts_at: datetime, ends_at: datetime, opens_at: str, closes_at: str
) -> bool:
    """Слот целиком лежит в ежедневных московских часах и не переходит через полночь."""
    local_start = starts_at.astimezone(LOCAL_TIMEZONE)
    local_end = ends_at.astimezone(LOCAL_TIMEZONE)
    opens = time.fromisoformat(opens_at)
    closes = time.fromisoformat(closes_at)
    return (
        local_start.date() == local_end.date()
        and local_start.time() >= opens
        and local_end.time() <= closes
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
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version > 3:
                raise RuntimeError("Эта база создана более новой версией приложения.")
            if version == 0:
                # executescript завершает прежнюю транзакцию, поэтому BEGIN входит в скрипт.
                connection.executescript(
                    "\n".join(
                        (
                            "BEGIN IMMEDIATE;",
                            SCHEMA,
                            SCHEDULE_INTERVALS_SCHEMA,
                            *DEPARTMENTS_SCHEMA,
                            "PRAGMA user_version = 3;",
                        )
                    )
                )
                return
            connection.execute("BEGIN IMMEDIATE")
            if version < 2:
                connection.execute(SCHEDULE_INTERVALS_SCHEMA)
                connection.execute("PRAGMA user_version = 2")
            if version < 3:
                for statement in DEPARTMENTS_SCHEMA:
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

    def get_working_hours(self, clinic_id: int) -> WorkingHours:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT c.id AS clinic_id,
                       COALESCE(w.opens_at, '09:00') AS opens_at,
                       COALESCE(w.closes_at, '18:00') AS closes_at
                FROM clinics c
                LEFT JOIN clinic_working_hours w ON w.clinic_id = c.id
                WHERE c.id = ?
                """,
                (clinic_id,),
            ).fetchone()
        if row is None:
            raise NotFoundError("Поликлиника не найдена.")
        return WorkingHours.model_validate(dict(row))

    def set_working_hours(self, clinic_id: int, data: WorkingHoursUpdate) -> WorkingHours:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            clinic = connection.execute(
                "SELECT 1 FROM clinics WHERE id = ?", (clinic_id,)
            ).fetchone()
            if clinic is None:
                raise NotFoundError("Поликлиника не найдена.")
            assigned = connection.execute(
                """
                SELECT s.starts_at, s.ends_at
                FROM doctor_room_assignments a
                JOIN rooms r ON r.id = a.room_id
                JOIN departments d ON d.id = r.department_id
                JOIN slots s ON s.id = a.slot_id
                WHERE d.clinic_id = ?
                """,
                (clinic_id,),
            ).fetchall()
            for slot in assigned:
                if not fits_working_hours(
                    parse_timestamp(slot["starts_at"]),
                    parse_timestamp(slot["ends_at"]),
                    data.opens_at,
                    data.closes_at,
                ):
                    raise ConflictError(WORKING_HOURS_OVERLAP)
            connection.execute(
                """
                INSERT INTO clinic_working_hours (clinic_id, opens_at, closes_at)
                VALUES (?, ?, ?)
                ON CONFLICT (clinic_id) DO UPDATE SET
                    opens_at = excluded.opens_at,
                    closes_at = excluded.closes_at
                """,
                (clinic_id, data.opens_at, data.closes_at),
            )
        return WorkingHours(clinic_id=clinic_id, opens_at=data.opens_at, closes_at=data.closes_at)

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

    def add_department(self, clinic_id: int, data: DepartmentCreate) -> Department:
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
                raise ConflictError(
                    "Отделение с таким названием уже есть в поликлинике. "
                    "Список отделений не изменён."
                )
            cursor = connection.execute(
                "INSERT INTO departments (clinic_id, name) VALUES (?, ?)",
                (clinic_id, data.name),
            )
            department_id = cursor.lastrowid
            assert department_id is not None
        return Department(id=department_id, clinic_id=clinic_id, name=data.name)

    def add_room(self, department_id: int, data: RoomCreate) -> Room:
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
                "SELECT 1 FROM rooms WHERE department_id = ? AND name = ?",
                (department_id, data.name),
            ).fetchone()
            if duplicate is not None:
                raise ConflictError(
                    "Кабинет с таким названием уже есть в отделении. Список кабинетов не изменён."
                )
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
            specialties=list(data.specialties),
        )

    def get_department(self, department_id: int) -> DepartmentDetails:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id, clinic_id, name FROM departments WHERE id = ?", (department_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError("Отделение не найдено.")
            room_rows = connection.execute(
                "SELECT id, department_id, name FROM rooms WHERE department_id = ? ORDER BY id",
                (department_id,),
            ).fetchall()
            specialty_rows = connection.execute(
                """
                SELECT rs.room_id, rs.specialty
                FROM room_specialties rs
                JOIN rooms r ON r.id = rs.room_id
                WHERE r.department_id = ?
                ORDER BY rs.room_id, rs.rowid
                """,
                (department_id,),
            ).fetchall()
            assignment_rows = connection.execute(
                """
                SELECT a.id AS assignment_id, a.slot_id, a.room_id,
                       s.doctor_id, d.full_name, d.specialty, s.starts_at, s.ends_at
                FROM doctor_room_assignments a
                JOIN rooms r ON r.id = a.room_id
                JOIN slots s ON s.id = a.slot_id
                JOIN doctors d ON d.id = s.doctor_id
                WHERE r.department_id = ?
                ORDER BY a.room_id, d.full_name, d.id, s.starts_at, a.id
                """,
                (department_id,),
            ).fetchall()
        specialties: dict[int, list[str]] = {}
        for item in specialty_rows:
            specialties.setdefault(item["room_id"], []).append(item["specialty"])
        doctors: dict[int, dict[int, dict[str, object]]] = {}
        for item in assignment_rows:
            room_doctors = doctors.setdefault(item["room_id"], {})
            doctor = room_doctors.get(item["doctor_id"])
            if doctor is None:
                doctor = {
                    "doctor_id": item["doctor_id"],
                    "full_name": item["full_name"],
                    "specialty": item["specialty"],
                    "slots": [],
                }
                room_doctors[item["doctor_id"]] = doctor
            slots = doctor["slots"]
            assert isinstance(slots, list)
            slots.append(
                AssignedSlot(
                    assignment_id=item["assignment_id"],
                    slot_id=item["slot_id"],
                    starts_at=parse_timestamp(item["starts_at"]),
                    ends_at=parse_timestamp(item["ends_at"]),
                )
            )
        rooms = [
            RoomDetails(
                id=room["id"],
                department_id=room["department_id"],
                name=room["name"],
                specialties=specialties.get(room["id"], []),
                doctors=[
                    RoomDoctor(
                        doctor_id=doctor["doctor_id"],
                        full_name=doctor["full_name"],
                        specialty=doctor["specialty"],
                        slots=doctor["slots"],
                    )
                    for doctor in doctors.get(room["id"], {}).values()
                ],
            )
            for room in room_rows
        ]
        return DepartmentDetails(
            id=row["id"], clinic_id=row["clinic_id"], name=row["name"], rooms=rooms
        )

    def assign_doctor_to_room(self, room_id: int, data: AssignmentCreate) -> RoomAssignment:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            room = connection.execute(
                """
                SELECT r.id AS room_id, r.department_id, d.clinic_id
                FROM rooms r
                JOIN departments d ON d.id = r.department_id
                WHERE r.id = ?
                """,
                (room_id,),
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
                raise NotFoundError("Слот не найден.")
            if doctor["clinic_id"] != room["clinic_id"]:
                raise InvalidDataError(
                    "Врач и кабинет должны относиться к одной поликлинике.", field="doctor_id"
                )
            if slot["doctor_id"] != doctor["id"]:
                raise InvalidDataError("Выбранный слот принадлежит другому врачу.", field="slot_id")
            allowed = connection.execute(
                "SELECT 1 FROM room_specialties WHERE room_id = ? AND specialty = ?",
                (room_id, doctor["specialty"]),
            ).fetchone()
            if allowed is None:
                raise InvalidDataError(
                    "Специальность врача не входит в специализации кабинета.",
                    field="doctor_id",
                )
            existing = connection.execute(
                "SELECT room_id FROM doctor_room_assignments WHERE slot_id = ?",
                (data.slot_id,),
            ).fetchone()
            if existing is not None and existing["room_id"] == room_id:
                raise ConflictError("Слот уже назначен в этот кабинет.")
            overlap = connection.execute(
                """
                SELECT 1 FROM doctor_room_assignments a
                JOIN slots s2 ON s2.id = a.slot_id
                WHERE s2.doctor_id = ? AND a.room_id != ?
                  AND s2.starts_at < ? AND s2.ends_at > ?
                LIMIT 1
                """,
                (doctor["id"], room_id, slot["ends_at"], slot["starts_at"]),
            ).fetchone()
            if overlap is not None:
                raise ConflictError(DOCTOR_OVERLAP)
            room_overlap = connection.execute(
                """
                SELECT 1 FROM doctor_room_assignments a
                JOIN slots s2 ON s2.id = a.slot_id
                WHERE a.room_id = ? AND s2.doctor_id != ?
                  AND s2.starts_at < ? AND s2.ends_at > ?
                LIMIT 1
                """,
                (room_id, doctor["id"], slot["ends_at"], slot["starts_at"]),
            ).fetchone()
            if room_overlap is not None:
                raise ConflictError(ROOM_OVERLAP)
            slot_start = parse_timestamp(slot["starts_at"])
            slot_end = parse_timestamp(slot["ends_at"])
            local_day = slot_start.astimezone(LOCAL_TIMEZONE).date()
            day_start_local = datetime.combine(local_day, time.min, LOCAL_TIMEZONE)
            day_end_local = day_start_local + timedelta(days=1)
            same_day = connection.execute(
                """
                SELECT 1 FROM doctor_room_assignments a
                JOIN slots s2 ON s2.id = a.slot_id
                WHERE s2.doctor_id = ? AND a.room_id != ?
                  AND s2.starts_at >= ? AND s2.starts_at < ?
                LIMIT 1
                """,
                (
                    doctor["id"],
                    room_id,
                    timestamp(day_start_local),
                    timestamp(day_end_local),
                ),
            ).fetchone()
            if same_day is not None:
                raise ConflictError(DOCTOR_TWO_ROOMS)
            hours = connection.execute(
                "SELECT opens_at, closes_at FROM clinic_working_hours WHERE clinic_id = ?",
                (room["clinic_id"],),
            ).fetchone()
            opens_at = hours["opens_at"] if hours is not None else "09:00"
            closes_at = hours["closes_at"] if hours is not None else "18:00"
            if not fits_working_hours(slot_start, slot_end, opens_at, closes_at):
                local_start = slot_start.astimezone(LOCAL_TIMEZONE)
                local_end = slot_end.astimezone(LOCAL_TIMEZONE)
                raise ConflictError(
                    f"Слот {local_start:%H:%M}–{local_end:%H:%M} не укладывается "
                    f"в рабочие часы поликлиники {opens_at}–{closes_at}."
                )
            now = datetime.now(UTC).replace(microsecond=0)
            cursor = connection.execute(
                """
                INSERT INTO doctor_room_assignments (slot_id, room_id, created_at)
                VALUES (?, ?, ?)
                """,
                (data.slot_id, room_id, timestamp(now)),
            )
            assignment_id = cursor.lastrowid
            assert assignment_id is not None
            assignment = RoomAssignment(
                id=assignment_id,
                room_id=room_id,
                department_id=room["department_id"],
                clinic_id=room["clinic_id"],
                doctor_id=doctor["id"],
                doctor_name=doctor["full_name"],
                specialty=doctor["specialty"],
                slot_id=slot["id"],
                starts_at=slot_start,
                ends_at=slot_end,
                created_at=now,
            )
        return assignment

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
                "clinic_working_hours",
                "departments",
                "rooms",
                "room_specialties",
                "doctor_room_assignments",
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
