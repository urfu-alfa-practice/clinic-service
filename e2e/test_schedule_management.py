"""Системные тесты управления расписанием: кейсы TC-1…TC-4.

Докстринг каждого теста записан в формате тест-кейса: предусловие, данные, шаги
и ожидаемый результат. Демонстрационное расписание занимает сегодня и 14 дней
вперёд, поэтому тесты работают с датами на 20–23 дня вперёд: так новый интервал
не пересекается с демо-слотами. Проверки идут через `expect(...)`, без фиксированных пауз.
"""

import re
from datetime import UTC, datetime, timedelta

from playwright.sync_api import Page, expect

SCHEDULE_CREATED = "Расписание создано. Новые слоты доступны для записи."
EMPTY_DAY = "На эту дату нет расписания"


def day_after(days: int) -> str:
    """Дата вне демонстрационного расписания в формате поля `date`."""
    return (datetime.now(UTC) + timedelta(days=days)).date().isoformat()


def fill_schedule(
    page: Page,
    day: str,
    *,
    work_start: str,
    work_end: str,
    break_start: str = "",
    break_end: str = "",
) -> None:
    """Открывает форму управления и заполняет поля врача, даты и интервалов."""
    page.goto("/schedule/manage")
    page.get_by_label("Поликлиника", exact=True).select_option("1")
    page.get_by_role("button", name="Показать врачей").click()
    page.get_by_label("Врач").select_option(index=1)
    page.get_by_label("Дата").fill(day)
    page.get_by_label("Начало работы").fill(work_start)
    page.get_by_label("Окончание работы").fill(work_end)
    if break_start:
        page.get_by_label("Начало перерыва").fill(break_start)
        page.get_by_label("Окончание перерыва").fill(break_end)


def open_schedule(page: Page, day: str) -> None:
    """Открывает расписание первой поликлиники на выбранную дату."""
    page.goto(f"/?clinic_id=1&date={day}")


def expect_slot(page: Page, index: int, starts: str, ends: str) -> None:
    """Проверяет время слота в строке таблицы: например «09:00 — 09:30»."""
    cell = page.locator("td.time-cell").nth(index)
    expect(cell).to_have_text(re.compile(rf"{starts}\s*—\s*{ends}"))


def test_tc1_work_interval_creates_four_slots(server: str, page: Page) -> None:
    """TC-1. Позитивный: интервал 09:00–11:00 без перерыва создаёт четыре слота.

    Предусловие: приложение запущено с демо-данными; открыта форма управления.
    Данные: первая поликлиника, первый врач, дата на 20 дней вперёд, 09:00–11:00.
    Шаги: выбрать врача и дату, заполнить интервал, нажать «Создать слоты».
    Ожидаемый результат: сообщение об успехе; в расписании ровно четыре слота
    09:00–09:30, 09:30–10:00, 10:00–10:30, 10:30–11:00, все «Свободно».
    """
    day = day_after(20)
    fill_schedule(page, day, work_start="09:00", work_end="11:00")
    page.get_by_role("button", name="Создать слоты").click()

    expect(page.get_by_text(SCHEDULE_CREATED)).to_be_visible()
    rows = page.locator("tbody tr")
    expect(rows).to_have_count(4)
    for index, (starts, ends) in enumerate(
        [("09:00", "09:30"), ("09:30", "10:00"), ("10:00", "10:30"), ("10:30", "11:00")]
    ):
        expect_slot(page, index, starts, ends)
        expect(rows.nth(index).get_by_role("link", name="Записать")).to_be_visible()


def test_tc2_break_outside_work_interval_rejected(server: str, page: Page) -> None:
    """TC-2. Негативный: перерыв за пределами рабочего интервала отклоняется.

    Предусловие: приложение запущено с демо-данными; открыта форма управления.
    Данные: первый врач, дата на 21 день вперёд, 09:00–11:00, перерыв 08:30–09:00.
    Шаги: заполнить поля и отправить форму.
    Ожидаемый результат: ошибка «Перерыв должен находиться внутри рабочего
    интервала.», введённые значения сохранены, новых слотов на дату нет.
    """
    day = day_after(21)
    fill_schedule(
        page,
        day,
        work_start="09:00",
        work_end="11:00",
        break_start="08:30",
        break_end="09:00",
    )
    page.get_by_role("button", name="Создать слоты").click()

    expect(page.get_by_text("Перерыв должен находиться внутри рабочего интервала.")).to_be_visible()
    expect(page.get_by_label("Начало работы")).to_have_value("09:00")
    expect(page.get_by_label("Окончание работы")).to_have_value("11:00")
    expect(page.get_by_label("Начало перерыва")).to_have_value("08:30")
    expect(page.get_by_label("Окончание перерыва")).to_have_value("09:00")

    open_schedule(page, day)
    expect(page.get_by_text(EMPTY_DAY)).to_be_visible()


def test_tc3_break_at_work_end_leaves_one_slot(server: str, page: Page) -> None:
    """TC-3. Граничный: перерыв встык с окончанием работы оставляет один слот.

    Предусловие: приложение запущено с демо-данными; открыта форма управления.
    Данные: первый врач, дата на 22 дня вперёд, 09:00–10:00, перерыв 09:30–10:00.
    Шаги: заполнить поля и отправить форму.
    Ожидаемый результат: сообщение об успехе; ровно один слот 09:00–09:30,
    время перерыва 09:30–10:00 слотом не стало.
    """
    day = day_after(22)
    fill_schedule(
        page,
        day,
        work_start="09:00",
        work_end="10:00",
        break_start="09:30",
        break_end="10:00",
    )
    page.get_by_role("button", name="Создать слоты").click()

    expect(page.get_by_text(SCHEDULE_CREATED)).to_be_visible()
    rows = page.locator("tbody tr")
    expect(rows).to_have_count(1)
    expect_slot(page, 0, "09:00", "09:30")


def test_tc4_overlapping_interval_rejected(server: str, page: Page) -> None:
    """TC-4. Негативный: пересекающийся интервал врача отклоняется.

    Предусловие: приложение запущено с демо-данными; открыта форма управления.
    Данные: первый врач, дата на 23 дня вперёд; сначала 09:00–11:00, затем 10:00–12:00.
    Шаги: создать первый интервал, вернуться в форму и отправить второй.
    Ожидаемый результат: первый интервал создаёт четыре слота; второй отклонён
    с ошибкой про пересечение 10:00–10:30; слотов по-прежнему четыре.
    """
    day = day_after(23)
    fill_schedule(page, day, work_start="09:00", work_end="11:00")
    page.get_by_role("button", name="Создать слоты").click()
    expect(page.get_by_text(SCHEDULE_CREATED)).to_be_visible()
    expect(page.locator("tbody tr")).to_have_count(4)

    fill_schedule(page, day, work_start="10:00", work_end="12:00")
    page.get_by_role("button", name="Создать слоты").click()
    conflict = "У врача уже есть расписание на пересекающееся время: 10:00–10:30."
    expect(page.get_by_text(conflict)).to_be_visible()

    open_schedule(page, day)
    expect(page.locator("tbody tr")).to_have_count(4)
