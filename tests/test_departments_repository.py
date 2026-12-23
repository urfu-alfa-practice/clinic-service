"""Атомарность правил назначения врачей в кабинеты."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Barrier

from app.errors import ConflictError
from app.models import AssignmentCreate, DepartmentCreate, RoomCreate, WorkingHoursUpdate
from app.repository import ClinicRepository, timestamp


def test_demo_population_creates_working_hours(tmp_path: Path) -> None:
    repository = ClinicRepository(tmp_path / "demo.sqlite3")
    repository.initialize()
    assert repository.seed_demo()
    for clinic_id in range(1, 6):
        hours = repository.get_working_hours(clinic_id)
        assert (hours.opens_at, hours.closes_at) == ("09:00", "18:00")
    assert not repository.seed_demo()
    with repository._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM clinic_working_hours").fetchone()[0] == 5


def test_concurrent_room_assignments_allow_only_one_doctor(repository: ClinicRepository) -> None:
    department = repository.add_department(1, DepartmentCreate(name="Терапевтическое отделение"))
    room = repository.add_room(
        department.id, RoomCreate(name="Кабинет 101", specialties=["Терапевт", "Кардиолог"])
    )
    barrier = Barrier(2)

    def assign(pair: tuple[int, int]) -> str:
        doctor_id, slot_id = pair
        barrier.wait(timeout=5)
        try:
            repository.assign_doctor_to_room(
                room.id, AssignmentCreate(doctor_id=doctor_id, slot_id=slot_id)
            )
        except ConflictError:
            return "conflict"
        return "assigned"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(assign, ((1, 1), (2, 2))))
    assert sorted(results) == ["assigned", "conflict"]
    details = repository.get_department(department.id)
    doctors = details.rooms[0].doctors
    assert len(doctors) == 1
    assert len(doctors[0].slots) == 1


def test_concurrent_same_day_assignments_allow_only_one_room(
    repository: ClinicRepository,
) -> None:
    department = repository.add_department(1, DepartmentCreate(name="Терапевтическое отделение"))
    room_one = repository.add_room(
        department.id, RoomCreate(name="Кабинет 101", specialties=["Терапевт"])
    )
    room_two = repository.add_room(
        department.id, RoomCreate(name="Кабинет 102", specialties=["Терапевт"])
    )
    barrier = Barrier(2)

    def assign(pair: tuple[int, int]) -> str:
        room_id, slot_id = pair
        barrier.wait(timeout=5)
        try:
            repository.assign_doctor_to_room(
                room_id, AssignmentCreate(doctor_id=1, slot_id=slot_id)
            )
        except ConflictError:
            return "conflict"
        return "assigned"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(assign, ((room_one.id, 1), (room_two.id, 4))))
    assert sorted(results) == ["assigned", "conflict"]
    details = repository.get_department(department.id)
    assigned_rooms = [room for room in details.rooms if room.doctors]
    assert len(assigned_rooms) == 1
    assert len(assigned_rooms[0].doctors) == 1
    assert len(assigned_rooms[0].doctors[0].slots) == 1


def test_concurrent_overlapping_assignments_of_one_doctor_allow_only_one_room(
    repository: ClinicRepository,
) -> None:
    slot = repository.get_slot(1)
    with repository._connect() as connection:
        cursor = connection.execute(
            "INSERT INTO slots (doctor_id, starts_at, ends_at) VALUES (?, ?, ?)",
            (
                1,
                timestamp(slot.starts_at + timedelta(minutes=15)),
                timestamp(slot.ends_at + timedelta(minutes=15)),
            ),
        )
        assert cursor.lastrowid is not None
        overlapping_slot_id = cursor.lastrowid
    department = repository.add_department(1, DepartmentCreate(name="Терапевтическое отделение"))
    room_one = repository.add_room(
        department.id, RoomCreate(name="Кабинет 101", specialties=["Терапевт"])
    )
    room_two = repository.add_room(
        department.id, RoomCreate(name="Кабинет 102", specialties=["Терапевт"])
    )
    barrier = Barrier(2)

    def assign(pair: tuple[int, int]) -> str:
        room_id, slot_id = pair
        barrier.wait(timeout=5)
        try:
            repository.assign_doctor_to_room(
                room_id, AssignmentCreate(doctor_id=1, slot_id=slot_id)
            )
        except ConflictError:
            return "conflict"
        return "assigned"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(assign, ((room_one.id, slot.id), (room_two.id, overlapping_slot_id)))
        )
    assert sorted(results) == ["assigned", "conflict"]
    details = repository.get_department(department.id)
    assigned_rooms = [room for room in details.rooms if room.doctors]
    assert len(assigned_rooms) == 1
    assert len(assigned_rooms[0].doctors) == 1
    assert len(assigned_rooms[0].doctors[0].slots) == 1


def test_concurrent_working_hours_change_and_assignment_stay_consistent(
    repository: ClinicRepository,
) -> None:
    department = repository.add_department(1, DepartmentCreate(name="Терапевтическое отделение"))
    room = repository.add_room(
        department.id, RoomCreate(name="Кабинет 101", specialties=["Терапевт"])
    )
    barrier = Barrier(2)

    def change_hours() -> str:
        barrier.wait(timeout=5)
        try:
            repository.set_working_hours(1, WorkingHoursUpdate(opens_at="10:30", closes_at="17:00"))
        except ConflictError:
            return "conflict"
        return "ok"

    def assign() -> str:
        barrier.wait(timeout=5)
        try:
            repository.assign_doctor_to_room(room.id, AssignmentCreate(doctor_id=1, slot_id=1))
        except ConflictError:
            return "conflict"
        return "ok"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(change_hours), pool.submit(assign)]
        outcomes = sorted(future.result() for future in results)
    assert outcomes == ["conflict", "ok"]
    hours = repository.get_working_hours(1)
    details = repository.get_department(department.id)
    doctors = details.rooms[0].doctors
    if hours.opens_at == "09:00":
        assert (hours.closes_at, len(doctors)) == ("18:00", 1)
    else:
        assert (hours.opens_at, hours.closes_at) == ("10:30", "17:00")
        assert doctors == []
