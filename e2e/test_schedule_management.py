"""Системные тесты доработки «Управление расписанием».

Кейсы TC-1–TC-4 из issue. Каждый тест получает своё приложение на чистой
демо-базе через фикстуру `server`, поэтому тесты независимы. Дата берётся из
значения по умолчанию поля «Дата приёма»: приложение подставляет завтрашнюю
дату по МСК, и тест не зависит от часового пояса машины.
"""

import re
from re import Pattern

from playwright.sync_api import Locator, Page, expect

CLINIC_ID = "1"
DOCTOR_ID = "1"  # Соколова Анна Сергеевна, поликлиника №01
DOCTOR_NAME = "Соколова Анна Сергеевна"

TIME_RANGES = (
    ("15:00", "15:30"),
    ("15:30", "16:00"),
    ("16:30", "17:00"),
)


def time_range(start: str, end: str) -> Pattern[str]:
    """Регулярное выражение для пары времени в ячейке таблицы."""
    return re.compile(rf"{re.escape(start)}\s*[—–-]\s*{re.escape(end)}")


def doctor_rows(page: Page) -> Locator:
    """Строки расписания выбранного врача."""
    return page.get_by_role("row").filter(has_text=DOCTOR_NAME)


def doctor_row(page: Page, start: str, end: str) -> Locator:
    """Строка врача с указанным интервалом времени."""
    return doctor_rows(page).filter(has_text=time_range(start, end))


def open_manage(page: Page) -> str:
    """Открывает форму для поликлиники №01 и врача Соколовой.

    Возвращает завтрашнюю дату по МСК, которую приложение подставляет
    в поле «Дата приёма» по умолчанию.
    """
    page.goto(f"/schedule/manage?clinic_id={CLINIC_ID}")
    page.get_by_role("combobox", name=re.compile(r"^Поликлиника")).select_option(CLINIC_ID)
    page.get_by_role("combobox", name=re.compile(r"^Врач")).select_option(DOCTOR_ID)
    date_value = page.get_by_label("Дата приёма").input_value()
    assert date_value, "Форма должна быть заполнена завтрашней датой по умолчанию"
    return date_value


def fill_interval(
    page: Page,
    *,
    start: str,
    end: str,
    break_start: str = "",
    break_end: str = "",
) -> None:
    """Заполняет рабочий интервал и, если нужно, перерыв."""
    page.get_by_label("Начало интервала").fill(start)
    page.get_by_label("Окончание интервала").fill(end)
    page.get_by_label("Начало перерыва").fill(break_start)
    page.get_by_label("Окончание перерыва").fill(break_end)


def submit(page: Page) -> None:
    """Отправляет форму создания расписания."""
    page.get_by_role("button", name="Создать слоты").click()


def test_tc1_interval_with_break_creates_three_slots(server: str, page: Page) -> None:
    """TC-1. Позитивный: интервал с перерывом создаёт три слота.

    Предусловие и данные: приложение на чистой демо-базе; страница
    «Управление расписанием»; поликлиника №01, врач Соколова Анна Сергеевна,
    завтрашняя дата; интервал 15:00–17:00, перерыв 16:00–16:30.
    Шаги: заполнить форму и нажать «Создать слоты».
    Ожидаемый результат: сообщение «Создано слотов: 3.»; в расписании появились
    слоты 15:00–15:30, 15:30–16:00 и 16:30–17:00, все отмечены как «Свободно»;
    слота 16:00–16:30 нет; существующие слоты 10:30–11:00 и 14:00–14:30
    остались без изменений.
    """
    open_manage(page)
    fill_interval(page, start="15:00", end="17:00", break_start="16:00", break_end="16:30")
    submit(page)

    expect(page.get_by_role("status")).to_have_text("Создано слотов: 3.")
    for start, end in TIME_RANGES:
        expect(doctor_row(page, start, end)).to_contain_text("Свободно")
    expect(doctor_row(page, "16:00", "16:30")).to_have_count(0)

    expect(doctor_row(page, "10:30", "11:00")).to_contain_text("Свободно")
    expect(doctor_row(page, "14:00", "14:30")).to_contain_text("Свободно")
    expect(doctor_rows(page)).to_have_count(9)


def test_tc2_break_outside_interval_shows_error_and_keeps_input(server: str, page: Page) -> None:
    """TC-2. Негативный: перерыв вне интервала отклоняется с понятной ошибкой.

    Предусловие и данные: приложение на чистой демо-базе; страница
    «Управление расписанием»; поликлиника №01, врач Соколова Анна Сергеевна,
    завтрашняя дата; интервал 11:00–13:00, перерыв 10:00–10:30.
    Шаги: заполнить форму, нажать «Создать слоты», открыть расписание на ту же дату.
    Ожидаемый результат: форма остаётся открытой; показаны сообщения
    «Проверьте данные формы. Поля с ошибками отмечены ниже.» и «Перерыв должен
    находиться внутри рабочего интервала и оставлять слоты до и после него.»;
    поля сохранили дату и время; новые слоты не созданы.
    """
    date_value = open_manage(page)
    fill_interval(page, start="11:00", end="13:00", break_start="10:00", break_end="10:30")
    submit(page)

    expect(page.get_by_role("heading", name="Управление расписанием")).to_be_visible()
    expect(page.get_by_role("alert")).to_have_text(
        "Проверьте данные формы. Поля с ошибками отмечены ниже."
    )
    expect(
        page.get_by_text(
            "Перерыв должен находиться внутри рабочего интервала "
            "и оставлять слоты до и после него.",
            exact=True,
        )
    ).to_be_visible()
    expect(page.get_by_label("Дата приёма")).to_have_value(date_value)
    expect(page.get_by_label("Начало интервала")).to_have_value("11:00")
    expect(page.get_by_label("Окончание интервала")).to_have_value("13:00")
    expect(page.get_by_label("Начало перерыва")).to_have_value("10:00")
    expect(page.get_by_label("Окончание перерыва")).to_have_value("10:30")

    page.goto(f"/?clinic_id={CLINIC_ID}&date={date_value}")
    expect(doctor_rows(page)).to_have_count(6)
    for start, end in (
        ("11:00", "11:30"),
        ("11:30", "12:00"),
        ("12:00", "12:30"),
        ("12:30", "13:00"),
    ):
        expect(doctor_row(page, start, end)).to_have_count(0)


def test_tc3_interval_between_existing_slots_creates_six(server: str, page: Page) -> None:
    """TC-3. Граничный: интервал встык к существующим слотам создаётся.

    Предусловие и данные: приложение на чистой демо-базе; страница
    «Управление расписанием»; поликлиника №01, врач Соколова Анна Сергеевна,
    завтрашняя дата; интервал 11:00–14:00. Он начинается ровно в момент
    окончания слота 10:30–11:00 и заканчивается ровно в момент начала слота
    14:00–14:30.
    Шаги: заполнить форму и нажать «Создать слоты».
    Ожидаемый результат: сообщение «Создано слотов: 6.»; появились слоты
    11:00–11:30, 11:30–12:00, 12:00–12:30, 12:30–13:00, 13:00–13:30 и
    13:30–14:00; существующие слоты 10:30–11:00 и 14:00–14:30 не изменились.
    """
    open_manage(page)
    fill_interval(page, start="11:00", end="14:00")
    submit(page)

    expect(page.get_by_role("status")).to_have_text("Создано слотов: 6.")
    for start, end in (
        ("11:00", "11:30"),
        ("11:30", "12:00"),
        ("12:00", "12:30"),
        ("12:30", "13:00"),
        ("13:00", "13:30"),
        ("13:30", "14:00"),
    ):
        expect(doctor_row(page, start, end)).to_contain_text("Свободно")

    expect(doctor_row(page, "10:30", "11:00")).to_contain_text("Свободно")
    expect(doctor_row(page, "14:00", "14:30")).to_contain_text("Свободно")
    expect(doctor_rows(page)).to_have_count(12)


def test_tc4_interval_with_existing_slots_is_rejected(server: str, page: Page) -> None:
    """TC-4. Негативный: интервал с существующими слотами отклоняется целиком.

    Предусловие и данные: приложение на чистой демо-базе; страница
    «Управление расписанием»; поликлиника №01, врач Соколова Анна Сергеевна,
    завтрашняя дата; интервал 09:00–11:30 без перерыва. У врача уже есть слоты
    09:00–09:30, 09:30–10:00, 10:00–10:30 и 10:30–11:00, а 11:00–11:30 свободен.
    Шаги: заполнить форму, нажать «Создать слоты», открыть расписание на ту же дату.
    Ожидаемый результат: форма остаётся открытой; показано сообщение
    «В выбранном интервале уже есть слоты врача.» и блок «Конфликтующие слоты»
    с четырьмя строками: 09:00–09:30, 09:30–10:00, 10:00–10:30 и 10:30–11:00;
    поля сохранили дату и время; новые слоты не созданы; существующая запись
    пациента на 09:00 остаётся занятой.
    """
    date_value = open_manage(page)
    fill_interval(page, start="09:00", end="11:30")
    submit(page)

    expect(page.get_by_role("heading", name="Управление расписанием")).to_be_visible()
    expect(page.get_by_role("alert")).to_have_text("В выбранном интервале уже есть слоты врача.")
    conflicts = page.get_by_role("region", name="Конфликтующие слоты")
    expect(conflicts.get_by_role("row")).to_have_count(5)  # строка заголовка и четыре слота
    for start, end in (
        ("09:00", "09:30"),
        ("09:30", "10:00"),
        ("10:00", "10:30"),
        ("10:30", "11:00"),
    ):
        expect(conflicts.get_by_role("row").filter(has_text=time_range(start, end))).to_be_visible()
    expect(
        conflicts.get_by_role("row").filter(has_text=time_range("11:00", "11:30"))
    ).to_have_count(0)

    expect(page.get_by_label("Дата приёма")).to_have_value(date_value)
    expect(page.get_by_label("Начало интервала")).to_have_value("09:00")
    expect(page.get_by_label("Окончание интервала")).to_have_value("11:30")

    page.goto(f"/?clinic_id={CLINIC_ID}&date={date_value}")
    expect(doctor_rows(page)).to_have_count(6)
    expect(doctor_row(page, "09:00", "09:30")).to_contain_text("Занято")
    expect(doctor_row(page, "11:00", "11:30")).to_have_count(0)
