"""API управления отделениями: сценарии документа проектирования.

ID сценария (S1, S2, N1–N5, B1, B2) — в названии и докстринге теста. Тесты обращаются
только к JSON API через client и не импортируют новые модели приложения: так их можно
прогнать на master без реализации и убедиться, что они падают.
"""

from datetime import date, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.models import local_today
from app.repository import SCHEDULE_INTERVALS_SCHEMA, SCHEMA, ClinicRepository

DAY = local_today() + timedelta(days=7)  # «20 января» в сценариях документа
NEXT = DAY + timedelta(days=1)  # «21 января»
SOKOLOVA = ("Соколова Анна Сергеевна", "09:00", "11:00")
ORLOV = ("Орлов Иван Петрович", "11:00", "13:00")


def iso(day: date) -> str:
    return day.isoformat()


def assignment_payload(doctor_id: int, day: date, start: str, end: str) -> dict:
    return {"doctor_id": doctor_id, "date": iso(day), "start_time": start, "end_time": end}


def assign(client: TestClient, room_id: int, payload: dict):
    return client.post(f"/api/rooms/{room_id}/assignments", json=payload)


def call(client: TestClient, method: str, path: str, payload: dict | None):
    """Запрос с телом JSON или без него."""
    return getattr(client, method)(path, **({"json": payload} if payload is not None else {}))


def create_interval(client: TestClient, doctor_id: int, day: date, start: str, end: str) -> None:
    response = client.post(
        "/api/schedule-intervals",
        json={
            "clinic_id": 1,
            "doctor_id": doctor_id,
            "date": iso(day),
            "start_time": start,
            "end_time": end,
            "break_start": None,
            "break_end": None,
        },
    )
    assert response.status_code == 201, response.text


def who_takes(client: TestClient, room_id: int, day: date) -> list[tuple[str, str, str]]:
    """Кто и когда принимает в кабинете в указанный день."""
    response = client.get(f"/api/rooms/{room_id}/assignments", params={"date": iso(day)})
    assert response.status_code == 200, response.text
    return [(item["full_name"], item["start_time"], item["end_time"]) for item in response.json()]


def prepare(client: TestClient, hours: tuple[str, str] | None = ("08:00", "20:00")) -> dict:
    """Данные сценариев: отделение «Терапевтическое» с кабинетами 101 и 102,
    рабочие интервалы Соколовой (врач 1) и Орлова (врач 2) 09:00–13:00 на DAY."""
    if hours is not None:
        response = client.put(
            "/api/clinics/1/working-hours", json={"opens_at": hours[0], "closes_at": hours[1]}
        )
        assert response.status_code == 200, response.text
    create_interval(client, 1, DAY, "09:00", "13:00")
    create_interval(client, 2, DAY, "09:00", "13:00")
    response = client.post("/api/clinics/1/departments", json={"name": "Терапевтическое"})
    assert response.status_code == 201, response.text
    department_id = response.json()["id"]
    rooms = {}
    for number in ("101", "102"):
        response = client.post(
            f"/api/departments/{department_id}/rooms",
            json={"number": number, "specializations": ["Терапевт", "Кардиолог"]},
        )
        assert response.status_code == 201, response.text
        rooms[number] = response.json()["id"]
    return {"department_id": department_id, "rooms": rooms}


def prepare_with_sokolova(client: TestClient) -> dict:
    """Данные сценариев плюс назначение Соколовой в кабинет 101 на 09:00–11:00."""
    data = prepare(client)
    response = assign(client, data["rooms"]["101"], assignment_payload(1, DAY, "09:00", "11:00"))
    assert response.status_code == 201, response.text
    return data


# --- Позитивные сценарии ------------------------------------------------------------------------


def test_s1_admin_creates_department_room_and_assignment(client: TestClient) -> None:
    """S1: задать часы, создать интервал и отделение с кабинетом, назначить врача, открыть отделение."""
    data = prepare(client)
    room_101 = data["rooms"]["101"]
    response = assign(client, room_101, assignment_payload(1, DAY, "09:00", "11:00"))
    assert response.status_code == 201, response.text
    assert response.headers["location"] == f"/api/rooms/{room_101}/assignments?date={iso(DAY)}"
    assert response.json() == {
        "id": response.json()["id"],
        "room_id": room_101,
        "doctor_id": 1,
        "date": iso(DAY),
        "start_time": "09:00",
        "end_time": "11:00",
    }
    # Отделение видно в списке поликлиники.
    response = client.get("/api/clinics/1/departments")
    assert response.status_code == 200
    assert [(item["id"], item["name"]) for item in response.json()] == [
        (data["department_id"], "Терапевтическое")
    ]
    # Кабинет и врач — в отделении; кабинет без назначений тоже показан.
    response = client.get(f"/api/departments/{data['department_id']}", params={"date": iso(DAY)})
    assert response.status_code == 200
    assert response.json() == {
        "id": data["department_id"],
        "clinic_id": 1,
        "name": "Терапевтическое",
        "rooms": [
            {
                "id": room_101,
                "number": "101",
                "specializations": ["Кардиолог", "Терапевт"],
                "assignments": [
                    {
                        "id": response.json()["rooms"][0]["assignments"][0]["id"],
                        "doctor_id": 1,
                        "full_name": SOKOLOVA[0],
                        "start_time": "09:00",
                        "end_time": "11:00",
                    }
                ],
            },
            {
                "id": data["rooms"]["102"],
                "number": "102",
                "specializations": ["Кардиолог", "Терапевт"],
                "assignments": [],
            },
        ],
    }


def test_s2_room_shows_specializations_and_assignments(client: TestClient) -> None:
    """S2: открыть кабинет 101 после назначений — две специализации, Соколова 09:00–11:00 и Орлов 11:00–13:00."""
    data = prepare_with_sokolova(client)
    room_101 = data["rooms"]["101"]
    response = assign(client, room_101, assignment_payload(2, DAY, "11:00", "13:00"))
    assert response.status_code == 201, response.text
    response = client.get(f"/api/rooms/{room_101}")
    assert response.status_code == 200
    assert response.json() == {
        "id": room_101,
        "department_id": data["department_id"],
        "number": "101",
        "specializations": ["Кардиолог", "Терапевт"],
    }
    assert who_takes(client, room_101, DAY) == [SOKOLOVA, ORLOV]
    # Без даты отделение показывается на текущий день: назначений на него нет.
    response = client.get(f"/api/departments/{data['department_id']}")
    assert response.status_code == 200
    assert [room["assignments"] for room in response.json()["rooms"]] == [[], []]


# --- Отказы по правилам -------------------------------------------------------------------------


def test_n1_doctor_cannot_take_two_rooms_at_once(client: TestClient) -> None:
    """N1 (П1): Соколова уже принимает в 101 с 09:00 до 11:00; её же назначение на 10:00–12:00 — 409."""
    data = prepare_with_sokolova(client)
    response = assign(client, data["rooms"]["101"], assignment_payload(1, DAY, "10:00", "12:00"))
    assert response.status_code == 409
    assert response.json() == {"detail": "У врача уже есть назначение на это время."}
    assert who_takes(client, data["rooms"]["101"], DAY) == [SOKOLOVA]
    assert who_takes(client, data["rooms"]["102"], DAY) == []


def test_n2_room_cannot_host_two_doctors_at_once(client: TestClient) -> None:
    """N2 (П2): Орлов в кабинет 101 на 10:30–12:30 поверх приёма Соколовой — 409."""
    data = prepare_with_sokolova(client)
    response = assign(client, data["rooms"]["101"], assignment_payload(2, DAY, "10:30", "12:30"))
    assert response.status_code == 409
    assert response.json() == {"detail": "Кабинет занят на это время."}
    assert who_takes(client, data["rooms"]["101"], DAY) == [SOKOLOVA]


def test_n3_doctor_takes_only_one_room_per_day(client: TestClient) -> None:
    """N3 (П3): Соколова в кабинет 102 на 11:00–13:00 — тот же день, по времени не пересекается — 409."""
    data = prepare_with_sokolova(client)
    response = assign(client, data["rooms"]["102"], assignment_payload(1, DAY, "11:00", "13:00"))
    assert response.status_code == 409
    assert response.json() == {"detail": "Врач уже принимает в этот день в другом кабинете."}
    assert who_takes(client, data["rooms"]["102"], DAY) == []
    assert who_takes(client, data["rooms"]["101"], DAY) == [SOKOLOVA]


def test_n4_assignment_must_fit_clinic_hours(client: TestClient) -> None:
    """N4 (П4): Орлов в кабинет 102 на 19:30–21:00 — окончание после закрытия (20:00) — 409."""
    data = prepare_with_sokolova(client)
    response = assign(client, data["rooms"]["102"], assignment_payload(2, DAY, "19:30", "21:00"))
    assert response.status_code == 409
    assert response.json() == {"detail": "Время назначения выходит за рабочие часы поликлиники."}
    assert who_takes(client, data["rooms"]["102"], DAY) == []


def test_n5_doctor_from_another_clinic_is_rejected(client: TestClient) -> None:
    """N5: врач из поликлиники №02 (id 3) в кабинет 101 — 404, назначение не создано."""
    data = prepare_with_sokolova(client)
    response = assign(client, data["rooms"]["101"], assignment_payload(3, DAY, "11:00", "13:00"))
    assert response.status_code == 404
    assert response.json() == {"detail": "Врач работает в другой поликлинике."}
    assert who_takes(client, data["rooms"]["101"], DAY) == [SOKOLOVA]


# --- Граничные случаи ---------------------------------------------------------------------------


def test_b1_adjacent_assignment_in_the_same_room_is_allowed(client: TestClient) -> None:
    """B1: Орлов в кабинет 101 на 11:00–13:00 встык к приёму Соколовой — 201."""
    data = prepare_with_sokolova(client)
    response = assign(client, data["rooms"]["101"], assignment_payload(2, DAY, "11:00", "13:00"))
    assert response.status_code == 201, response.text
    assert who_takes(client, data["rooms"]["101"], DAY) == [SOKOLOVA, ORLOV]


def test_b2_assignment_ending_at_closing_on_another_day_is_allowed(client: TestClient) -> None:
    """B2: интервал Орлова 18:00–20:00 на следующий день и назначение в кабинет 102 на 18:00–20:00 — 201."""
    data = prepare_with_sokolova(client)
    create_interval(client, 2, NEXT, "18:00", "20:00")
    response = assign(client, data["rooms"]["102"], assignment_payload(2, NEXT, "18:00", "20:00"))
    assert response.status_code == 201, response.text
    assert who_takes(client, data["rooms"]["102"], NEXT) == [
        ("Орлов Иван Петрович", "18:00", "20:00")
    ]
    # Назначения другого дня не попадают в просмотр.
    assert who_takes(client, data["rooms"]["102"], DAY) == []


# --- Дополнительно к сценариям ------------------------------------------------------------------


def test_refusal_names_the_first_broken_rule(client: TestClient) -> None:
    """Порядок отказов П1, П2, П3, П4: при нескольких нарушениях называется первое."""
    data = prepare_with_sokolova(client)
    room_101, room_102 = data["rooms"]["101"], data["rooms"]["102"]
    # Нарушены П1 и П3 — называется П1.
    response = assign(client, room_102, assignment_payload(1, DAY, "10:00", "12:00"))
    assert response.json() == {"detail": "У врача уже есть назначение на это время."}
    # Орлов уже принимает в этот день в 102: в 101 на 10:30–12:30 нарушены П2 и П3 — называется П2.
    assert assign(client, room_102, assignment_payload(2, DAY, "09:00", "10:00")).status_code == 201
    response = assign(client, room_101, assignment_payload(2, DAY, "10:30", "12:30"))
    assert response.json() == {"detail": "Кабинет занят на это время."}
    # Соколова в 102 на 19:30–21:00: нарушены П3 и П4 — называется П3.
    response = assign(client, room_102, assignment_payload(1, DAY, "19:30", "21:00"))
    assert response.json() == {"detail": "Врач уже принимает в этот день в другом кабинете."}


def test_duplicate_department_and_room_are_rejected(client: TestClient) -> None:
    data = prepare(client)
    response = client.post("/api/clinics/1/departments", json={"name": "Терапевтическое"})
    assert response.status_code == 409
    assert response.json() == {"detail": "Отделение с таким названием уже есть."}
    response = client.post(
        f"/api/departments/{data['department_id']}/rooms",
        json={"number": "101", "specializations": ["Терапевт"]},
    )
    assert response.status_code == 409
    assert response.json() == {"detail": "Кабинет с таким номером уже есть."}
    assert client.get("/api/clinics/1/departments").json() == [
        {"id": data["department_id"], "clinic_id": 1, "name": "Терапевтическое"}
    ]
    # Те же названия в другой поликлинике и тот же номер в другом отделении разрешены.
    other = client.post("/api/clinics/2/departments", json={"name": "Терапевтическое"})
    assert other.status_code == 201
    assert other.headers["location"] == f"/api/departments/{other.json()['id']}"
    response = client.post(
        f"/api/departments/{other.json()['id']}/rooms",
        json={"number": "101", "specializations": ["Терапевт"]},
    )
    assert response.status_code == 201
    assert response.headers["location"] == f"/api/rooms/{response.json()['id']}"


def test_unknown_entities_return_404(client: TestClient) -> None:
    data = prepare(client)
    room_101 = data["rooms"]["101"]
    cases = [
        ("put", "/api/clinics/999/working-hours", {"opens_at": "08:00", "closes_at": "20:00"}),
        ("get", "/api/clinics/999/departments", None),
        ("post", "/api/clinics/999/departments", {"name": "Хирургическое"}),
        ("get", "/api/departments/999", None),
        ("post", "/api/departments/999/rooms", {"number": "1", "specializations": ["Терапевт"]}),
        ("get", "/api/rooms/999", None),
        ("get", "/api/rooms/999/assignments?date=" + iso(DAY), None),
        ("post", "/api/rooms/999/assignments", assignment_payload(1, DAY, "09:00", "11:00")),
        (
            "post",
            f"/api/rooms/{room_101}/assignments",
            assignment_payload(999, DAY, "09:00", "11:00"),
        ),
    ]
    for method, path, payload in cases:
        response = call(client, method, path, payload)
        assert response.status_code == 404, (path, response.text)
        assert isinstance(response.json()["detail"], str)
    assert who_takes(client, room_101, DAY) == []
    # Некорректная дата — ошибка валидации, а не «не найдено».
    assert client.get("/api/departments/999?date=invalid").status_code == 422
    assert client.get("/api/departments/999").status_code == 404


def test_invalid_input_returns_422_and_changes_nothing(client: TestClient) -> None:
    data = prepare(client)
    room_101 = data["rooms"]["101"]
    day = iso(DAY)
    cases = [
        (
            "put",
            "/api/clinics/1/working-hours",
            {"opens_at": "20:00", "closes_at": "08:00"},
            "позже начала",
        ),
        (
            "put",
            "/api/clinics/1/working-hours",
            {"opens_at": "08:15", "closes_at": "20:00"},
            "получаса",
        ),
        ("put", "/api/clinics/1/working-hours", {"opens_at": "08:00"}, "missing"),
        (
            "post",
            "/api/schedule-intervals",
            {
                "clinic_id": 1,
                "doctor_id": 1,
                "date": day,
                "start_time": "09:15",
                "end_time": "10:00",
                "break_start": None,
                "break_end": None,
            },
            "получаса",
        ),
        ("post", "/api/clinics/1/departments", {"name": "   "}, "at least 1"),
        ("post", "/api/clinics/1/departments", {"name": "x" * 121}, "at most 120"),
        (
            "post",
            f"/api/departments/{data['department_id']}/rooms",
            {"number": "101", "specializations": []},
            "at least 1",
        ),
        (
            "post",
            f"/api/departments/{data['department_id']}/rooms",
            {"number": "101", "specializations": ["Терапевт", "Терапевт"]},
            "повторяться",
        ),
        (
            "post",
            f"/api/departments/{data['department_id']}/rooms",
            {"number": "1", "specializations": ["Терапевт"], "floor": "2"},
            "extra_forbidden",
        ),
        (
            "post",
            f"/api/rooms/{room_101}/assignments",
            assignment_payload(1, DAY, "12:00", "11:00"),
            "позже начала",
        ),
        (
            "post",
            f"/api/rooms/{room_101}/assignments",
            assignment_payload(1, DAY, "09:00", "10:00:00"),
            "ЧЧ:ММ",
        ),
        (
            "post",
            f"/api/rooms/{room_101}/assignments",
            assignment_payload(1, DAY, "09:00", "10:15"),
            "получаса",
        ),
        (
            "post",
            f"/api/rooms/{room_101}/assignments",
            assignment_payload(0, DAY, "09:00", "10:00"),
            "greater than or equal to 1",
        ),
        (
            "post",
            f"/api/rooms/{room_101}/assignments",
            {"doctor_id": 1, "date": day, "start_time": "09:00", "end_time": "10:00", "room_id": 5},
            "extra_forbidden",
        ),
    ]
    for method, path, payload, fragment in cases:
        response = call(client, method, path, payload)
        assert response.status_code == 422, (path, response.text)
        assert isinstance(response.json()["detail"], list), path
        assert fragment in response.text, path
    assert client.get("/api/clinics/1/departments").json() == [
        {"id": data["department_id"], "clinic_id": 1, "name": "Терапевтическое"}
    ]
    assert who_takes(client, room_101, DAY) == []


def test_schedule_interval_must_fit_clinic_hours(client: TestClient) -> None:
    """П4 для рабочего интервала: интервал вне часов поликлиники не создаётся и слотов не даёт."""
    response = client.put(
        "/api/clinics/1/working-hours", json={"opens_at": "08:00", "closes_at": "12:00"}
    )
    assert response.status_code == 200
    assert response.json() == {
        "id": 1,
        "name": "Поликлиника №01",
        "address": "ул. Учебная, д. 1",
        "opens_at": "08:00",
        "closes_at": "12:00",
    }
    payload = {
        "clinic_id": 1,
        "doctor_id": 1,
        "date": iso(DAY),
        "start_time": "11:00",
        "end_time": "13:00",
        "break_start": None,
        "break_end": None,
    }
    response = client.post("/api/schedule-intervals", json=payload)
    assert response.status_code == 409
    assert response.json() == {"detail": "Рабочий интервал выходит за рабочие часы поликлиники."}
    assert client.get("/api/slots", params={"clinic_id": 1, "date": iso(DAY)}).json() == []
    # Окончание ровно в закрытие разрешено.
    response = client.post("/api/schedule-intervals", json={**payload, "end_time": "12:00"})
    assert response.status_code == 201, response.text
    assert response.headers["location"] == f"/api/slots?clinic_id=1&date={iso(DAY)}"
    assert response.json() == {**payload, "end_time": "12:00"}


def test_changing_hours_keeps_existing_assignments(client: TestClient) -> None:
    data = prepare_with_sokolova(client)
    room_102 = data["rooms"]["102"]
    response = client.put(
        "/api/clinics/1/working-hours", json={"opens_at": "10:00", "closes_at": "12:00"}
    )
    assert response.status_code == 200
    # Прежнее назначение сохраняется, хотя теперь выходит за часы.
    assert who_takes(client, data["rooms"]["101"], DAY) == [SOKOLOVA]
    response = assign(client, room_102, assignment_payload(2, DAY, "09:30", "11:00"))
    assert response.status_code == 409
    assert response.json() == {"detail": "Время назначения выходит за рабочие часы поликлиники."}
    assert assign(client, room_102, assignment_payload(2, DAY, "11:00", "12:00")).status_code == 201
    assert who_takes(client, room_102, DAY) == [("Орлов Иван Петрович", "11:00", "12:00")]


def test_without_clinic_hours_rule_p4_is_not_applied(client: TestClient) -> None:
    data = prepare(client, hours=None)
    response = assign(client, data["rooms"]["101"], assignment_payload(1, DAY, "07:30", "23:30"))
    assert response.status_code == 201, response.text
    assert who_takes(client, data["rooms"]["101"], DAY) == [
        ("Соколова Анна Сергеевна", "07:30", "23:30")
    ]


def test_migration_from_version_2_keeps_data(tmp_path: Path) -> None:
    """База версии 2 открывается: схема становится версией 3, данные на месте, отделения работают."""
    repository = ClinicRepository(tmp_path / "legacy.sqlite3")
    today = local_today()
    with repository._connect() as connection:
        connection.executescript(SCHEMA + SCHEDULE_INTERVALS_SCHEMA + "PRAGMA user_version = 2;")
        connection.execute(
            "INSERT INTO clinics (id, name, address) VALUES (1, 'Старая', 'ул. Старая, д. 1')"
        )
        connection.execute(
            "INSERT INTO doctors VALUES (1, 1, 'Соколова Анна Сергеевна', 'Терапевт')"
        )
    previous = repository.list_doctors(1)
    with TestClient(create_app(repository.database_path), base_url="http://127.0.0.1") as client:
        with repository._connect() as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == 3
            hours = connection.execute(
                "SELECT opens_at, closes_at FROM clinics WHERE id = 1"
            ).fetchone()
            assert tuple(hours) == (None, None)
        assert client.get("/api/clinics").json() == [
            {"id": 1, "name": "Старая", "address": "ул. Старая, д. 1"}
        ]
        assert repository.list_doctors(1) == previous
        response = client.post("/api/clinics/1/departments", json={"name": "Терапевтическое"})
        assert response.status_code == 201
        room = client.post(
            f"/api/departments/{response.json()['id']}/rooms",
            json={"number": "1", "specializations": ["Терапевт"]},
        )
        assert room.status_code == 201
        day = today + timedelta(days=3)
        assignment = client.post(
            f"/api/rooms/{room.json()['id']}/assignments",
            json=assignment_payload(1, day, "09:00", "10:00"),
        )
        assert assignment.status_code == 201
    repository.initialize()  # повторный запуск ничего не дублирует
    with repository._connect() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 3
        assert connection.execute("SELECT count(*) FROM assignments").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM doctors").fetchone()[0] == 1
    assert repository.list_doctors(1) == previous
