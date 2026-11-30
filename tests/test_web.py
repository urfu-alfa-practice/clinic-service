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


def test_schedule_management_page_filters_doctors(client: TestClient) -> None:
    response = client.get("/schedule/manage")
    assert response.status_code == 200
    assert "Управление расписанием" in response.text
    assert 'name="doctor_id"' in response.text
    assert "Соколова Анна Сергеевна" in response.text
    assert "Белов Игорь Олегович" not in response.text
    assert "Управление расписанием" in client.get("/").text
    other = client.get("/schedule/manage", params={"clinic_id": 2})
    assert other.status_code == 200
    assert "Белов Игорь Олегович" in other.text
    assert "Соколова Анна Сергеевна" not in other.text
    assert client.get("/schedule/manage", params={"clinic_id": 999}).status_code == 404


def test_schedule_management_creates_bookable_slots(client: TestClient) -> None:
    day = (local_today() + timedelta(days=7)).isoformat()
    response = client.post(
        "/schedule",
        data={
            "clinic_id": "1",
            "doctor_id": "1",
            "date": day,
            "work_start": "09:00",
            "work_end": "11:00",
            "break_start": "",
            "break_end": "",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    location = response.headers["location"]
    assert "clinic_id=1" in location
    assert f"date={day}" in location
    assert "notice=slots-created" in location
    schedule = client.get(location)
    assert "Расписание создано." in schedule.text
    assert "09:00" in schedule.text
    slots = client.get("/api/slots", params={"clinic_id": 1, "date": day}).json()
    assert len(slots) == 4
    assert all(slot["is_available"] for slot in slots)
    booked = client.post("/api/appointments", json={"slot_id": slots[0]["id"], "patient_id": 1})
    assert booked.status_code == 201


def test_schedule_management_error_preserves_values(client: TestClient) -> None:
    day = (local_today() + timedelta(days=7)).isoformat()
    response = client.post(
        "/schedule",
        data={
            "clinic_id": "1",
            "doctor_id": "1",
            "date": day,
            "work_start": "09:15",
            "work_end": "11:00",
            "break_start": "",
            "break_end": "",
        },
    )
    assert response.status_code == 422
    assert "кратно 30 минутам" in response.text
    assert 'value="09:15"' in response.text
    assert '<option value="1" selected>' in response.text
    assert client.get("/api/slots", params={"clinic_id": 1, "date": day}).json() == []


def test_schedule_management_reports_overlap_without_partial_slots(
    client: TestClient,
) -> None:
    day = (local_today() + timedelta(days=8)).isoformat()
    payload = {
        "clinic_id": "1",
        "doctor_id": "1",
        "date": day,
        "work_start": "09:00",
        "work_end": "10:00",
        "break_start": "",
        "break_end": "",
    }
    assert client.post("/schedule", data=payload, follow_redirects=False).status_code == 303
    payload.update({"work_start": "09:30", "work_end": "10:30"})
    response = client.post("/schedule", data=payload)
    assert response.status_code == 409
    assert "пересекается с существующим слотом" in response.text
    assert len(client.get("/api/slots", params={"clinic_id": 1, "date": day}).json()) == 2


@pytest.mark.parametrize(
    "overrides,status,message",
    [
        ({"doctor_id": "3"}, 409, "не работает в выбранной поликлинике"),
        ({"doctor_id": ""}, 422, "Выберите врача"),
        ({"break_start": "10:00"}, 422, "оба поля перерыва"),
        (
            {"date": (local_today() - timedelta(days=1)).isoformat()},
            422,
            "не может быть в прошлом",
        ),
    ],
)
def test_schedule_management_form_errors(
    client: TestClient, overrides: dict[str, str], status: int, message: str
) -> None:
    payload = {
        "clinic_id": "1",
        "doctor_id": "1",
        "date": (local_today() + timedelta(days=7)).isoformat(),
        "work_start": "09:00",
        "work_end": "11:00",
        "break_start": "",
        "break_end": "",
    }
    payload.update(overrides)
    response = client.post("/schedule", data=payload)
    assert response.status_code == status
    assert message in response.text
