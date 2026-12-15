"""Браузерные тесты управления расписанием на независимых демо-базах."""

import re
from datetime import date, timedelta

from playwright.sync_api import Locator, Page, expect

CLINIC = "Поликлиника №01"
DOCTOR = "Соколова Анна Сергеевна"
DOCTOR_OPTION = f"{DOCTOR} · Терапевт"
DEMO_TIMES = [
    "09:00 — 09:30",
    "09:30 — 10:00",
    "10:00 — 10:30",
    "10:30 — 11:00",
    "14:00 — 14:30",
    "14:30 — 15:00",
]
TIME_CELL = re.compile(r"^\d{2}:\d{2} — \d{2}:\d{2}$")


def open_manage_form(page: Page, day: date) -> None:
    page.get_by_role("link", name="Управление", exact=True).click()
    expect(page.get_by_role("heading", name="Управление расписанием")).to_be_visible()
    page.get_by_label("Поликлиника", exact=True).select_option("1")
    page.get_by_role("button", name="Показать врачей").click()
    page.get_by_label("Врач выбранной поликлиники").select_option(label=DOCTOR_OPTION)
    page.get_by_label("Дата").fill(day.isoformat())


def fill_work_interval(page: Page, start: str, end: str) -> None:
    page.get_by_label("Начало рабочего интервала").fill(start)
    page.get_by_label("Окончание рабочего интервала").fill(end)


def open_schedule(page: Page, day: date) -> None:
    page.get_by_role("link", name="Открыть расписание").click()
    expect(page.get_by_label("Дата приёма")).to_have_value(day.isoformat())


def doctor_rows(page: Page) -> Locator:
    return (
        page.get_by_role("region", name=CLINIC)
        .get_by_role("row")
        .filter(has=page.get_by_role("cell", name=DOCTOR, exact=True))
    )


def slot_row(rows: Locator, interval: str) -> Locator:
    return rows.filter(has=rows.page.get_by_role("cell", name=interval, exact=True))


def expect_free_slots(rows: Locator, times: list[str]) -> None:
    expect(rows.get_by_role("cell", name=TIME_CELL)).to_have_text(times)
    expect(rows.get_by_role("cell", name="Свободно", exact=True)).to_have_count(len(times))
    expect(rows.get_by_role("link", name="Записать", exact=True)).to_have_count(len(times))


def expect_appointment(page: Page, day: date, interval: str, patient: str) -> None:
    start = interval.split(" — ", maxsplit=1)[0]
    expect(page.get_by_role("heading", level=1)).to_have_text(f"{day:%d.%m.%Y}, {start}")
    expect(page.get_by_text("Запланирован", exact=True)).to_be_visible()
    details = page.get_by_role("region", name="Информация о приёме")
    expect(details.get_by_role("link", name=patient, exact=True)).to_be_visible()
    expect(details).to_contain_text(DOCTOR)
    expect(details.get_by_text(f"{interval} (МСК)", exact=True)).to_be_visible()


def test_tc1_book_patient_after_break(server: str, page: Page) -> None:
    """TC-1. Позитивный. Создание слотов с перерывом и запись на новый слот.

    Предусловие и данные: чистая демо-база, поликлиника №01, Соколова Анна
    Сергеевна, сегодня + 21 день по МСК. Интервал 12:00–14:00, перерыв 12:30–13:00.
    Шаги: создать слоты, открыть расписание, записать Белова на 13:00 и подтвердить.
    Ожидаемый результат: созданы ровно три свободных слота 12:00–12:30,
    13:00–13:30, 13:30–14:00. Запись подтверждена, карточка совпадает с выбором.
    Источник правила: задание 1, «Требования» (слоты и запись), README, «Правила данных».
    """
    page.goto("/")
    day = date.fromisoformat(page.get_by_label("Дата приёма").input_value()) + timedelta(days=20)
    open_manage_form(page, day)
    fill_work_interval(page, "12:00", "14:00")
    page.get_by_label("Начало перерыва").fill("12:30")
    page.get_by_label("Окончание перерыва").fill("13:00")
    page.get_by_role("button", name="Создать слоты").click()

    expect(page.get_by_role("status")).to_have_text(
        "Создано 3 слота. Новые слоты доступны для записи."
    )
    open_schedule(page, day)
    rows = doctor_rows(page)
    interval = "13:00 — 13:30"
    expect_free_slots(rows, ["12:00 — 12:30", interval, "13:30 — 14:00"])

    slot_row(rows, interval).get_by_role("link", name="Записать").click()
    patient = "Белов Михаил Андреевич"
    page.get_by_label("Медицинская карта").select_option(label=f"{patient} · 23.09.1985 · №2")
    page.get_by_role("button", name="Подтвердить запись").click()

    expect(page.get_by_role("status")).to_have_text("Пациент записан на приём.")
    expect_appointment(page, day, interval, patient)


def test_tc2_booking_conflict_rejects_entire_interval(server: str, page: Page) -> None:
    """TC-2. Негативный. Запись на приём блокирует создание всего интервала.

    Предусловие и данные: чистая демо-база, поликлиника №01, Соколова Анна
    Сергеевна. Завтра в 09:00 записана Васильева. Интервал 08:00–09:30 без перерыва.
    Шаги: отправить форму, открыть расписание, перейти к приёму на 09:00.
    Ожидаемый результат: ошибка указывает время конфликта, форма сохраняет ввод.
    Список слотов прежний, ссылка по-прежнему ведёт на тот же приём Васильевой.
    Источник правила: задание 1, «Требования» (пересечения, сохранность, ошибка формы).
    """
    page.goto("/")
    day = date.fromisoformat(page.get_by_label("Дата приёма").input_value())
    rows = doctor_rows(page)
    interval = "09:00 — 09:30"
    booked_slot = slot_row(rows, interval)
    appointment_link = booked_slot.get_by_role("link", name="Открыть приём")
    appointment_url = appointment_link.get_attribute("href")
    assert appointment_url is not None

    open_manage_form(page, day)
    fill_work_interval(page, "08:00", "09:30")
    page.get_by_role("button", name="Создать слоты").click()

    expect(page.get_by_role("alert")).to_have_text("У врача уже есть запись на 09:00–09:30.")
    expect(
        page.get_by_label("Врач выбранной поликлиники").get_by_role(
            "option", name=DOCTOR_OPTION, selected=True
        )
    ).to_have_count(1)
    expect(page.get_by_label("Дата")).to_have_value(day.isoformat())
    expect(page.get_by_label("Начало рабочего интервала")).to_have_value("08:00")
    expect(page.get_by_label("Окончание рабочего интервала")).to_have_value("09:30")

    open_schedule(page, day)
    expect(rows.get_by_role("cell", name=TIME_CELL)).to_have_text(DEMO_TIMES)
    expect(booked_slot.get_by_role("cell", name="Занято", exact=True)).to_be_visible()
    expect(appointment_link).to_have_attribute("href", appointment_url)
    appointment_link.click()
    expect_appointment(page, day, interval, "Васильева Ирина Павловна")


def test_tc3_break_end_may_equal_work_end(server: str, page: Page) -> None:
    """TC-3. Граничный. Перерыв заканчивается на границе смены или позже неё.

    Предусловие и данные: чистая демо-база, поликлиника №01, Соколова Анна
    Сергеевна, сегодня + 21 день по МСК. Смена 11:30–13:00, перерыв 12:30–13:30.
    Шаги: отправить форму, затем изменить только конец перерыва на 13:00 и отправить снова.
    Ожидаемый результат: сначала ошибка о границах перерыва, поля сохранены, слотов нет.
    После исправления доступны ровно два свободных слота 11:30–12:00 и 12:00–12:30.
    Источник правила: README, «Правила данных» (перерыв может касаться границ интервала).
    """
    page.goto("/")
    day = date.fromisoformat(page.get_by_label("Дата приёма").input_value()) + timedelta(days=20)
    open_manage_form(page, day)
    fill_work_interval(page, "11:30", "13:00")
    page.get_by_label("Начало перерыва").fill("12:30")
    break_end = page.get_by_label("Окончание перерыва")
    break_end.fill("13:30")
    submit = page.get_by_role("button", name="Создать слоты")
    submit.click()

    expect(page.get_by_role("alert")).to_have_text(
        "Перерыв должен находиться внутри рабочего интервала."
    )
    expect(page.get_by_label("Дата")).to_have_value(day.isoformat())
    expect(page.get_by_label("Начало рабочего интервала")).to_have_value("11:30")
    expect(page.get_by_label("Окончание рабочего интервала")).to_have_value("13:00")
    expect(page.get_by_label("Начало перерыва")).to_have_value("12:30")
    expect(break_end).to_have_value("13:30")
    expect(page.get_by_text("На эту дату у врача нет слотов.")).to_be_visible()

    break_end.fill("13:00")
    submit.click()

    expect(page.get_by_role("status")).to_have_text(
        "Создано 2 слота. Новые слоты доступны для записи."
    )
    open_schedule(page, day)
    expect_free_slots(doctor_rows(page), ["11:30 — 12:00", "12:00 — 12:30"])


def test_tc4_reuse_existing_slots_and_resubmit(server: str, page: Page) -> None:
    """TC-4. Позитивный. Совпадающие слоты переиспользуются при повторной отправке.

    Предусловие и данные: чистая демо-база, поликлиника №01, Соколова Анна
    Сергеевна. Завтра в 10:00 есть слот с отменённой записью, в 10:30 — свободный.
    Шаги: дважды создать интервал 10:00–11:30 без перерыва, открывая расписание после каждой отправки.
    Ожидаемый результат: сначала добавлен только слот 11:00–11:30, затем создано 0 слотов.
    В расписании семь слотов врача, ссылки на запись на три выбранных слота сохраняются.
    Источник правила: README, «Правила данных» (совпадающие слоты переиспользуются).
    """
    page.goto("/")
    day = date.fromisoformat(page.get_by_label("Дата приёма").input_value())
    rows = doctor_rows(page)
    reused_times = ["10:00 — 10:30", "10:30 — 11:00"]
    new_time = "11:00 — 11:30"
    booking_links = {
        interval: slot_row(rows, interval).get_by_role("link", name="Записать")
        for interval in [*reused_times, new_time]
    }
    original_urls = {
        interval: booking_links[interval].get_attribute("href") for interval in reused_times
    }
    expect(slot_row(rows, new_time)).to_have_count(0)
    expected_times = [*DEMO_TIMES[:4], new_time, *DEMO_TIMES[4:]]

    open_manage_form(page, day)
    fill_work_interval(page, "10:00", "11:30")
    page.get_by_role("button", name="Создать слоты").click()

    expect(page.get_by_role("status")).to_have_text(
        "Создан 1 слот. Новые слоты доступны для записи."
    )
    open_schedule(page, day)
    expect(rows.get_by_role("cell", name=TIME_CELL)).to_have_text(expected_times)
    for interval, href in original_urls.items():
        assert href is not None
        expect(booking_links[interval]).to_have_attribute("href", href)
    new_url = booking_links[new_time].get_attribute("href")
    assert new_url is not None

    open_manage_form(page, day)
    fill_work_interval(page, "10:00", "11:30")
    page.get_by_role("button", name="Создать слоты").click()

    expect(page.get_by_role("status")).to_have_text(
        "Создано 0 слотов. Все выбранные слоты уже были в расписании."
    )
    open_schedule(page, day)
    expect(rows.get_by_role("cell", name=TIME_CELL)).to_have_text(expected_times)
    for interval, href in {**original_urls, new_time: new_url}.items():
        assert href is not None
        expect(booking_links[interval]).to_have_attribute("href", href)
