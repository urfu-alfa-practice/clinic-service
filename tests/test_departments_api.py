from datetime import timedelta

from fastapi.testclient import TestClient

from app.models import LOCAL_TIMEZONE
from app.repository import ClinicRepository, timestamp


def set_opening_hours(
    client: TestClient, repository: ClinicRepository, *, opens_at: str = "09:00"
) -> None:
    weekday = repository.get_slot(1).starts_at.astimezone(LOCAL_TIMEZONE).weekday()
    days = [
        {
            "weekday": day,
            "intervals": ([{"opens_at": opens_at, "closes_at": "18:00"}] if day == weekday else []),
        }
        for day in range(7)
    ]
    response = client.put("/api/clinics/1/opening-hours", json={"days": days})
    assert response.status_code == 200
    assert len(response.json()["days"]) == 7


def create_department_and_rooms(
    client: TestClient, room_names: tuple[str, ...] = ("101",)
) -> tuple[int, list[int]]:
    department_response = client.post(
        "/api/clinics/1/departments", json={"name": "Терапевтическое отделение"}
    )
    assert department_response.status_code == 201
    department_id = department_response.json()["id"]
    rooms = []
    for name in room_names:
        room_response = client.post(
            f"/api/departments/{department_id}/rooms",
            json={"name": name, "specialties": ["Терапия", "Кардиология"]},
        )
        assert room_response.status_code == 201
        rooms.append(room_response.json()["id"])
    return department_id, rooms


def assignment_rows(repository: ClinicRepository) -> list[tuple[int, int]]:
    with repository._connect() as connection:
        return [
            (row["slot_id"], row["room_id"])
            for row in connection.execute(
                "SELECT slot_id, room_id FROM room_assignments ORDER BY slot_id"
            )
        ]


def test_s1_department_structure_hours_and_room_assignment(
    client: TestClient, repository: ClinicRepository
) -> None:
    set_opening_hours(client, repository)
    _, rooms = create_department_and_rooms(client)
    room_id = rooms[0]

    assigned = client.post(f"/api/rooms/{room_id}/assignments", json={"slot_id": 1})
    assert assigned.status_code == 201
    assert assigned.json()["id"] == assigned.json()["slot_id"] == 1

    structure = client.get("/api/clinics/1/departments")
    assert structure.status_code == 200
    department = structure.json()["departments"][0]
    assert department["name"] == "Терапевтическое отделение"
    assert department["rooms"] == [
        {"id": room_id, "name": "101", "specialties": ["Кардиология", "Терапия"]}
    ]
    assignments = client.get(f"/api/rooms/{room_id}/assignments")
    assert assignments.status_code == 200
    assert assignments.json()[0]["doctor_id"] == 1
    assert assignments.json()[0]["doctor_name"] == "Соколова Анна Сергеевна"

    removed = client.delete("/api/room-assignments/1")
    assert removed.status_code == 200
    assert removed.json() == {"slot_id": 1, "removed": True}
    assert client.get(f"/api/rooms/{room_id}/assignments").json() == []
    assert repository.get_slot(1).id == 1


def test_n1_overlapping_doctor_assignment_returns_p1_without_changes(
    client: TestClient, repository: ClinicRepository
) -> None:
    set_opening_hours(client, repository)
    _, rooms = create_department_and_rooms(client, ("101", "102"))
    assert client.post(f"/api/rooms/{rooms[0]}/assignments", json={"slot_id": 1}).status_code == 201

    original = repository.get_slot(1)
    with repository._connect() as connection:
        connection.execute(
            "INSERT INTO slots (id, doctor_id, starts_at, ends_at) VALUES (?, ?, ?, ?)",
            (
                7,
                original.doctor_id,
                timestamp(original.starts_at + timedelta(minutes=15)),
                timestamp(original.ends_at + timedelta(minutes=15)),
            ),
        )
    before = assignment_rows(repository)

    response = client.post(f"/api/rooms/{rooms[1]}/assignments", json={"slot_id": 7})
    assert response.status_code == 409
    assert response.json()["detail"] == (
        "Врач уже назначен в другой кабинет на пересекающееся время."
    )
    assert assignment_rows(repository) == before == [(1, rooms[0])]
    assert client.get(f"/api/rooms/{rooms[1]}/assignments").json() == []


def test_n2_overlapping_other_doctor_in_room_is_rejected_without_changes(
    client: TestClient, repository: ClinicRepository
) -> None:
    set_opening_hours(client, repository)
    _, rooms = create_department_and_rooms(client)
    room_id = rooms[0]
    assert client.post(f"/api/rooms/{room_id}/assignments", json={"slot_id": 1}).status_code == 201
    before = assignment_rows(repository)

    response = client.post(f"/api/rooms/{room_id}/assignments", json={"slot_id": 2})
    assert response.status_code == 409
    assert response.json()["detail"] == "Кабинет уже занят в это время."
    assert assignment_rows(repository) == before == [(1, room_id)]


def test_n3_same_doctor_other_room_same_date_is_rejected_without_changes(
    client: TestClient, repository: ClinicRepository
) -> None:
    set_opening_hours(client, repository)
    _, rooms = create_department_and_rooms(client, ("101", "102"))
    assert client.post(f"/api/rooms/{rooms[0]}/assignments", json={"slot_id": 1}).status_code == 201
    before = assignment_rows(repository)

    response = client.post(f"/api/rooms/{rooms[1]}/assignments", json={"slot_id": 4})
    assert response.status_code == 409
    assert response.json()["detail"] == "Врач уже назначен в другой кабинет в эту дату."
    assert assignment_rows(repository) == before == [(1, rooms[0])]


def test_n4_slot_outside_opening_hours_is_rejected_without_changes(
    client: TestClient, repository: ClinicRepository
) -> None:
    set_opening_hours(client, repository, opens_at="10:15")
    _, rooms = create_department_and_rooms(client)
    before = assignment_rows(repository)

    response = client.post(f"/api/rooms/{rooms[0]}/assignments", json={"slot_id": 1})
    assert response.status_code == 409
    assert response.json()["detail"] == (
        "Слот целиком должен находиться в часах работы поликлиники."
    )
    assert assignment_rows(repository) == before == []
