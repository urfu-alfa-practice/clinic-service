from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.errors import ConflictError, NotFoundError
from app.models import (
    LOCAL_TIMEZONE,
    AppointmentCreate,
    AppointmentStatus,
    ScheduleCreate,
    Slot,
    local_today,
)
from app.repository import ClinicRepository


def schedule_data(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "clinic_id": 1,
        "doctor_id": 1,
        "day": local_today() + timedelta(days=1),
        "work_start": "09:00",
        "work_end": "11:00",
    }
    values.update(overrides)
    return values


def make_schedule(**overrides: object) -> ScheduleCreate:
    return ScheduleCreate.model_validate(schedule_data(**overrides))


def slot_times(schedule: ScheduleCreate) -> list[tuple[str, str]]:
    return [
        (
            start.astimezone(LOCAL_TIMEZONE).strftime("%H:%M"),
            end.astimezone(LOCAL_TIMEZONE).strftime("%H:%M"),
        )
        for start, end in schedule.slot_bounds()
    ]


def test_interval_is_split_into_half_hours() -> None:
    schedule = make_schedule()
    assert slot_times(schedule) == [
        ("09:00", "09:30"),
        ("09:30", "10:00"),
        ("10:00", "10:30"),
        ("10:30", "11:00"),
    ]


def test_break_removes_only_its_slots() -> None:
    schedule = make_schedule(break_start="10:00", break_end="10:30")
    assert slot_times(schedule) == [
        ("09:00", "09:30"),
        ("09:30", "10:00"),
        ("10:30", "11:00"),
    ]


def test_break_at_interval_start_removes_first_slot() -> None:
    schedule = make_schedule(break_start="09:00", break_end="09:30")
    assert slot_times(schedule) == [
        ("09:30", "10:00"),
        ("10:00", "10:30"),
        ("10:30", "11:00"),
    ]


def test_break_until_interval_end_removes_last_slot() -> None:
    schedule = make_schedule(break_start="10:30", break_end="11:00")
    assert slot_times(schedule) == [
        ("09:00", "09:30"),
        ("09:30", "10:00"),
        ("10:00", "10:30"),
    ]


def test_short_break_leaves_one_slot() -> None:
    schedule = make_schedule(break_start="09:00", break_end="10:30")
    assert slot_times(schedule) == [("10:30", "11:00")]


def test_empty_break_fields_mean_no_break() -> None:
    schedule = make_schedule(break_start="", break_end="")
    assert schedule.break_start is None
    assert len(schedule.slot_bounds()) == 4


def test_slot_bounds_are_local_times() -> None:
    schedule = make_schedule()
    start, end = schedule.slot_bounds()[0]
    assert start.tzinfo == LOCAL_TIMEZONE
    assert start.astimezone(UTC) == datetime.combine(schedule.day, time(6, 0), UTC)
    assert end - start == timedelta(minutes=30)


def test_today_is_allowed() -> None:
    assert make_schedule(day=local_today()).slot_bounds()


@pytest.mark.parametrize(
    ("overrides", "field", "message"),
    [
        ({"work_start": "09:15"}, "work_start", "кратно 30 минутам"),
        ({"work_end": "11:45"}, "work_end", "кратно 30 минутам"),
        ({"work_start": "09:00:15"}, "work_start", "без секунд"),
        ({"work_end": "09:00"}, "work_end", "позже начала"),
        ({"work_start": "23:00", "work_end": "01:00"}, "work_end", "позже начала"),
        ({"break_start": "08:00", "break_end": "09:00"}, "break_start", "внутри рабочего"),
        ({"break_start": "08:30", "break_end": "09:30"}, "break_start", "внутри рабочего"),
        ({"break_start": "10:00", "break_end": "10:15"}, "break_end", "кратно 30 минутам"),
        ({"break_start": "10:00", "break_end": "11:30"}, "break_end", "внутри рабочего"),
        ({"break_start": "10:00"}, "break_end", "Укажите окончание"),
        ({"break_end": "10:30"}, "break_end", "Укажите начало"),
        ({"break_start": "10:00", "break_end": "10:00"}, "break_end", "позже начала"),
        ({"break_start": "09:00", "break_end": "11:00"}, "break_end", "ни одного слота"),
    ],
)
def test_invalid_input_is_rejected(overrides: dict[str, object], field: str, message: str) -> None:
    with pytest.raises(ValidationError) as info:
        make_schedule(**overrides)
    errors = info.value.errors()
    assert any(
        str(item["loc"][0]) == field and message in str(item["ctx"]["error"]) for item in errors
    ), errors


def test_past_date_is_rejected() -> None:
    with pytest.raises(ValidationError) as info:
        make_schedule(day=local_today() - timedelta(days=1))
    error = info.value.errors()[0]
    assert error["loc"][0] == "day"
    assert "прошедшую дату" in str(error["ctx"]["error"])


# --- Репозиторий ---------------------------------------------------------


def fixture_day(repository: ClinicRepository) -> date:
    return repository.get_slot(1).starts_at.astimezone(LOCAL_TIMEZONE).date()


def slot_start_times(slots: list[Slot]) -> list[str]:
    return [slot.starts_at.astimezone(LOCAL_TIMEZONE).strftime("%H:%M") for slot in slots]


def test_created_slots_are_stored_in_utc_and_bookable(repository: ClinicRepository) -> None:
    day = fixture_day(repository)
    created = repository.create_schedule(
        make_schedule(day=day, work_start="12:00", work_end="14:00")
    )
    assert slot_start_times(created) == ["12:00", "12:30", "13:00", "13:30"]
    assert created[0].starts_at == datetime.combine(day, time(12, 0), LOCAL_TIMEZONE)
    with repository._connect() as connection:
        stored = connection.execute(
            "SELECT starts_at FROM slots WHERE id = ?", (created[0].id,)
        ).fetchone()[0]
    assert stored.endswith("+00:00")

    listed = repository.list_slots(1, day)
    assert {slot.id for slot in created} <= {slot.id for slot in listed}
    appointment = repository.book(AppointmentCreate(slot_id=created[0].id, patient_id=1))
    assert appointment.slot_id == created[0].id


def test_break_is_not_created_as_slots(repository: ClinicRepository) -> None:
    day = fixture_day(repository)
    created = repository.create_schedule(
        make_schedule(
            day=day, work_start="12:00", work_end="14:00", break_start="12:30", break_end="13:00"
        )
    )
    assert slot_start_times(created) == ["12:00", "13:00", "13:30"]


def test_overlap_with_existing_slot_names_the_time(repository: ClinicRepository) -> None:
    day = fixture_day(repository)
    before = repository.list_slots(1, day)
    with pytest.raises(ConflictError, match="пересекается") as info:
        repository.create_schedule(make_schedule(day=day, work_start="09:00", work_end="11:00"))
    assert "10:00–10:30" in str(info.value)
    assert repository.list_slots(1, day) == before


def test_break_does_not_hide_existing_slot(repository: ClinicRepository) -> None:
    day = fixture_day(repository)
    with pytest.raises(ConflictError, match="пересекается") as info:
        repository.create_schedule(
            make_schedule(
                day=day,
                work_start="10:00",
                work_end="12:00",
                break_start="10:00",
                break_end="11:00",
            )
        )
    assert "10:00–10:30" in str(info.value)


def test_adjacent_interval_is_allowed(repository: ClinicRepository) -> None:
    day = fixture_day(repository)
    created = repository.create_schedule(
        make_schedule(day=day, work_start="11:00", work_end="12:00")
    )
    assert slot_start_times(created) == ["11:00", "11:30"]


def test_repeated_interval_is_rejected(repository: ClinicRepository) -> None:
    day = fixture_day(repository)
    repository.create_schedule(make_schedule(day=day, work_start="12:00", work_end="13:00"))
    with pytest.raises(ConflictError, match="пересекается"):
        repository.create_schedule(make_schedule(day=day, work_start="12:00", work_end="13:00"))
    assert slot_start_times(repository.list_slots(1, day)).count("12:00") == 1


def test_same_time_for_another_doctor_is_allowed(repository: ClinicRepository) -> None:
    day = fixture_day(repository)
    repository.create_schedule(
        make_schedule(day=day, doctor_id=1, work_start="12:00", work_end="13:00")
    )
    created = repository.create_schedule(
        make_schedule(day=day, doctor_id=2, work_start="12:00", work_end="13:00")
    )
    assert {slot.doctor_id for slot in created} == {2}


def test_doctor_from_another_clinic_is_rejected(repository: ClinicRepository) -> None:
    day = fixture_day(repository)
    before = repository.list_slots(2, day)
    with pytest.raises(ConflictError, match="Выберите врача из выбранной поликлиники"):
        repository.create_schedule(
            make_schedule(day=day, clinic_id=1, doctor_id=3, work_start="12:00", work_end="13:00")
        )
    assert repository.list_slots(2, day) == before


def test_unknown_doctor_is_not_found(repository: ClinicRepository) -> None:
    with pytest.raises(NotFoundError, match="Врач не найден"):
        repository.create_schedule(
            make_schedule(
                day=fixture_day(repository), doctor_id=999, work_start="12:00", work_end="13:00"
            )
        )


def test_creation_keeps_existing_appointments(repository: ClinicRepository) -> None:
    day = fixture_day(repository)
    appointment = repository.book(AppointmentCreate(slot_id=1, patient_id=1))
    with pytest.raises(ConflictError):
        repository.create_schedule(make_schedule(day=day, work_start="09:00", work_end="11:00"))
    assert repository.get_appointment(appointment.id).status == AppointmentStatus.SCHEDULED
    assert repository.get_slot(1).appointment_id == appointment.id


def test_concurrent_schedule_creation(repository: ClinicRepository) -> None:
    day = fixture_day(repository)
    data = make_schedule(day=day, work_start="12:00", work_end="13:00")
    barrier = Barrier(2)

    def create(_: int) -> str:
        barrier.wait(timeout=5)
        try:
            repository.create_schedule(data)
        except ConflictError:
            return "conflict"
        return "created"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(create, range(2)))
    assert sorted(results) == ["conflict", "created"]
    assert slot_start_times(repository.list_slots(1, day)).count("12:00") == 1


# --- Веб-форма -----------------------------------------------------------


def form_values(day: date, **overrides: str) -> dict[str, str]:
    values = {
        "clinic_id": "1",
        "doctor_id": "1",
        "day": day.isoformat(),
        "work_start": "12:00",
        "work_end": "14:00",
        "break_start": "",
        "break_end": "",
    }
    values.update(overrides)
    return values


def test_schedule_form_shows_doctors_of_selected_clinic(client: TestClient) -> None:
    response = client.get("/schedule/new")
    assert response.status_code == 200
    assert "Управление расписанием" in response.text
    assert "Соколова" in response.text
    assert "Белов" not in response.text
    assert "<script" not in response.text
    response = client.get("/schedule/new", params={"clinic_id": 2})
    assert "Белов" in response.text
    assert "Соколова" not in response.text


def test_created_schedule_is_visible_and_bookable(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = fixture_day(repository)
    response = client.post("/schedule", data=form_values(day), follow_redirects=False)
    assert response.status_code == 303
    location = response.headers["location"]
    assert location == f"/?clinic_id=1&date={day.isoformat()}"
    page = client.get(location)
    assert "12:00" in page.text
    assert "13:30" in page.text
    new_slot = next(
        slot
        for slot in repository.list_slots(1, day)
        if slot.starts_at.astimezone(LOCAL_TIMEZONE).strftime("%H:%M") == "12:00"
    )
    assert f"/appointments/new?slot_id={new_slot.id}" in page.text
    booked = client.post(
        "/appointments", data={"slot_id": new_slot.id, "patient_id": 1}, follow_redirects=False
    )
    assert booked.status_code == 303
    assert repository.get_slot(new_slot.id).appointment_id is not None


def test_schedule_form_error_preserves_input(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = fixture_day(repository)
    response = client.post("/schedule", data=form_values(day, work_start="09:15"))
    assert response.status_code == 422
    assert "кратно 30 минутам" in response.text
    assert 'value="09:15"' in response.text
    assert 'value="14:00"' in response.text
    assert f'value="{day.isoformat()}"' in response.text
    assert '<option value="1" selected>' in response.text
    assert 'aria-invalid="true"' in response.text


def test_schedule_form_rejects_break_outside_interval(
    client: TestClient, repository: ClinicRepository
) -> None:
    response = client.post(
        "/schedule",
        data=form_values(fixture_day(repository), break_start="08:00", break_end="09:00"),
    )
    assert response.status_code == 422
    assert "внутри рабочего интервала" in response.text


def test_schedule_form_rejects_break_without_end(
    client: TestClient, repository: ClinicRepository
) -> None:
    response = client.post(
        "/schedule", data=form_values(fixture_day(repository), break_start="12:30")
    )
    assert response.status_code == 422
    assert "Укажите окончание перерыва" in response.text


def test_schedule_form_rejects_past_date(client: TestClient) -> None:
    response = client.post("/schedule", data=form_values(local_today() - timedelta(days=1)))
    assert response.status_code == 422
    assert "прошедшую дату" in response.text


def test_schedule_overlap_returns_conflict(
    client: TestClient, repository: ClinicRepository
) -> None:
    day = fixture_day(repository)
    before = repository.list_slots(1, day)
    response = client.post("/schedule", data=form_values(day, work_start="09:00", work_end="11:00"))
    assert response.status_code == 409
    assert "пересекается" in response.text
    assert "10:00–10:30" in response.text
    assert repository.list_slots(1, day) == before


def test_schedule_form_rejects_doctor_from_another_clinic(
    client: TestClient, repository: ClinicRepository
) -> None:
    response = client.post("/schedule", data=form_values(fixture_day(repository), doctor_id="3"))
    assert response.status_code == 422
    assert "Выберите врача из выбранной поликлиники" in response.text
    assert 'id="doctor_id-error"' in response.text


def test_schedule_form_rejects_unknown_doctor(
    client: TestClient, repository: ClinicRepository
) -> None:
    response = client.post("/schedule", data=form_values(fixture_day(repository), doctor_id="999"))
    assert response.status_code == 422
    assert "Выберите врача из выбранной поликлиники" in response.text


def test_schedule_form_requires_doctor(client: TestClient, repository: ClinicRepository) -> None:
    response = client.post("/schedule", data=form_values(fixture_day(repository), doctor_id=""))
    assert response.status_code == 422
    assert "Выберите врача из списка." in response.text
