from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.models import LOCAL_TIMEZONE, local_today
from app.repository import ClinicRepository


def test_schedule_and_booking_flow(client: TestClient, repository: ClinicRepository) -> None:
    day = repository.get_slot(1).starts_at.astimezone(LOCAL_TIMEZONE).date().isoformat()
    response = client.get("/", params={"clinic_id": 1, "date": day})
    assert response.status_code == 200
    assert "Расписание приёмов" in response.text
    assert "/appointments/new?slot_id=1" in response.text
    assert client.get("/appointments/new?slot_id=1").status_code == 200
    response = client.post(
        "/appointments", data={"slot_id": 1, "patient_id": 1}, follow_redirects=False
    )
    assert response.status_code == 303
    detail = client.get(response.headers["location"])
    assert "Пациент записан на приём." in detail.text
    assert "Иванов Иван" in detail.text
    appointment_id = repository.list_appointments()[0].id
    assert f"/appointments/{appointment_id}" in client.get("/appointments").text
    assert "Иванов Иван" in client.get("/patients").text
    assert "Запланирован" in client.get("/patients/1").text
    response = client.post(f"/appointments/{appointment_id}/cancel", follow_redirects=False)
    assert response.status_code == 303
    assert "Запись отменена." in client.get(response.headers["location"]).text
    assert repository.get_slot(1).is_available


def test_patient_form_errors_preserve_input(client: TestClient) -> None:
    response = client.post(
        "/patients",
        data={"full_name": "Сидорова Анна", "birth_date": "2000-01-01", "phone": "ошибка"},
    )
    assert response.status_code == 422
    assert 'value="Сидорова Анна"' in response.text
    assert 'value="2000-01-01"' in response.text
    assert 'value="ошибка"' in response.text
    assert 'aria-invalid="true"' in response.text
    assert "от 7 до 15 цифр" in response.text


def test_patient_creation_and_html_escaping(client: TestClient) -> None:
    payload = '<script>alert("x")</script>'
    response = client.post(
        "/patients", data={"full_name": payload, "birth_date": "2000-01-01"}, follow_redirects=False
    )
    assert response.status_code == 303
    detail = client.get(response.headers["location"])
    assert payload not in detail.text
    assert "&lt;script&gt;" in detail.text
    assert payload not in client.get("/patients").text
    assert any(patient["full_name"] == payload for patient in client.get("/api/patients").json())


def test_booking_error_keeps_selected_patient(client: TestClient) -> None:
    client.post("/appointments", data={"slot_id": 1, "patient_id": 1})
    response = client.post("/appointments", data={"slot_id": 2, "patient_id": 1})
    assert response.status_code == 409
    assert "пересекающееся время" in response.text
    assert '<option value="1" selected>' in response.text
    assert client.post("/appointments", data={"slot_id": 2, "patient_id": ""}).status_code == 422


def test_schedule_management_creates_and_displays_slots(
    client: TestClient, repository: ClinicRepository
) -> None:
    page = client.get("/schedule/manage", params={"clinic_id": 1})
    assert page.status_code == 200
    assert "Управление расписанием" in page.text
    assert "Орлов Иван Петрович" in page.text

    schedule_date = (local_today() + timedelta(days=10)).isoformat()
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": 1,
            "doctor_id": 1,
            "date": schedule_date,
            "work_start": "09:00",
            "work_end": "11:00",
            "break_start": "09:30",
            "break_end": "10:00",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == (
        f"/?clinic_id=1&date={schedule_date}&notice=schedule-created"
    )
    schedule_page = client.get(response.headers["location"])
    assert "Расписание создано." in schedule_page.text
    created = [
        slot
        for slot in repository.list_slots(1, local_today() + timedelta(days=10))
        if slot.doctor_id == 1
    ]
    assert [slot.starts_at.astimezone(LOCAL_TIMEZONE).strftime("%H:%M") for slot in created] == [
        "09:00",
        "10:00",
        "10:30",
    ]
    assert all(f"/appointments/new?slot_id={slot.id}" in schedule_page.text for slot in created)


def test_schedule_form_validation_preserves_values(client: TestClient) -> None:
    schedule_date = (local_today() + timedelta(days=9)).isoformat()
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": 1,
            "doctor_id": 1,
            "date": schedule_date,
            "work_start": "09:15",
            "work_end": "11:00",
            "break_start": "09:30",
            "break_end": "",
        },
    )
    assert response.status_code == 422
    assert 'value="09:15"' in response.text
    assert f'value="{schedule_date}"' in response.text
    assert '<option value="1" selected>' in response.text
    assert (
        'id="work_start" name="work_start" type="time" step="1800" value="09:15" required aria-invalid="true"'
        in response.text
    )
    assert "кратно 30 минутам" in response.text


def test_schedule_form_partial_break_error_preserves_input(client: TestClient) -> None:
    schedule_date = (local_today() + timedelta(days=8)).isoformat()
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": 1,
            "doctor_id": 1,
            "date": schedule_date,
            "work_start": "09:00",
            "work_end": "11:00",
            "break_start": "09:30",
            "break_end": "",
        },
    )
    assert response.status_code == 422
    assert 'value="09:30"' in response.text
    assert (
        'id="break_end" name="break_end" type="time" step="1800" value="" aria-invalid="true"'
        in response.text
    )
    assert "Укажите обе границы перерыва" in response.text


def test_schedule_form_conflict_preserves_values(
    client: TestClient, repository: ClinicRepository
) -> None:
    slot = repository.get_slot(1)
    local_start = slot.starts_at.astimezone(LOCAL_TIMEZONE)
    response = client.post(
        "/schedule/manage",
        data={
            "clinic_id": slot.clinic_id,
            "doctor_id": slot.doctor_id,
            "date": local_start.date().isoformat(),
            "work_start": local_start.strftime("%H:%M"),
            "work_end": (local_start + timedelta(hours=1)).strftime("%H:%M"),
        },
    )
    assert response.status_code == 409
    assert "пересекающееся" in response.text
    assert f'value="{local_start.strftime("%H:%M")}"' in response.text


def test_complete_and_escape_note(client: TestClient, past_appointment: int) -> None:
    path = f"/appointments/{past_appointment}"
    assert 'name="note"' in client.get(path).text
    assert client.post(path + "/complete", data={"note": " "}).status_code == 422
    note = "<b>Учебная заметка</b>\nВторая строка"
    response = client.post(path + "/complete", data={"note": note}, follow_redirects=False)
    assert response.status_code == 303
    for target in (path, "/patients/1"):
        text = client.get(target).text
        assert "&lt;b&gt;Учебная заметка&lt;/b&gt;" in text
        assert note not in text
    assert client.post(path + "/cancel").status_code == 409


@pytest.mark.parametrize(
    "path,status",
    [
        ("/patients/new", 200),
        ("/patients/999", 404),
        ("/appointments/999", 404),
        ("/appointments/new?slot_id=999", 404),
        ("/unknown", 404),
        ("/?clinic_id=999", 404),
        ("/?date=bad", 422),
        ("/patients/9223372036854775808", 422),
    ],
)
def test_pages(client: TestClient, path: str, status: int) -> None:
    response = client.get(path)
    assert response.status_code == status
    assert '<html lang="ru">' in response.text


def test_cross_site_posts_rejected(client: TestClient) -> None:
    for path, kwargs in (
        ("/patients", {"data": {"full_name": "Иван", "birth_date": "2000-01-01"}}),
        ("/api/appointments", {"json": {"slot_id": 1, "patient_id": 1}}),
    ):
        response = client.post(path, headers={"Origin": "https://other.example"}, **kwargs)
        assert response.status_code == 403
    assert len(client.get("/api/patients").json()) == 2
    assert client.get("/api/appointments").json() == []


def test_same_origin_post_and_untrusted_host(client: TestClient) -> None:
    response = client.post(
        "/api/appointments",
        json={"slot_id": 1, "patient_id": 1},
        headers={"Origin": "http://127.0.0.1"},
    )
    assert response.status_code == 201
    assert client.get("/", headers={"Host": "other.example"}).status_code == 400


def test_styles_are_local(client: TestClient) -> None:
    response = client.get("/static/styles.css")
    assert response.status_code == 200
    assert "--accent:" in response.text
    text = client.get("/").text
    assert "<script" not in text
