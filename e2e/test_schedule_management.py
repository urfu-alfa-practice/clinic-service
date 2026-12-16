"""Системные тесты управления расписанием врача."""

import re
from datetime import date, datetime, timedelta, timezone

from playwright.sync_api import Locator, Page, expect

CLINIC = "Поликлиника №02"
CLINIC_OPTION = f"{CLINIC} · ул. Солнечная, д. 2"
DOCTOR = "Волкова Мария Андреевна"
DOCTOR_OPTION = f"{DOCTOR} · Терапевт"
PATIENT = "Александрова Ольга Игоревна"
TIME_RANGE = re.compile(r"^\d{2}:\d{2} — \d{2}:\d{2}$")


def open_empty_schedule(page: Page) -> date:
    # Демо-слоты заканчиваются через 14 дней по московскому времени.
    moscow_time = timezone(timedelta(hours=3))
    day = datetime.now(moscow_time).date() + timedelta(days=21)
    page.goto("/")
    page.get_by_label("Поликлиника", exact=True).select_option(label=CLINIC_OPTION)
    page.get_by_label("Дата приёма", exact=True).fill(day.isoformat())
    page.get_by_role("button", name="Показать расписание", exact=True).click()
    expect(page.get_by_role("heading", name="На эту дату нет расписания")).to_be_visible()
    return day


def fill_work_interval(page: Page, starts_at: str, ends_at: str) -> None:
    page.get_by_role("link", name="Управление расписанием", exact=True).click()
    page.get_by_label("Врач").select_option(label=DOCTOR_OPTION)
    page.get_by_label("Начало рабочего интервала").fill(starts_at)
    page.get_by_label("Окончание рабочего интервала").fill(ends_at)


def expect_slots(page: Page, day: date, *times: str) -> Locator:
    table = page.get_by_role("table", name=f"Расписание {CLINIC} на {day:%d.%m.%Y}", exact=True)
    expect(table.get_by_role("cell", name=TIME_RANGE)).to_have_text(list(times))
    expect(table.get_by_role("cell", name=DOCTOR, exact=True)).to_have_count(len(times))
    return table


def test_tc1_create_slots_and_book_a_patient(server: str, page: Page) -> None:
    """ID: TC-1
    Название: Четыре получасовых слота доступны для записи
    Тип: позитивный
    Предусловие и данные: чистая демо-база, поликлиника №02, врач Волкова Мария Андреевна,
    дата через 21 день по МСК, интервал 09:00–11:00 без перерыва, пациент Александрова Ольга Игоревна.
    Шаги: открыть расписание поликлиники на эту дату, создать рабочий интервал через «Управление
    расписанием», записать пациента на 09:30–10:00.
    Ожидаемый результат: сообщение «Добавлено слотов: 4.», у врача четыре свободных слота:
    09:00–09:30, 09:30–10:00, 10:00–10:30, 10:30–11:00. Карточка подтверждает запись выбранного
    пациента к этому врачу на 09:30–10:00 в выбранную дату со статусом «Запланирован».
    Источник правила: tasks/task1.md, «Требования», разбиение на слоты и доступность для записи.
    docs/task1/README.md, «Что добавлено», сообщение об успехе.
    """
    day = open_empty_schedule(page)
    fill_work_interval(page, "09:00", "11:00")
    page.get_by_role("button", name="Создать расписание", exact=True).click()

    expect(page.get_by_role("status")).to_have_text("Добавлено слотов: 4.")
    table = expect_slots(
        page, day, "09:00 — 09:30", "09:30 — 10:00", "10:00 — 10:30", "10:30 — 11:00"
    )
    expect(table.get_by_role("cell", name="Свободно", exact=True)).to_have_count(4)
    slot = table.get_by_role("row").filter(has=page.get_by_role("cell", name="09:30 — 10:00"))
    slot.get_by_role("link", name="Записать", exact=True).click()
    page.get_by_label("Медицинская карта").select_option(label=f"{PATIENT} · 12.04.1991 · №1")
    page.get_by_role("button", name="Подтвердить запись", exact=True).click()

    expect(page.get_by_role("status")).to_have_text("Пациент записан на приём.")
    expect(page.get_by_role("heading", level=1)).to_have_text(f"{day:%d.%m.%Y}, 09:30")
    expect(page.get_by_text("09:30 — 10:00 (МСК)", exact=True)).to_be_visible()
    expect(
        page.get_by_role("region", name="Информация о приёме").get_by_text(DOCTOR)
    ).to_be_visible()
    expect(page.get_by_role("link", name=PATIENT, exact=True)).to_be_visible()
    expect(page.get_by_text("Запланирован", exact=True)).to_be_visible()


def test_tc2_overlap_rejects_the_whole_interval(server: str, page: Page) -> None:
    """ID: TC-2
    Название: Пересечение отклоняет весь новый интервал
    Тип: негативный
    Предусловие и данные: чистая демо-база, поликлиника №02, врач Волкова Мария Андреевна,
    дата через 21 день по МСК. В расписании подготовлен один свободный слот 09:30–10:00.
    Шаги: через «Управление расписанием» отправить 09:00–10:30 для того же врача и даты.
    Проверить форму, затем нажать «Отмена» и проверить расписание.
    Ожидаемый результат: ошибка указывает на пересечение со слотом 09:30–10:00 на выбранную
    дату. Врач, дата и границы 09:00 и 10:30 остаются в форме. В расписании остаётся ровно
    один свободный слот 09:30–10:00, доступный для записи.
    Источник правила: README.md, «Правила данных», отклонение всего запроса при пересечении,
    сохранение существующих слотов и введённых значений. tasks/task1.md, «Требования»,
    объяснение причины ошибки.
    """
    day = open_empty_schedule(page)
    fill_work_interval(page, "09:30", "10:00")
    submit = page.get_by_role("button", name="Создать расписание", exact=True)
    submit.click()
    table = expect_slots(page, day, "09:30 — 10:00")
    existing_slot_href = table.get_by_role("link", name="Записать", exact=True).get_attribute(
        "href"
    )
    assert existing_slot_href is not None

    fill_work_interval(page, "09:00", "10:30")
    submit.click()

    expect(page.get_by_role("alert")).to_have_text(
        f"У врача уже есть слот {day:%d.%m.%Y}, 09:30–10:00, пересекающийся с указанным интервалом."
    )
    expect(page.get_by_label("Врач").locator("option:checked")).to_have_text(DOCTOR_OPTION)
    expect(page.get_by_label("Дата")).to_have_value(day.isoformat())
    expect(page.get_by_label("Начало рабочего интервала")).to_have_value("09:00")
    expect(page.get_by_label("Окончание рабочего интервала")).to_have_value("10:30")

    page.get_by_role("link", name="Отмена", exact=True).click()
    table = expect_slots(page, day, "09:30 — 10:00")
    expect(table.get_by_role("cell", name="Свободно", exact=True)).to_have_count(1)
    expect(table.get_by_role("link", name="Записать", exact=True)).to_have_attribute(
        "href", existing_slot_href
    )


def test_tc3_minimum_slot_duration_is_30_minutes(server: str, page: Page) -> None:
    """ID: TC-3
    Название: 29 минут отклоняются, 30 минут дают один слот
    Тип: граничный
    Предусловие и данные: чистая демо-база, поликлиника №02, врач Волкова Мария Андреевна,
    дата через 21 день по МСК, начало 09:00 без перерыва, окончания 09:29 и 09:30.
    Шаги: отправить интервал 09:00–09:29, нажать «Отмена» и проверить расписание.
    Снова открыть форму для той же поликлиники и даты, отправить 09:00–09:30.
    Ожидаемый результат: при 09:29 браузер блокирует отправку и фокусирует поле окончания.
    Расписание пусто. При 09:30 появляется сообщение «Добавлено слотов: 1.» и ровно один
    свободный слот врача 09:00–09:30.
    Источник правила: README.md, «Правила данных», шаг 30 минут и хотя бы один полный слот
    вне перерыва. tasks/task1.md, «Требования», получасовая длительность слота.
    """
    day = open_empty_schedule(page)
    fill_work_interval(page, "09:00", "09:29")
    submit = page.get_by_role("button", name="Создать расписание", exact=True)
    submit.click()

    end = page.get_by_label("Окончание рабочего интервала")
    expect(end.and_(page.locator(":invalid"))).to_be_focused()
    expect(end).to_have_value("09:29")
    page.get_by_role("link", name="Отмена", exact=True).click()
    expect(page.get_by_role("heading", name="На эту дату нет расписания")).to_be_visible()

    fill_work_interval(page, "09:00", "09:30")
    submit.click()

    expect(page.get_by_role("status")).to_have_text("Добавлено слотов: 1.")
    table = expect_slots(page, day, "09:00 — 09:30")
    expect(table.get_by_role("cell", name="Свободно", exact=True)).to_have_count(1)


def test_tc4_break_excludes_its_slot(server: str, page: Page) -> None:
    """ID: TC-4
    Название: Перерыв исключается из расписания врача
    Тип: позитивный
    Предусловие и данные: чистая демо-база, поликлиника №02, врач Волкова Мария Андреевна,
    дата через 21 день по МСК, работа 09:00–11:00, перерыв 09:30–10:00.
    Шаги: открыть «Управление расписанием» на выбранную дату, заполнить границы работы
    и перерыва, нажать «Создать расписание».
    Ожидаемый результат: сообщение «Добавлено слотов: 3.» подтверждает создание. В расписании ровно
    09:00–09:30, 10:00–10:30 и 10:30–11:00. Слота 09:30–10:00 нет.
    Источник правила: docs/task1/README.md, «Что добавлено», разбиение на получасовые слоты
    с исключением перерыва. README.md, «Правила данных», перерыв внутри рабочего интервала.
    """
    day = open_empty_schedule(page)
    fill_work_interval(page, "09:00", "11:00")
    page.get_by_label("Начало перерыва").fill("09:30")
    page.get_by_label("Окончание перерыва").fill("10:00")
    page.get_by_role("button", name="Создать расписание", exact=True).click()

    expect(page.get_by_role("status")).to_have_text("Добавлено слотов: 3.")
    expect_slots(page, day, "09:00 — 09:30", "10:00 — 10:30", "10:30 — 11:00")
