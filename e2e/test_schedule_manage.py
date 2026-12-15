"""Системные тесты доработки «Управление расписанием».

Каждый тест соответствует тест-кейсу TC-1…TC-4 из issue: предусловие и данные,
шаги и ожидаемый результат повторены в докстринге.
"""

from datetime import datetime, timedelta, timezone

from playwright.sync_api import Page, expect

MSK = timezone(timedelta(hours=3))
MANAGE_URL = "/schedule/manage"


def date_after(days: int) -> str:
    """Дата через N дней по московскому времени в формате поля date."""
    return (datetime.now(MSK) + timedelta(days=days)).date().isoformat()


def open_manage(page: Page) -> None:
    """Открывает форму и выбирает первую поликлинику и её первого врача."""
    page.goto(MANAGE_URL)
    page.get_by_role("combobox", name="Поликлиника").select_option("1")
    page.get_by_role("combobox", name="Врач").select_option("1")


def fill_interval(
    page: Page,
    day: str,
    start: str,
    end: str,
    break_start: str = "",
    break_end: str = "",
) -> None:
    """Заполняет дату, рабочий интервал, при необходимости перерыв, и отправляет форму."""
    page.get_by_label("Дата").fill(day)
    page.get_by_label("Начало рабочего интервала").fill(start)
    page.get_by_label("Окончание рабочего интервала").fill(end)
    if break_start:
        page.get_by_label("Начало перерыва").fill(break_start)
    if break_end:
        page.get_by_label("Окончание перерыва").fill(break_end)
    page.get_by_role("button", name="Создать расписание").click()


def test_tc1_interval_creates_four_bookable_slots(server: str, page: Page) -> None:
    """ID: TC-1. Позитивный: интервал 12:00–14:00 создаёт четыре доступных слота.

    Предусловие: приложение запущено с демо-данными; открыта страница
    «Управление расписанием».
    Данные: поликлиника №01, врач Соколова Анна Сергеевна, дата через 20 дней
    по МСК, интервал 12:00–14:00 без перерыва.
    Шаги: заполнить форму, нажать «Создать расписание», затем «Записать» у слота
    12:00–12:30.
    Ожидаемый результат: сообщение «Создано слотов: 4…», четыре слота, счётчик
    «Свободно: 4 из 4», открывается форма записи с временем 12:00–12:30.
    """
    day = date_after(20)
    open_manage(page)
    fill_interval(page, day, "12:00", "14:00")

    expect(page.get_by_text("Создано слотов: 4. Существующие слоты сохранены.")).to_be_visible()
    expect(page.get_by_text("Свободно: 4 из 4")).to_be_visible()
    expect(page.locator("tbody tr")).to_have_count(4)
    for time_range in ("12:00 — 12:30", "12:30 — 13:00", "13:00 — 13:30", "13:30 — 14:00"):
        expect(page.get_by_text(time_range)).to_be_visible()
    expect(page.get_by_role("cell", name="Соколова Анна Сергеевна")).to_have_count(4)

    page.get_by_role("link", name="Записать").first.click()
    expect(page.get_by_text("12:00 — 12:30")).to_be_visible()
    expect(page.get_by_role("heading", name="Соколова Анна Сергеевна", level=2)).to_be_visible()


def test_tc2_break_outside_interval_is_rejected(server: str, page: Page) -> None:
    """ID: TC-2. Негативный: перерыв за пределами рабочего интервала отклоняется.

    Предусловие: приложение запущено с демо-данными; открыта страница
    «Управление расписанием».
    Данные: поликлиника №01, врач Соколова Анна Сергеевна, дата через 21 день
    по МСК, интервал 09:00–11:00, перерыв 08:30–09:00.
    Шаги: заполнить форму, нажать «Создать расписание», открыть расписание на дату.
    Ожидаемый результат: форма объясняет проблему, сохраняет введённые значения,
    новых слотов нет.
    """
    day = date_after(21)
    open_manage(page)
    fill_interval(page, day, "09:00", "11:00", "08:30", "09:00")

    message = (
        "Перерыв должен целиком находиться внутри рабочего интервала, "
        "не совпадая с его границами. Выберите другое время."
    )
    expect(page.get_by_text(message)).to_be_visible()
    expect(page.get_by_label("Дата")).to_have_value(day)
    expect(page.get_by_label("Начало рабочего интервала")).to_have_value("09:00")
    expect(page.get_by_label("Окончание рабочего интервала")).to_have_value("11:00")
    expect(page.get_by_label("Начало перерыва")).to_have_value("08:30")
    expect(page.get_by_label("Окончание перерыва")).to_have_value("09:00")

    page.goto(f"/?clinic_id=1&doctor_id=1&date={day}")
    expect(page.get_by_text("На эту дату нет расписания")).to_be_visible()


def test_tc3_thirty_minute_boundary(server: str, page: Page) -> None:
    """ID: TC-3. Граничный: ровно 30 минут создаёт слот, 29 минут отклоняются.

    Предусловие: приложение запущено с демо-данными; открыта страница
    «Управление расписанием».
    Данные: поликлиника №01, врач Соколова Анна Сергеевна, дата через 22 дня
    по МСК; первый ввод 12:00–12:30, второй ввод 12:30–12:59.
    Шаги: создать интервал 12:00–12:30, открыть расписание; затем отправить
    12:30–12:59 и снова открыть расписание.
    Ожидаемый результат: после первого ввода один слот 12:00–12:30; после
    второго — сообщение об отсутствии полного слота и тот же один слот.
    """
    day = date_after(22)
    open_manage(page)
    fill_interval(page, day, "12:00", "12:30")

    expect(page.get_by_text("Создано слотов: 1. Существующие слоты сохранены.")).to_be_visible()
    expect(page.get_by_text("Свободно: 1 из 1")).to_be_visible()
    expect(page.locator("tbody tr")).to_have_count(1)
    expect(page.get_by_text("12:00 — 12:30")).to_be_visible()
    expect(page.get_by_text("12:30 — 13:00")).to_have_count(0)

    open_manage(page)
    fill_interval(page, day, "12:30", "12:59")

    message = (
        "В указанном интервале не остаётся ни одного полного 30-минутного слота. "
        "Увеличьте рабочий интервал или измените перерыв."
    )
    expect(page.get_by_text(message)).to_be_visible()

    page.goto(f"/?clinic_id=1&doctor_id=1&date={day}")
    expect(page.get_by_text("Свободно: 1 из 1")).to_be_visible()
    expect(page.locator("tbody tr")).to_have_count(1)
    expect(page.get_by_text("12:00 — 12:30")).to_be_visible()
    expect(page.get_by_text("12:30 — 13:00")).to_have_count(0)


def test_tc4_partial_edges_are_dropped(server: str, page: Page) -> None:
    """ID: TC-4. Граничный: слоты режутся строго по границам :00/:30.

    Предусловие: приложение запущено с демо-данными; открыта страница
    «Управление расписанием».
    Данные: поликлиника №01, врач Соколова Анна Сергеевна. Значение на границе:
    дата через 23 дня по МСК, интервал 12:00–13:00 без перерыва. Значение рядом
    с границей: дата через 24 дня по МСК, интервал 12:01–13:29 без перерыва.
    Шаги: 1) создать интервал 12:00–13:00 и открыть расписание на эту дату;
    2) вернуться в «Управление расписанием», отправить интервал 12:01–13:29 на
    вторую дату и открыть расписание на неё.
    Ожидаемый результат: после шага 1 два слота 12:00–12:30 и 12:30–13:00;
    после шага 2 — один слот 12:30–13:00, крайние слоты отброшены, потому что
    начало сдвинуто на минуту вперёд, а окончание — на минуту назад.
    """
    boundary_day = date_after(23)
    shifted_day = date_after(24)

    open_manage(page)
    fill_interval(page, boundary_day, "12:00", "13:00")

    expect(page.get_by_text("Создано слотов: 2. Существующие слоты сохранены.")).to_be_visible()
    expect(page.get_by_text("Свободно: 2 из 2")).to_be_visible()
    expect(page.locator("tbody tr")).to_have_count(2)
    expect(page.get_by_text("12:00 — 12:30")).to_be_visible()
    expect(page.get_by_text("12:30 — 13:00")).to_be_visible()

    open_manage(page)
    fill_interval(page, shifted_day, "12:01", "13:29")

    expect(page.get_by_text("Создано слотов: 1. Существующие слоты сохранены.")).to_be_visible()
    expect(page.get_by_text("Свободно: 1 из 1")).to_be_visible()
    expect(page.locator("tbody tr")).to_have_count(1)
    expect(page.get_by_text("12:30 — 13:00")).to_be_visible()
    expect(page.get_by_text("12:00 — 12:30")).to_have_count(0)
    expect(page.get_by_text("13:00 — 13:30")).to_have_count(0)
