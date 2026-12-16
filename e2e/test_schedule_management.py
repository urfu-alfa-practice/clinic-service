"""Управление расписанием врача через браузер на чистой демо-базе."""

from datetime import date, datetime, timedelta, timezone

import pytest
from playwright.sync_api import Page, expect

CLINIC = "Поликлиника №02"
DOCTOR = "Волкова Мария Андреевна"
PATIENT = "Александрова Ольга Игоревна"


@pytest.fixture
def day() -> date:
    # Демо-расписание заканчивается через 14 дней по МСК.
    return datetime.now(timezone(timedelta(hours=3))).date() + timedelta(days=21)


def add_schedule(
    page: Page, day: date, start: str, end: str, pause: tuple[str, str] | None = None
) -> None:
    page.goto("/schedule/manage")
    page.get_by_role("combobox", name="Поликлиника").select_option(label=CLINIC)
    page.get_by_role("button", name="Показать врачей").click()
    page.get_by_label("Врач").select_option(label=f"{DOCTOR} · Терапевт")
    page.get_by_label("Дата приёма").fill(day.isoformat())
    work = page.get_by_role("group", name="Рабочий интервал")
    work.get_by_label("Начало").fill(start)
    work.get_by_label("Окончание").fill(end)
    if pause:
        rest = page.get_by_role("group", name="Перерыв")
        rest.get_by_label("Начало").fill(pause[0])
        rest.get_by_label("Окончание").fill(pause[1])
    page.get_by_role("button", name="Добавить расписание").click()


def show_schedule(page: Page, day: date) -> None:
    page.get_by_role("link", name="Расписание", exact=True).click()
    page.get_by_role("combobox", name="Поликлиника").select_option(
        label=f"{CLINIC} · ул. Солнечная, д. 2"
    )
    page.get_by_label("Дата приёма").fill(day.isoformat())
    page.get_by_role("button", name="Показать расписание").click()
    expect(page.get_by_role("heading", name=CLINIC)).to_be_visible()
    expect(page.get_by_label("Дата приёма")).to_have_value(day.isoformat())


def expect_free_slots(page: Page, day: date, times: list[str]) -> None:
    table = page.get_by_role("table", name=f"Расписание {CLINIC} на {day:%d.%m.%Y}")
    rows = table.get_by_role("row").filter(has=page.get_by_role("cell"))
    expect(rows).to_have_count(len(times))
    for interval in times:
        row = rows.filter(has=page.get_by_role("cell", name=interval, exact=True))
        expect(row.get_by_role("cell", name=DOCTOR)).to_be_visible()
        expect(row.get_by_role("cell", name="Свободно")).to_be_visible()
        expect(row.get_by_role("link", name="Записать")).to_be_visible()


def test_tc1_break_excludes_only_its_slots(server: str, page: Page, day: date) -> None:
    """ID: TC-1
    Название: Рабочий интервал с перерывом даёт три свободных слота
    Тип: позитивный
    Предусловие и данные: чистая демо-база, через 21 день по МСК расписания нет.
    Шаги: в «Управлении расписанием» выбрать поликлинику №02, нажать «Показать врачей»,
    выбрать Волкову Марию Андреевну и указанную дату. Задать 09:00–11:00 с перерывом
    09:30–10:00 и нажать «Добавить расписание».
    Ожидаемый результат: в расписании №02 на выбранную дату у Волковой ровно три слота
    09:00–09:30, 10:00–10:30 и 10:30–11:00. У каждого статус «Свободно» и ссылка «Записать».
    Источник правила: задание 1, «Требования», пп. 1–2 (шаг и доступность слотов).
    README, «Правила данных», п. 2 (время перерыва исключается).
    """
    add_schedule(page, day, "09:00", "11:00", ("09:30", "10:00"))
    expect_free_slots(page, day, ["09:00 — 09:30", "10:00 — 10:30", "10:30 — 11:00"])


def test_tc2_break_outside_shift_preserves_input(server: str, page: Page, day: date) -> None:
    """ID: TC-2
    Название: Перерыв за пределами смены отклоняется с сохранением данных
    Тип: негативный
    Предусловие и данные: чистая демо-база, через 21 день по МСК расписания нет.
    Шаги: в «Управлении расписанием» выбрать поликлинику №02, нажать «Показать врачей»,
    выбрать Волкову Марию Андреевну и указанную дату. Задать 09:00–11:00 с перерывом
    10:30–11:30 и нажать «Добавить расписание». Проверить поля, затем открыть
    «Расписание», выбрать №02 и ту же дату, нажать «Показать расписание».
    Ожидаемый результат: форма сообщает, что перерыв должен целиком находиться внутри
    рабочего интервала. Сохранены поликлиника, врач, дата и все четыре значения времени.
    В расписании показано «На эту дату нет расписания».
    Источник правила: README, «Правила данных», пп. 2 и 5 и абзац об ошибках формы
    (границы перерыва, атомарность, сохранение ввода). Задание 1, «Требования», п. 5.
    """
    add_schedule(page, day, "09:00", "11:00", ("10:30", "11:30"))
    expect(page.get_by_role("alert")).to_have_text(
        "Перерыв должен целиком находиться внутри рабочего интервала."
    )
    expect(page.get_by_role("option", name=CLINIC, selected=True)).to_have_count(1)
    expect(page.get_by_role("option", name=DOCTOR, selected=True)).to_have_count(1)
    expect(page.get_by_label("Дата приёма")).to_have_value(day.isoformat())
    work = page.get_by_role("group", name="Рабочий интервал")
    rest = page.get_by_role("group", name="Перерыв")
    expect(work.get_by_label("Начало")).to_have_value("09:00")
    expect(work.get_by_label("Окончание")).to_have_value("11:00")
    expect(rest.get_by_label("Начало")).to_have_value("10:30")
    expect(rest.get_by_label("Окончание")).to_have_value("11:30")
    show_schedule(page, day)
    expect(page.get_by_role("heading", name="На эту дату нет расписания")).to_be_visible()
    expect(page.get_by_role("table")).to_have_count(0)


def test_tc3_zero_then_one_remaining_slot(server: str, page: Page, day: date) -> None:
    """ID: TC-3
    Название: После перерыва остаётся ноль или ровно один получасовой слот
    Тип: граничный
    Предусловие и данные: чистая демо-база, через 21 день по МСК расписания нет.
    Шаги: в «Управлении расписанием» выбрать поликлинику №02, нажать «Показать врачей»,
    выбрать Волкову Марию Андреевну и указанную дату. Задать 09:00–10:00 и перерыв
    09:00–10:00. Нажать «Добавить расписание». Изменить только конец перерыва на 09:30
    и повторно отправить форму.
    Ожидаемый результат: при нуле свободных минут форма объясняет, что после перерыва
    не остаётся времени для слотов. При 30 минутах в расписании №02 на выбранную дату
    у Волковой только 09:30–10:00 со статусом «Свободно» и ссылкой «Записать».
    Источник правила: README, «Правила данных», пп. 1–2 (шаг 30 минут, совпадение
    краёв допустимо, пустой результат запрещён). Задание 1, «Требования», пп. 1–2 и 5.
    """
    add_schedule(page, day, "09:00", "10:00", ("09:00", "10:00"))
    expect(page.get_by_role("alert")).to_have_text(
        "После исключения перерыва не остаётся времени для создания слотов."
    )
    page.get_by_role("group", name="Перерыв").get_by_label("Окончание").fill("09:30")
    page.get_by_role("button", name="Добавить расписание").click()
    expect_free_slots(page, day, ["09:30 — 10:00"])


def test_tc4_conflict_preserves_booking_and_rejects_entire_shift(
    server: str, page: Page, day: date
) -> None:
    """ID: TC-4
    Название: Конфликт в середине интервала сохраняет запись и не создаёт соседних слотов
    Тип: негативный
    Предусловие и данные: чистая демо-база, через 21 день по МСК расписания нет.
    Шаги: в «Управлении расписанием» выбрать поликлинику №02, нажать «Показать врачей»,
    выбрать Волкову Марию Андреевну и указанную дату. Добавить 10:00–10:30 без перерыва.
    Нажать «Записать», выбрать Александрову Ольгу Игоревну и подтвердить запись.
    Для того же врача и даты добавить 09:30–11:00 без перерыва. Открыть «Расписание»,
    выбрать №02 и ту же дату, нажать «Показать расписание» и открыть приём.
    Ожидаемый результат: форма сообщает о пересечении с 10:00–10:30 на выбранную дату.
    В расписании остаётся только занятый слот 10:00–10:30. Открывается прежний приём
    Александровой у Волковой на эту дату и время со статусом «Запланирован».
    Источник правила: задание 1, «Требования», пп. 3–5 (пересечения, сохранность
    записей и объяснение ошибки). README, «Правила данных», п. 5 (атомарность).
    """
    add_schedule(page, day, "10:00", "10:30")
    expect_free_slots(page, day, ["10:00 — 10:30"])
    page.get_by_role("link", name="Записать").click()
    page.get_by_label("Медицинская карта").select_option(label=f"{PATIENT} · 12.04.1991 · №1")
    page.get_by_role("button", name="Подтвердить запись").click()
    expect(page.get_by_role("status")).to_have_text("Пациент записан на приём.")
    appointment_url = page.url.split("?")[0]

    add_schedule(page, day, "09:30", "11:00")
    expect(page.get_by_role("alert")).to_have_text(
        f"Новый слот пересекается с существующим временем врача {day:%d.%m.%Y} 10:00–10:30."
    )
    show_schedule(page, day)
    table = page.get_by_role("table")
    expect(table.get_by_role("row").filter(has=page.get_by_role("cell"))).to_have_count(1)
    expect(table.get_by_role("cell", name="10:00 — 10:30")).to_be_visible()
    expect(table.get_by_role("cell", name="Занято")).to_be_visible()
    table.get_by_role("link", name="Открыть приём").click()
    expect(page).to_have_url(appointment_url)
    expect(page.get_by_role("heading", name=f"{day:%d.%m.%Y}, 10:00")).to_be_visible()
    expect(page.get_by_role("link", name=PATIENT)).to_be_visible()
    expect(page.get_by_role("region", name="Информация о приёме")).to_contain_text(DOCTOR)
    expect(page.get_by_text("Запланирован", exact=True)).to_be_visible()
