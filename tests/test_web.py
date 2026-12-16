from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.models import LOCAL_TIMEZONE, local_today
from app.repository import ClinicRepository


def schedule_payload(**overrides: str) -> dict[str, str]:
    payload = {
        "clinic_id": "1",
        "doctor_id": "1",
        "date": (local_today() + timedelta(days=3)).isoformat(),
        "starts_at": "09:00",
        "ends_at": "11:00",
        "break_starts_at": "",
        "break_ends_at": "",
    }
    payload.update(overrides)
    return payload


def slot_times(client: TestClient, day: str, doctor_id: int = 1) -> list[str]:
    slots = client.get("/api/slots", params={"clinic_id": 1, "date": day}).json()
    return [
        datetime.fromisoformat(slot["starts_at"]).astimezone(LOCAL_TIMEZONE).strftime("%H:%M")
        for slot in slots
        if slot["doctor_id"] == doctor_id
    ]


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


def test_schedule_management_page_shows_doctors_of_clinic(client: TestClient) -> None:
    response = client.get("/schedule/manage", params={"clinic_id": 1})
    assert response.status_code == 200
    assert "Управление расписанием" in response.text
    assert "Соколова Анна Сергеевна" in response.text
    assert "Белов Игорь Олегович" not in response.text
    assert client.get("/schedule/manage?clinic_id=999").status_code == 404


def test_create_schedule_from_form_and_book_new_slot(client: TestClient) -> None:
    day = (local_today() + timedelta(days=3)).isoformat()
    response = client.post(
        "/schedule/manage", data=schedule_payload(date=day), follow_redirects=False
    )
    assert response.status_code == 303
    assert "notice=schedule_created" in response.headers["location"]
    schedule_page = client.get(response.headers["location"])
    assert "Создано слотов: 4. Расписание обновлено." in schedule_page.text
    assert slot_times(client, day) == ["09:00", "09:30", "10:00", "10:30"]
    slots = client.get("/api/slots", params={"clinic_id": 1, "date": day}).json()
    created = next(slot for slot in slots if slot["doctor_id"] == 1)
    assert (
        client.post(
            "/appointments",
            data={"slot_id": created["id"], "patient_id": 1},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert "09:00" in client.get(response.headers["location"]).text


def test_create_schedule_skips_break(client: TestClient) -> None:
    day = (local_today() + timedelta(days=4)).isoformat()
    response = client.post(
        "/schedule/manage",
        data=schedule_payload(date=day, break_starts_at="10:00", break_ends_at="10:30"),
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert slot_times(client, day) == ["09:00", "09:30", "10:30"]


@pytest.mark.parametrize(
    "overrides,status,message",
    [
        ({"starts_at": "10:15"}, 422, "кратны 30 минутам"),
        ({"ends_at": "11:15"}, 422, "кратны 30 минутам"),
        ({"break_starts_at": "10:15", "break_ends_at": "10:45"}, 422, "кратны 30 минутам"),
        ({"ends_at": "09:00"}, 422, "больше нуля"),
        ({"starts_at": "22:00", "ends_at": "02:00"}, 422, "через полночь"),
        ({"break_starts_at": "10:00", "break_ends_at": "10:00"}, 422, "раньше"),
        ({"break_starts_at": "08:00", "break_ends_at": "09:30"}, 422, "внутри"),
        ({"break_starts_at": "10:00"}, 422, "оба поля"),
        ({"break_ends_at": "10:30"}, 422, "оба поля"),
        (
            {"date": (local_today() - timedelta(days=1)).isoformat()},
            422,
            "в прошлом",
        ),
        ({"starts_at": "25:00"}, 422, "формате ЧЧ:ММ"),
        ({"doctor_id": ""}, 422, "Выберите"),
        ({"doctor_id": "3"}, 404, "не найден"),
    ],
)
def test_schedule_form_errors(
    client: TestClient, overrides: dict[str, str], status: int, message: str
) -> None:
    response = client.post("/schedule/manage", data=schedule_payload(**overrides))
    assert response.status_code == status
    assert message in response.text
    assert slot_times(client, schedule_payload()["date"]) == []


def test_overlapping_schedule_rejected_and_existing_data_preserved(client: TestClient) -> None:
    day = (local_today() + timedelta(days=5)).isoformat()
    assert (
        client.post(
            "/schedule/manage", data=schedule_payload(date=day), follow_redirects=False
        ).status_code
        == 303
    )
    slots = client.get("/api/slots", params={"clinic_id": 1, "date": day}).json()
    booked_slot = next(slot for slot in slots if slot["doctor_id"] == 1)
    assert (
        client.post(
            "/appointments",
            data={"slot_id": booked_slot["id"], "patient_id": 1},
            follow_redirects=False,
        ).status_code
        == 303
    )
    response = client.post(
        "/schedule/manage",
        data=schedule_payload(date=day, starts_at="10:00", ends_at="12:00"),
    )
    assert response.status_code == 409
    assert "пересекается с расписанием врача" in response.text
    assert "10:00–10:30" in response.text
    assert [
        slot["id"] for slot in client.get("/api/slots", params={"clinic_id": 1, "date": day}).json()
    ] == [slot["id"] for slot in slots]
    appointments = client.get("/api/appointments").json()
    assert [appointment["slot_id"] for appointment in appointments] == [booked_slot["id"]]


def test_repeated_schedule_submit_does_not_duplicate(client: TestClient) -> None:
    day = (local_today() + timedelta(days=6)).isoformat()
    payload = schedule_payload(date=day)
    assert client.post("/schedule/manage", data=payload, follow_redirects=False).status_code == 303
    response = client.post("/schedule/manage", data=payload)
    assert response.status_code == 409
    assert "уже создано расписание" in response.text
    assert slot_times(client, day) == ["09:00", "09:30", "10:00", "10:30"]


def test_adjacent_intervals_in_one_day_are_allowed(client: TestClient) -> None:
    day = (local_today() + timedelta(days=7)).isoformat()
    for starts_at, ends_at in (("09:00", "10:00"), ("10:00", "11:00")):
        response = client.post(
            "/schedule/manage",
            data=schedule_payload(date=day, starts_at=starts_at, ends_at=ends_at),
            follow_redirects=False,
        )
        assert response.status_code == 303
    assert slot_times(client, day) == ["09:00", "09:30", "10:00", "10:30"]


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
