"""Сценарии документа проектирования «Управление отделениями»."""

from datetime import datetime, time, timedelta

from fastapi.testclient import TestClient

from app.models import LOCAL_TIMEZONE, local_today
from app.repository import ClinicRepository, timestamp


def create_department(
    client: TestClient, clinic_id: int = 1, name: str = "Терапевтическое отделение"
) -> dict:
    response = client.post(f"/api/clinics/{clinic_id}/departments", json={"name": name})
    assert response.status_code == 201
    return response.json()


def create_room(
    client: TestClient,
    department_id: int,
    *,
    name: str = "Кабинет 101",
    specialties: tuple[str, ...] = ("Терапевт",),
) -> dict:
    response = client.post(
        f"/api/departments/{department_id}/rooms",
        json={"name": name, "specialties": list(specialties)},
    )
    assert response.status_code == 201
    return response.json()


def add_slot(
    repository: ClinicRepository,
    doctor_id: int,
    day,
    hour: int,
    minute: int,
    *,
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
        assert cursor.lastrowid is not None
        return cursor.lastrowid


def test_s1_set_and_get_working_hours(client: TestClient) -> None:
    """S1: администратор задаёт рабочие часы поликлиники и читает их."""
    response = client.put(
        "/api/clinics/1/working-hours", json={"opens_at": "09:00", "closes_at": "18:00"}
    )
    assert response.status_code == 200
    assert response.json() == {"clinic_id": 1, "opens_at": "09:00", "closes_at": "18:00"}
    response = client.get("/api/clinics/1/working-hours")
    assert response.status_code == 200
    assert response.json() == {"clinic_id": 1, "opens_at": "09:00", "closes_at": "18:00"}


def test_s2_add_and_list_departments(client: TestClient) -> None:
    """S2: администратор добавляет отделение и видит его в списке поликлиники."""
    response = client.post(
        "/api/clinics/1/departments", json={"name": "  Терапевтическое отделение  "}
    )
    assert response.status_code == 201
    department = response.json()
    assert department["clinic_id"] == 1
    assert department["name"] == "Терапевтическое отделение"
    assert response.headers["location"] == f"/api/departments/{department['id']}"
    listing = client.get("/api/clinics/1/departments")
    assert listing.status_code == 200
    assert listing.json() == [department]
    assert client.get("/api/clinics/2/departments").json() == []


def test_s3_add_room_with_specialties(client: TestClient) -> None:
    """S3: администратор добавляет кабинет с несколькими специализациями."""
    department = create_department(client)
    response = client.post(
        f"/api/departments/{department['id']}/rooms",
        json={"name": "Кабинет 101", "specialties": ["Терапевт", "Кардиолог"]},
    )
    assert response.status_code == 201
    room = response.json()
    assert room["department_id"] == department["id"]
    assert room["name"] == "Кабинет 101"
    assert room["specialties"] == ["Терапевт", "Кардиолог"]
    assert response.headers["location"] == f"/api/rooms/{room['id']}"
    details = client.get(f"/api/departments/{department['id']}").json()
    assert details["rooms"][0]["specialties"] == ["Терапевт", "Кардиолог"]


def test_s4_assign_doctor_to_room_keeps_slot_and_appointment(
    client: TestClient, repository: ClinicRepository
) -> None:
    """S4: врач назначен в кабинет на свой слот, слот и запись пациента не изменились."""
    day = local_today() + timedelta(days=5)
    slot_id = add_slot(repository, 1, day, 9, 0)
    department = create_department(client)
    room = create_room(client, department["id"], specialties=("Терапевт",))
    booking = client.post("/api/appointments", json={"slot_id": slot_id, "patient_id": 1})
    assert booking.status_code == 201
    appointment = booking.json()
    slots_before = client.get("/api/slots", params={"clinic_id": 1, "date": day.isoformat()}).json()
    slot_before = next(slot for slot in slots_before if slot["id"] == slot_id)

    response = client.post(
        f"/api/rooms/{room['id']}/assignments", json={"doctor_id": 1, "slot_id": slot_id}
    )
    assert response.status_code == 201
    assignment = response.json()
    assert response.headers["location"] == f"/api/room-assignments/{assignment['id']}"
    assert assignment["room_id"] == room["id"]
    assert assignment["department_id"] == department["id"]
    assert assignment["clinic_id"] == 1
    assert assignment["doctor_id"] == 1
    assert assignment["doctor_name"] == "Соколова Анна Сергеевна"
    assert assignment["specialty"] == "Терапевт"
    assert assignment["slot_id"] == slot_id
    assert assignment["starts_at"] == slot_before["starts_at"]
    assert assignment["ends_at"] == slot_before["ends_at"]
    local_start = datetime.fromisoformat(assignment["starts_at"]).astimezone(LOCAL_TIMEZONE)
    local_end = datetime.fromisoformat(assignment["ends_at"]).astimezone(LOCAL_TIMEZONE)
    assert (local_start.strftime("%H:%M"), local_end.strftime("%H:%M")) == ("09:00", "09:30")
    assert client.get(f"/api/appointments/{appointment['id']}").json() == appointment
    assert (
        client.get("/api/slots", params={"clinic_id": 1, "date": day.isoformat()}).json()
        == slots_before
    )


def test_s5_department_shows_rooms_and_doctors(
    client: TestClient, repository: ClinicRepository
) -> None:
    """S5: отделение показывает кабинеты, специализации, врачей и их слоты."""
    day = local_today() + timedelta(days=5)
    slot_id = add_slot(repository, 1, day, 9, 0)
    department = create_department(client)
    room = create_room(client, department["id"], specialties=("Терапевт", "Кардиолог"))
    assignment = client.post(
        f"/api/rooms/{room['id']}/assignments", json={"doctor_id": 1, "slot_id": slot_id}
    )
    assert assignment.status_code == 201
    response = client.get(f"/api/departments/{department['id']}")
    assert response.status_code == 200
    details = response.json()
    assert details["id"] == department["id"]
    assert details["clinic_id"] == 1
    assert details["name"] == "Терапевтическое отделение"
    assert len(details["rooms"]) == 1
    room_details = details["rooms"][0]
    assert room_details["id"] == room["id"]
    assert room_details["name"] == "Кабинет 101"
    assert room_details["specialties"] == ["Терапевт", "Кардиолог"]
    assert len(room_details["doctors"]) == 1
    doctor = room_details["doctors"][0]
    assert doctor["doctor_id"] == 1
    assert doctor["full_name"] == "Соколова Анна Сергеевна"
    assert doctor["specialty"] == "Терапевт"
    assert [slot["slot_id"] for slot in doctor["slots"]] == [slot_id]
    assert doctor["slots"][0]["assignment_id"] == assignment.json()["id"]
    slot = doctor["slots"][0]
    local_start = datetime.fromisoformat(slot["starts_at"]).astimezone(LOCAL_TIMEZONE)
    local_end = datetime.fromisoformat(slot["ends_at"]).astimezone(LOCAL_TIMEZONE)
    assert (local_start.strftime("%H:%M"), local_end.strftime("%H:%M")) == ("09:00", "09:30")


def test_s6_working_hours_boundaries_are_allowed(
    client: TestClient, repository: ClinicRepository
) -> None:
    """S6 (П4): слот может начинаться при открытии и заканчиваться при закрытии."""
    day = local_today() + timedelta(days=5)
    assert (
        client.put(
            "/api/clinics/1/working-hours", json={"opens_at": "09:00", "closes_at": "18:00"}
        ).status_code
        == 200
    )
    department = create_department(client)
    room = create_room(client, department["id"], specialties=("Терапевт", "Кардиолог"))
    first = add_slot(repository, 1, day, 9, 0)
    second = add_slot(repository, 2, day, 17, 30)
    assert (
        client.post(
            f"/api/rooms/{room['id']}/assignments",
            json={"doctor_id": 1, "slot_id": first},
        ).status_code
        == 201
    )
    assert (
        client.post(
            f"/api/rooms/{room['id']}/assignments",
            json={"doctor_id": 2, "slot_id": second},
        ).status_code
        == 201
    )
    details = client.get(f"/api/departments/{department['id']}").json()
    assert {doctor["doctor_id"] for doctor in details["rooms"][0]["doctors"]} == {1, 2}


def test_s7_adjacent_slots_in_one_room_are_allowed(
    client: TestClient, repository: ClinicRepository
) -> None:
    """S7 (П2): соседние слоты разных врачей в одном кабинете не пересекаются."""
    day = local_today() + timedelta(days=5)
    department = create_department(client)
    room = create_room(client, department["id"], specialties=("Терапевт", "Кардиолог"))
    first = add_slot(repository, 1, day, 9, 0)
    second = add_slot(repository, 2, day, 9, 30)
    assert (
        client.post(
            f"/api/rooms/{room['id']}/assignments",
            json={"doctor_id": 1, "slot_id": first},
        ).status_code
        == 201
    )
    assert (
        client.post(
            f"/api/rooms/{room['id']}/assignments",
            json={"doctor_id": 2, "slot_id": second},
        ).status_code
        == 201
    )
    details = client.get(f"/api/departments/{department['id']}").json()
    assert {doctor["doctor_id"] for doctor in details["rooms"][0]["doctors"]} == {1, 2}


def test_n1_doctor_cannot_work_in_two_rooms_at_overlapping_time(
    client: TestClient, repository: ClinicRepository
) -> None:
    """N1 (П1): при одновременном нарушении П1 и П3 возвращается причина П1."""
    day = local_today() + timedelta(days=5)
    slot_id = add_slot(repository, 1, day, 9, 0)
    department = create_department(client)
    room_one = create_room(client, department["id"], name="Кабинет 101")
    room_two = create_room(client, department["id"], name="Кабинет 102")
    first = client.post(
        f"/api/rooms/{room_one['id']}/assignments", json={"doctor_id": 1, "slot_id": slot_id}
    )
    assert first.status_code == 201
    before = client.get(f"/api/departments/{department['id']}").json()
    response = client.post(
        f"/api/rooms/{room_two['id']}/assignments", json={"doctor_id": 1, "slot_id": slot_id}
    )
    assert response.status_code == 409
    assert response.json() == {
        "detail": "Врач уже назначен в другой кабинет на пересекающееся время."
    }
    after = client.get(f"/api/departments/{department['id']}").json()
    assert after == before
    rooms = {room["id"]: room for room in after["rooms"]}
    assert rooms[room_one["id"]]["doctors"][0]["slots"][0]["slot_id"] == slot_id
    assert rooms[room_two["id"]]["doctors"] == []


def test_n2_room_cannot_host_two_doctors_simultaneously(
    client: TestClient, repository: ClinicRepository
) -> None:
    """N2 (П2): в одном кабинете одновременно не могут принимать два врача."""
    day = local_today() + timedelta(days=5)
    first_slot = add_slot(repository, 1, day, 9, 0)
    second_slot = add_slot(repository, 2, day, 9, 0)
    department = create_department(client)
    room = create_room(client, department["id"], specialties=("Терапевт", "Кардиолог"))
    first = client.post(
        f"/api/rooms/{room['id']}/assignments", json={"doctor_id": 1, "slot_id": first_slot}
    )
    assert first.status_code == 201
    before = client.get(f"/api/departments/{department['id']}").json()
    response = client.post(
        f"/api/rooms/{room['id']}/assignments", json={"doctor_id": 2, "slot_id": second_slot}
    )
    assert response.status_code == 409
    assert response.json() == {"detail": "В кабинете уже принимает другой врач в это же время."}
    after = client.get(f"/api/departments/{department['id']}").json()
    assert after == before
    assert [doctor["doctor_id"] for doctor in after["rooms"][0]["doctors"]] == [1]


def test_n3_doctor_cannot_be_assigned_to_two_rooms_on_same_day(
    client: TestClient, repository: ClinicRepository
) -> None:
    """N3 (П3): в течение одной даты врач принимает только в одном кабинете."""
    day = local_today() + timedelta(days=5)
    morning_slot = add_slot(repository, 1, day, 9, 0)
    afternoon_slot = add_slot(repository, 1, day, 14, 0)
    department = create_department(client)
    room_one = create_room(client, department["id"], name="Кабинет 101")
    room_two = create_room(client, department["id"], name="Кабинет 102")
    first = client.post(
        f"/api/rooms/{room_one['id']}/assignments", json={"doctor_id": 1, "slot_id": morning_slot}
    )
    assert first.status_code == 201
    before = client.get(f"/api/departments/{department['id']}").json()
    response = client.post(
        f"/api/rooms/{room_two['id']}/assignments",
        json={"doctor_id": 1, "slot_id": afternoon_slot},
    )
    assert response.status_code == 409
    assert response.json() == {
        "detail": "В течение одной календарной даты врача можно назначить только в один кабинет."
    }
    after = client.get(f"/api/departments/{department['id']}").json()
    assert after == before
    rooms = {room["id"]: room for room in after["rooms"]}
    assert rooms[room_one["id"]]["doctors"][0]["slots"][0]["slot_id"] == morning_slot
    assert rooms[room_two["id"]]["doctors"] == []


def test_n4_slot_before_opening_rejected(client: TestClient, repository: ClinicRepository) -> None:
    """N4 (П4): слот, начинающийся до открытия, отклоняется без изменения данных."""
    day = local_today() + timedelta(days=5)
    assert (
        client.put(
            "/api/clinics/1/working-hours", json={"opens_at": "09:00", "closes_at": "18:00"}
        ).status_code
        == 200
    )
    department = create_department(client)
    room = create_room(client, department["id"])
    slot_id = add_slot(repository, 1, day, 8, 30)
    booking = client.post("/api/appointments", json={"slot_id": slot_id, "patient_id": 1})
    assert booking.status_code == 201
    appointment = booking.json()
    before = client.get(f"/api/departments/{department['id']}").json()
    response = client.post(
        f"/api/rooms/{room['id']}/assignments", json={"doctor_id": 1, "slot_id": slot_id}
    )
    assert response.status_code == 409
    assert response.json() == {
        "detail": "Слот 08:30–09:00 не укладывается в рабочие часы поликлиники 09:00–18:00."
    }
    assert client.get(f"/api/departments/{department['id']}").json() == before
    assert client.get(f"/api/appointments/{appointment['id']}").json() == appointment
    slots = client.get("/api/slots", params={"clinic_id": 1, "date": day.isoformat()}).json()
    slot = next(item for item in slots if item["id"] == slot_id)
    assert slot["appointment_id"] == appointment["id"]
    assert slot["is_available"] is False


def test_n5_slot_after_closing_rejected(client: TestClient, repository: ClinicRepository) -> None:
    """N5 (П4): слот, заканчивающийся после закрытия, отклоняется."""
    day = local_today() + timedelta(days=5)
    assert (
        client.put(
            "/api/clinics/1/working-hours", json={"opens_at": "09:00", "closes_at": "18:00"}
        ).status_code
        == 200
    )
    department = create_department(client)
    room = create_room(client, department["id"])
    slot_id = add_slot(repository, 1, day, 17, 30, duration_minutes=60)
    booking = client.post("/api/appointments", json={"slot_id": slot_id, "patient_id": 1})
    assert booking.status_code == 201
    appointment = booking.json()
    before = client.get(f"/api/departments/{department['id']}").json()
    slots_before = client.get("/api/slots", params={"clinic_id": 1, "date": day.isoformat()}).json()
    response = client.post(
        f"/api/rooms/{room['id']}/assignments", json={"doctor_id": 1, "slot_id": slot_id}
    )
    assert response.status_code == 409
    assert response.json() == {
        "detail": "Слот 17:30–18:30 не укладывается в рабочие часы поликлиники 09:00–18:00."
    }
    assert client.get(f"/api/departments/{department['id']}").json() == before
    assert client.get(f"/api/appointments/{appointment['id']}").json() == appointment
    assert (
        client.get("/api/slots", params={"clinic_id": 1, "date": day.isoformat()}).json()
        == slots_before
    )
    slot = next(
        item
        for item in client.get(
            "/api/slots", params={"clinic_id": 1, "date": day.isoformat()}
        ).json()
        if item["id"] == slot_id
    )
    assert slot["appointment_id"] == appointment["id"]
    assert slot["is_available"] is False


def test_n6_narrowing_working_hours_rejected_when_assignment_exists(
    client: TestClient, repository: ClinicRepository
) -> None:
    """N6: нельзя сузить часы, если существующее назначение перестанет в них влезать."""
    day = local_today() + timedelta(days=5)
    assert (
        client.put(
            "/api/clinics/1/working-hours", json={"opens_at": "09:00", "closes_at": "18:00"}
        ).status_code
        == 200
    )
    department = create_department(client)
    room = create_room(client, department["id"])
    slot_id = add_slot(repository, 1, day, 9, 0)
    assert (
        client.post(
            f"/api/rooms/{room['id']}/assignments", json={"doctor_id": 1, "slot_id": slot_id}
        ).status_code
        == 201
    )
    department_before = client.get(f"/api/departments/{department['id']}").json()
    slots_before = client.get("/api/slots", params={"clinic_id": 1, "date": day.isoformat()}).json()
    response = client.put(
        "/api/clinics/1/working-hours", json={"opens_at": "10:00", "closes_at": "17:00"}
    )
    assert response.status_code == 409
    assert response.json() == {
        "detail": (
            "Новые рабочие часы не охватывают уже назначенные слоты. "
            "Назначения и слоты не изменены."
        )
    }
    assert client.get("/api/clinics/1/working-hours").json() == {
        "clinic_id": 1,
        "opens_at": "09:00",
        "closes_at": "18:00",
    }
    assert client.get(f"/api/departments/{department['id']}").json() == department_before
    assert (
        client.get("/api/slots", params={"clinic_id": 1, "date": day.isoformat()}).json()
        == slots_before
    )


def test_n7_doctor_from_another_clinic_rejected(client: TestClient) -> None:
    """N7: врач и кабинет должны относиться к одной поликлинике."""
    department = create_department(client, clinic_id=2)
    room = create_room(client, department["id"])
    before = client.get(f"/api/departments/{department['id']}").json()
    response = client.post(
        f"/api/rooms/{room['id']}/assignments", json={"doctor_id": 1, "slot_id": 1}
    )
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail[0]["loc"] == ["body", "doctor_id"]
    assert detail[0]["msg"] == (
        "Value error, Врач и кабинет должны относиться к одной поликлинике."
    )
    after = client.get(f"/api/departments/{department['id']}").json()
    assert after == before
    assert after["rooms"][0]["doctors"] == []


def test_n8_doctor_specialty_must_match_room(client: TestClient) -> None:
    """N8: специальность врача должна входить в специализации кабинета."""
    department = create_department(client)
    room = create_room(client, department["id"], specialties=("Терапевт",))
    before = client.get(f"/api/departments/{department['id']}").json()
    response = client.post(
        f"/api/rooms/{room['id']}/assignments", json={"doctor_id": 2, "slot_id": 2}
    )
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail[0]["loc"] == ["body", "doctor_id"]
    assert detail[0]["msg"] == (
        "Value error, Специальность врача не входит в специализации кабинета."
    )
    after = client.get(f"/api/departments/{department['id']}").json()
    assert after == before
    assert after["rooms"][0]["doctors"] == []


def test_n9_duplicate_department_name_rejected(client: TestClient) -> None:
    """N9: повторное название отделения в поликлинике отклоняется."""
    first = client.post("/api/clinics/1/departments", json={"name": "Терапевтическое отделение"})
    assert first.status_code == 201
    before = client.get("/api/clinics/1/departments").json()
    response = client.post(
        "/api/clinics/1/departments", json={"name": "  Терапевтическое отделение  "}
    )
    assert response.status_code == 409
    assert response.json() == {
        "detail": "Отделение с таким названием уже есть в поликлинике. Список отделений не изменён."
    }
    assert client.get("/api/clinics/1/departments").json() == before


def test_validation_and_missing_entities(client: TestClient) -> None:
    assert client.get("/api/clinics/999/working-hours").status_code == 404
    assert (
        client.put(
            "/api/clinics/999/working-hours", json={"opens_at": "09:00", "closes_at": "18:00"}
        ).status_code
        == 404
    )
    for payload in (
        {"opens_at": "9:00", "closes_at": "18:00"},
        {"opens_at": "09:15", "closes_at": "18:00"},
        {"opens_at": "18:00", "closes_at": "09:00"},
        {"opens_at": "09:00", "closes_at": "18:00", "extra": "x"},
    ):
        assert client.put("/api/clinics/1/working-hours", json=payload).status_code == 422
    assert client.get("/api/clinics/1/working-hours").json()["opens_at"] == "09:00"

    assert (
        client.post("/api/clinics/999/departments", json={"name": "Отделение"}).status_code == 404
    )
    assert client.get("/api/clinics/999/departments").status_code == 404
    for payload in ({"name": "   "}, {"name": "x" * 121}, {"name": "Отделение", "extra": 1}):
        assert client.post("/api/clinics/1/departments", json=payload).status_code == 422
    assert client.get("/api/clinics/1/departments").json() == []

    department = create_department(client)
    assert client.get("/api/departments/999").status_code == 404
    assert (
        client.post(
            "/api/departments/999/rooms",
            json={"name": "Кабинет", "specialties": ["Терапевт"]},
        ).status_code
        == 404
    )
    for payload in (
        {"name": "Кабинет", "specialties": []},
        {"name": "Кабинет", "specialties": ["Терапевт", "Терапевт"]},
        {"name": "   ", "specialties": ["Терапевт"]},
        {"name": "Кабинет", "specialties": ["Терапевт"], "extra": 1},
    ):
        assert (
            client.post(f"/api/departments/{department['id']}/rooms", json=payload).status_code
            == 422
        )
    room = create_room(client, department["id"])
    duplicate = client.post(
        f"/api/departments/{department['id']}/rooms",
        json={"name": "Кабинет 101", "specialties": ["Терапевт"]},
    )
    assert duplicate.status_code == 409
    assert duplicate.json() == {
        "detail": "Кабинет с таким названием уже есть в отделении. Список кабинетов не изменён."
    }

    assert (
        client.post("/api/rooms/999/assignments", json={"doctor_id": 1, "slot_id": 1}).status_code
        == 404
    )
    assert (
        client.post(
            f"/api/rooms/{room['id']}/assignments", json={"doctor_id": 999, "slot_id": 1}
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/api/rooms/{room['id']}/assignments", json={"doctor_id": 1, "slot_id": 999}
        ).status_code
        == 404
    )
    wrong_slot = client.post(
        f"/api/rooms/{room['id']}/assignments", json={"doctor_id": 1, "slot_id": 2}
    )
    assert wrong_slot.status_code == 422
    assert wrong_slot.json()["detail"][0]["msg"] == (
        "Value error, Выбранный слот принадлежит другому врачу."
    )
    assert (
        client.post(
            f"/api/rooms/{room['id']}/assignments",
            json={"doctor_id": 1, "slot_id": 1, "extra": 1},
        ).status_code
        == 422
    )
    assigned = client.post(
        f"/api/rooms/{room['id']}/assignments", json={"doctor_id": 1, "slot_id": 1}
    )
    assert assigned.status_code == 201
    duplicate_assignment = client.post(
        f"/api/rooms/{room['id']}/assignments", json={"doctor_id": 1, "slot_id": 1}
    )
    assert duplicate_assignment.status_code == 409
    assert duplicate_assignment.json() == {"detail": "Слот уже назначен в этот кабинет."}
    expanded = client.put(
        "/api/clinics/1/working-hours", json={"opens_at": "08:00", "closes_at": "19:00"}
    )
    assert expanded.status_code == 200
    assert expanded.json() == {"clinic_id": 1, "opens_at": "08:00", "closes_at": "19:00"}
