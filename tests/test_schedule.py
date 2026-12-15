import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.errors import ConflictError
from app.models import AppointmentCreate, ScheduleCreate
from app.repository import ClinicRepository


@pytest.fixture
def form(repository: ClinicRepository) -> dict[str, str]:
    return {
        "clinic_id": "1",
        "doctor_id": "1",
        "day": repository.get_slot(1).starts_at.date().isoformat(),
        "work_start": "14:00",
        "work_end": "16:00",
    }


def test_add_schedule_with_break_and_book_slot(client: TestClient, form: dict[str, str]) -> None:
    response = client.post(
        "/schedule/manage", data=form | {"break_start": "14:30", "break_end": "15:00"}
    )
    assert response.history[0].status_code == 303
    assert "Слоты доступны для записи" in response.text
    slots = client.get("/api/slots", params={"clinic_id": 1, "date": form["day"]}).json()
    added = [slot for slot in slots if slot["id"] > 6]
    assert [slot["starts_at"][11:16] for slot in added] == ["11:00", "12:00", "12:30"]
    assert (
        client.post(
            "/api/appointments", json={"slot_id": added[0]["id"], "patient_id": 1}
        ).status_code
        == 201
    )


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"doctor_id": "3"}, "Выберите врача указанной поликлиники"),
        ({"work_start": "14:10"}, "с минутами 00 или 30"),
        ({"work_end": "14:00"}, "Окончание работы должно быть позже начала"),
        ({"break_start": "14:30"}, "Введите оба времени перерыва"),
        ({"break_start": "14:00", "break_end": "14:30"}, "быть внутри работы"),
        ({"day": "2000-01-01"}, "Дата приёма не может быть в прошлом"),
    ],
)
def test_invalid_schedule_keeps_form_and_adds_no_slots(
    client: TestClient, form: dict[str, str], changes: dict[str, str], message: str
) -> None:
    response = client.post("/schedule/manage", data=form | changes)
    assert response.status_code == 422
    assert message in response.text
    assert f'value="{changes.get("work_end", form["work_end"])}"' in response.text
    assert len(client.get("/api/slots", params={"clinic_id": 1, "date": form["day"]}).json()) == 3


def test_existing_booking_survives_schema_upgrade_and_overlap(
    repository: ClinicRepository, form: dict[str, str]
) -> None:
    booking = repository.book(AppointmentCreate(slot_id=1, patient_id=1))
    with sqlite3.connect(repository.database_path) as connection:
        connection.execute("DROP TABLE work_intervals")
        connection.execute("PRAGMA user_version = 1")
    repository.initialize()
    with pytest.raises(ConflictError, match="пересекается"):
        repository.create_schedule(
            ScheduleCreate.model_validate(form | {"work_start": "09:30", "work_end": "10:30"})
        )
    repository.create_schedule(
        ScheduleCreate.model_validate(form | {"work_start": "11:00", "work_end": "11:30"})
    )
    assert repository.get_appointment(booking.id) == booking
    with sqlite3.connect(repository.database_path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (2,)


def test_concurrent_schedule_writes_and_break_overlap(
    repository: ClinicRepository, form: dict[str, str]
) -> None:
    data = ScheduleCreate.model_validate(form | {"break_start": "14:30", "break_end": "15:00"})

    def add_interval() -> bool:
        try:
            repository.create_schedule(data)
        except ConflictError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: add_interval(), range(2))) == [False, True]
    with pytest.raises(ConflictError, match="пересекается"):
        repository.create_schedule(
            ScheduleCreate.model_validate(form | {"work_start": "14:30", "work_end": "15:00"})
        )
    added = [slot for slot in repository.list_slots(1, data.day) if slot.id > 6]
    assert len(added) == 3
    assert all(slot.ends_at - slot.starts_at == timedelta(minutes=30) for slot in added)
