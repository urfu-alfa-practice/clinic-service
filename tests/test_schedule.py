from concurrent.futures import ThreadPoolExecutor
from datetime import date, time, timedelta
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.errors import ConflictError
from app.models import (
    LOCAL_TIMEZONE,
    AppointmentCreate,
    ScheduleCreate,
    local_today,
)
from app.repository import ClinicRepository


def clean_day() -> date:
    return local_today() + timedelta(days=5)


def fixture_day(repository: ClinicRepository) -> date:
    return repository.get_slot(1).starts_at.astimezone(LOCAL_TIMEZONE).date()


def schedule(
    *,
    clinic_id: int = 1,
    doctor_id: int = 1,
    day: date | None = None,
    start_time: time = time(9, 0),
    end_time: time = time(11, 0),
    break_start: time | None = None,
    break_end: time | None = None,
) -> ScheduleCreate:
    return ScheduleCreate(
        clinic_id=clinic_id,
        doctor_id=doctor_id,
        day=day or clean_day(),
        start_time=start_time,
        end_time=end_time,
        break_start=break_start,
        break_end=break_end,
    )


def local_times(slots: list) -> list[str]:
    return [slot.starts_at.astimezone(LOCAL_TIMEZONE).strftime("%H:%M") for slot in slots]


def test_schedule_splits_interval_into_half_hour_slots(repository: ClinicRepository) -> None:
    data = schedule()
    assert [
        (
            start.astimezone(LOCAL_TIMEZONE).strftime("%H:%M"),
            end.astimezone(LOCAL_TIMEZONE).strftime("%H:%M"),
        )
        for start, end in data.slot_bounds()
    ] == [("09:00", "09:30"), ("09:30", "10:00"), ("10:00", "10:30"), ("10:30", "11:00")]
    assert repository.create_schedule(data) == 4
    slots = repository.list_doctor_slots(1, clean_day())
    assert local_times(slots) == ["09:00", "09:30", "10:00", "10:30"]
    assert all(slot.is_available for slot in slots)


def test_created_slot_can_be_booked(repository: ClinicRepository) -> None:
    day = clean_day()
    repository.create_schedule(schedule(day=day))
    slot = repository.list_doctor_slots(1, day)[0]
    appointment = repository.book(AppointmentCreate(slot_id=slot.id, patient_id=1))
    assert appointment.slot_id == slot.id
    assert repository.get_slot(slot.id).appointment_id == appointment.id


def test_schedule_break_is_excluded_but_can_touch_boundaries() -> None:
    data = schedule(break_start=time(9, 30), break_end=time(10, 0))
    assert [
        start.astimezone(LOCAL_TIMEZONE).strftime("%H:%M") for start, _ in data.slot_bounds()
    ] == ["09:00", "10:00", "10:30"]

    at_start = schedule(
        day=clean_day(),
        start_time=time(9, 0),
        end_time=time(10, 0),
        break_start=time(9, 0),
        break_end=time(9, 30),
    )
    assert [
        start.astimezone(LOCAL_TIMEZONE).strftime("%H:%M") for start, _ in at_start.slot_bounds()
    ] == ["09:30"]

    at_end = schedule(
        day=clean_day(),
        start_time=time(9, 0),
        end_time=time(10, 0),
        break_start=time(9, 30),
        break_end=time(10, 0),
    )
    assert [
        start.astimezone(LOCAL_TIMEZONE).strftime("%H:%M") for start, _ in at_end.slot_bounds()
    ] == ["09:00"]


@pytest.mark.parametrize(
    "kwargs,message",
    [
        ({"start_time": time(9, 15)}, "кратно 30"),
        ({"end_time": time(10, 15)}, "кратно 30"),
        ({"break_start": time(9, 15), "break_end": time(9, 45)}, "перерыва"),
        (
            {"start_time": time(22, 0), "end_time": time(2, 0)},
            "через полночь",
        ),
        (
            {
                "start_time": time(9, 0),
                "end_time": time(10, 0),
                "break_start": time(8, 30),
                "break_end": time(9, 0),
            },
            "внутри рабочего интервала",
        ),
        (
            {"start_time": time(9, 0), "end_time": time(10, 0), "break_start": time(9, 0)},
            "и начало, и окончание",
        ),
        (
            {
                "start_time": time(9, 0),
                "end_time": time(9, 30),
                "break_start": time(9, 0),
                "break_end": time(9, 30),
            },
            "ни одного",
        ),
        ({"day": local_today() - timedelta(days=1)}, "в прошлом"),
        ({"day": local_today() + timedelta(days=366)}, "на год"),
        (
            {"day": local_today(), "start_time": time(0, 0), "end_time": time(0, 30)},
            "уже прошло",
        ),
    ],
)
def test_schedule_validation_errors(kwargs: dict, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        schedule(**kwargs)


def test_schedule_reuses_free_and_cancelled_slots(repository: ClinicRepository) -> None:
    day = fixture_day(repository)
    appointment = repository.book(AppointmentCreate(slot_id=1, patient_id=1))
    repository.cancel(appointment.id)

    assert (
        repository.create_schedule(schedule(day=day, start_time=time(10, 0), end_time=time(11, 0)))
        == 0
    )
    slots = repository.list_doctor_slots(1, day)
    assert [slot.id for slot in slots] == [1, 4]
    assert repository.get_slot(1).appointment_id is None


def test_schedule_reuses_existing_free_slot_and_adds_missing(
    repository: ClinicRepository,
) -> None:
    day = clean_day()
    assert repository.create_schedule(schedule(day=day, end_time=time(10, 0))) == 2
    assert (
        repository.create_schedule(schedule(day=day, start_time=time(9, 30), end_time=time(10, 30)))
        == 1
    )
    assert local_times(repository.list_doctor_slots(1, day)) == ["09:00", "09:30", "10:00"]


def test_schedule_allows_adjacent_interval(repository: ClinicRepository) -> None:
    day = clean_day()
    assert repository.create_schedule(schedule(day=day, end_time=time(10, 0))) == 2
    assert (
        repository.create_schedule(schedule(day=day, start_time=time(10, 0), end_time=time(11, 0)))
        == 2
    )
    assert local_times(repository.list_doctor_slots(1, day)) == [
        "09:00",
        "09:30",
        "10:00",
        "10:30",
    ]


def test_schedule_rejects_active_appointment(repository: ClinicRepository) -> None:
    day = fixture_day(repository)
    appointment = repository.book(AppointmentCreate(slot_id=1, patient_id=1))
    before = repository.list_doctor_slots(1, day)

    with pytest.raises(ConflictError, match="10:00"):
        repository.create_schedule(schedule(day=day, start_time=time(9, 0), end_time=time(11, 0)))
    assert repository.list_doctor_slots(1, day) == before
    assert repository.get_appointment(appointment.id).status.value == "scheduled"


def test_schedule_rejects_slot_inside_break(repository: ClinicRepository) -> None:
    day = fixture_day(repository)
    with pytest.raises(ConflictError, match="перерыве"):
        repository.create_schedule(
            schedule(
                day=day,
                start_time=time(9, 0),
                end_time=time(11, 0),
                break_start=time(10, 0),
                break_end=time(10, 30),
            )
        )
    assert local_times(repository.list_doctor_slots(1, day)) == ["10:00", "10:30"]


def test_schedule_break_conflicts_even_with_cancelled_appointment(
    repository: ClinicRepository,
) -> None:
    day = fixture_day(repository)
    appointment = repository.book(AppointmentCreate(slot_id=1, patient_id=1))
    repository.cancel(appointment.id)
    with pytest.raises(ConflictError, match="перерыве"):
        repository.create_schedule(
            schedule(
                day=day,
                start_time=time(9, 0),
                end_time=time(11, 0),
                break_start=time(10, 0),
                break_end=time(10, 30),
            )
        )


def test_schedule_rejects_partial_overlap_with_existing_slot(
    repository: ClinicRepository,
) -> None:
    day = fixture_day(repository)
    before = repository.list_doctor_slots(3, day)
    # В тестовом наборе у третьего врача намеренно есть слот 10:15–10:45.
    with pytest.raises(ConflictError, match="10:15"):
        repository.create_schedule(
            schedule(
                clinic_id=2,
                doctor_id=3,
                day=day,
                start_time=time(10, 0),
                end_time=time(11, 0),
            )
        )
    assert repository.list_doctor_slots(3, day) == before


def test_schedule_preserves_existing_appointments(repository: ClinicRepository) -> None:
    appointment = repository.book(AppointmentCreate(slot_id=1, patient_id=1))
    assert repository.create_schedule(schedule(day=clean_day())) == 4
    assert repository.get_appointment(appointment.id).status.value == "scheduled"
    assert repository.get_slot(1).appointment_id == appointment.id


def test_concurrent_schedule_creation_does_not_duplicate_slots(
    repository: ClinicRepository,
) -> None:
    barrier = Barrier(2)

    def create() -> int:
        barrier.wait(timeout=5)
        return repository.create_schedule(schedule())

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: create(), range(2)))
    assert sorted(results) == [0, 4]
    assert len(repository.list_doctor_slots(1, clean_day())) == 4


def test_manage_schedule_page_and_doctor_filter(client: TestClient) -> None:
    tomorrow = (local_today() + timedelta(days=1)).isoformat()
    response = client.get("/schedule/manage")
    assert response.status_code == 200
    assert "Управление расписанием" in response.text
    assert "Показать врачей" in response.text
    assert "Соколова Анна Сергеевна" in response.text
    assert "Белов Игорь Олегович" not in response.text
    assert tomorrow in response.text
    assert "<script" not in response.text

    response = client.get("/schedule/manage", params={"clinic_id": 2})
    assert "Белов Игорь Олегович" in response.text
    assert "Соколова Анна Сергеевна" not in response.text


def test_manage_schedule_shows_selected_doctor_slots(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = fixture_day(repository)
    response = client.get(
        "/schedule/manage",
        params={"clinic_id": 1, "doctor_id": 1, "date": day.isoformat()},
    )
    assert response.status_code == 200
    assert "Слоты Соколова Анна Сергеевна" in response.text
    assert "10:00" in response.text
    assert "10:30" in response.text
    assert "Открыть расписание" in response.text


def test_manage_schedule_creates_slots_and_returns_to_page(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = fixture_day(repository)
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": "1",
            "doctor_id": "1",
            "date": day.isoformat(),
            "start_time": "11:00",
            "end_time": "12:30",
            "break_start": "",
            "break_end": "",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    location = response.headers["location"]
    assert "notice=created" in location
    assert "count=3" in location

    page = client.get(location)
    assert "Создано 3 слота." in page.text
    assert "11:00" in page.text
    assert "12:00" in page.text
    assert "Открыть расписание" in page.text
    assert [slot.id for slot in repository.list_doctor_slots(1, day)][:2] == [1, 4]

    schedule_page = client.get("/", params={"clinic_id": 1, "date": day.isoformat()})
    assert "11:00" in schedule_page.text
    assert "12:00" in schedule_page.text


def test_manage_schedule_validation_keeps_values(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = fixture_day(repository)
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": "1",
            "doctor_id": "1",
            "date": day.isoformat(),
            "start_time": "09:15",
            "end_time": "10:00",
            "break_start": "",
            "break_end": "",
        },
    )
    assert response.status_code == 422
    assert 'value="09:15"' in response.text
    assert 'value="10:00"' in response.text
    assert "кратно 30" in response.text
    assert '<option value="1" selected>' in response.text


@pytest.mark.parametrize(
    "field,value,message",
    [
        ("doctor_id", "", "Выберите врача."),
        ("date", "not-a-date", "Укажите существующую дату."),
        ("start_time", "nine", "Укажите время в формате ЧЧ:ММ."),
    ],
)
def test_manage_schedule_invalid_form_input(
    client: TestClient, field: str, value: str, message: str
) -> None:
    data = {
        "clinic_id": "1",
        "doctor_id": "1",
        "date": (local_today() + timedelta(days=1)).isoformat(),
        "start_time": "09:00",
        "end_time": "10:00",
        "break_start": "",
        "break_end": "",
    }
    data[field] = value
    response = client.post("/schedule/manage", data=data)
    assert response.status_code == 422
    assert message in response.text
    assert f'value="{value}"' in response.text or field == "doctor_id"


def test_manage_schedule_conflict_shows_explicit_time(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = fixture_day(repository)
    repository.book(AppointmentCreate(slot_id=1, patient_id=1))
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": "1",
            "doctor_id": "1",
            "date": day.isoformat(),
            "start_time": "09:00",
            "end_time": "11:00",
            "break_start": "",
            "break_end": "",
        },
    )
    assert response.status_code == 409
    assert "10:00" in response.text
    assert "уже есть запись" in response.text
    assert 'value="09:00"' in response.text


def test_manage_schedule_break_conflict(client: TestClient, repository: ClinicRepository) -> None:
    day = fixture_day(repository)
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": "1",
            "doctor_id": "1",
            "date": day.isoformat(),
            "start_time": "09:00",
            "end_time": "11:00",
            "break_start": "10:00",
            "break_end": "10:30",
        },
    )
    assert response.status_code == 409
    assert "перерыве" in response.text
    assert "10:00" in response.text


def test_manage_schedule_rejects_doctor_from_another_clinic(
    client: TestClient,
) -> None:
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": "1",
            "doctor_id": "3",
            "date": (local_today() + timedelta(days=1)).isoformat(),
            "start_time": "09:00",
            "end_time": "10:00",
            "break_start": "",
            "break_end": "",
        },
    )
    assert response.status_code == 409
    assert "не работает в этой поликлинике" in response.text


def test_manage_schedule_cancelled_slot_is_reused(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = fixture_day(repository)
    appointment = repository.book(AppointmentCreate(slot_id=1, patient_id=1))
    repository.cancel(appointment.id)
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": "1",
            "doctor_id": "1",
            "date": day.isoformat(),
            "start_time": "10:00",
            "end_time": "10:30",
            "break_start": "",
            "break_end": "",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    page = client.get(response.headers["location"])
    assert "Создано 0 слотов." in page.text
    assert len(repository.list_doctor_slots(1, day)) == 2


@pytest.mark.parametrize(
    "path,status",
    [
        ("/schedule/manage?clinic_id=999", 404),
        ("/schedule/manage?clinic_id=1&doctor_id=3", 404),
        ("/schedule/manage?date=bad", 422),
    ],
)
def test_manage_schedule_invalid_pages(client: TestClient, path: str, status: int) -> None:
    assert client.get(path).status_code == status
