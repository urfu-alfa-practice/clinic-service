from datetime import date, datetime, time, timedelta

from fastapi.testclient import TestClient

from app.models import LOCAL_TIMEZONE, local_today
from app.repository import ClinicRepository, timestamp

FULL_HOURS = [
    {"weekday": 1, "opens_at": "08:00", "closes_at": "20:00"},
    {"weekday": 2, "opens_at": "08:00", "closes_at": "20:00"},
    {"weekday": 3, "opens_at": "08:00", "closes_at": "20:00"},
    {"weekday": 4, "opens_at": "08:00", "closes_at": "20:00"},
    {"weekday": 5, "opens_at": "08:00", "closes_at": "20:00"},
    {"weekday": 6, "opens_at": "09:00", "closes_at": "15:00"},
]


def next_monday() -> date:
    today = local_today()
    days_ahead = (1 - today.isoweekday()) % 7
    if days_ahead < 3:
        days_ahead += 7
    return today + timedelta(days=days_ahead)


def local_time_text(value: str) -> str:
    return (
        datetime.fromisoformat(value.replace("Z", "+00:00"))
        .astimezone(LOCAL_TIMEZONE)
        .strftime("%H:%M")
    )


def add_slot(
    repository: ClinicRepository,
    doctor_id: int,
    day: date,
    hour: int,
    minute: int = 0,
) -> int:
    starts_at = datetime.combine(day, time(hour, minute), LOCAL_TIMEZONE)
    ends_at = starts_at + timedelta(minutes=30)
    with repository._connect() as connection:
        cursor = connection.execute(
            "INSERT INTO slots (doctor_id, starts_at, ends_at) VALUES (?, ?, ?)",
            (doctor_id, timestamp(starts_at), timestamp(ends_at)),
        )
        slot_id = cursor.lastrowid
    assert slot_id is not None
    return int(slot_id)


def set_hours(
    client: TestClient,
    days: list[dict[str, object]] | None = None,
    clinic_id: int = 1,
) -> dict[str, object]:
    response = client.put(
        f"/api/clinics/{clinic_id}/working-hours",
        json={"days": FULL_HOURS if days is None else days},
    )
    assert response.status_code == 200, response.text
    return response.json()


def create_department(
    client: TestClient,
    name: str = "Терапевтическое отделение",
    clinic_id: int = 1,
) -> dict[str, object]:
    response = client.post(f"/api/clinics/{clinic_id}/departments", json={"name": name})
    assert response.status_code == 201, response.text
    department = response.json()
    assert response.headers["location"] == f"/api/departments/{department['id']}"
    return department


def create_room(
    client: TestClient,
    department_id: int,
    number: str = "101",
    specialties: list[str] | None = None,
) -> dict[str, object]:
    response = client.post(
        f"/api/departments/{department_id}/rooms",
        json={
            "number": number,
            "specialties": ["Терапевт"] if specialties is None else specialties,
        },
    )
    assert response.status_code == 201, response.text
    room = response.json()
    assert response.headers["location"] == f"/api/rooms/{room['id']}"
    return room


def assign(
    client: TestClient,
    room_id: int,
    doctor_id: int,
    slot_id: int,
) -> dict[str, object]:
    response = client.post(
        f"/api/rooms/{room_id}/assignments",
        json={"doctor_id": doctor_id, "slot_id": slot_id},
    )
    assert response.status_code == 201, response.text
    assert response.headers["location"] == f"/api/rooms/{room_id}"
    return response.json()


def assert_conflict(response, detail: str) -> None:
    assert response.status_code == 409, response.text
    assert response.json() == {"detail": detail}


def assert_not_found(response, detail: str) -> None:
    assert response.status_code == 404, response.text
    assert response.json() == {"detail": detail}


def assert_validation_error(response, fragment: str | None = None) -> None:
    assert response.status_code == 422, response.text
    body = response.json()
    assert set(body) == {"detail"}
    assert isinstance(body["detail"], list) and body["detail"]
    if fragment is not None:
        assert any(fragment in item.get("msg", "") for item in body["detail"]), body


def test_s1_admin_full_flow(client: TestClient, repository: ClinicRepository) -> None:
    """S1: часы, отделение, кабинет, назначение врача и карточка отделения."""
    day = next_monday()
    hours = set_hours(client)
    assert hours == {"clinic_id": 1, "days": FULL_HOURS}
    department = create_department(client, name="  Терапевтическое отделение  ")
    assert department["name"] == "Терапевтическое отделение"
    assert department["clinic_id"] == 1
    assert set(department) == {"id", "clinic_id", "name", "created_at"}
    room = create_room(client, department["id"], number=" 101 ", specialties=["Терапевт"])
    assert room["number"] == "101"
    assert room["department_id"] == department["id"]
    assert room["specialties"] == ["Терапевт"]
    slot_id = add_slot(repository, 1, day, 9, 0)
    assignment = assign(client, room["id"], 1, slot_id)
    assert assignment["room_id"] == room["id"]
    assert assignment["slot_id"] == slot_id
    assert assignment["doctor_id"] == 1
    assert assignment["doctor_name"] == "Соколова Анна Сергеевна"
    assert assignment["doctor_specialty"] == "Терапевт"
    assert assignment["local_date"] == day.isoformat()
    assert local_time_text(assignment["starts_at"]) == "09:00"
    assert local_time_text(assignment["ends_at"]) == "09:30"

    response = client.get(f"/api/departments/{department['id']}")
    assert response.status_code == 200
    detail = response.json()
    assert detail["id"] == department["id"]
    assert detail["clinic_id"] == 1
    assert detail["name"] == department["name"]
    assert len(detail["rooms"]) == 1
    detail_room = detail["rooms"][0]
    assert detail_room["id"] == room["id"]
    assert detail_room["number"] == "101"
    assert detail_room["specialties"] == ["Терапевт"]
    assert detail_room["assignments"] == [assignment]


def test_s2_view_working_hours_departments_and_room(
    client: TestClient, repository: ClinicRepository
) -> None:
    """S2: просмотр сохранённых часов, списка отделений и карточки кабинета."""
    day = next_monday()
    saved_days = [
        {"weekday": 1, "opens_at": "09:00", "closes_at": "18:00"},
        {"weekday": 6, "opens_at": "10:00", "closes_at": "14:00"},
    ]
    response = client.put("/api/clinics/1/working-hours", json={"days": saved_days})
    assert response.status_code == 200
    assert response.json() == {"clinic_id": 1, "days": saved_days}
    response = client.get("/api/clinics/1/working-hours")
    assert response.status_code == 200
    assert response.json() == {"clinic_id": 1, "days": saved_days}

    department = create_department(client, name="Кардиологическое отделение")
    room = create_room(
        client,
        department["id"],
        number="202",
        specialties=["Кардиолог", "Терапевт"],
    )
    slot_id = add_slot(repository, 2, day, 10, 0)
    assignment = assign(client, room["id"], 2, slot_id)

    response = client.get("/api/clinics/1/departments")
    assert response.status_code == 200
    assert response.json() == [department]
    response = client.get(f"/api/rooms/{room['id']}")
    assert response.status_code == 200
    assert response.json() == {**room, "assignments": [assignment]}


def test_s3_slot_starting_at_opening_allowed(
    client: TestClient, repository: ClinicRepository
) -> None:
    """S3: начало слота совпадает с открытием поликлиники."""
    day = next_monday()
    set_hours(client)
    department = create_department(client)
    room = create_room(client, department["id"], specialties=["Терапевт"])
    slot_id = add_slot(repository, 1, day, 8, 0)
    assignment = assign(client, room["id"], 1, slot_id)
    assert local_time_text(assignment["starts_at"]) == "08:00"
    assert local_time_text(assignment["ends_at"]) == "08:30"
    assert client.get(f"/api/rooms/{room['id']}").json()["assignments"] == [assignment]


def test_s4_slot_ending_at_closing_allowed(
    client: TestClient, repository: ClinicRepository
) -> None:
    """S4: окончание слота совпадает с закрытием поликлиники."""
    day = next_monday()
    set_hours(client)
    department = create_department(client)
    room = create_room(client, department["id"], specialties=["Терапевт"])
    slot_id = add_slot(repository, 1, day, 19, 30)
    assignment = assign(client, room["id"], 1, slot_id)
    assert local_time_text(assignment["starts_at"]) == "19:30"
    assert local_time_text(assignment["ends_at"]) == "20:00"
    assert client.get(f"/api/rooms/{room['id']}").json()["assignments"] == [assignment]


def test_s5_adjacent_slots_same_doctor_and_room_allowed(
    client: TestClient, repository: ClinicRepository
) -> None:
    """S5: соседние непересекающиеся слоты одного врача в одном кабинете."""
    day = next_monday()
    set_hours(client)
    department = create_department(client)
    room = create_room(client, department["id"], specialties=["Терапевт"])
    first_slot = add_slot(repository, 1, day, 9, 0)
    second_slot = add_slot(repository, 1, day, 9, 30)
    first = assign(client, room["id"], 1, first_slot)
    second = assign(client, room["id"], 1, second_slot)
    assignments = client.get(f"/api/rooms/{room['id']}").json()["assignments"]
    assert [item["id"] for item in assignments] == [first["id"], second["id"]]
    assert [
        (local_time_text(item["starts_at"]), local_time_text(item["ends_at"]))
        for item in assignments
    ] == [("09:00", "09:30"), ("09:30", "10:00")]


def test_s6_narrow_working_hours_preserves_assignments(
    client: TestClient, repository: ClinicRepository
) -> None:
    """S6: сужение часов сохраняет назначения, новые вне часов отклоняются по П4."""
    day = next_monday()
    set_hours(client)
    department = create_department(client)
    room = create_room(client, department["id"], specialties=["Терапевт"])
    slot_id = add_slot(repository, 1, day, 9, 0)
    assignment = assign(client, room["id"], 1, slot_id)

    narrowed = [{"weekday": 1, "opens_at": "10:00", "closes_at": "12:00"}]
    response = client.put("/api/clinics/1/working-hours", json={"days": narrowed})
    assert response.status_code == 200
    assert response.json() == {"clinic_id": 1, "days": narrowed}
    assert client.get(f"/api/departments/{department['id']}").json()["rooms"][0]["assignments"] == [
        assignment
    ]
    slots = client.get("/api/slots", params={"clinic_id": 1, "date": day.isoformat()}).json()
    assert [item["id"] for item in slots] == [slot_id]

    late_slot = add_slot(repository, 1, day, 12, 0)
    response = client.post(
        f"/api/rooms/{room['id']}/assignments",
        json={"doctor_id": 1, "slot_id": late_slot},
    )
    assert_conflict(response, "Приём должен полностью укладываться в рабочие часы поликлиники.")
    assert client.get(f"/api/rooms/{room['id']}").json()["assignments"] == [assignment]


def test_n1_same_slot_other_room_rejected_by_p1(
    client: TestClient, repository: ClinicRepository
) -> None:
    """N1: тот же слот в другой кабинет в тот же день — П1 приоритетнее П3."""
    day = next_monday()
    set_hours(client)
    department = create_department(client)
    first_room = create_room(client, department["id"], number="101", specialties=["Терапевт"])
    second_room = create_room(client, department["id"], number="102", specialties=["Терапевт"])
    slot_id = add_slot(repository, 1, day, 9, 0)
    assign(client, first_room["id"], 1, slot_id)
    department_before = client.get(f"/api/departments/{department['id']}").json()
    first_before = client.get(f"/api/rooms/{first_room['id']}").json()
    second_before = client.get(f"/api/rooms/{second_room['id']}").json()

    response = client.post(
        f"/api/rooms/{second_room['id']}/assignments",
        json={"doctor_id": 1, "slot_id": slot_id},
    )
    assert_conflict(response, "Врач не может принимать в разных кабинетах в пересекающееся время.")
    assert client.get(f"/api/departments/{department['id']}").json() == department_before
    assert client.get(f"/api/rooms/{first_room['id']}").json() == first_before
    assert client.get(f"/api/rooms/{second_room['id']}").json() == second_before
    assert second_before["assignments"] == []


def test_n2_other_doctor_overlapping_in_room_rejected_by_p2(
    client: TestClient, repository: ClinicRepository
) -> None:
    """N2: другой врач на пересекающееся время в занятый кабинет — П2."""
    day = next_monday()
    set_hours(client)
    department = create_department(client)
    room = create_room(
        client,
        department["id"],
        specialties=["Терапевт", "Кардиолог"],
    )
    first_slot = add_slot(repository, 1, day, 9, 0)
    second_slot = add_slot(repository, 2, day, 9, 0)
    assign(client, room["id"], 1, first_slot)
    room_before = client.get(f"/api/rooms/{room['id']}").json()
    department_before = client.get(f"/api/departments/{department['id']}").json()

    response = client.post(
        f"/api/rooms/{room['id']}/assignments",
        json={"doctor_id": 2, "slot_id": second_slot},
    )
    assert_conflict(response, "В кабинете уже принимает другой врач в пересекающееся время.")
    assert client.get(f"/api/rooms/{room['id']}").json() == room_before
    assert client.get(f"/api/departments/{department['id']}").json() == department_before
    assert len(room_before["assignments"]) == 1


def test_n3_same_doctor_other_room_same_day_rejected_by_p3(
    client: TestClient, repository: ClinicRepository
) -> None:
    """N3: тот же врач в другой кабинет в тот же день без пересечения — П3."""
    day = next_monday()
    set_hours(client)
    department = create_department(client)
    first_room = create_room(client, department["id"], number="101", specialties=["Терапевт"])
    second_room = create_room(client, department["id"], number="102", specialties=["Терапевт"])
    morning = add_slot(repository, 1, day, 9, 0)
    later = add_slot(repository, 1, day, 10, 0)
    assign(client, first_room["id"], 1, morning)
    department_before = client.get(f"/api/departments/{department['id']}").json()
    first_before = client.get(f"/api/rooms/{first_room['id']}").json()
    second_before = client.get(f"/api/rooms/{second_room['id']}").json()

    response = client.post(
        f"/api/rooms/{second_room['id']}/assignments",
        json={"doctor_id": 1, "slot_id": later},
    )
    assert_conflict(response, "В течение одного дня врач может принимать только в одном кабинете.")
    assert client.get(f"/api/departments/{department['id']}").json() == department_before
    assert client.get(f"/api/rooms/{first_room['id']}").json() == first_before
    assert client.get(f"/api/rooms/{second_room['id']}").json() == second_before
    assert second_before["assignments"] == []


def test_n4_slot_starts_before_opening_rejected_by_p4(
    client: TestClient, repository: ClinicRepository
) -> None:
    """N4: слот начинается раньше открытия — П4."""
    day = next_monday()
    set_hours(client)
    department = create_department(client)
    room = create_room(client, department["id"], specialties=["Терапевт"])
    slot_id = add_slot(repository, 1, day, 7, 30)
    room_before = client.get(f"/api/rooms/{room['id']}").json()
    department_before = client.get(f"/api/departments/{department['id']}").json()

    response = client.post(
        f"/api/rooms/{room['id']}/assignments",
        json={"doctor_id": 1, "slot_id": slot_id},
    )
    assert_conflict(response, "Приём должен полностью укладываться в рабочие часы поликлиники.")
    assert client.get(f"/api/rooms/{room['id']}").json() == room_before
    assert client.get(f"/api/departments/{department['id']}").json() == department_before
    assert room_before["assignments"] == []


def test_n5_slot_ends_after_closing_rejected_by_p4(
    client: TestClient, repository: ClinicRepository
) -> None:
    """N5: слот заканчивается позже закрытия — П4."""
    day = next_monday()
    set_hours(client)
    department = create_department(client)
    room = create_room(client, department["id"], specialties=["Терапевт"])
    slot_id = add_slot(repository, 1, day, 20, 0)
    room_before = client.get(f"/api/rooms/{room['id']}").json()
    department_before = client.get(f"/api/departments/{department['id']}").json()

    response = client.post(
        f"/api/rooms/{room['id']}/assignments",
        json={"doctor_id": 1, "slot_id": slot_id},
    )
    assert_conflict(response, "Приём должен полностью укладываться в рабочие часы поликлиники.")
    assert client.get(f"/api/rooms/{room['id']}").json() == room_before
    assert client.get(f"/api/departments/{department['id']}").json() == department_before
    assert room_before["assignments"] == []


def test_n6_slot_on_closed_day_rejected_by_p4(
    client: TestClient, repository: ClinicRepository
) -> None:
    """N6: у поликлиники нет рабочих часов на дату слота (воскресенье) — П4."""
    day = next_monday() + timedelta(days=6)
    hours = set_hours(client)
    assert {item["weekday"] for item in hours["days"]} == {1, 2, 3, 4, 5, 6}
    department = create_department(client)
    room = create_room(client, department["id"], specialties=["Терапевт"])
    slot_id = add_slot(repository, 1, day, 9, 0)
    room_before = client.get(f"/api/rooms/{room['id']}").json()
    department_before = client.get(f"/api/departments/{department['id']}").json()

    response = client.post(
        f"/api/rooms/{room['id']}/assignments",
        json={"doctor_id": 1, "slot_id": slot_id},
    )
    assert_conflict(response, "Приём должен полностью укладываться в рабочие часы поликлиники.")
    assert client.get(f"/api/rooms/{room['id']}").json() == room_before
    assert client.get(f"/api/departments/{department['id']}").json() == department_before
    assert room_before["assignments"] == []


def test_n7_incompatible_specialty_rejected(
    client: TestClient, repository: ClinicRepository
) -> None:
    """N7: специализация врача не входит в специализации кабинета."""
    day = next_monday()
    set_hours(client)
    department = create_department(client)
    room = create_room(client, department["id"], specialties=["Кардиолог"])
    slot_id = add_slot(repository, 1, day, 9, 0)
    room_before = client.get(f"/api/rooms/{room['id']}").json()
    department_before = client.get(f"/api/departments/{department['id']}").json()

    response = client.post(
        f"/api/rooms/{room['id']}/assignments",
        json={"doctor_id": 1, "slot_id": slot_id},
    )
    assert_conflict(response, "Специализация врача не входит в специализации кабинета.")
    assert client.get(f"/api/rooms/{room['id']}").json() == room_before
    assert client.get(f"/api/departments/{department['id']}").json() == department_before
    assert room_before["assignments"] == []


def test_n8_foreign_clinic_or_foreign_slot_rejected(
    client: TestClient, repository: ClinicRepository
) -> None:
    """N8: врач другой поликлиники или слот другого врача отклоняются."""
    day = next_monday()
    set_hours(client)
    department = create_department(client)
    room = create_room(client, department["id"], specialties=["Терапевт"])
    other_clinic_slot = add_slot(repository, 3, day, 9, 0)
    other_doctor_slot = add_slot(repository, 2, day, 9, 0)
    room_before = client.get(f"/api/rooms/{room['id']}").json()
    department_before = client.get(f"/api/departments/{department['id']}").json()

    response = client.post(
        f"/api/rooms/{room['id']}/assignments",
        json={"doctor_id": 3, "slot_id": other_clinic_slot},
    )
    assert_conflict(response, "Врач и кабинет относятся к разным поликлиникам.")
    response = client.post(
        f"/api/rooms/{room['id']}/assignments",
        json={"doctor_id": 1, "slot_id": other_doctor_slot},
    )
    assert_conflict(response, "Выбранный слот принадлежит другому врачу.")
    assert client.get(f"/api/rooms/{room['id']}").json() == room_before
    assert client.get(f"/api/departments/{department['id']}").json() == department_before
    assert room_before["assignments"] == []


def test_n9_duplicate_assignment_rejected(client: TestClient, repository: ClinicRepository) -> None:
    """N9: повторное назначение того же слота в тот же кабинет."""
    day = next_monday()
    set_hours(client)
    department = create_department(client)
    room = create_room(client, department["id"], specialties=["Терапевт"])
    slot_id = add_slot(repository, 1, day, 9, 0)
    first = assign(client, room["id"], 1, slot_id)
    room_before = client.get(f"/api/rooms/{room['id']}").json()
    department_before = client.get(f"/api/departments/{department['id']}").json()

    response = client.post(
        f"/api/rooms/{room['id']}/assignments",
        json={"doctor_id": 1, "slot_id": slot_id},
    )
    assert_conflict(response, "Слот врача уже назначен в этот кабинет.")
    assert client.get(f"/api/rooms/{room['id']}").json() == room_before
    assert client.get(f"/api/departments/{department['id']}").json() == department_before
    assert room_before["assignments"] == [first]


def test_n10_missing_entities_return_404(client: TestClient, repository: ClinicRepository) -> None:
    """N10: несуществующие поликлиника, отделение, кабинет, врач или слот — 404."""
    day = next_monday()
    set_hours(client)
    department = create_department(client)
    room = create_room(client, department["id"], specialties=["Терапевт"])
    slot_id = add_slot(repository, 1, day, 9, 0)
    clinics_before = client.get("/api/clinics").json()
    hours_before = client.get("/api/clinics/1/working-hours").json()
    departments_before = client.get("/api/clinics/1/departments").json()
    department_before = client.get(f"/api/departments/{department['id']}").json()
    room_before = client.get(f"/api/rooms/{room['id']}").json()

    assert_not_found(
        client.get("/api/clinics/999/working-hours"),
        "Поликлиника не найдена.",
    )
    assert_not_found(
        client.put("/api/clinics/999/working-hours", json={"days": FULL_HOURS}),
        "Поликлиника не найдена.",
    )
    assert_not_found(
        client.post("/api/clinics/999/departments", json={"name": "Новое отделение"}),
        "Поликлиника не найдена.",
    )
    assert_not_found(
        client.get("/api/clinics/999/departments"),
        "Поликлиника не найдена.",
    )
    assert_not_found(
        client.post(
            "/api/departments/999/rooms",
            json={"number": "999", "specialties": ["Терапевт"]},
        ),
        "Отделение не найдено.",
    )
    assert_not_found(
        client.get("/api/departments/999"),
        "Отделение не найдено.",
    )
    assert_not_found(
        client.get("/api/rooms/999"),
        "Кабинет не найден.",
    )
    assert_not_found(
        client.post(
            "/api/rooms/999/assignments",
            json={"doctor_id": 1, "slot_id": slot_id},
        ),
        "Кабинет не найден.",
    )
    assert_not_found(
        client.post(
            f"/api/rooms/{room['id']}/assignments",
            json={"doctor_id": 999, "slot_id": slot_id},
        ),
        "Врач не найден.",
    )
    assert_not_found(
        client.post(
            f"/api/rooms/{room['id']}/assignments",
            json={"doctor_id": 1, "slot_id": 999},
        ),
        "Время приёма не найдено.",
    )

    assert client.get("/api/clinics").json() == clinics_before
    assert client.get("/api/clinics/1/working-hours").json() == hours_before
    assert client.get("/api/clinics/1/departments").json() == departments_before
    assert client.get(f"/api/departments/{department['id']}").json() == department_before
    assert client.get(f"/api/rooms/{room['id']}").json() == room_before
    assert client.get("/api/rooms/999").status_code == 404


def test_n11_invalid_payloads_return_422(client: TestClient, repository: ClinicRepository) -> None:
    """N11: неверные часы, отделение и кабинет отклоняются без изменения данных."""
    set_hours(client)
    department = create_department(client)
    room = create_room(client, department["id"], specialties=["Терапевт"])
    hours_before = client.get("/api/clinics/1/working-hours").json()
    departments_before = client.get("/api/clinics/1/departments").json()
    department_before = client.get(f"/api/departments/{department['id']}").json()
    room_before = client.get(f"/api/rooms/{room['id']}").json()

    invalid_hours = [
        (
            {"days": [{"weekday": 1, "opens_at": "08:15", "closes_at": "20:00"}]},
            "Укажите время в формате ЧЧ:ММ с шагом 30 минут.",
        ),
        (
            {"days": [{"weekday": 1, "opens_at": "20:00", "closes_at": "08:00"}]},
            "Время закрытия должно быть позже времени открытия.",
        ),
        (
            {
                "days": [
                    {"weekday": 1, "opens_at": "08:00", "closes_at": "20:00"},
                    {"weekday": 1, "opens_at": "09:00", "closes_at": "18:00"},
                ]
            },
            "День недели указан дважды.",
        ),
        ({"days": []}, "Укажите хотя бы один рабочий день."),
    ]
    for payload, fragment in invalid_hours:
        response = client.put("/api/clinics/1/working-hours", json=payload)
        assert_validation_error(response, fragment)
        assert client.get("/api/clinics/1/working-hours").json() == hours_before

    invalid_departments = ["", "   ", "x" * 121]
    for name in invalid_departments:
        response = client.post("/api/clinics/1/departments", json={"name": name})
        assert_validation_error(
            response,
            "Название отделения должно содержать от 1 до 120 символов.",
        )
        assert client.get("/api/clinics/1/departments").json() == departments_before

    invalid_rooms = [
        (
            {"number": "102", "specialties": []},
            "Укажите хотя бы одну специализацию кабинета.",
        ),
        (
            {"number": "102", "specialties": ["Терапевт", "терапевт"]},
            "Специализация кабинета указана дважды.",
        ),
        (
            {"number": "   ", "specialties": ["Терапевт"]},
            "Номер кабинета должен содержать от 1 до 20 символов.",
        ),
        (
            {"number": "102", "specialties": ["   "]},
            "Название специализации должно содержать от 1 до 120 символов.",
        ),
        ({"number": "102"}, None),
    ]
    for payload, fragment in invalid_rooms:
        response = client.post(f"/api/departments/{department['id']}/rooms", json=payload)
        assert_validation_error(response, fragment)
        assert client.get(f"/api/departments/{department['id']}").json() == department_before

    assert client.get("/api/clinics/1/working-hours").json() == hours_before
    assert client.get("/api/clinics/1/departments").json() == departments_before
    assert client.get(f"/api/rooms/{room['id']}").json() == room_before


def test_n12_duplicates_rejected(client: TestClient) -> None:
    """N12: дубликаты названия отделения и номера кабинета в поликлинике."""
    set_hours(client)
    first_department = create_department(client, name="Терапевтическое отделение")
    first_room = create_room(
        client,
        first_department["id"],
        number="101",
        specialties=["Терапевт"],
    )
    departments_before = client.get("/api/clinics/1/departments").json()
    first_department_before = client.get(f"/api/departments/{first_department['id']}").json()

    response = client.post(
        "/api/clinics/1/departments",
        json={"name": "  терапевтическое отделение  "},
    )
    assert_conflict(response, "Отделение с таким названием уже есть в поликлинике.")
    assert client.get("/api/clinics/1/departments").json() == departments_before
    assert (
        client.get(f"/api/departments/{first_department['id']}").json() == first_department_before
    )

    second_department = create_department(client, name="Кардиологическое отделение")
    second_department_before = client.get(f"/api/departments/{second_department['id']}").json()
    assert second_department_before["rooms"] == []
    response = client.post(
        f"/api/departments/{second_department['id']}/rooms",
        json={"number": "101", "specialties": ["Кардиолог"]},
    )
    assert_conflict(response, "Кабинет с таким номером уже есть в поликлинике.")
    assert client.get(f"/api/departments/{second_department['id']}").json() == (
        second_department_before
    )
    assert (
        client.get(f"/api/departments/{first_department['id']}").json() == first_department_before
    )
    assert client.get(f"/api/rooms/{first_room['id']}").json() == first_room | {"assignments": []}
    assert client.get("/api/clinics/1/departments").json() == [
        first_department,
        second_department,
    ]


def test_specialty_comparison_ignores_case_and_spaces(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = next_monday()
    set_hours(client)
    department = create_department(client)
    room = create_room(client, department["id"], specialties=["  терапевт  "])
    assert room["specialties"] == ["терапевт"]
    slot_id = add_slot(repository, 1, day, 9, 0)
    assignment = assign(client, room["id"], 1, slot_id)
    assert assignment["doctor_specialty"] == "Терапевт"
    assert assignment["doctor_id"] == 1
    assert client.get(f"/api/rooms/{room['id']}").json()["assignments"] == [assignment]


def test_assignment_keeps_existing_slot_and_appointment(
    client: TestClient, repository: ClinicRepository
) -> None:
    slot = repository.get_slot(1)
    day = slot.starts_at.astimezone(LOCAL_TIMEZONE).date()
    set_hours(
        client,
        [
            {
                "weekday": day.isoweekday(),
                "opens_at": "08:00",
                "closes_at": "20:00",
            }
        ],
    )
    booking = client.post("/api/appointments", json={"slot_id": 1, "patient_id": 1})
    assert booking.status_code == 201
    appointment = booking.json()
    department = create_department(client)
    room = create_room(client, department["id"], specialties=["Терапевт"])
    assignment = assign(client, room["id"], 1, 1)
    assert assignment["slot_id"] == 1
    assert client.get(f"/api/appointments/{appointment['id']}").json() == appointment
    described = client.get(f"/api/rooms/{room['id']}").json()["assignments"]
    assert described == [assignment]


def test_names_and_numbers_unique_only_within_clinic(client: TestClient) -> None:
    department = create_department(client, name="Терапевтическое отделение", clinic_id=1)
    create_room(client, department["id"], number="101", specialties=["Терапевт"])
    second_department = create_department(
        client,
        name="Терапевтическое отделение",
        clinic_id=2,
    )
    room = create_room(
        client,
        second_department["id"],
        number="101",
        specialties=["Терапевт"],
    )
    assert room["department_id"] == second_department["id"]
    assert client.get("/api/clinics/1/departments").json() == [department]
    assert client.get("/api/clinics/2/departments").json() == [second_department]
