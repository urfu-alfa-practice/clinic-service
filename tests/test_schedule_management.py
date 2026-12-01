from concurrent.futures import ThreadPoolExecutor
from datetime import date, time, timedelta
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.errors import ConflictError
from app.models import LOCAL_TIMEZONE, AppointmentCreate, ScheduleCreate, local_today
from app.repository import ClinicRepository


def make_schedule(
    day: date,
    *,
    clinic_id: int = 1,
    doctor_id: int = 1,
    start_time: time = time(9, 0),
    end_time: time = time(11, 0),
    break_start: time | None = None,
    break_end: time | None = None,
) -> ScheduleCreate:
    return ScheduleCreate(
        clinic_id=clinic_id,
        doctor_id=doctor_id,
        date=day,
        start_time=start_time,
        end_time=end_time,
        break_start=break_start,
        break_end=break_end,
    )


def local_times(slots: list) -> list[str]:
    return [slot.starts_at.astimezone(LOCAL_TIMEZONE).strftime("%H:%M") for slot in slots]


def test_creates_half_hour_slots_available_for_booking(repository: ClinicRepository) -> None:
    day = local_today() + timedelta(days=10)
    slots = repository.create_schedule(make_schedule(day))
    assert local_times(slots) == ["09:00", "09:30", "10:00", "10:30"]
    assert len(repository.list_slots(1, day)) == 4
    appointment = repository.book(AppointmentCreate(slot_id=slots[0].id, patient_id=1))
    assert appointment.slot_id == slots[0].id
    assert repository.get_slot(slots[0].id).appointment_id == appointment.id


def test_creates_only_full_slots_on_half_hour_grid(repository: ClinicRepository) -> None:
    day = local_today() + timedelta(days=10)
    slots = repository.create_schedule(
        make_schedule(day, start_time=time(9, 15), end_time=time(10, 45))
    )
    assert local_times(slots) == ["09:30", "10:00"]


def test_break_removes_overlapping_slots(repository: ClinicRepository) -> None:
    day = local_today() + timedelta(days=10)
    slots = repository.create_schedule(
        make_schedule(day, break_start=time(10, 10), break_end=time(10, 20))
    )
    assert local_times(slots) == ["09:00", "09:30", "10:30"]


def test_past_schedule_is_created_but_not_available(repository: ClinicRepository) -> None:
    day = local_today() - timedelta(days=10)
    slots = repository.create_schedule(make_schedule(day))
    assert len(slots) == 4
    assert all(not slot.is_available for slot in slots)


def test_overlap_creates_only_missing_slots_and_preserves_existing(
    repository: ClinicRepository,
) -> None:
    slot = repository.get_slot(1)
    day = slot.starts_at.astimezone(LOCAL_TIMEZONE).date()
    appointment = repository.book(AppointmentCreate(slot_id=1, patient_id=1))
    before = {item.id for item in repository.list_slots(1, day)}
    created = repository.create_schedule(
        make_schedule(day, start_time=time(9, 0), end_time=time(11, 0))
    )
    assert local_times(created) == ["09:00", "09:30"]
    after = {item.id for item in repository.list_slots(1, day)}
    assert before <= after
    assert len(after) == len(before) + 2
    assert repository.get_appointment(appointment.id).slot_id == 1
    assert repository.get_slot(1).appointment_id == appointment.id


def test_fully_occupied_interval_creates_nothing(repository: ClinicRepository) -> None:
    slot = repository.get_slot(1)
    day = slot.starts_at.astimezone(LOCAL_TIMEZONE).date()
    before = {item.id for item in repository.list_slots(1, day)}
    created = repository.create_schedule(
        make_schedule(day, start_time=time(10, 0), end_time=time(11, 0))
    )
    assert created == []
    assert {item.id for item in repository.list_slots(1, day)} == before


def test_new_schedule_preserves_existing_slots_and_appointments(
    repository: ClinicRepository,
) -> None:
    slot = repository.get_slot(1)
    day = slot.starts_at.astimezone(LOCAL_TIMEZONE).date()
    starts_at = slot.starts_at.astimezone(LOCAL_TIMEZONE)
    appointment = repository.book(AppointmentCreate(slot_id=1, patient_id=1))
    before = {item.id for item in repository.list_slots(1, day)}
    created = repository.create_schedule(
        make_schedule(
            day,
            start_time=(starts_at + timedelta(hours=1)).time(),
            end_time=(starts_at + timedelta(hours=2)).time(),
        )
    )
    assert created
    after = {item.id for item in repository.list_slots(1, day)}
    assert before <= after
    assert repository.get_appointment(appointment.id).slot_id == 1
    assert repository.get_slot(1).appointment_id == appointment.id


def test_doctor_from_another_clinic_is_rejected(repository: ClinicRepository) -> None:
    with pytest.raises(ConflictError, match="не относится"):
        repository.create_schedule(make_schedule(local_today() + timedelta(days=10), doctor_id=3))


@pytest.mark.parametrize(
    "changes,message",
    [
        ({"end_time": time(9, 0)}, "позже начала"),
        ({"break_start": time(10, 0)}, "оба поля"),
        ({"break_end": time(10, 0)}, "оба поля"),
        ({"break_start": time(8, 30), "break_end": time(9, 30)}, "внутри рабочего"),
        ({"break_start": time(9, 0), "break_end": time(10, 0)}, "внутри рабочего"),
        ({"break_start": time(10, 0), "break_end": time(11, 0)}, "внутри рабочего"),
        ({"break_start": time(10, 0), "break_end": time(10, 0)}, "позже его начала"),
        ({"start_time": time(9, 15), "end_time": time(9, 45)}, "полного 30-минутного"),
        (
            {
                "start_time": time(9, 0),
                "end_time": time(10, 0),
                "break_start": time(9, 1),
                "break_end": time(9, 59),
            },
            "полного 30-минутного",
        ),
    ],
)
def test_invalid_schedule_is_rejected(changes: dict[str, time], message: str) -> None:
    values = {
        "clinic_id": 1,
        "doctor_id": 1,
        "date": local_today() + timedelta(days=10),
        "start_time": time(9, 0),
        "end_time": time(11, 0),
    }
    values.update(changes)
    with pytest.raises(ValidationError, match=message):
        ScheduleCreate.model_validate(values)


def test_schedule_rejects_unsupported_date_range() -> None:
    with pytest.raises(ValidationError, match="другую дату"):
        ScheduleCreate.model_validate(
            {
                "clinic_id": 1,
                "doctor_id": 1,
                "date": date.min,
                "start_time": time(0, 0),
                "end_time": time(1, 0),
            }
        )


def test_concurrent_schedule_creation_does_not_duplicate_slots(
    repository: ClinicRepository,
) -> None:
    day = local_today() + timedelta(days=12)
    data = make_schedule(day)
    barrier = Barrier(2)

    def create() -> int:
        barrier.wait(timeout=5)
        return len(repository.create_schedule(data))

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: create(), range(2)))
    assert sorted(results) == [0, 4]
    assert len(repository.list_slots(1, day)) == 4


def test_schedule_survives_restart(repository: ClinicRepository) -> None:
    day = local_today() + timedelta(days=10)
    repository.create_schedule(make_schedule(day))
    restarted = ClinicRepository(repository.database_path)
    restarted.initialize()
    assert len(restarted.list_slots(1, day)) == 4


def test_manage_page_groups_doctors_by_clinic(client: TestClient) -> None:
    response = client.get("/schedule/manage", params={"clinic_id": 1})
    assert response.status_code == 200
    assert "Управление расписанием" in response.text
    assert (
        '<optgroup label="Поликлиника №01 · ул. Учебная, д. 1" data-clinic-id="1">' in response.text
    )
    assert (
        '<optgroup label="Поликлиника №02 · ул. Парковая, д. 2" data-clinic-id="2">'
        in response.text
    )
    first_group = response.text.index('<optgroup label="Поликлиника №01 · ул. Учебная, д. 1"')
    second_group = response.text.index('<optgroup label="Поликлиника №02 · ул. Парковая, д. 2"')
    first_doctor = response.text.index("Соколова Анна Сергеевна")
    second_clinic_doctor = response.text.index("Белов Игорь Олегович")
    assert first_group < first_doctor < second_group < second_clinic_doctor
    assert 'data-clinic-id="1"' in response.text
    assert 'data-clinic-id="2"' in response.text
    assert "/static/schedule.js" in response.text
    assert client.get("/schedule/manage", params={"clinic_id": 999}).status_code == 404


def test_doctor_filter_script_is_local_and_available(client: TestClient) -> None:
    response = client.get("/static/schedule.js")
    assert response.status_code == 200
    assert "clinic_id" in response.text
    assert "doctor_id" in response.text
    assert "optgroup" in response.text


def test_manage_page_creates_slots_and_shows_them_in_schedule(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = local_today() + timedelta(days=10)
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": "1",
            "doctor_id": "1",
            "date": day.isoformat(),
            "start_time": "09:00",
            "end_time": "11:00",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "notice=created" in response.headers["location"]
    schedule_page = client.get(response.headers["location"])
    assert "Создано слотов: 4" in schedule_page.text
    assert "09:00" in schedule_page.text
    slots = repository.list_slots(1, day)
    assert local_times(slots) == ["09:00", "09:30", "10:00", "10:30"]
    assert client.get(f"/appointments/new?slot_id={slots[0].id}").status_code == 200


def test_manage_form_explains_invalid_break_and_keeps_values(
    client: TestClient,
) -> None:
    day = local_today() + timedelta(days=10)
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": "1",
            "doctor_id": "1",
            "date": day.isoformat(),
            "start_time": "09:00",
            "end_time": "11:00",
            "break_start": "08:30",
            "break_end": "09:30",
        },
    )
    assert response.status_code == 422
    assert "Перерыв должен целиком находиться внутри рабочего интервала" in response.text
    assert 'value="08:30"' in response.text
    assert 'value="09:30"' in response.text
    assert f'value="{day.isoformat()}"' in response.text


def test_manage_form_adds_missing_slots_and_keeps_appointment(
    client: TestClient, repository: ClinicRepository
) -> None:
    slot = repository.get_slot(1)
    day = slot.starts_at.astimezone(LOCAL_TIMEZONE).date()
    appointment = repository.book(AppointmentCreate(slot_id=1, patient_id=1))
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": "1",
            "doctor_id": "1",
            "date": day.isoformat(),
            "start_time": "09:00",
            "end_time": "11:00",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    schedule_page = client.get(response.headers["location"])
    assert "Создано слотов: 2" in schedule_page.text
    assert "Существующие слоты сохранены" in schedule_page.text
    assert repository.get_appointment(appointment.id).slot_id == 1
    assert repository.get_slot(1).appointment_id == appointment.id


def test_manage_form_reports_when_interval_is_already_full(
    client: TestClient, repository: ClinicRepository
) -> None:
    slot = repository.get_slot(1)
    day = slot.starts_at.astimezone(LOCAL_TIMEZONE).date()
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": "1",
            "doctor_id": "1",
            "date": day.isoformat(),
            "start_time": "10:00",
            "end_time": "11:00",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    schedule_page = client.get(response.headers["location"])
    assert "Новых слотов не создано" in schedule_page.text
    assert "Существующие слоты сохранены" in schedule_page.text


def test_manage_form_rejects_doctor_from_another_clinic(client: TestClient) -> None:
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": "1",
            "doctor_id": "3",
            "date": (local_today() + timedelta(days=10)).isoformat(),
            "start_time": "09:00",
            "end_time": "11:00",
        },
    )
    assert response.status_code == 409
    assert "не относится к указанной поликлинике" in response.text


def test_manage_form_reports_invalid_time(client: TestClient) -> None:
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": "1",
            "doctor_id": "1",
            "date": (local_today() + timedelta(days=10)).isoformat(),
            "start_time": "25:00",
            "end_time": "11:00",
        },
    )
    assert response.status_code == 422
    assert "Укажите время в формате ЧЧ:ММ" in response.text
