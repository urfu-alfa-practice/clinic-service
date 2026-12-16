"""Системные тесты управления расписанием: кейсы TC-1 — TC-4 из issue.

Каждый тест автоматизирует один тест-кейс: создаёт расписание через форму, проверяет
результат в расписании и доступность новых слотов для записи. Проверки выполняются
через `expect(...)`, без `time.sleep`; каждый тест получает своё приложение и чистую
демо-базу от фикстуры `server`.
"""

import re
from datetime import date, timedelta

from playwright.sync_api import Page, expect


def future_day(days: int) -> str:
    """Будущая дата вне демонстрационного расписания (оно занимает 14 дней вперёд)."""
    return (date.today() + timedelta(days=days)).isoformat()


def fill_schedule_form(
    page: Page,
    *,
    day: str,
    starts_at: str,
    ends_at: str,
    break_starts_at: str = "",
    break_ends_at: str = "",
) -> None:
    """Открывает форму управления и заполняет интервал врача Соколовой (id 1)."""
    page.goto("/schedule/manage?clinic_id=1")
    page.get_by_label("Врач поликлиники").select_option("1")
    page.get_by_label("Дата").fill(day)
    page.get_by_label("Начало интервала").fill(starts_at)
    page.get_by_label("Окончание интервала").fill(ends_at)
    page.get_by_label("Перерыв — начало").fill(break_starts_at)
    page.get_by_label("Перерыв — окончание").fill(break_ends_at)


def test_tc1_interval_with_break_creates_three_slots(server: str, page: Page) -> None:
    """TC-1: позитивный — интервал с перерывом создаёт три доступных слота.

    Предусловие и данные: приложение запущено с демо-данными; открыта страница
    «Управление расписанием» для поликлиники №01; выбран врач Соколова Анна Сергеевна;
    дата — сегодня + 30 дней; интервал 09:00–11:00; перерыв 10:00–10:30.
    Шаги: заполнить форму и нажать «Создать расписание»; затем нажать «Записать»
    у слота 09:00.
    Ожидаемый результат: показано «Создано слотов: 3. Расписание обновлено.»;
    в расписании ровно три свободных слота 09:00–09:30, 09:30–10:00 и 10:30–11:00,
    слота 10:00 нет; слот 09:00 открывает страницу «Запись на приём» с временем 09:00.
    """
    day = future_day(30)
    fill_schedule_form(
        page,
        day=day,
        starts_at="09:00",
        ends_at="11:00",
        break_starts_at="10:00",
        break_ends_at="10:30",
    )
    page.get_by_role("button", name="Создать расписание").click()
    expect(page.get_by_text("Создано слотов: 3. Расписание обновлено.")).to_be_visible()
    expect(page.get_by_text("Свободно: 3 из 3")).to_be_visible()
    rows = page.locator("tbody tr")
    expect(rows).to_have_count(3)
    expect(rows.nth(0)).to_contain_text("09:00")
    expect(rows.nth(0)).to_contain_text("Соколова Анна Сергеевна")
    expect(rows.nth(1)).to_contain_text("09:30")
    expect(rows.nth(2)).to_contain_text("10:30")
    expect(page.locator("tbody tr", has_text=re.compile(r"10:00\s*—\s*10:30"))).to_have_count(0)
    rows.nth(0).get_by_role("link", name="Записать").click()
    expect(page.get_by_role("heading", name="Запись на приём")).to_be_visible()
    expect(page.locator(".appointment-time")).to_contain_text("09:00")


def test_tc2_break_outside_interval_rejected_without_slots(server: str, page: Page) -> None:
    """TC-2: негативный — перерыв вне интервала отклоняется, данные сохранены.

    Предусловие и данные: приложение с демо-данными; страница «Управление расписанием»,
    поликлиника №01, врач Соколова Анна Сергеевна; дата — сегодня + 31 день;
    интервал 09:00–11:00; перерыв 08:00–09:30 начинается раньше интервала.
    Шаги: заполнить форму и нажать «Создать расписание»; открыть расписание на дату.
    Ожидаемый результат: форма возвращается с текстом «Перерыв должен находиться внутри
    рабочего интервала, например 10:00–10:30 при интервале 09:00–11:00.»; введённые
    значения сохранены в полях; на выбранную дату не создано ни одного слота —
    показано «На эту дату нет расписания».
    """
    day = future_day(31)
    fill_schedule_form(
        page,
        day=day,
        starts_at="09:00",
        ends_at="11:00",
        break_starts_at="08:00",
        break_ends_at="09:30",
    )
    page.get_by_role("button", name="Создать расписание").click()
    message = (
        "Перерыв должен находиться внутри рабочего интервала, "
        "например 10:00–10:30 при интервале 09:00–11:00."
    )
    expect(page.get_by_text(message)).to_be_visible()
    expect(page.get_by_label("Дата")).to_have_value(day)
    expect(page.get_by_label("Начало интервала")).to_have_value("09:00")
    expect(page.get_by_label("Окончание интервала")).to_have_value("11:00")
    expect(page.get_by_label("Перерыв — начало")).to_have_value("08:00")
    expect(page.get_by_label("Перерыв — окончание")).to_have_value("09:30")
    page.goto(f"/?clinic_id=1&date={day}")
    expect(page.get_by_text("На эту дату нет расписания")).to_be_visible()


def test_tc3_adjacent_intervals_are_not_overlap(server: str, page: Page) -> None:
    """TC-3: граничный — соседние интервалы встык разрешены и дают четыре слота.

    Предусловие и данные: приложение с демо-данными; поликлиника №01, врач Соколова
    Анна Сергеевна, дата — сегодня + 32 дня; интервалы 09:00–10:00 и 10:00–11:00,
    их граница совпадает.
    Шаги: создать интервал 09:00–10:00; затем на ту же дату и к тому же врачу создать
    интервал 10:00–11:00; открыть расписание на эту дату.
    Ожидаемый результат: оба сохранения успешны, после второго показано «Создано
    слотов: 2. Расписание обновлено.»; в расписании ровно четыре свободных слота
    09:00, 09:30, 10:00 и 10:30.
    """
    day = future_day(32)
    fill_schedule_form(page, day=day, starts_at="09:00", ends_at="10:00")
    page.get_by_role("button", name="Создать расписание").click()
    expect(page.get_by_text("Создано слотов: 2. Расписание обновлено.")).to_be_visible()
    fill_schedule_form(page, day=day, starts_at="10:00", ends_at="11:00")
    page.get_by_role("button", name="Создать расписание").click()
    expect(page.get_by_text("Создано слотов: 2. Расписание обновлено.")).to_be_visible()
    expect(page.get_by_text("Свободно: 4 из 4")).to_be_visible()
    rows = page.locator("tbody tr")
    expect(rows).to_have_count(4)
    for index, start in enumerate(("09:00", "09:30", "10:00", "10:30")):
        expect(rows.nth(index)).to_contain_text(start)


def test_tc4_repeated_schedule_submit_rejected_without_duplicates(server: str, page: Page) -> None:
    """TC-4: негативный — повторное сохранение того же интервала отклоняется.

    Предусловие и данные: приложение с демо-данными; на дату сегодня + 33 дня для врача
    Соколовой Анны Сергеевны уже создано расписание 09:00–11:00 с перерывом 10:00–10:30.
    Шаги: открыть «Управление расписанием»; повторно заполнить те же данные и нажать
    «Создать расписание»; открыть расписание на эту дату.
    Ожидаемый результат: показано «На это время у врача уже создано расписание.
    Повторно слоты не добавляются, существующие данные не изменены.»; в расписании
    по-прежнему ровно три слота и «Свободно: 3 из 3».
    """
    day = future_day(33)
    form = {
        "day": day,
        "starts_at": "09:00",
        "ends_at": "11:00",
        "break_starts_at": "10:00",
        "break_ends_at": "10:30",
    }
    fill_schedule_form(page, **form)
    page.get_by_role("button", name="Создать расписание").click()
    expect(page.get_by_text("Создано слотов: 3. Расписание обновлено.")).to_be_visible()
    fill_schedule_form(page, **form)
    page.get_by_role("button", name="Создать расписание").click()
    message = (
        "На это время у врача уже создано расписание. "
        "Повторно слоты не добавляются, существующие данные не изменены."
    )
    expect(page.get_by_text(message)).to_be_visible()
    expect(page.get_by_label("Дата")).to_have_value(day)
    page.goto(f"/?clinic_id=1&date={day}")
    expect(page.get_by_text("Свободно: 3 из 3")).to_be_visible()
    expect(page.locator("tbody tr")).to_have_count(3)
