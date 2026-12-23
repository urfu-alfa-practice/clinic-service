from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from app.models import LOCAL_TIMEZONE, local_today
from app.repository import ClinicRepository, timestamp

DEPARTMENTS = "/api/clinics/1/departments"
HOURS = "/api/clinics/1/working-hours"
A_MORNING, B_MORNING, A_AFTERNOON, A_AFTER_CLOSE = 101, 102, 103, 104
A_EVENING, B_LAST, A_NEXT_DAY, A_LAST = 105, 106, 107, 108
OTHER_CLINIC, SHORT_SLOT, PAST_SLOT, A_MIDNIGHT = 109, 110, 111, 112
OUTSIDE_HOURS = "Приём должен полностью укладываться в рабочие часы поликлиники."
ROOM_OCCUPIED = "Кабинет уже занят другим врачом в это время."
OTHER_ROOM_SAME_DAY = "Врач уже назначен в другой кабинет на эту дату."


@pytest.fixture
def monday(repository: ClinicRepository) -> date:
    tomorrow = local_today() + timedelta(days=1)
    day = tomorrow + timedelta(days=(-tomorrow.weekday()) % 7)
    slots = [
        (A_MORNING, 1, day, "09:00", 30),
        (B_MORNING, 2, day, "09:00", 30),
        (A_AFTERNOON, 1, day, "14:00", 30),
        (A_AFTER_CLOSE, 1, day, "20:00", 30),
        (A_EVENING, 1, day, "19:00", 30),
        (B_LAST, 2, day, "19:30", 30),
        (A_NEXT_DAY, 1, day + timedelta(days=1), "09:00", 30),
        (A_LAST, 1, day, "19:30", 30),
        (OTHER_CLINIC, 3, day, "09:00", 30),
        (SHORT_SLOT, 1, day, "11:00", 15),
        (PAST_SLOT, 1, local_today() - timedelta(days=1), "09:00", 30),
        (A_MIDNIGHT, 1, day, "00:00", 30),
    ]
    with repository._connect() as connection:
        connection.execute("UPDATE doctors SET specialty = 'Терапевт' WHERE id = 2")
        for slot_id, doctor_id, slot_day, local_time, duration in slots:
            start = datetime.combine(slot_day, time.fromisoformat(local_time), LOCAL_TIMEZONE)
            connection.execute(
                "INSERT INTO slots (id, doctor_id, starts_at, ends_at) VALUES (?, ?, ?, ?)",
                (
                    slot_id,
                    doctor_id,
                    timestamp(start),
                    timestamp(start + timedelta(minutes=duration)),
                ),
            )
    return day


def get_json(client: TestClient, path: str, **kwargs):
    response = client.get(path, **kwargs)
    assert response.status_code == 200, response.text
    return response.json()


def created(response: Response) -> Response:
    assert response.status_code == 201, response.text
    assert response.headers["Location"].startswith("/api/")
    return response


def create_department(client: TestClient, name: str = "Терапия") -> Response:
    return created(client.post(DEPARTMENTS, json={"name": name}))


def create_room(
    client: TestClient, department: str, number: str = "101", specialty: str = "Терапевт"
) -> Response:
    return created(
        client.post(f"{department}/rooms", json={"number": number, "specialties": [specialty]})
    )


@pytest.fixture
def rooms(client: TestClient, monday: date) -> tuple[str, str, str]:
    department = create_department(client).headers["Location"]
    room1 = create_room(client, department).headers["Location"]
    room2 = create_room(client, department, "102").headers["Location"]
    return department, room1, room2


def assign(client: TestClient, room: str, slot_id: int) -> Response:
    return client.post(f"{room}/assignments", json={"slot_id": slot_id})


def view(client: TestClient, department: str, day: date) -> dict:
    return get_json(client, department, params={"date": day.isoformat()})


def schedule(client: TestClient, day: date) -> list[dict]:
    return get_json(client, "/api/slots", params={"clinic_id": 1, "date": day.isoformat()})


def assert_error(response: Response, status: int, detail: str) -> None:
    assert response.status_code == status, response.text
    assert response.json() == {"detail": detail}
    assert "Location" not in response.headers


def change_monday(client: TestClient, opens_at: str, closes_at: str) -> dict:
    hours = get_json(client, HOURS)
    hours["days"][0] = {"weekday": 1, "opens_at": opens_at, "closes_at": closes_at}
    return hours


def test_s1_configure_clinic_and_show_booked_doctor(client: TestClient, monday: date) -> None:
    hours = change_monday(client, "09:00", "17:00")
    updated = client.put(HOURS, json=hours)
    assert updated.status_code == 200
    assert updated.json() == get_json(client, HOURS) == hours

    assert get_json(client, DEPARTMENTS) == []
    department = create_department(client)
    department_path = department.headers["Location"]
    assert department_path == f"{DEPARTMENTS}/{department.json()['id']}"
    assert get_json(client, DEPARTMENTS) == [department.json()]

    room = create_room(client, department_path)
    room_path = room.headers["Location"]
    assert room_path == f"{department_path}/rooms/{room.json()['id']}"
    assert get_json(client, room_path) == room.json()

    booking = created(
        client.post("/api/appointments", json={"slot_id": A_MORNING, "patient_id": 1})
    )
    original_slots = schedule(client, monday)
    assignment = created(assign(client, room_path, A_MORNING))
    assert assignment.headers["Location"] == f"{room_path}/assignments/{A_MORNING}"
    assert (
        get_json(client, assignment.headers["Location"])
        == assignment.json()
        == {
            "slot_id": A_MORNING,
            "room_id": room.json()["id"],
            "doctor": {"id": 1, "full_name": "Соколова Анна Сергеевна", "specialty": "Терапевт"},
            "starts_at": f"{monday}T06:00:00Z",
            "ends_at": f"{monday}T06:30:00Z",
        }
    )
    assert view(client, department_path, monday) == {
        **department.json(),
        "date": monday.isoformat(),
        "rooms": [{**room.json(), "assignments": [assignment.json()]}],
    }
    assert schedule(client, monday) == original_slots
    assert get_json(client, booking.headers["Location"]) == booking.json()


def test_n1_same_slot_in_two_rooms(
    client: TestClient, monday: date, rooms: tuple[str, str, str]
) -> None:
    department, room1, room2 = rooms
    created(assign(client, room1, A_MORNING))
    before = view(client, department, monday)
    assert_error(
        assign(client, room2, A_MORNING), 409, "Врач уже принимает в другом кабинете в это время."
    )
    assert view(client, department, monday) == before


def test_n2_two_doctors_in_one_room(
    client: TestClient, monday: date, rooms: tuple[str, str, str]
) -> None:
    department, room1, _ = rooms
    created(assign(client, room1, A_MORNING))
    before = view(client, department, monday)
    assert_error(assign(client, room1, B_MORNING), 409, ROOM_OCCUPIED)
    assert view(client, department, monday) == before


def test_n3_second_room_after_break_in_another_department(
    client: TestClient, monday: date, rooms: tuple[str, str, str]
) -> None:
    department, room1, _ = rooms
    other = create_department(client, "Амбулатория").headers["Location"]
    room2 = create_room(client, other, "102").headers["Location"]
    created(assign(client, room1, A_MORNING))
    before = [view(client, path, monday) for path in (department, other)]
    assert_error(assign(client, room2, A_AFTERNOON), 409, OTHER_ROOM_SAME_DAY)
    assert [view(client, path, monday) for path in (department, other)] == before


def test_n4_slot_after_closing(
    client: TestClient, monday: date, rooms: tuple[str, str, str]
) -> None:
    department, room1, _ = rooms
    before, slots = view(client, department, monday), schedule(client, monday)
    assert_error(assign(client, room1, A_AFTER_CLOSE), 409, OUTSIDE_HOURS)
    assert view(client, department, monday) == before
    assert schedule(client, monday) == slots


def test_s2_adjacent_slots_and_end_at_closing(
    client: TestClient, monday: date, rooms: tuple[str, str, str]
) -> None:
    department, room1, _ = rooms
    first = created(assign(client, room1, A_EVENING)).json()
    second = created(assign(client, room1, B_LAST)).json()
    assert first["ends_at"] == second["starts_at"] == f"{monday}T16:30:00Z"
    assert second["ends_at"] == f"{monday}T17:00:00Z"
    assert view(client, department, monday)["rooms"][0]["assignments"] == [first, second]


def test_s3_change_room_on_another_day(
    client: TestClient, monday: date, rooms: tuple[str, str, str]
) -> None:
    department, room1, room2 = rooms
    first = created(assign(client, room1, A_MORNING)).json()
    second = created(assign(client, room2, A_NEXT_DAY)).json()
    current_day = view(client, department, monday)["rooms"]
    next_day = view(client, department, monday + timedelta(days=1))["rooms"]
    assert [room["assignments"] for room in current_day] == [[first], []]
    assert [room["assignments"] for room in next_day] == [[], [second]]


def test_n5_replacement_preserves_hours_and_assignment_on_conflict(
    client: TestClient, rooms: tuple[str, str, str]
) -> None:
    _, room1, _ = rooms
    assignment = created(assign(client, room1, A_LAST))
    before = get_json(client, HOURS)
    update = change_monday(client, "08:00", "19:30")
    assert_error(
        client.put(HOURS, json=update), 409, "Новые часы не покрывают действующие назначения."
    )
    assert get_json(client, HOURS) == before
    assert get_json(client, assignment.headers["Location"]) == assignment.json()


def test_n6_concurrent_room_conflict(
    client: TestClient, monday: date, rooms: tuple[str, str, str]
) -> None:
    department, room1, room2 = rooms
    barrier = Barrier(2)

    def try_to_assign(slot_id: int) -> Response:
        barrier.wait(timeout=5)
        return assign(client, room1, slot_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = sorted(
            pool.map(try_to_assign, (A_MORNING, B_MORNING)), key=lambda r: r.status_code
        )
    winner, rejected = results
    created(winner)
    assert_error(rejected, 409, ROOM_OCCUPIED)
    assert get_json(client, winner.headers["Location"]) == winner.json()
    assert [room["assignments"] for room in view(client, department, monday)["rooms"]] == [
        [winner.json()],
        [],
    ]
    assert get_json(client, room2)["number"] == "102"


def test_n7_closed_weekday(client: TestClient, monday: date, rooms: tuple[str, str, str]) -> None:
    department, room1, _ = rooms
    hours = get_json(client, HOURS)
    hours["days"] = [day for day in hours["days"] if day["weekday"] != 1]
    result = client.put(HOURS, json=hours)
    assert result.status_code == 200
    assert result.json() == hours
    before, slots = view(client, department, monday), schedule(client, monday)
    assert_error(assign(client, room1, A_MORNING), 409, OUTSIDE_HOURS)
    assert view(client, department, monday) == before
    assert schedule(client, monday) == slots


def test_n8_slot_from_another_clinic(
    client: TestClient, monday: date, rooms: tuple[str, str, str]
) -> None:
    department, room1, _ = rooms
    before = view(client, department, monday)
    assert_error(assign(client, room1, OTHER_CLINIC), 404, "Время приёма не найдено.")
    assert view(client, department, monday) == before


def test_n9_incompatible_specialty(
    client: TestClient, monday: date, rooms: tuple[str, str, str]
) -> None:
    department, _, _ = rooms
    room = create_room(client, department, "103", "Кардиолог").headers["Location"]
    before = view(client, department, monday)
    assert_error(
        assign(client, room, A_MORNING),
        409,
        "Специальность врача не входит в специализации кабинета.",
    )
    assert view(client, department, monday) == before


def test_n10_started_slot(client: TestClient, rooms: tuple[str, str, str]) -> None:
    department, room1, _ = rooms
    yesterday = local_today() - timedelta(days=1)
    before = view(client, department, yesterday)
    assert_error(
        assign(client, room1, PAST_SLOT), 409, "Назначение возможно только до начала приёма."
    )
    assert view(client, department, yesterday) == before


def test_n11_repeating_assignment(
    client: TestClient, monday: date, rooms: tuple[str, str, str]
) -> None:
    department, room1, _ = rooms
    created(assign(client, room1, A_MORNING))
    before = view(client, department, monday)
    assert_error(assign(client, room1, A_MORNING), 409, "Слот уже назначен в этот кабинет.")
    assert view(client, department, monday) == before


def test_n12_wrong_duration(client: TestClient, monday: date, rooms: tuple[str, str, str]) -> None:
    department, room1, _ = rooms
    before, slots = view(client, department, monday), schedule(client, monday)
    assert_error(
        assign(client, room1, SHORT_SLOT),
        409,
        "Назначить можно только получасовой слот в пределах одной даты по МСК.",
    )
    assert view(client, department, monday) == before
    assert schedule(client, monday) == slots


def test_s4_cancel_booking_keeps_slot_assignment(
    client: TestClient, rooms: tuple[str, str, str]
) -> None:
    _, room1, _ = rooms
    booking = created(
        client.post("/api/appointments", json={"slot_id": A_MORNING, "patient_id": 1})
    )
    assignment = created(assign(client, room1, A_MORNING))
    cancelled = client.post(booking.headers["Location"] + "/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    assert get_json(client, assignment.headers["Location"]) == assignment.json()


def test_s5_unassigned_slots_and_bookings_are_preserved(client: TestClient, monday: date) -> None:
    booked = created(client.post("/api/appointments", json={"slot_id": A_EVENING, "patient_id": 1}))
    slots = schedule(client, monday)
    hours = change_monday(client, "08:00", "19:00")
    update = client.put(HOURS, json=hours)
    assert update.status_code == 200
    assert update.json() == get_json(client, HOURS) == hours
    assert schedule(client, monday) == slots
    assert get_json(client, booked.headers["Location"]) == booked.json()
    new_booking = created(
        client.post("/api/appointments", json={"slot_id": A_LAST, "patient_id": 2})
    )
    assert new_booking.json()["slot_id"] == A_LAST


def test_doctor_day_uses_moscow_midnight(
    client: TestClient, monday: date, rooms: tuple[str, str, str]
) -> None:
    department, room1, room2 = rooms
    assert client.put(HOURS, json=change_monday(client, "00:00", "20:00")).status_code == 200
    first = created(assign(client, room1, A_MIDNIGHT)).json()
    assert first["starts_at"] == f"{monday - timedelta(days=1)}T21:00:00Z"
    before = view(client, department, monday)
    assert before["rooms"][0]["assignments"] == [first]
    assert_error(assign(client, room2, A_MORNING), 409, OTHER_ROOM_SAME_DAY)
    assert view(client, department, monday) == before
    assert view(client, department, monday - timedelta(days=1))["rooms"][0]["assignments"] == []
    second = created(assign(client, room1, A_MORNING)).json()
    assert view(client, department, monday)["rooms"][0]["assignments"] == [first, second]


@pytest.mark.parametrize(
    "days",
    [
        [{"weekday": 1, "opens_at": "09:15", "closes_at": "17:00"}],
        [{"weekday": 1, "opens_at": "17:00", "closes_at": "17:00"}],
        [{"weekday": 1, "opens_at": "09:00", "closes_at": "17:00"}] * 2,
        [{"weekday": 0, "opens_at": "09:00", "closes_at": "17:00"}],
    ],
)
def test_invalid_working_hours_do_not_replace_schedule(
    client: TestClient, days: list[dict]
) -> None:
    before = get_json(client, HOURS)
    response = client.put(HOURS, json={"days": days})
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)
    assert get_json(client, HOURS) == before


def test_duplicate_labels_validation_and_wrong_hierarchy(
    client: TestClient, monday: date, rooms: tuple[str, str, str]
) -> None:
    department, room, _ = rooms
    before = view(client, department, monday)
    assert_error(
        client.post(DEPARTMENTS, json={"name": "  тЕРАпия  "}),
        409,
        "Отделение с таким названием уже существует.",
    )
    assert_error(
        client.post(f"{department}/rooms", json={"number": " 101 ", "specialties": ["Терапевт"]}),
        409,
        "Кабинет с таким номером уже существует в отделении.",
    )
    invalid = client.post(
        f"{department}/rooms", json={"number": "103", "specialties": [" Терапевт ", "терапевт"]}
    )
    assert invalid.status_code == 422
    assert invalid.json()["detail"][0]["loc"] == ["body", "specialties"]
    assert_error(
        client.get(room.replace("/clinics/1/", "/clinics/2/")),
        404,
        "Кабинет не найден в указанном отделении.",
    )
    assert view(client, department, monday) == before
    assert len(get_json(client, DEPARTMENTS)) == 1
