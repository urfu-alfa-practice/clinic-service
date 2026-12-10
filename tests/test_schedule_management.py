from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.errors import ConflictError, ScheduleValidationError
from app.models import (
    LOCAL_TIMEZONE,
    AppointmentCreate,
    ScheduleCreate,
    local_today,
)
from app.repository import ClinicRepository, timestamp

DAY = local_today() + timedelta(days=10)


def schedule(
    *,
    clinic_id: int = 1,
    doctor_id: int = 1,
    work_start: tuple[int, int] = (9, 0),
    work_end: tuple[int, int] = (11, 0),
    break_start: tuple[int, int] | None = None,
    break_end: tuple[int, int] | None = None,
) -> ScheduleCreate:
    return ScheduleCreate(
        clinic_id=clinic_id,
        doctor_id=doctor_id,
        day=DAY,
        work_start=time(*work_start),
        work_end=time(*work_end),
        break_start=time(*break_start) if break_start is not None else None,
        break_end=time(*break_end) if break_end is not None else None,
    )


def local_times(slots: list) -> list[str]:
    return [
        slot.starts_at.astimezone(LOCAL_TIMEZONE).strftime("%H:%M")
        for slot in slots
        if slot.doctor_id == 1
    ]


def doctor_slots(repository: ClinicRepository, doctor_id: int = 1) -> list:
    return [slot for slot in repository.list_slots(1, DAY) if slot.doctor_id == doctor_id]


def test_work_interval_creates_four_slots(repository: ClinicRepository) -> None:
    created = repository.create_schedule(schedule())
    assert local_times(created) == ["09:00", "09:30", "10:00", "10:30"]
    assert all(
        slot.ends_at - slot.starts_at == timedelta(minutes=30) for slot in doctor_slots(repository)
    )
    expected = timestamp(datetime.combine(DAY, time(9, 0), LOCAL_TIMEZONE))
    with repository._connect() as connection:
        stored = connection.execute(
            "SELECT starts_at FROM slots WHERE doctor_id = 1 AND starts_at = ?", (expected,)
        ).fetchone()
    assert stored is not None


def test_break_is_excluded_from_slots(repository: ClinicRepository) -> None:
    created = repository.create_schedule(schedule(break_start=(9, 30), break_end=(10, 0)))
    assert local_times(created) == ["09:00", "10:00", "10:30"]


def test_break_covering_whole_interval_is_rejected(repository: ClinicRepository) -> None:
    with pytest.raises(ScheduleValidationError, match="перерыв занимает всё время"):
        repository.create_schedule(schedule(break_start=(9, 0), break_end=(11, 0)))
    assert doctor_slots(repository) == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"work_start": (9, 15)},
        {"work_end": (10, 15)},
        {"break_start": (9, 15), "break_end": (10, 0)},
        {"break_start": (8, 30), "break_end": (9, 0)},
        {"break_start": (10, 0), "break_end": (9, 30)},
        {"work_start": (11, 0), "work_end": (9, 0)},
        {"work_end": (0, 0)},
    ],
)
def test_invalid_interval_is_rejected(kwargs: dict) -> None:
    with pytest.raises(ValidationError):
        schedule(**kwargs)


def test_break_requires_both_boundaries() -> None:
    with pytest.raises(ValidationError, match="и начало, и окончание перерыва"):
        ScheduleCreate(
            clinic_id=1,
            doctor_id=1,
            day=DAY,
            work_start=time(9, 0),
            work_end=time(11, 0),
            break_start=time(9, 30),
        )


def test_overlapping_schedule_is_rejected_atomically(repository: ClinicRepository) -> None:
    repository.create_schedule(schedule())
    before = doctor_slots(repository)
    with pytest.raises(ConflictError, match="пересекающееся время"):
        repository.create_schedule(schedule(work_start=(10, 0), work_end=(12, 0)))
    assert doctor_slots(repository) == before


def test_repeated_schedule_is_rejected(repository: ClinicRepository) -> None:
    repository.create_schedule(schedule())
    before = doctor_slots(repository)
    with pytest.raises(ConflictError):
        repository.create_schedule(schedule())
    assert doctor_slots(repository) == before


def test_adjacent_schedule_is_allowed(repository: ClinicRepository) -> None:
    repository.create_schedule(schedule())
    created = repository.create_schedule(schedule(work_start=(11, 0), work_end=(12, 0)))
    assert local_times(created) == [
        "09:00",
        "09:30",
        "10:00",
        "10:30",
        "11:00",
        "11:30",
    ]


def test_time_of_old_break_can_be_booked(repository: ClinicRepository) -> None:
    repository.create_schedule(schedule(break_start=(9, 30), break_end=(10, 0)))
    created = repository.create_schedule(schedule(work_start=(9, 30), work_end=(10, 0)))
    assert local_times(created) == ["09:00", "09:30", "10:00", "10:30"]


def test_doctor_from_another_clinic_is_rejected(repository: ClinicRepository) -> None:
    with pytest.raises(ScheduleValidationError, match="не работает в этой поликлинике"):
        repository.create_schedule(schedule(clinic_id=1, doctor_id=3))
    assert doctor_slots(repository, doctor_id=3) == []


def test_existing_slots_and_appointments_are_preserved(repository: ClinicRepository) -> None:
    appointment = repository.book(AppointmentCreate(slot_id=1, patient_id=1))
    appointments_before = repository.list_appointments()
    slots_before = repository.list_slots(1, DAY)
    repository.create_schedule(schedule())
    assert repository.list_appointments() == appointments_before
    assert repository.get_slot(1).appointment_id == appointment.id
    assert len(repository.list_slots(1, DAY)) == len(slots_before) + 4


def test_concurrent_overlapping_schedules_create_only_one_interval(
    repository: ClinicRepository,
) -> None:
    barrier = Barrier(2)

    def create(hour: int) -> str:
        barrier.wait(timeout=5)
        try:
            repository.create_schedule(schedule(work_start=(hour, 0), work_end=(hour + 2, 0)))
        except ConflictError:
            return "conflict"
        return "created"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(create, (9, 10)))
    assert sorted(results) == ["conflict", "created"]
    assert len(doctor_slots(repository)) == 4


def test_manage_page_lists_doctors_of_selected_clinic(client: TestClient) -> None:
    response = client.get("/schedule/manage")
    assert response.status_code == 200
    assert "Управление расписанием" in response.text
    assert "Соколова Анна Сергеевна" in response.text
    assert "Белов Игорь Олегович" not in response.text
    other = client.get("/schedule/manage", params={"clinic_id": 2})
    assert "Белов Игорь Олегович" in other.text
    assert "Соколова Анна Сергеевна" not in other.text


def test_manage_page_creates_slots_visible_in_schedule(client: TestClient) -> None:
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": "1",
            "doctor_id": "1",
            "day": DAY.isoformat(),
            "work_start": "09:00",
            "work_end": "11:00",
            "break_start": "09:30",
            "break_end": "10:00",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "clinic_id=1" in response.headers["location"]
    assert f"date={DAY.isoformat()}" in response.headers["location"]
    page = client.get(response.headers["location"])
    assert "Расписание создано." in page.text
    assert "10:30" in page.text
    slots = client.get("/api/slots", params={"clinic_id": 1, "date": DAY.isoformat()}).json()
    assert [slot["starts_at"][11:16] for slot in slots] == ["06:00", "07:00", "07:30"]


def test_manage_form_reports_misaligned_time(client: TestClient) -> None:
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": "1",
            "doctor_id": "1",
            "day": DAY.isoformat(),
            "work_start": "09:15",
            "work_end": "11:00",
            "break_start": "",
            "break_end": "",
        },
    )
    assert response.status_code == 422
    assert "кратно 30 минутам" in response.text
    assert 'value="09:15"' in response.text
    assert 'value="11:00"' in response.text
    assert client.get("/api/slots", params={"clinic_id": 1, "date": DAY.isoformat()}).json() == []


def test_manage_form_reports_model_validator_error(client: TestClient) -> None:
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": "1",
            "doctor_id": "1",
            "day": DAY.isoformat(),
            "work_start": "09:00",
            "work_end": "11:00",
            "break_start": "10:00",
            "break_end": "09:30",
        },
    )
    assert response.status_code == 422
    assert "Окончание перерыва должно быть позже его начала." in response.text


def test_manage_form_reports_break_covering_whole_interval(client: TestClient) -> None:
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": "1",
            "doctor_id": "1",
            "day": DAY.isoformat(),
            "work_start": "09:00",
            "work_end": "11:00",
            "break_start": "09:00",
            "break_end": "11:00",
        },
    )
    assert response.status_code == 422
    assert "перерыв занимает всё время" in response.text


def test_manage_form_reports_overlap_and_keeps_values(client: TestClient) -> None:
    payload = {
        "clinic_id": "1",
        "doctor_id": "1",
        "day": DAY.isoformat(),
        "work_start": "09:00",
        "work_end": "11:00",
        "break_start": "",
        "break_end": "",
    }
    assert client.post("/schedule/manage", data=payload, follow_redirects=False).status_code == 303
    response = client.post(
        "/schedule/manage", data={**payload, "work_start": "10:00", "work_end": "12:00"}
    )
    assert response.status_code == 409
    assert "пересекающееся время" in response.text
    assert 'value="10:00"' in response.text
    assert 'value="12:00"' in response.text
    assert 'value="1" selected' in response.text


def test_manage_form_reports_doctor_from_another_clinic(client: TestClient) -> None:
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": "1",
            "doctor_id": "3",
            "day": DAY.isoformat(),
            "work_start": "09:00",
            "work_end": "11:00",
            "break_start": "",
            "break_end": "",
        },
    )
    assert response.status_code == 422
    assert "не работает в этой поликлинике" in response.text
    assert client.get("/api/slots", params={"clinic_id": 1, "date": DAY.isoformat()}).json() == []


def test_manage_form_reports_unknown_clinic_without_server_error(client: TestClient) -> None:
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": "999",
            "doctor_id": "1",
            "day": DAY.isoformat(),
            "work_start": "09:00",
            "work_end": "11:00",
            "break_start": "",
            "break_end": "",
        },
    )
    assert response.status_code == 422
    assert "не работает в этой поликлинике" in response.text


def test_manage_form_reports_empty_clinic(client: TestClient) -> None:
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": "",
            "doctor_id": "1",
            "day": DAY.isoformat(),
            "work_start": "09:00",
            "work_end": "11:00",
            "break_start": "",
            "break_end": "",
        },
    )
    assert response.status_code == 422
    assert "Выберите поликлинику из списка." in response.text


def test_manage_form_reports_invalid_time_without_server_error(client: TestClient) -> None:
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": "1",
            "doctor_id": "1",
            "day": DAY.isoformat(),
            "work_start": "abc",
            "work_end": "11:00",
            "break_start": "",
            "break_end": "",
        },
    )
    assert response.status_code == 422
    assert "Укажите время в формате ЧЧ:ММ." in response.text
