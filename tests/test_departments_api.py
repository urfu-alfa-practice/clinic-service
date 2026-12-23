from datetime import datetime, time, timedelta

import pytest
from fastapi.testclient import TestClient

from app.models import LOCAL_TIMEZONE, local_today
from app.repository import ClinicRepository, timestamp

P1_DETAIL = "Врач не может принимать в разных кабинетах в пересекающееся время."
P2_DETAIL = "В кабинете уже принимает другой врач в это время."
P3_DETAIL = "В течение одной календарной даты врача можно назначить только в один кабинет."
P4_DETAIL = "Слот не укладывается в рабочие часы поликлиники."


def insert_slot(
    repository: ClinicRepository,
    doctor_id: int,
    day,
    hour: int,
    minute: int = 0,
    duration_minutes: int = 30,
) -> int:
    start = datetime.combine(day, time(hour, minute), LOCAL_TIMEZONE)
    with repository._connect() as connection:
        cursor = connection.execute(
            "INSERT INTO slots (doctor_id, starts_at, ends_at) VALUES (?, ?, ?)",
            (
                doctor_id,
                timestamp(start),
                timestamp(start + timedelta(minutes=duration_minutes)),
            ),
        )
        slot_id = cursor.lastrowid
    assert slot_id is not None
    return slot_id


def set_hours(
    client: TestClient, opens_at: str = "09:00", closes_at: str = "18:00", clinic_id: int = 1
) -> dict:
    response = client.put(
        f"/api/clinics/{clinic_id}/working-hours",
        json={"opens_at": opens_at, "closes_at": closes_at},
    )
    assert response.status_code == 200, response.text
    return response.json()


def create_department(client: TestClient, name: str = "Терапевтическое отделение") -> dict:
    response = client.post("/api/clinics/1/departments", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()


def create_room(
    client: TestClient,
    department_id: int,
    name: str = "Кабинет 101",
    specializations: list[str] | None = None,
) -> dict:
    response = client.post(
        f"/api/departments/{department_id}/rooms",
        json={
            "name": name,
            "specializations": specializations or ["Терапевт", "Кардиолог"],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def assign(client: TestClient, room_id: int, slot_id: int):
    return client.post(f"/api/rooms/{room_id}/assignments", json={"slot_id": slot_id})


def local_datetime(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(LOCAL_TIMEZONE)


def test_s1_full_department_flow(client: TestClient, repository: ClinicRepository) -> None:
    day = repository.get_slot(1).starts_at.astimezone(LOCAL_TIMEZONE).date()
    clinics_before = client.get("/api/clinics").json()
    doctors_before = client.get("/api/doctors", params={"clinic_id": 1}).json()
    patients_before = client.get("/api/patients").json()
    appointments_before = client.get("/api/appointments").json()
    slots_params = {"clinic_id": 1, "date": day.isoformat()}
    slots_before = client.get("/api/slots", params=slots_params).json()

    hours = client.put(
        "/api/clinics/1/working-hours", json={"opens_at": "09:00", "closes_at": "18:00"}
    )
    assert hours.status_code == 200
    assert hours.json() == {"clinic_id": 1, "opens_at": "09:00", "closes_at": "18:00"}

    department_response = client.post(
        "/api/clinics/1/departments", json={"name": "  Терапевтическое отделение  "}
    )
    assert department_response.status_code == 201
    department = department_response.json()
    assert department == {
        "id": 1,
        "clinic_id": 1,
        "name": "Терапевтическое отделение",
    }
    assert department_response.headers["location"] == "/api/departments/1"

    listed = client.get("/api/clinics/1/departments")
    assert listed.status_code == 200
    assert listed.json() == [department]

    room_response = client.post(
        "/api/departments/1/rooms",
        json={
            "name": "  Кабинет 101  ",
            "specializations": [" Терапевт ", "Кардиолог"],
        },
    )
    assert room_response.status_code == 201
    room = room_response.json()
    assert room == {
        "id": 1,
        "department_id": 1,
        "name": "Кабинет 101",
        "specializations": ["Терапевт", "Кардиолог"],
    }
    assert room_response.headers["location"] == "/api/departments/1"

    assignment_response = assign(client, 1, 1)
    assert assignment_response.status_code == 201
    assignment = assignment_response.json()
    assert assignment["room_id"] == 1
    assert assignment["doctor_id"] == 1
    assert assignment["slot_id"] == 1
    assert assignment["id"] > 0
    assert assignment_response.headers["location"] == "/api/departments/1"
    slot = next(item for item in slots_before if item["id"] == 1)
    assert assignment["starts_at"] == slot["starts_at"]
    assert assignment["ends_at"] == slot["ends_at"]

    details_response = client.get(department_response.headers["location"])
    assert details_response.status_code == 200
    assert details_response.json() == {
        "id": 1,
        "clinic_id": 1,
        "name": "Терапевтическое отделение",
        "rooms": [
            {
                "id": 1,
                "name": "Кабинет 101",
                "specializations": ["Терапевт", "Кардиолог"],
                "doctors": [
                    {
                        "id": 1,
                        "full_name": "Соколова Анна Сергеевна",
                        "specialty": "Терапевт",
                        "slots": [
                            {
                                "assignment_id": assignment["id"],
                                "slot_id": 1,
                                "starts_at": assignment["starts_at"],
                                "ends_at": assignment["ends_at"],
                            }
                        ],
                    }
                ],
            }
        ],
    }

    assert client.get("/api/clinics").json() == clinics_before
    assert client.get("/api/doctors", params={"clinic_id": 1}).json() == doctors_before
    assert client.get("/api/patients").json() == patients_before
    assert client.get("/api/appointments").json() == appointments_before
    assert client.get("/api/slots", params=slots_params).json() == slots_before


def test_s2_slot_boundaries_fit_working_hours(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = local_today() + timedelta(days=10)
    assert set_hours(client, "09:00", "10:00") == {
        "clinic_id": 1,
        "opens_at": "09:00",
        "closes_at": "10:00",
    }
    department = create_department(client)
    room = create_room(client, department["id"])
    opening_slot = insert_slot(repository, 1, day, 9, 0)
    closing_slot = insert_slot(repository, 1, day, 9, 30)

    first = assign(client, room["id"], opening_slot)
    second = assign(client, room["id"], closing_slot)
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text

    details = client.get(f"/api/departments/{department['id']}").json()
    doctors = details["rooms"][0]["doctors"]
    assert len(doctors) == 1
    slots = doctors[0]["slots"]
    assert [slot["slot_id"] for slot in slots] == [opening_slot, closing_slot]
    first_start = local_datetime(slots[0]["starts_at"])
    first_end = local_datetime(slots[0]["ends_at"])
    second_start = local_datetime(slots[1]["starts_at"])
    second_end = local_datetime(slots[1]["ends_at"])
    assert first_start.strftime("%H:%M") == "09:00"
    assert first_end.strftime("%H:%M") == "09:30"
    assert second_start.strftime("%H:%M") == "09:30"
    assert second_end.strftime("%H:%M") == "10:00"
    assert first_start == datetime.combine(day, time(9, 0), LOCAL_TIMEZONE)
    assert second_end == datetime.combine(day, time(10, 0), LOCAL_TIMEZONE)


def test_n1_same_slot_in_another_room_rejected_by_p1(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = local_today() + timedelta(days=10)
    department = create_department(client)
    room_101 = create_room(client, department["id"], "Кабинет 101")
    room_102 = create_room(client, department["id"], "Кабинет 102")
    slot_id = insert_slot(repository, 1, day, 9, 0)
    first = assign(client, room_101["id"], slot_id)
    assert first.status_code == 201, first.text
    slot_before = repository.get_slot(slot_id)
    details_before = client.get(f"/api/departments/{department['id']}").json()

    response = assign(client, room_102["id"], slot_id)
    assert response.status_code == 409
    assert response.json() == {"detail": P1_DETAIL}
    assert client.get(f"/api/departments/{department['id']}").json() == details_before
    assert repository.get_slot(slot_id) == slot_before
    assert details_before["rooms"][1]["doctors"] == []


def test_assign_rejects_different_overlapping_slots_of_one_doctor_by_p1(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = local_today() + timedelta(days=10)
    department = create_department(client)
    room_101 = create_room(client, department["id"], "Кабинет 101")
    room_102 = create_room(client, department["id"], "Кабинет 102")
    first_slot = insert_slot(repository, 1, day, 10, 0)
    overlapping_slot = insert_slot(repository, 1, day, 10, 15, duration_minutes=30)
    assert assign(client, room_101["id"], first_slot).status_code == 201
    details_before = client.get(f"/api/departments/{department['id']}").json()

    response = assign(client, room_102["id"], overlapping_slot)
    assert response.status_code == 409
    assert response.json() == {"detail": P1_DETAIL}
    assert client.get(f"/api/departments/{department['id']}").json() == details_before


def test_n2_second_doctor_in_same_room_at_same_time_rejected(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = local_today() + timedelta(days=10)
    department = create_department(client)
    room = create_room(client, department["id"])
    first_slot = insert_slot(repository, 1, day, 9, 0)
    second_slot = insert_slot(repository, 2, day, 9, 0)
    first = assign(client, room["id"], first_slot)
    assert first.status_code == 201, first.text
    details_before = client.get(f"/api/departments/{department['id']}").json()
    second_slot_before = repository.get_slot(second_slot)

    response = assign(client, room["id"], second_slot)
    assert response.status_code == 409
    assert response.json() == {"detail": P2_DETAIL}
    assert client.get(f"/api/departments/{department['id']}").json() == details_before
    assert repository.get_slot(second_slot) == second_slot_before


def test_n3_one_doctor_two_rooms_on_same_day_rejected_even_without_overlap(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = local_today() + timedelta(days=10)
    department = create_department(client)
    room_101 = create_room(client, department["id"], "Кабинет 101")
    room_102 = create_room(client, department["id"], "Кабинет 102")
    first_slot = insert_slot(repository, 1, day, 9, 0)
    second_slot = insert_slot(repository, 1, day, 10, 0)
    first = assign(client, room_101["id"], first_slot)
    assert first.status_code == 201, first.text
    details_before = client.get(f"/api/departments/{department['id']}").json()
    second_slot_before = repository.get_slot(second_slot)

    response = assign(client, room_102["id"], second_slot)
    assert response.status_code == 409
    assert response.json() == {"detail": P3_DETAIL}
    assert client.get(f"/api/departments/{department['id']}").json() == details_before
    assert repository.get_slot(second_slot) == second_slot_before


def test_n4_slot_before_clinic_opening_rejected(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = local_today() + timedelta(days=10)
    set_hours(client, "09:00", "18:00")
    department = create_department(client)
    room = create_room(client, department["id"])
    slot_id = insert_slot(repository, 1, day, 8, 30)
    slot_before = repository.get_slot(slot_id)

    response = assign(client, room["id"], slot_id)
    assert response.status_code == 409
    assert response.json() == {"detail": P4_DETAIL}
    assert repository.get_slot(slot_id) == slot_before
    assert client.get(f"/api/departments/{department['id']}").json()["rooms"][0]["doctors"] == []


def test_n5_slot_after_clinic_closing_rejected(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = local_today() + timedelta(days=10)
    set_hours(client, "09:00", "18:00")
    department = create_department(client)
    room = create_room(client, department["id"])
    slot_id = insert_slot(repository, 1, day, 18, 0)
    slot_before = repository.get_slot(slot_id)

    response = assign(client, room["id"], slot_id)
    assert response.status_code == 409
    assert response.json() == {"detail": P4_DETAIL}
    assert repository.get_slot(slot_id) == slot_before
    assert client.get(f"/api/departments/{department['id']}").json()["rooms"][0]["doctors"] == []


def test_p3_uses_moscow_calendar_day(client: TestClient, repository: ClinicRepository) -> None:
    day = local_today() + timedelta(days=10)
    assert set_hours(client, "00:00", "23:30")["opens_at"] == "00:00"
    department = create_department(client)
    first_room = create_room(client, department["id"], "Кабинет 101")
    second_room = create_room(client, department["id"], "Кабинет 102")
    first_slot = insert_slot(repository, 1, day, 0, 0)
    late_slot = insert_slot(repository, 1, day, 23, 0)
    assert assign(client, first_room["id"], first_slot).status_code == 201
    before = client.get(f"/api/departments/{department['id']}").json()

    response = assign(client, second_room["id"], late_slot)
    assert response.status_code == 409
    assert response.json() == {"detail": P3_DETAIL}
    assert client.get(f"/api/departments/{department['id']}").json() == before


def test_missing_entities_and_foreign_clinic_doctor(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = local_today() + timedelta(days=10)
    assert client.put(
        "/api/clinics/999/working-hours",
        json={"opens_at": "09:00", "closes_at": "18:00"},
    ).json() == {"detail": "Поликлиника не найдена."}
    assert client.get("/api/clinics/999/departments").status_code == 404
    assert (
        client.post("/api/clinics/999/departments", json={"name": "Отделение"}).status_code == 404
    )
    assert client.get("/api/departments/999").json() == {"detail": "Отделение не найдено."}
    assert client.post(
        "/api/departments/999/rooms",
        json={"name": "Кабинет", "specializations": ["Терапевт"]},
    ).json() == {"detail": "Отделение не найдено."}

    department = create_department(client)
    room = create_room(client, department["id"])
    assert assign(client, 999, 1).json() == {"detail": "Кабинет не найден."}
    assert assign(client, room["id"], 999).json() == {"detail": "Время приёма не найдено."}

    foreign_slot = insert_slot(repository, 3, day, 10, 0)
    details_before = client.get(f"/api/departments/{department['id']}").json()
    response = assign(client, room["id"], foreign_slot)
    assert response.status_code == 409
    assert response.json() == {
        "detail": "Врач может быть назначен только в кабинет своей поликлиники."
    }
    assert client.get(f"/api/departments/{department['id']}").json() == details_before


def test_duplicate_assignment_is_rejected(client: TestClient, repository: ClinicRepository) -> None:
    day = local_today() + timedelta(days=10)
    department = create_department(client)
    room = create_room(client, department["id"])
    slot_id = insert_slot(repository, 1, day, 11, 0)
    assert assign(client, room["id"], slot_id).status_code == 201
    before = client.get(f"/api/departments/{department['id']}").json()
    response = assign(client, room["id"], slot_id)
    assert response.status_code == 409
    assert response.json() == {"detail": "Слот уже назначен в этот кабинет."}
    assert client.get(f"/api/departments/{department['id']}").json() == before


@pytest.mark.parametrize(
    "payload",
    [
        {"opens_at": "9:00", "closes_at": "18:00"},
        {"opens_at": "09:15", "closes_at": "18:00"},
        {"opens_at": "09:00:00", "closes_at": "18:00"},
        {"opens_at": "24:00", "closes_at": "23:30"},
        {"opens_at": "18:00", "closes_at": "09:00"},
        {"opens_at": "09:00", "closes_at": "09:00"},
        {"opens_at": "09:00"},
        {"opens_at": "09:00", "closes_at": "18:00", "extra": "x"},
    ],
)
def test_invalid_working_hours(client: TestClient, payload: dict) -> None:
    response = client.put("/api/clinics/1/working-hours", json=payload)
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)


@pytest.mark.parametrize(
    "payload",
    [
        {"name": "   "},
        {"name": "x" * 121},
        {"name": "\x00Отделение"},
        {"name": "Отделение", "extra": "x"},
        {},
    ],
)
def test_invalid_department(client: TestClient, payload: dict) -> None:
    response = client.post("/api/clinics/1/departments", json=payload)
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)


@pytest.mark.parametrize(
    "payload",
    [
        {"name": "Кабинет", "specializations": []},
        {"name": "Кабинет", "specializations": ["   "]},
        {"name": "Кабинет", "specializations": ["Терапевт", " Терапевт "]},
        {"name": "Кабинет", "specializations": ["x" * 121]},
        {"name": "Кабинет", "specializations": ["Терапевт", "Терапевт"]},
        {"name": "Кабинет", "specializations": [f"Специализация {index}" for index in range(21)]},
        {"name": "Кабинет"},
        {"name": "   ", "specializations": ["Терапевт"]},
        {"name": "Кабинет", "specializations": ["\x00Терапевт"]},
        {"name": "Кабинет", "specializations": ["Терапевт"], "extra": "x"},
    ],
)
def test_invalid_room(client: TestClient, payload: dict) -> None:
    department = create_department(client)
    response = client.post(f"/api/departments/{department['id']}/rooms", json=payload)
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)


def test_duplicate_department_and_room_names_conflict(client: TestClient) -> None:
    department = create_department(client, "Терапевтическое отделение")
    duplicate_department = client.post(
        "/api/clinics/1/departments", json={"name": "  Терапевтическое отделение  "}
    )
    assert duplicate_department.status_code == 409
    assert duplicate_department.json() == {
        "detail": "Отделение с таким названием уже есть в поликлинике."
    }
    assert len(client.get("/api/clinics/1/departments").json()) == 1

    create_room(client, department["id"], "Кабинет 101")
    duplicate_room = client.post(
        f"/api/departments/{department['id']}/rooms",
        json={"name": "  Кабинет 101  ", "specializations": ["Терапевт"]},
    )
    assert duplicate_room.status_code == 409
    assert duplicate_room.json() == {"detail": "Кабинет с таким названием уже есть в отделении."}
    details = client.get(f"/api/departments/{department['id']}").json()
    assert len(details["rooms"]) == 1


def test_changed_working_hours_keep_old_assignments_and_check_new_ones(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = local_today() + timedelta(days=10)
    set_hours(client, "09:00", "18:00")
    department = create_department(client)
    first_room = create_room(client, department["id"], "Кабинет 101")
    second_room = create_room(client, department["id"], "Кабинет 102")
    first_slot = insert_slot(repository, 1, day, 9, 0)
    second_slot = insert_slot(repository, 2, day, 9, 30)
    first = assign(client, first_room["id"], first_slot)
    assert first.status_code == 201, first.text
    before = client.get(f"/api/departments/{department['id']}").json()

    assert set_hours(client, "10:00", "16:00")["opens_at"] == "10:00"
    details = client.get(f"/api/departments/{department['id']}").json()
    assert details == before
    assert details["rooms"][0]["doctors"][0]["slots"][0]["slot_id"] == first_slot

    response = assign(client, second_room["id"], second_slot)
    assert response.status_code == 409
    assert response.json() == {"detail": P4_DETAIL}
    assert client.get(f"/api/departments/{department['id']}").json() == before


def test_assignment_keeps_patient_appointment_and_allows_past_slot(
    client: TestClient, repository: ClinicRepository, past_appointment: int
) -> None:
    department = create_department(client)
    future_room = create_room(client, department["id"], "Кабинет 101")
    past_room = create_room(client, department["id"], "Кабинет 102")

    booking = client.post("/api/appointments", json={"slot_id": 1, "patient_id": 1})
    assert booking.status_code == 201
    appointment = booking.json()
    assert assign(client, future_room["id"], 1).status_code == 201
    assert client.get(f"/api/appointments/{appointment['id']}").json() == appointment
    cancelled = client.post(f"/api/appointments/{appointment['id']}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"

    past = client.get(f"/api/appointments/{past_appointment}").json()
    assert assign(client, past_room["id"], 5).status_code == 201
    assert client.get(f"/api/appointments/{past_appointment}").json() == past
    completed = client.post(
        f"/api/appointments/{past_appointment}/complete",
        json={"note": "Приём завершён после назначения кабинета."},
    )
    assert completed.status_code == 200
    assert completed.json()["status"] == "completed"
    assert completed.json()["created_at"] == past["created_at"]
    assert completed.json()["note"] == "Приём завершён после назначения кабинета."


def test_get_department_orders_rooms_doctors_and_slots(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = local_today() + timedelta(days=10)
    department = create_department(client)
    first_room = create_room(client, department["id"], "Кабинет 101")
    second_room = create_room(client, department["id"], "Кабинет 102")
    late_for_first_doctor = insert_slot(repository, 1, day, 10, 0)
    early_for_first_doctor = insert_slot(repository, 1, day, 9, 0)
    second_doctor_slot = insert_slot(repository, 2, day, 9, 30)
    assert assign(client, first_room["id"], second_doctor_slot).status_code == 201
    assert assign(client, first_room["id"], late_for_first_doctor).status_code == 201
    assert assign(client, first_room["id"], early_for_first_doctor).status_code == 201

    details = client.get(f"/api/departments/{department['id']}").json()
    assert [room["id"] for room in details["rooms"]] == [
        first_room["id"],
        second_room["id"],
    ]
    doctors = details["rooms"][0]["doctors"]
    assert [doctor["id"] for doctor in doctors] == [2, 1]
    assert [slot["slot_id"] for slot in doctors[1]["slots"]] == [
        early_for_first_doctor,
        late_for_first_doctor,
    ]
    assert len(details["rooms"]) == 2
    assert second_room["id"] == details["rooms"][1]["id"]
