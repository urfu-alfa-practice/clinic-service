"""Сценарии раунда 2. Каждое приложение работает с отдельной временной SQLite."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from pathlib import Path
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from app.demo import populate_demo
from app.main import create_app
from app.models import LOCAL_TIMEZONE, ScheduleIntervalCreate, local_today
from app.repository import SCHEDULE_INTERVALS_SCHEMA, SCHEMA, ClinicRepository

BASE_URL = "http://127.0.0.1"
HOURS = "/api/clinics/1/hours"
DEPARTMENTS = "/api/clinics/1/departments"
DEFAULT_HOURS = {"opens_at": "08:00", "closes_at": "20:00"}
SPECIALTIES = ["Кардиолог", "Терапевт"]


@pytest.fixture
def api(tmp_path: Path) -> Iterator[TestClient]:
    app = create_app(tmp_path / "clinic.sqlite3", demo=True)
    with TestClient(app, base_url=BASE_URL) as client:
        yield client


@pytest.fixture
def day() -> date:
    return local_today() + timedelta(days=1)


def get(api: TestClient, path: str, **params):
    response = api.get(path, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def slot(api: TestClient, day: date, doctor: int, at: str, clinic: int = 1) -> dict:
    slots = get(api, "/api/slots", clinic_id=clinic, date=day.isoformat())
    start = datetime.fromisoformat(f"{day}T{at}").replace(tzinfo=LOCAL_TIMEZONE)
    return next(
        item
        for item in slots
        if item["doctor_id"] == doctor and datetime.fromisoformat(item["starts_at"]) == start
    )


def set_hours(api: TestClient, opening: str = "09:00", closing: str = "11:00") -> None:
    hours = {"opens_at": opening, "closes_at": closing}
    response = api.put(HOURS, json=hours)
    assert response.status_code == 200, response.text
    assert response.json() == get(api, HOURS) == hours


def create_department(api: TestClient, name: str = "Диагностика") -> int:
    response = api.post(DEPARTMENTS, json={"name": name})
    assert response.status_code == 201, response.text
    department = response.json()
    key = department["id"]
    assert department == {"id": key, "clinic_id": 1, "name": name.strip()}
    assert response.headers["Location"] == f"/api/departments/{key}"
    assert get(api, response.headers["Location"]) == {
        **department,
        "rooms": [],
        "date": local_today().isoformat(),
    }
    return key


def create_room(api: TestClient, department: int, number: str) -> dict:
    response = api.post(
        f"/api/departments/{department}/rooms",
        json={"number": number, "specialties": ["Терапевт", "Кардиолог"]},
    )
    assert response.status_code == 201, response.text
    room = response.json()
    assert response.headers["Location"] == f"/api/rooms/{room['id']}"
    assert (
        room
        == get(api, response.headers["Location"])
        == {
            "id": room["id"],
            "department_id": department,
            "number": number,
            "specialties": SPECIALTIES,
        }
    )
    return room


def assign(api: TestClient, room: int, item: dict) -> dict:
    response = api.post(f"/api/rooms/{room}/assignments", json={"slot_id": item["id"]})
    assert response.status_code == 201, response.text
    assert response.headers["Location"] == f"/api/assignments/{item['id']}"
    result = response.json()
    assert (
        result
        == get(api, response.headers["Location"])
        == {
            "slot_id": item["id"],
            "room_id": room,
            "doctor_id": item["doctor_id"],
            "full_name": item["doctor_name"],
            "specialty": item["specialty"],
            "starts_at": item["starts_at"],
            "ends_at": item["ends_at"],
        }
    )
    return result


def view(api: TestClient, department: int, day: date) -> dict:
    return get(api, f"/api/departments/{department}", date=day.isoformat())


def prepare(api: TestClient, day: date, *, occupied: bool = True) -> tuple[int, int, int]:
    set_hours(api)
    department = create_department(api)
    first = create_room(api, department, "101")["id"]
    second = create_room(api, department, "102")["id"]
    if occupied:
        assign(api, first, slot(api, day, 1, "09:00"))
    return department, first, second


def snapshot(api: TestClient, day: date) -> dict:
    return {
        "hours": get(api, HOURS),
        "departments": [view(api, dep["id"], day) for dep in get(api, DEPARTMENTS)],
        "slots": get(api, "/api/slots", clinic_id=1, date=day.isoformat()),
        "appointments": get(api, "/api/appointments"),
    }


def reject_assignment(
    api: TestClient, day: date, room: int, item: dict, detail: str, status: int = 409
) -> None:
    before = snapshot(api, day)
    url = f"/api/assignments/{item['id']}"
    prior = api.get(url)
    response = api.post(f"/api/rooms/{room}/assignments", json={"slot_id": item["id"]})
    assert response.status_code == status, response.text
    assert response.json() == {"detail": detail}
    assert snapshot(api, day) == before
    after = api.get(url)
    assert (after.status_code, after.json()) == (prior.status_code, prior.json())


def add_midnight_slot(tmp_path: Path, day: date) -> None:
    # Рабочие интервалы в исходном сервисе создаются только через HTML.
    ClinicRepository(tmp_path / "clinic.sqlite3").create_schedule_interval(
        ScheduleIntervalCreate(
            clinic_id=1, doctor_id=1, date=day, start_time="00:00", end_time="00:30"
        )
    )


def test_s1_department_with_booked_demo_slot(api: TestClient, day: date) -> None:
    assert get(api, HOURS) == DEFAULT_HOURS
    assert get(api, DEPARTMENTS) == []
    set_hours(api)
    department = create_department(api, " Диагностика ")
    listing = {"id": department, "clinic_id": 1, "name": "Диагностика"}
    assert get(api, DEPARTMENTS) == [listing]
    assert get(api, "/api/clinics/2/departments") == []
    assert get(api, "/api/clinics/2/hours") == DEFAULT_HOURS
    first = create_room(api, department, "101")
    second = create_room(api, department, "102")
    booked = slot(api, day, 1, "09:00")
    assert booked["appointment_id"] is not None
    appointment_url = f"/api/appointments/{booked['appointment_id']}"
    before = get(api, appointment_url)
    assignment = assign(api, first["id"], booked)
    assert view(api, department, day) == {
        **listing,
        "date": day.isoformat(),
        "rooms": [{**first, "assignments": [assignment]}, {**second, "assignments": []}],
    }
    assert slot(api, day, 1, "09:00") == booked
    assert get(api, appointment_url) == before


def test_s2_touching_slots_and_inclusive_hours(api: TestClient, day: date) -> None:
    department, first, _ = prepare(api, day)
    opening = get(api, f"/api/assignments/{slot(api, day, 1, '09:00')['id']}")
    closing = assign(api, first, slot(api, day, 1, "10:30"))
    adjacent = assign(api, first, slot(api, day, 2, "09:30"))
    assert opening["ends_at"] == adjacent["starts_at"]
    assert view(api, department, day)["rooms"][0]["assignments"] == [opening, adjacent, closing]


def test_s3_next_moscow_day_same_utc_date(api: TestClient, day: date, tmp_path: Path) -> None:
    department, _, second = prepare(api, day)
    set_hours(api, opening="00:00")
    before = view(api, department, day)
    tomorrow = day + timedelta(days=1)
    add_midnight_slot(tmp_path, tomorrow)
    midnight = slot(api, tomorrow, 1, "00:00")
    assert datetime.fromisoformat(midnight["starts_at"]).date() == day
    assignment = assign(api, second, midnight)
    assert view(api, department, day) == before
    rooms = view(api, department, tomorrow)["rooms"]
    assert rooms[0]["assignments"] == []
    assert rooms[1]["assignments"] == [assignment]


def test_s4_parallel_doctors_in_different_rooms(api: TestClient, day: date) -> None:
    department, _, second = prepare(api, day)
    free = slot(api, day, 2, "09:00")
    assert free["is_available"]
    assignment = assign(api, second, free)
    rooms = view(api, department, day)["rooms"]
    assert rooms[0]["assignments"][0]["doctor_id"] == 1
    assert rooms[1]["assignments"] == [assignment]
    assert slot(api, day, 2, "09:00") == free
    booking = api.post("/api/appointments", json={"slot_id": free["id"], "patient_id": 6})
    assert booking.status_code == 201
    assert api.post(booking.headers["Location"] + "/cancel").status_code == 200
    assert view(api, department, day)["rooms"] == rooms


def test_s5_upgrade_v2_and_restart(tmp_path: Path, day: date) -> None:
    path = tmp_path / "clinic.sqlite3"
    repository = ClinicRepository(path)
    with repository._connect() as db:
        db.executescript(SCHEMA + SCHEDULE_INTERVALS_SCHEMA + "PRAGMA user_version = 2;")
        populate_demo(db, today=day - timedelta(days=1))
    add_midnight_slot(tmp_path, day)

    def old_tables() -> dict:
        tables = (
            "clinics",
            "doctors",
            "patients",
            "slots",
            "schedule_intervals",
            "appointments",
            "lab_results",
        )
        with repository._connect() as db:
            return {
                name: db.execute(f"SELECT * FROM {name} ORDER BY rowid").fetchall()
                for name in tables
            }

    before = old_tables()
    for _ in range(2):
        with TestClient(create_app(path, demo=True), base_url=BASE_URL) as client:
            assert get(client, HOURS) == DEFAULT_HOURS
            assert get(client, DEPARTMENTS) == []
            assert old_tables() == before
            with repository._connect() as db:
                assert db.execute("PRAGMA user_version").fetchone()[0] == 3
                assert not db.execute("PRAGMA foreign_key_check").fetchall()
                assert db.execute("SELECT COUNT(*) FROM room_assignments").fetchone()[0] == 0


def test_n1_same_slot_in_another_room_takes_priority(api: TestClient, day: date) -> None:
    _, _, second = prepare(api, day)
    reject_assignment(
        api,
        day,
        second,
        slot(api, day, 1, "09:00"),
        "Врач уже принимает в другом кабинете в это время",
    )


def test_n2_room_occupied_by_another_doctor(api: TestClient, day: date) -> None:
    _, first, _ = prepare(api, day)
    reject_assignment(api, day, first, slot(api, day, 2, "09:00"), "Кабинет занят другим врачом")


def test_n3_another_room_without_overlap(api: TestClient, day: date) -> None:
    _, _, second = prepare(api, day)
    reject_assignment(
        api,
        day,
        second,
        slot(api, day, 1, "09:30"),
        "Врач уже назначен в другой кабинет на эту дату",
    )


def test_n4_slot_ends_after_closing(api: TestClient, day: date) -> None:
    _, first, _ = prepare(api, day)
    set_hours(api, closing="10:45")
    reject_assignment(
        api, day, first, slot(api, day, 1, "10:30"), "Слот выходит за рабочие часы поликлиники"
    )


def test_n5_slot_starts_before_opening(api: TestClient, day: date) -> None:
    _, first, _ = prepare(api, day, occupied=False)
    set_hours(api, opening="09:15")
    reject_assignment(
        api, day, first, slot(api, day, 1, "09:00"), "Слот выходит за рабочие часы поликлиники"
    )


def test_n6_changing_hours_would_invalidate_assignment(api: TestClient, day: date) -> None:
    prepare(api, day)
    before = snapshot(api, day)
    response = api.put(HOURS, json={"opens_at": "09:15", "closes_at": "11:00"})
    assert response.status_code == 409
    assert response.json() == {"detail": "Новые часы нарушают существующие назначения"}
    assert snapshot(api, day) == before


def test_n7_concurrent_assignments_to_one_room(api: TestClient, day: date) -> None:
    _, first, _ = prepare(api, day, occupied=False)
    before = snapshot(api, day)
    ids = [slot(api, day, doctor, "09:00")["id"] for doctor in (1, 2)]
    barrier = Barrier(2)

    def attempt(slot_id: int):
        barrier.wait(timeout=5)
        return api.post(f"/api/rooms/{first}/assignments", json={"slot_id": slot_id})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, ids))
    assert sorted(response.status_code for response in results) == [201, 409]
    winner = next(i for i, response in enumerate(results) if response.status_code == 201)
    assert results[1 - winner].json() == {"detail": "Кабинет занят другим врачом"}
    assignment = results[winner].json()
    assert assignment["slot_id"] == ids[winner]
    assert assignment["room_id"] == first
    assert api.get(f"/api/assignments/{ids[1 - winner]}").status_code == 404
    before["departments"][0]["rooms"][0]["assignments"] = [assignment]
    assert snapshot(api, day) == before


def test_n8_same_moscow_day_different_utc_dates(api: TestClient, day: date, tmp_path: Path) -> None:
    prepare(api, day)
    set_hours(api, opening="00:00")
    add_midnight_slot(tmp_path, day)
    midnight = slot(api, day, 1, "00:00")
    assert datetime.fromisoformat(midnight["starts_at"]).date() == day - timedelta(days=1)
    other = create_department(api, "Терапия")
    room = create_room(api, other, "101")
    reject_assignment(
        api, day, room["id"], midnight, "Врач уже назначен в другой кабинет на эту дату"
    )


def test_wrong_clinic_and_specialty(api: TestClient, day: date) -> None:
    department, first, _ = prepare(api, day, occupied=False)
    reject_assignment(
        api, day, first, slot(api, day, 3, "09:00", clinic=2), "Врач из другой поликлиники."
    )
    response = api.post(
        f"/api/departments/{department}/rooms", json={"number": "103", "specialties": ["Терапевт"]}
    )
    assert response.status_code == 201
    reject_assignment(
        api,
        day,
        response.json()["id"],
        slot(api, day, 2, "09:00"),
        "Специальность врача не подходит кабинету.",
    )


def test_repeated_assignment_and_past_slot(api: TestClient, day: date) -> None:
    _, first, _ = prepare(api, day)
    reject_assignment(
        api, day, first, slot(api, day, 1, "09:00"), "Слот уже назначен в этот кабинет."
    )
    yesterday = day - timedelta(days=2)
    reject_assignment(api, yesterday, first, slot(api, yesterday, 1, "09:00"), "Слот уже начался.")


def test_unknown_room_or_slot(api: TestClient, day: date) -> None:
    _, first, _ = prepare(api, day)
    reject_assignment(api, day, 999, slot(api, day, 1, "09:30"), "Кабинет не найден.", 404)
    reject_assignment(api, day, first, {"id": 99999}, "Время приёма не найдено.", 404)


def test_invalid_assignment_does_not_override_schedule(api: TestClient, day: date) -> None:
    _, first, _ = prepare(api, day)
    before = snapshot(api, day)
    for payload in [
        {"slot_id": slot(api, day, 1, "09:30")["id"], "doctor_id": 2},
        {"slot_id": 0},
        {"slot_id": 2**63},
        {"slot_id": True},
        {},
    ]:
        response = api.post(f"/api/rooms/{first}/assignments", json=payload)
        assert response.status_code == 422
        assert isinstance(response.json()["detail"], list)
        assert snapshot(api, day) == before


def test_reject_duplicate_and_invalid_names(api: TestClient, day: date) -> None:
    department, _, _ = prepare(api, day)
    before = snapshot(api, day)
    duplicate = api.post(DEPARTMENTS, json={"name": " Диагностика "})
    assert duplicate.status_code == 409
    assert duplicate.json() == {"detail": "Отделение с таким названием уже есть."}
    assert api.post(DEPARTMENTS, json={"name": "  "}).status_code == 422
    rooms = f"/api/departments/{department}/rooms"
    duplicate = api.post(rooms, json={"number": " 101 ", "specialties": ["Терапевт"]})
    assert duplicate.status_code == 409
    assert duplicate.json() == {"detail": "Номер занят в этом отделении."}
    for values in ([], [" "], ["Терапевт", " Терапевт "], ["Терапевт\x00"]):
        response = api.post(rooms, json={"number": "103", "specialties": values})
        assert response.status_code == 422
        assert response.json()["detail"][0]["loc"][:2] == ["body", "specialties"]
    assert snapshot(api, day) == before


@pytest.mark.parametrize(
    ("opening", "closing"),
    [("9:00", "11:00"), ("08:00", "24:00"), ("09:00", "09:00"), ("20:00", "08:00")],
)
def test_invalid_hours(api: TestClient, opening: str, closing: str) -> None:
    response = api.put(HOURS, json={"opens_at": opening, "closes_at": closing})
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)
    assert get(api, HOURS) == DEFAULT_HOURS


@pytest.mark.parametrize(
    ("path", "detail"),
    [
        ("/api/clinics/999/hours", "Поликлиника не найдена."),
        ("/api/clinics/999/departments", "Поликлиника не найдена."),
        ("/api/departments/999", "Отделение не найдено."),
        ("/api/rooms/999", "Кабинет не найден."),
        ("/api/assignments/999", "Назначение не найдено."),
    ],
)
def test_missing_resource(api: TestClient, path: str, detail: str) -> None:
    response = api.get(path)
    assert response.status_code == 404
    assert response.json() == {"detail": detail}


def test_hours_and_department_survive_restart(api: TestClient, day: date, tmp_path: Path) -> None:
    prepare(api, day)
    before = snapshot(api, day)
    with TestClient(
        create_app(tmp_path / "clinic.sqlite3", demo=True), base_url=BASE_URL
    ) as second:
        assert snapshot(second, day) == before


def test_concurrent_hours_and_assignment(api: TestClient, day: date) -> None:
    department, first, _ = prepare(api, day, occupied=False)
    original = get(api, HOURS)
    delayed = {"opens_at": "09:15", "closes_at": "11:00"}
    slot_id = slot(api, day, 1, "09:00")["id"]
    barrier = Barrier(2)

    def set_later_opening():
        barrier.wait(timeout=5)
        return api.put(HOURS, json=delayed)

    with ThreadPoolExecutor(max_workers=2) as pool:
        future = pool.submit(set_later_opening)
        barrier.wait(timeout=5)
        assigned = api.post(f"/api/rooms/{first}/assignments", json={"slot_id": slot_id})
        changed = future.result()
    actual = view(api, department, day)["rooms"][0]["assignments"]
    if changed.status_code == 200:
        assert assigned.status_code == 409
        assert assigned.json() == {"detail": "Слот выходит за рабочие часы поликлиники"}
        assert get(api, HOURS) == delayed
        assert actual == []
    else:
        assert changed.status_code == 409
        assert changed.json() == {"detail": "Новые часы нарушают существующие назначения"}
        assert assigned.status_code == 201
        assert get(api, HOURS) == original
        assert actual == [assigned.json()]


@pytest.mark.parametrize("invalid", ["2030-02-29", "0", "2030-05-20T00:00:00"])
def test_department_date_must_be_calendar_date(api: TestClient, invalid: str) -> None:
    key = create_department(api)
    response = api.get(f"/api/departments/{key}", params={"date": invalid})
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["query", "date"]


def test_hours_protect_current_appointment_but_keep_history(
    api: TestClient, day: date, monkeypatch: pytest.MonkeyPatch
) -> None:
    department, _, second = prepare(api, day)
    before = view(api, department, day)

    class Clock(datetime):
        current = time(9, 15)

        @classmethod
        def now(cls, tz=None):
            return datetime.combine(day, cls.current, LOCAL_TIMEZONE).astimezone(tz)

    monkeypatch.setattr("app.repository.datetime", Clock)
    changed = api.put(HOURS, json={"opens_at": "09:30", "closes_at": "11:00"})
    assert changed.status_code == 409
    assert changed.json() == {"detail": "Новые часы нарушают существующие назначения"}
    assert get(api, HOURS) == {"opens_at": "09:00", "closes_at": "11:00"}
    assert view(api, department, day) == before

    Clock.current = time(9, 30)
    set_hours(api, opening="09:30")
    assert view(api, department, day) == before
    reject_assignment(
        api,
        day,
        second,
        slot(api, day, 1, "10:00"),
        "Врач уже назначен в другой кабинет на эту дату",
    )


def test_upgrade_rolls_back_if_legacy_references_are_broken(tmp_path: Path) -> None:
    repository = ClinicRepository(tmp_path / "broken.sqlite3")
    with repository._connect() as db:
        db.executescript(SCHEMA + SCHEDULE_INTERVALS_SCHEMA + "PRAGMA user_version = 2;")
        db.execute("PRAGMA foreign_keys = OFF")
        db.execute("INSERT INTO doctors VALUES (1, 999, 'Соколов Игорь', 'Терапевт')")
    with pytest.raises(RuntimeError, match="Нарушены связи"):
        repository.initialize()
    with repository._connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert db.execute("SELECT COUNT(*) FROM doctors").fetchone()[0] == 1
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='clinic_hours'").fetchall()


def test_off_grid_legacy_slot_is_not_assigned(
    client: TestClient, repository: ClinicRepository
) -> None:
    # В стандартной фикстуре у врача поликлиники №2 слот начинается в 10:15 МСК.
    department = client.post("/api/clinics/2/departments", json={"name": "Терапия"})
    assert department.status_code == 201
    key = department.json()["id"]
    room = create_room(client, key, "101")
    day = repository.get_slot(3).starts_at.astimezone(LOCAL_TIMEZONE).date()
    item = slot(client, day, 3, "10:15", clinic=2)
    before = view(client, key, day)
    response = client.post(f"/api/rooms/{room['id']}/assignments", json={"slot_id": item["id"]})
    assert response.status_code == 409
    assert response.json() == {"detail": "Слот не подходит для назначения."}
    assert view(client, key, day) == before
