"""Системные проверки управления расписанием врача."""

import re
from datetime import date, timedelta

from playwright.sync_api import Locator, Page, expect

CLINIC = "Поликлиника №01 · ул. Учебная, д. 1"
DOCTOR = "Соколова Анна Сергеевна"
SUBMIT = "Добавить слоты"


def open_schedule_form(page: Page, day: str, start: str, end: str) -> None:
    page.get_by_role("link", name="Управление расписанием").click()
    page.get_by_label("Поликлиника", exact=True).select_option(label=CLINIC)
    page.get_by_role("button", name="Показать врачей").click()
    page.get_by_label("Врач", exact=True).select_option(label=f"{DOCTOR} · Терапевт")
    page.get_by_label("Дата", exact=True).fill(day)
    page.get_by_label("Начало", exact=True).fill(start)
    page.get_by_label("Окончание", exact=True).fill(end)


def doctor_slots(page: Page) -> Locator:
    return page.get_by_role("row").filter(has=page.get_by_role("cell", name=DOCTOR, exact=True))


def expect_schedule_date(page: Page, day: str) -> None:
    expect(page.get_by_role("heading", name="Поликлиника №01")).to_be_visible()
    expect(page.get_by_label("Дата приёма")).to_have_value(day)


def expect_slot_times(rows: Locator, *periods: tuple[str, str]) -> None:
    expect(rows).to_have_count(len(periods))
    for index, (start, end) in enumerate(periods):
        expect(
            rows.nth(index).get_by_role("cell", name=re.compile(rf"^{start}\s+\S\s*{end}$"))
        ).to_be_visible()


def test_tc1_break_excludes_slots_and_allows_booking(server: str, page: Page) -> None:
    """ID: TC-1
    Название: Рабочий интервал с перерывом создаёт четыре доступных слота
    Тип: позитивный
    Предусловие и данные: демо-база; поликлиника №01, Соколова Анна Сергеевна;
        дата через 21 день по МСК; рабочее время 09:00-12:00, перерыв 10:00-11:00.
    Шаги: заполнить форму, добавить слоты, открыть запись на 11:00.
    Ожидаемый результат: расписание выбранной поликлиники и даты содержит ровно
        четыре свободных слота врача: 09:00-09:30, 09:30-10:00, 11:00-11:30,
        11:30-12:00. На 11:00 открывается форма записи к указанному врачу.
    Источник правила: задание 1, «Требования»; README, «Добавление расписания».
    """
    page.goto("/")
    tomorrow = date.fromisoformat(page.get_by_label("Дата приёма").input_value())
    day = (tomorrow + timedelta(days=20)).isoformat()
    open_schedule_form(page, day, "09:00", "12:00")
    page.get_by_label("Начало перерыва").fill("10:00")
    page.get_by_label("Окончание перерыва").fill("11:00")
    page.get_by_role("button", name=SUBMIT).click()

    expect_schedule_date(page, day)
    rows = doctor_slots(page)
    expect_slot_times(
        rows, ("09:00", "09:30"), ("09:30", "10:00"), ("11:00", "11:30"), ("11:30", "12:00")
    )
    expect(rows.get_by_role("cell", name="Свободно", exact=True)).to_have_count(4)
    rows.filter(has_text="11:00").get_by_role("link", name="Записать").click()
    expect(page.get_by_role("heading", name=DOCTOR)).to_be_visible()
    expect(page.get_by_text(re.compile(r"^11:00\s+\S\s*11:30$"))).to_be_visible()
    expect(page.get_by_role("combobox", name="Медицинская карта")).to_be_enabled()


def test_tc2_overlap_retains_input_without_creating_slots(server: str, page: Page) -> None:
    """ID: TC-2
    Название: Пересечение отклоняется целиком и сохраняет введённые поля
    Тип: негативный
    Предусловие и данные: демо-база; поликлиника №01, Соколова Анна Сергеевна;
        завтра по МСК у врача есть слоты с 09:00. Вводим 08:30-10:30,
        перерыв 09:00-09:30.
    Шаги: запомнить слоты врача, отправить форму и вернуться к расписанию.
    Ожидаемый результат: ошибка «Интервал пересекается с расписанием врача.
        Выберите другое время.». Сохранены поликлиника, врач, дата и четыре значения
        времени. Список слотов врача совпадает с исходным, слот на 08:30 не появился.
    Источник правила: задание 1, «Требования»; README, «Добавление расписания».
    """
    page.goto("/")
    day = page.get_by_label("Дата приёма").input_value()
    baseline = doctor_slots(page).all_text_contents()
    assert len(baseline) == 6

    open_schedule_form(page, day, "08:30", "10:30")
    page.get_by_label("Начало перерыва").fill("09:00")
    page.get_by_label("Окончание перерыва").fill("09:30")
    page.get_by_role("button", name=SUBMIT).click()

    expect(page.get_by_role("alert")).to_have_text(
        "Интервал пересекается с расписанием врача. Выберите другое время."
    )
    expect(page.get_by_label("Поликлиника", exact=True).locator("option:checked")).to_have_text(
        CLINIC
    )
    expect(page.get_by_label("Врач", exact=True).locator("option:checked")).to_have_text(
        f"{DOCTOR} · Терапевт"
    )
    expect(page.get_by_label("Дата", exact=True)).to_have_value(day)
    expect(page.get_by_label("Начало", exact=True)).to_have_value("08:30")
    expect(page.get_by_label("Окончание", exact=True)).to_have_value("10:30")
    expect(page.get_by_label("Начало перерыва")).to_have_value("09:00")
    expect(page.get_by_label("Окончание перерыва")).to_have_value("09:30")

    page.get_by_role("link", name="К расписанию", exact=True).click()
    expect_schedule_date(page, day)
    expect(doctor_slots(page)).to_have_text(baseline)


def test_tc3_break_must_start_strictly_inside_interval(server: str, page: Page) -> None:
    """ID: TC-3
    Название: Перерыв на границе рабочего времени отклоняется
    Тип: граничный
    Предусловие и данные: демо-база; поликлиника №01, Соколова Анна Сергеевна;
        дата через 21 день по МСК; рабочее время 09:00-11:00.
    Шаги: отправить перерыв 09:00-10:00; после ошибки сдвинуть начало перерыва
        на ближайшую допустимую границу 09:30 и снова отправить форму.
    Ожидаемый результат: первый ввод отклонён с сообщением «Перерыв должен начинаться
        и заканчиваться внутри рабочего интервала.». После исправления в расписании
        ровно три слота врача: 09:00-09:30, 10:00-10:30 и 10:30-11:00.
    Источник правила: README, «Добавление расписания», шаг 3 и правило о получасовом шаге.
    """
    page.goto("/")
    tomorrow = date.fromisoformat(page.get_by_label("Дата приёма").input_value())
    day = (tomorrow + timedelta(days=20)).isoformat()
    open_schedule_form(page, day, "09:00", "11:00")
    break_start = page.get_by_label("Начало перерыва")
    break_start.fill("09:00")
    page.get_by_label("Окончание перерыва").fill("10:00")
    page.get_by_role("button", name=SUBMIT).click()

    expect(page.get_by_role("alert")).to_have_text(
        "Перерыв должен начинаться и заканчиваться внутри рабочего интервала."
    )
    break_start.fill("09:30")
    page.get_by_role("button", name=SUBMIT).click()

    expect_schedule_date(page, day)
    rows = doctor_slots(page)
    expect_slot_times(rows, ("09:00", "09:30"), ("10:00", "10:30"), ("10:30", "11:00"))


def test_tc4_adding_adjacent_interval_preserves_existing_appointment(
    server: str, page: Page
) -> None:
    """ID: TC-4
    Название: Добавление соседнего интервала сохраняет запись пациента
    Тип: позитивный
    Предусловие и данные: демо-база; поликлиника №01, Соколова Анна Сергеевна;
        завтра по МСК слот 09:00-09:30 занят Васильевой Ириной Павловной.
    Шаги: открыть существующую запись и запомнить её адрес; добавить интервал
        11:00-11:30 без перерыва; открыть ту же запись из расписания.
    Ожидаемый результат: у врача семь слотов, новый слот 11:00-11:30 свободен;
        09:00-09:30 по-прежнему занят. Ссылка ведёт в ту же карточку приёма
        с прежними пациентом, врачом, временем и статусом «Запланирован».
    Источник правила: задание 1, «Требования» о сохранении слотов и записей;
        README, «Добавление расписания», правило о соседних интервалах.
    """
    page.goto("/")
    day = page.get_by_label("Дата приёма").input_value()
    rows = doctor_slots(page)
    booked = rows.filter(has_text="09:00")
    booked.get_by_role("link", name="Открыть приём").click()
    appointment_url = page.url

    open_schedule_form(page, day, "11:00", "11:30")
    page.get_by_role("button", name=SUBMIT).click()

    expect_schedule_date(page, day)
    expect(rows).to_have_count(7)
    new_slot = rows.filter(has_text="11:30")
    expect_slot_times(new_slot, ("11:00", "11:30"))
    expect(new_slot.get_by_role("cell", name="Свободно", exact=True)).to_be_visible()
    expect(booked.get_by_role("cell", name="Занято", exact=True)).to_be_visible()
    booked.get_by_role("link", name="Открыть приём").click()
    expect(page).to_have_url(appointment_url)
    expect(page.get_by_role("link", name="Васильева Ирина Павловна")).to_be_visible()
    expect(page.get_by_text(DOCTOR, exact=False)).to_be_visible()
    expect(page.get_by_text(re.compile(r"^09:00\s+\S\s*09:30 \(МСК\)$"))).to_be_visible()
    expect(page.get_by_text("Запланирован", exact=True)).to_be_visible()
