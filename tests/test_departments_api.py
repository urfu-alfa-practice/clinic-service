from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from app.models import LOCAL_TIMEZONE, local_today
from app.repository import ClinicRepository, timestamp

HOURS_URL = "/api/clinics/1/work-hours"
DEPARTMENTS_URL = "/api/clinics/1/departments"


@pytest.fixture
def repository(repository: ClinicRepository) -> ClinicRepository:
    # Подготовить часы и третий слот врача А в точности по документу раунда 2.
    for slot_id in (1, 2, 4):
        slot = repository.get_slot(slot_id)
        with repository._connect() as connection:
            connection.execute(
                "UPDATE slots SET starts_at = ?, ends_at = ? WHERE id = ?",
                (
                    timestamp(slot.starts_at - timedelta(hours=1)),
                    timestamp(slot.ends_at - timedelta(hours=1)),
                    slot_id,
                ),
            )
    start = repository.get_slot(4).ends_at
    with repository._connect() as connection:
        connection.execute(
            "INSERT INTO slots (id, doctor_id, starts_at, ends_at) VALUES (7, 1, ?, ?)",
            (timestamp(start), timestamp(start + timedelta(minutes=30))),
        )
    return repository


@pytest.fixture
def day(repository: ClinicRepository) -> str:
    return repository.get_slot(1).starts_at.astimezone(LOCAL_TIMEZONE).date().isoformat()


def create_department(client: TestClient) -> dict:
    response = client.post(DEPARTMENTS_URL, json={"name": "Общая практика"})
    assert response.status_code == 201
    department = response.json()
    assert response.headers["Location"] == f"/api/departments/{department['id']}"
    return department


def create_room(client: TestClient, department_id: int, number: str) -> dict:
    response = client.post(
        f"/api/departments/{department_id}/rooms",
        json={"number": number, "specialties": ["Терапевт", "Кардиолог"]},
    )
    assert response.status_code == 201
    room = response.json()
    assert response.headers["Location"] == f"/api/rooms/{room['id']}"
    return room


@pytest.fixture
def rooms(client: TestClient) -> tuple[int, int, int]:
    department_id = create_department(client)["id"]
    first = create_room(client, department_id, "101")["id"]
    second = create_room(client, department_id, "102")["id"]
    return department_id, first, second


def view_department(client: TestClient, department_id: int, day: str) -> dict:
    response = client.get(f"/api/departments/{department_id}", params={"date": day})
    assert response.status_code == 200
    return response.json()


def assign_slot(client: TestClient, room_id: int, slot_id: int) -> dict:
    response = client.post(f"/api/rooms/{room_id}/assignments", json={"slot_id": slot_id})
    assert response.status_code == 201
    assignment = response.json()
    assert response.headers["Location"] == f"/api/room-assignments/{assignment['id']}"
    return assignment


def set_hours(client: TestClient, opens_at: str, closes_at: str) -> None:
    hours = {"opens_at": opens_at, "closes_at": closes_at}
    response = client.put(HOURS_URL, json=hours)
    assert response.status_code == 200
    assert response.json() == hours


def assert_assignment_refused(
    client: TestClient, day: str, department_id: int, room_id: int, slot_id: int, message: str
) -> None:
    before = view_department(client, department_id, day)
    slots_query = {"clinic_id": 1, "date": day}
    slots_before = client.get("/api/slots", params=slots_query).json()
    response = client.post(f"/api/rooms/{room_id}/assignments", json={"slot_id": slot_id})
    assert response.status_code == 409
    assert response.json() == {"detail": message}
    assert view_department(client, department_id, day) == before
    assert client.get("/api/slots", params=slots_query).json() == slots_before


def test_s1_add_department_room_and_assign_existing_slot(client: TestClient, day: str) -> None:
    assert client.get(HOURS_URL).json() == {"opens_at": "08:00", "closes_at": "18:00"}
    set_hours(client, "09:00", "17:00")
    department = create_department(client)
    assert client.get(DEPARTMENTS_URL).json() == [department]
    room = create_room(client, department["id"], "101")

    booking = client.post("/api/appointments", json={"patient_id": 1, "slot_id": 1})
    assert booking.status_code == 201
    assignment = assign_slot(client, room["id"], 1)
    assert assignment["doctor_name"] == "Соколова Анна Сергеевна"
    assert assignment["specialty"] == "Терапевт"
    assert assignment["starts_at"] == f"{day}T06:00:00Z"
    assert assignment["ends_at"] == f"{day}T06:30:00Z"
    assert view_department(client, department["id"], day) == department | {
        "date": day,
        "rooms": [room | {"assignments": [assignment]}],
    }
    assert client.get(booking.headers["Location"]).json() == booking.json()
    assert client.get(f"/api/departments/{department['id']}").json()["date"] == (
        local_today().isoformat()
    )


def test_s2_adjacent_slots_at_both_work_hour_boundaries(
    client: TestClient, day: str, rooms: tuple[int, int, int]
) -> None:
    department, first, _ = rooms
    set_hours(client, "09:00", "10:00")
    late = assign_slot(client, first, 4)
    early = assign_slot(client, first, 1)
    view = view_department(client, department, day)
    assert view["rooms"][0]["assignments"] == [early, late]
    assert view["rooms"][1]["assignments"] == []


def test_n1_same_slot_in_two_rooms_prefers_overlap_error(
    client: TestClient, day: str, rooms: tuple[int, int, int]
) -> None:
    department, first, second = rooms
    assign_slot(client, first, 1)
    assert_assignment_refused(
        client, day, department, second, 1, "Врач уже принимает в другом кабинете в это время."
    )


def test_n2_two_doctors_cannot_use_same_room_at_same_time(
    client: TestClient, day: str, rooms: tuple[int, int, int]
) -> None:
    department, first, _ = rooms
    assign_slot(client, first, 1)
    assert_assignment_refused(
        client, day, department, first, 2, "Кабинет уже занят другим врачом в это время."
    )


def test_n3_adjacent_slot_of_same_doctor_cannot_use_other_room(
    client: TestClient, day: str, rooms: tuple[int, int, int]
) -> None:
    department, first, second = rooms
    assign_slot(client, first, 1)
    assert_assignment_refused(
        client, day, department, second, 4, "На эту дату врач уже назначен в другой кабинет."
    )


def test_n4_slot_outside_work_hours(
    client: TestClient, day: str, rooms: tuple[int, int, int]
) -> None:
    department, first, _ = rooms
    set_hours(client, "09:00", "10:00")
    assert_assignment_refused(
        client, day, department, first, 7, "Слот выходит за рабочие часы поликлиники."
    )


def test_n5_cannot_shorten_hours_past_an_assignment(
    client: TestClient, day: str, rooms: tuple[int, int, int]
) -> None:
    department, first, _ = rooms
    set_hours(client, "09:00", "10:30")
    assign_slot(client, first, 7)
    before = view_department(client, department, day)
    response = client.put(HOURS_URL, json={"opens_at": "09:00", "closes_at": "10:00"})
    assert response.status_code == 409
    assert response.json() == {"detail": "Новые часы исключают уже назначенный слот."}
    assert client.get(HOURS_URL).json() == {"opens_at": "09:00", "closes_at": "10:30"}
    assert view_department(client, department, day) == before


def test_concurrent_assignments_cannot_share_room(
    client: TestClient, day: str, rooms: tuple[int, int, int]
) -> None:
    department, first, _ = rooms
    barrier = Barrier(2, timeout=5)

    def request(slot_id: int) -> tuple[int, dict]:
        barrier.wait()
        response = client.post(f"/api/rooms/{first}/assignments", json={"slot_id": slot_id})
        return response.status_code, response.json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        winner, loser = sorted(pool.map(request, (1, 2)))
    assert winner[0] == 201
    assert loser == (409, {"detail": "Кабинет уже занят другим врачом в это время."})
    assert view_department(client, department, day)["rooms"][0]["assignments"] == [winner[1]]


def test_room_specialty_and_clinic_must_match(
    client: TestClient, day: str, rooms: tuple[int, int, int]
) -> None:
    department, first, _ = rooms
    assert_assignment_refused(
        client, day, department, first, 3, "Врач и кабинет относятся к разным поликлиникам."
    )
    response = client.post(
        f"/api/departments/{department}/rooms", json={"number": "103А", "specialties": ["Терапевт"]}
    )
    assert response.status_code == 201
    assert_assignment_refused(
        client,
        day,
        department,
        response.json()["id"],
        2,
        "Специальность врача не входит в специализации кабинета.",
    )


def test_validation_and_uniqueness(client: TestClient, rooms: tuple[int, int, int]) -> None:
    department, first, _ = rooms
    response = client.put(HOURS_URL, json={"opens_at": "09:00", "closes_at": "08:30"})
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "closes_at"]
    response = client.post(DEPARTMENTS_URL, json={"name": " общая ПРАКТИКА "})
    assert response.status_code == 409
    response = client.post(
        f"/api/departments/{department}/rooms",
        json={"number": "103", "specialties": [" Терапевт ", "терапевт"]},
    )
    assert response.status_code == 422
    response = client.post(f"/api/rooms/{first}/assignments", json={"slot_id": 1000})
    assert response.status_code == 404
    assert response.json() == {"detail": "Запрошенная сущность не найдена."}
    assert (
        client.get(
            f"/api/departments/{department}", params={"date": date.min.isoformat()}
        ).status_code
        == 200
    )
