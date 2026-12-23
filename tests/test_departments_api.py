"""API управления отделениями: сценарии документа и проверки ошибок."""

from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.models import local_today

MOSCOW = timezone(timedelta(hours=3))
P1_MESSAGE = (
    "Врач уже принимает в другом кабинете в пересекающееся время. "
    "Выберите другое время или кабинет."
)
P2_MESSAGE = "В кабинете уже принимает другой врач в это время. Выберите другой кабинет или время."
P3_MESSAGE = (
    "Врача уже назначили в другой кабинет на эту дату. "
    "Один врач может принимать только в одном кабинете в течение календарного дня."
)
P4_MESSAGE = (
    "Слот не укладывается в рабочие часы поликлиники. "
    "Назначение возможно только на слот целиком внутри рабочих часов, "
    "включая границы открытия и закрытия."
)
HOURS_CONFLICT = "Новые рабочие часы не вмещают существующие назначения врачей в кабинеты."


@pytest.fixture
def demo_client(tmp_path: Path) -> Iterator[TestClient]:
    database = tmp_path / "departments.sqlite3"
    with TestClient(create_app(database, demo=True), base_url="http://127.0.0.1") as client:
        yield client


def _local_time(value: str) -> str:
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return moment.astimezone(MOSCOW).strftime("%H:%M")


def _slot_for(
    client: TestClient, day: date, doctor_id: int, local_time: str, *, clinic_id: int = 1
) -> dict:
    response = client.get("/api/slots", params={"clinic_id": clinic_id, "date": day.isoformat()})
    assert response.status_code == 200
    matches = [
        slot
        for slot in response.json()
        if slot["doctor_id"] == doctor_id and _local_time(slot["starts_at"]) == local_time
    ]
    assert len(matches) == 1
    return matches[0]


def _create_department(
    client: TestClient, name: str = "Терапевтическое отделение", *, clinic_id: int = 1
) -> dict:
    response = client.post(f"/api/clinics/{clinic_id}/departments", json={"name": name})
    assert response.status_code == 201
    department = response.json()
    assert response.headers["location"] == f"/api/departments/{department['id']}"
    return department


def _create_room(
    client: TestClient,
    department_id: int,
    number: str = "101",
    specialty: str = "Терапевт",
) -> dict:
    response = client.post(
        f"/api/departments/{department_id}/rooms",
        json={"number": number, "specialty": specialty},
    )
    assert response.status_code == 201
    room = response.json()
    assert response.headers["location"] == f"/api/rooms/{room['id']}"
    return room


def _assign(client: TestClient, room_id: int, slot_id: int):
    return client.post(f"/api/rooms/{room_id}/assignments", json={"slot_id": slot_id})


def test_s1_hours_department_and_room(demo_client: TestClient) -> None:
    """S1: часы поликлиники, отделение, список, кабинет и просмотр структуры."""
    hours = demo_client.put(
        "/api/clinics/1/working-hours", json={"opens_at": "09:00", "closes_at": "15:00"}
    )
    assert hours.status_code == 200
    assert hours.json() == {"clinic_id": 1, "opens_at": "09:00", "closes_at": "15:00"}
    assert demo_client.get("/api/clinics/1/working-hours").json() == hours.json()

    department = _create_department(demo_client)
    assert department == {
        "id": 1,
        "clinic_id": 1,
        "name": "Терапевтическое отделение",
    }
    assert demo_client.get("/api/clinics/1/departments").json() == [department]

    room = _create_room(demo_client, department["id"])
    assert room == {"id": 1, "department_id": 1, "number": "101", "specialty": "Терапевт"}
    assert demo_client.get("/api/rooms/1").json() == {
        **room,
        "assignments": [],
    }
    assert demo_client.get("/api/departments/1").json() == {
        "id": 1,
        "clinic_id": 1,
        "name": "Терапевтическое отделение",
        "rooms": [{"id": 1, "number": "101", "specialty": "Терапевт", "assignments": []}],
    }


def test_s2_assign_doctor_and_view(demo_client: TestClient) -> None:
    """S2: назначение слота врача в кабинет и просмотр назначения, кабинета, отделения."""
    day = local_today() + timedelta(days=1)
    slot = _slot_for(demo_client, day, 1, "09:00")
    assert slot["starts_at"] == f"{day.isoformat()}T06:00:00Z"
    department = _create_department(demo_client)
    room = _create_room(demo_client, department["id"])

    response = _assign(demo_client, room["id"], slot["id"])
    assert response.status_code == 201
    assignment = response.json()
    assert response.headers["location"] == f"/api/assignments/{assignment['id']}"
    assert assignment == {
        "id": assignment["id"],
        "room_id": room["id"],
        "department_id": department["id"],
        "clinic_id": 1,
        "doctor_id": 1,
        "doctor_name": "Соколова Анна Сергеевна",
        "doctor_specialty": "Терапевт",
        "slot_id": slot["id"],
        "starts_at": f"{day.isoformat()}T06:00:00Z",
        "ends_at": f"{day.isoformat()}T06:30:00Z",
    }
    assert demo_client.get(response.headers["location"]).json() == assignment
    assert demo_client.get(f"/api/rooms/{room['id']}").json()["assignments"] == [assignment]
    department_view = demo_client.get(f"/api/departments/{department['id']}").json()
    assert department_view["rooms"][0]["assignments"] == [assignment]
    assert department_view["rooms"][0]["assignments"][0]["doctor_name"] == (
        "Соколова Анна Сергеевна"
    )
    assert demo_client.get("/api/clinics/1/working-hours").json() == {
        "clinic_id": 1,
        "opens_at": "08:00",
        "closes_at": "20:00",
    }


def test_s3_boundary_and_adjacent_slots(demo_client: TestClient) -> None:
    """S3: границы рабочих часов включительно и соседние слоты в одном кабинете."""
    assert (
        demo_client.put(
            "/api/clinics/1/working-hours", json={"opens_at": "09:00", "closes_at": "15:00"}
        ).status_code
        == 200
    )
    day = local_today() + timedelta(days=1)
    department = _create_department(demo_client)
    room = _create_room(demo_client, department["id"])
    first = _slot_for(demo_client, day, 1, "09:00")
    second = _slot_for(demo_client, day, 2, "09:30")
    third = _slot_for(demo_client, day, 1, "14:30")

    for slot in (first, second, third):
        response = _assign(demo_client, room["id"], slot["id"])
        assert response.status_code == 201, response.json()

    department_view = demo_client.get(f"/api/departments/{department['id']}").json()
    assignments = department_view["rooms"][0]["assignments"]
    assert len(assignments) == 3
    assert [item["slot_id"] for item in assignments] == [first["id"], second["id"], third["id"]]
    assert [item["doctor_id"] for item in assignments] == [1, 2, 1]
    assert all(item["room_id"] == room["id"] for item in assignments)


def test_n1_rule_p1_overlap_in_other_room(demo_client: TestClient) -> None:
    """N1 (П1): тот же слот врача в другом кабинете отклоняется с причиной по П1."""
    day = local_today() + timedelta(days=1)
    slot = _slot_for(demo_client, day, 1, "09:00")
    department = _create_department(demo_client)
    room_one = _create_room(demo_client, department["id"], number="101")
    room_two = _create_room(demo_client, department["id"], number="102")
    created = _assign(demo_client, room_one["id"], slot["id"])
    assert created.status_code == 201

    response = _assign(demo_client, room_two["id"], slot["id"])
    assert response.status_code == 409
    assert response.json() == {"detail": P1_MESSAGE}
    assert demo_client.get(f"/api/rooms/{room_two['id']}").json()["assignments"] == []
    assert demo_client.get(f"/api/rooms/{room_one['id']}").json()["assignments"] == [created.json()]
    department_view = demo_client.get(f"/api/departments/{department['id']}").json()
    assert sum(len(room["assignments"]) for room in department_view["rooms"]) == 1


def test_n2_rule_p2_two_doctors_same_room_time(demo_client: TestClient) -> None:
    """N2 (П2): другой врач в том же кабинете в то же время отклоняется."""
    day = local_today() + timedelta(days=1)
    first = _slot_for(demo_client, day, 1, "09:00")
    second = _slot_for(demo_client, day, 2, "09:00")
    department = _create_department(demo_client)
    room = _create_room(demo_client, department["id"])
    created = _assign(demo_client, room["id"], first["id"])
    assert created.status_code == 201

    response = _assign(demo_client, room["id"], second["id"])
    assert response.status_code == 409
    assert response.json() == {"detail": P2_MESSAGE}
    room_view = demo_client.get(f"/api/rooms/{room['id']}").json()
    assert room_view["assignments"] == [created.json()]
    department_view = demo_client.get(f"/api/departments/{department['id']}").json()
    assert all(
        item["doctor_id"] == 1
        for room_item in department_view["rooms"]
        for item in room_item["assignments"]
    )


def test_n3_rule_p3_same_day_other_room(demo_client: TestClient) -> None:
    """N3 (П3): непересекающийся слот того же врача в другой кабинет в ту же дату."""
    day = local_today() + timedelta(days=1)
    first = _slot_for(demo_client, day, 1, "09:00")
    second = _slot_for(demo_client, day, 1, "10:00")
    department = _create_department(demo_client)
    room_one = _create_room(demo_client, department["id"], number="101")
    room_two = _create_room(demo_client, department["id"], number="102")
    created = _assign(demo_client, room_one["id"], first["id"])
    assert created.status_code == 201

    response = _assign(demo_client, room_two["id"], second["id"])
    assert response.status_code == 409
    assert response.json() == {"detail": P3_MESSAGE}
    assert demo_client.get(f"/api/rooms/{room_two['id']}").json()["assignments"] == []
    assert demo_client.get(f"/api/rooms/{room_one['id']}").json()["assignments"] == [created.json()]
    department_view = demo_client.get(f"/api/departments/{department['id']}").json()
    assert sum(len(room["assignments"]) for room in department_view["rooms"]) == 1


def test_n4_rule_p4_outside_working_hours(demo_client: TestClient) -> None:
    """N4 (П4): слоты до открытия и на границе закрытия отклоняются."""
    assert (
        demo_client.put(
            "/api/clinics/1/working-hours", json={"opens_at": "10:00", "closes_at": "14:00"}
        ).status_code
        == 200
    )
    day = local_today() + timedelta(days=1)
    before_open = _slot_for(demo_client, day, 2, "09:30")
    at_close = _slot_for(demo_client, day, 2, "14:00")
    slots_before = demo_client.get(
        "/api/slots", params={"clinic_id": 1, "date": day.isoformat()}
    ).json()
    department = _create_department(demo_client)
    room = _create_room(demo_client, department["id"])

    for slot in (before_open, at_close):
        response = _assign(demo_client, room["id"], slot["id"])
        assert response.status_code == 409
        assert response.json() == {"detail": P4_MESSAGE}

    assert (
        demo_client.get(f"/api/departments/{department['id']}").json()["rooms"][0]["assignments"]
        == []
    )
    assert demo_client.get("/api/clinics/1/working-hours").json() == {
        "clinic_id": 1,
        "opens_at": "10:00",
        "closes_at": "14:00",
    }
    slots_after = demo_client.get(
        "/api/slots", params={"clinic_id": 1, "date": day.isoformat()}
    ).json()
    assert slots_after == slots_before


@pytest.mark.parametrize(
    "payload",
    [
        {"opens_at": "09:15", "closes_at": "15:00"},
        {"opens_at": "9:00", "closes_at": "15:00"},
        {"opens_at": "24:00", "closes_at": "15:00"},
        {"opens_at": "09:00", "closes_at": "24:30"},
        {"opens_at": "15:00", "closes_at": "09:00"},
        {"opens_at": "09:00", "closes_at": "09:00"},
        {"opens_at": "09:00"},
        {"opens_at": "09:00", "closes_at": "15:00", "extra": 1},
        {"opens_at": None, "closes_at": "15:00"},
    ],
)
def test_working_hours_reject_invalid(demo_client: TestClient, payload: dict) -> None:
    response = demo_client.put("/api/clinics/1/working-hours", json=payload)
    assert response.status_code == 422
    assert "detail" in response.json()
    assert demo_client.get("/api/clinics/1/working-hours").json() == {
        "clinic_id": 1,
        "opens_at": "08:00",
        "closes_at": "20:00",
    }


def test_working_hours_missing_clinic_and_limits(demo_client: TestClient) -> None:
    assert demo_client.get("/api/clinics/999/working-hours").json() == {
        "detail": "Поликлиника не найдена."
    }
    assert demo_client.get("/api/clinics/999/working-hours").status_code == 404
    response = demo_client.put(
        "/api/clinics/999/working-hours", json={"opens_at": "09:00", "closes_at": "15:00"}
    )
    assert response.status_code == 404
    assert response.json() == {"detail": "Поликлиника не найдена."}
    assert demo_client.get("/api/clinics/0/working-hours").status_code == 422
    assert demo_client.get("/api/clinics/9223372036854775808/working-hours").status_code == 422


def test_working_hours_change_conflict_with_existing_assignment(
    demo_client: TestClient,
) -> None:
    day = local_today() + timedelta(days=1)
    slot = _slot_for(demo_client, day, 1, "09:00")
    department = _create_department(demo_client)
    room = _create_room(demo_client, department["id"])
    assert _assign(demo_client, room["id"], slot["id"]).status_code == 201

    too_narrow = demo_client.put(
        "/api/clinics/1/working-hours", json={"opens_at": "10:00", "closes_at": "14:00"}
    )
    assert too_narrow.status_code == 409
    assert too_narrow.json() == {"detail": HOURS_CONFLICT}
    assert demo_client.get("/api/clinics/1/working-hours").json() == {
        "clinic_id": 1,
        "opens_at": "08:00",
        "closes_at": "20:00",
    }
    accepted = demo_client.put(
        "/api/clinics/1/working-hours", json={"opens_at": "09:00", "closes_at": "15:00"}
    )
    assert accepted.status_code == 200
    assert accepted.json() == {"clinic_id": 1, "opens_at": "09:00", "closes_at": "15:00"}


def test_department_validation_duplicate_and_missing(demo_client: TestClient) -> None:
    assert demo_client.get("/api/clinics/1/departments").json() == []
    missing = demo_client.get("/api/clinics/999/departments")
    assert missing.status_code == 404
    assert missing.json() == {"detail": "Поликлиника не найдена."}
    assert (
        demo_client.post("/api/clinics/999/departments", json={"name": "Отделение"}).status_code
        == 404
    )
    department = _create_department(demo_client, "  Терапевтическое отделение  ")
    assert department["name"] == "Терапевтическое отделение"
    assert demo_client.get("/api/clinics/1/departments").json() == [department]
    duplicate = demo_client.post(
        "/api/clinics/1/departments", json={"name": "Терапевтическое отделение"}
    )
    assert duplicate.status_code == 409
    assert duplicate.json() == {"detail": "Отделение с таким названием уже есть в поликлинике."}
    for payload in (
        {"name": ""},
        {"name": "   "},
        {"name": "x" * 121},
        {"name": "\x00Отделение"},
        {},
        {"name": "Другое", "extra": 1},
    ):
        response = demo_client.post("/api/clinics/1/departments", json=payload)
        assert response.status_code == 422
        assert "detail" in response.json()
    assert demo_client.get("/api/clinics/1/departments").json() == [department]
    assert demo_client.get("/api/clinics/0/departments").status_code == 422
    assert demo_client.get("/api/departments/999").status_code == 404
    assert demo_client.get("/api/departments/999").json() == {"detail": "Отделение не найдено."}
    assert demo_client.get("/api/departments/0").status_code == 422


def test_room_validation_duplicate_and_missing(demo_client: TestClient) -> None:
    department = _create_department(demo_client)
    room = _create_room(demo_client, department["id"], " 101 ", " Терапевт ")
    assert room["number"] == "101"
    assert room["specialty"] == "Терапевт"
    assert demo_client.get(f"/api/rooms/{room['id']}").json() == {
        **room,
        "assignments": [],
    }
    duplicate = demo_client.post(
        f"/api/departments/{department['id']}/rooms",
        json={"number": "101", "specialty": "Кардиолог"},
    )
    assert duplicate.status_code == 409
    assert duplicate.json() == {"detail": "Кабинет с таким номером уже есть в отделении."}
    second_department = _create_department(demo_client, "Кардиологическое отделение")
    assert (
        _create_room(demo_client, second_department["id"], "101", "Кардиолог")["department_id"]
        == second_department["id"]
    )
    for payload in (
        {"number": "", "specialty": "Терапевт"},
        {"number": "   ", "specialty": "Терапевт"},
        {"number": "102", "specialty": "   "},
        {"number": "x" * 31, "specialty": "Терапевт"},
        {"number": "102", "specialty": "x" * 121},
        {"number": "\x00102", "specialty": "Терапевт"},
        {"number": "102"},
        {"number": "102", "specialty": "Терапевт", "extra": 1},
    ):
        response = demo_client.post(f"/api/departments/{department['id']}/rooms", json=payload)
        assert response.status_code == 422
        assert "detail" in response.json()
    assert demo_client.post(
        "/api/departments/999/rooms", json={"number": "101", "specialty": "Терапевт"}
    ).json() == {"detail": "Отделение не найдено."}
    assert demo_client.get("/api/rooms/999").status_code == 404
    assert demo_client.get("/api/rooms/999").json() == {"detail": "Кабинет не найден."}
    assert demo_client.get("/api/rooms/0").status_code == 422


def test_assignment_validation_conflicts_and_missing(demo_client: TestClient) -> None:
    day = local_today() + timedelta(days=1)
    slot = _slot_for(demo_client, day, 1, "09:00")
    other_clinic_slot = _slot_for(demo_client, day, 3, "09:00", clinic_id=2)
    department = _create_department(demo_client)
    room = _create_room(demo_client, department["id"], number="101")
    second_room = _create_room(demo_client, department["id"], number="102")

    missing_room = _assign(demo_client, 999, slot["id"])
    assert missing_room.status_code == 404
    assert missing_room.json() == {"detail": "Кабинет не найден."}
    missing_slot = _assign(demo_client, room["id"], 999)
    assert missing_slot.status_code == 404
    assert missing_slot.json() == {"detail": "Время приёма не найдено."}
    foreign = _assign(demo_client, room["id"], other_clinic_slot["id"])
    assert foreign.status_code == 409
    assert foreign.json() == {"detail": "Кабинет относится к отделению другой поликлиники."}
    for payload in (
        {"slot_id": 0},
        {"slot_id": 2**63},
        {"slot_id": "abc"},
        {"slot_id": None},
        {},
        {"slot_id": slot["id"], "extra": 1},
    ):
        response = demo_client.post(f"/api/rooms/{room['id']}/assignments", json=payload)
        assert response.status_code == 422
        assert "detail" in response.json()
    assert demo_client.get(f"/api/rooms/{room['id']}").json()["assignments"] == []

    created = _assign(demo_client, room["id"], slot["id"])
    assert created.status_code == 201
    duplicate = _assign(demo_client, room["id"], slot["id"])
    assert duplicate.status_code == 409
    assert duplicate.json() == {"detail": "Слот уже назначен в этот кабинет."}
    other_room = _assign(demo_client, second_room["id"], slot["id"])
    assert other_room.status_code == 409
    assert other_room.json() == {"detail": P1_MESSAGE}
    assert demo_client.get(f"/api/rooms/{second_room['id']}").json()["assignments"] == []
    assert demo_client.get(f"/api/rooms/{room['id']}").json()["assignments"] == [created.json()]
    assert demo_client.get("/api/assignments/999").status_code == 404
    assert demo_client.get("/api/assignments/999").json() == {"detail": "Назначение не найдено."}
    assert demo_client.get("/api/assignments/0").status_code == 422


def test_p3_allows_other_day_and_same_room_has_several_slots(demo_client: TestClient) -> None:
    first_day = local_today() + timedelta(days=1)
    next_day = local_today() + timedelta(days=2)
    morning = _slot_for(demo_client, first_day, 1, "09:00")
    evening = _slot_for(demo_client, first_day, 1, "14:30")
    next_morning = _slot_for(demo_client, next_day, 1, "09:00")
    department = _create_department(demo_client)
    room_one = _create_room(demo_client, department["id"], number="101")
    room_two = _create_room(demo_client, department["id"], number="102")

    assert _assign(demo_client, room_one["id"], morning["id"]).status_code == 201
    assert _assign(demo_client, room_one["id"], evening["id"]).status_code == 201
    assert _assign(demo_client, room_two["id"], next_morning["id"]).status_code == 201
    department_view = demo_client.get(f"/api/departments/{department['id']}").json()
    assert sum(len(room["assignments"]) for room in department_view["rooms"]) == 3
