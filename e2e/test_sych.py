"""Системные тесты для управления расписанием (доработка задания 1).

Докстринг каждого теста записан в формате тест-кейса: предусловие, данные, шаги
и ожидаемый результат. Проверки выполняются через `expect(...)`.
"""

import re
from datetime import datetime, timedelta, timezone
from re import Pattern

from playwright.sync_api import Locator, Page, expect

MSK = timezone(timedelta(hours=3))
CLINIC_ID = "1"
CLINIC_NAME = "Поликлиника №01"
DOCTOR_ID = "1"
DOCTOR_NAME = "Соколова Анна Сергеевна"
DOCTOR_OPTION = "Соколова Анна Сергеевна · Терапевт"
CLINIC_OPTION = "Поликлиника №01 · ул. Учебная, д. 1"


def future_day(days: int) -> str:
    """Дата в МСК через указанное число дней (детерминированно, без привязки к локали машины)."""
    return (datetime.now(MSK).date() + timedelta(days=days)).isoformat()


def time_range(start: str, end: str) -> Pattern[str]:
    """Диапазон времени в строке таблицы (с обычным или длинным тире)."""
    return re.compile(rf"{re.escape(start)}\s*[—–-]\s*{re.escape(end)}")


def doctor_rows(page: Page, doctor: str = DOCTOR_NAME) -> Locator:
    """Строки расписания выбранного врача."""
    return page.locator("tbody tr").filter(has_text=doctor)


def slot_row(page: Page, start: str, end: str, doctor: str = DOCTOR_NAME) -> Locator:
    """Строка расписания врача с указанным интервалом."""
    return doctor_rows(page, doctor).filter(has_text=time_range(start, end))


def open_manage(page: Page) -> None:
    page.goto("/schedule/manage")
    expect(page.get_by_role("heading", name="Управление расписанием")).to_be_visible()


def fill_schedule(
    page: Page,
    *,
    day: str,
    start: str,
    end: str,
    break_start: str = "",
    break_end: str = "",
    clinic: str = CLINIC_OPTION,
    doctor: str = DOCTOR_OPTION,
) -> None:
    page.get_by_label("Поликлиника *").select_option(label=clinic)
    page.get_by_label("Врач *").select_option(label=doctor)
    page.get_by_label("Дата приёма *").fill(day)
    page.get_by_label("Начало интервала *").fill(start)
    page.get_by_label("Окончание интервала *").fill(end)
    if break_start:
        page.get_by_label("Перерыв: начало необязательно").fill(break_start)
    if break_end:
        page.get_by_label("Перерыв: окончание необязательно").fill(break_end)


def submit_schedule(page: Page) -> None:
    page.get_by_role("button", name="Создать слоты").click()


def open_schedule(page: Page, *, clinic_id: str = CLINIC_ID, day: str) -> None:
    page.goto(f"/?clinic_id={clinic_id}&date={day}")
    expect(page.get_by_role("heading", name="Расписание приёмов")).to_be_visible()


def test_tc1_create_schedule_slots_with_break(server: str, page: Page) -> None:
    """TC-1 Создание расписания с перерывом (позитивный).

    Предусловие: приложение запущено с демо-данными; у врача «Соколова Анна Сергеевна»
    (Поликлиника №01) нет расписания на выбранную дату.
    Данные: поликлиника «Поликлиника №01 · ул. Учебная, д. 1», врач
    «Соколова Анна Сергеевна · Терапевт», дата = сегодня (МСК) + 20 дней,
    интервал 09:00–11:00, перерыв 09:30–10:00.
    Шаги:
      1. Открыть страницу «Управление расписанием».
      2. Заполнить поля формы указанными данными.
      3. Нажать «Создать слоты».
    Ожидаемый результат: открывается страница расписания выбранной поликлиники на
    выбранную дату, показано уведомление «Создано слотов: 3». В расписании врача
    отображаются слоты 09:00, 10:00, 10:30 со статусом «Свободно»; слот 09:30
    (перерыв) отсутствует. Слот доступен для записи (есть действие «Записать»).
    Источник правила: tasks/task1.md п. 1–3, 5; README разделы «Управление расписанием»
    и «Правила данных» (шаг 30 минут, перерыв не создаёт слот).
    """
    day = future_day(20)
    open_manage(page)
    fill_schedule(page, day=day, start="09:00", end="11:00", break_start="09:30", break_end="10:00")
    submit_schedule(page)

    expect(page).to_have_url(
        f"/?clinic_id={CLINIC_ID}&date={day}&notice=schedule_created&created=3"
    )
    expect(page.get_by_role("status")).to_contain_text("Создано слотов: 3")
    expect(page.get_by_role("heading", name=CLINIC_NAME)).to_be_visible()

    created = [("09:00", "09:30"), ("10:00", "10:30"), ("10:30", "11:00")]
    for start, end in created:
        row = slot_row(page, start, end)
        expect(row).to_be_visible()
        expect(row).to_contain_text("Свободно")
        expect(row.get_by_role("link", name="Записать")).to_be_visible()

    expect(doctor_rows(page)).to_have_count(3)
    expect(slot_row(page, "09:30", "10:00")).to_have_count(0)

    # Созданный слот реально доступен для записи.
    slot_row(page, "09:00", "09:30").get_by_role("link", name="Записать").click()
    expect(page.get_by_role("heading", name="Запись на приём")).to_be_visible()
    expect(page.get_by_text(time_range("09:00", "09:30"))).to_be_visible()


def test_tc2_reject_unaligned_time_and_keep_form_values(server: str, page: Page) -> None:
    """TC-2 Отклонение времени, не кратного 30 минутам (негативный).

    Предусловие: приложение запущено с демо-данными.
    Данные: поликлиника «Поликлиника №01 · ул. Учебная, д. 1», врач
    «Соколова Анна Сергеевна · Терапевт», дата = сегодня (МСК) + 20 дней,
    интервал 09:10–11:00 (начало не кратно 30 минутам), без перерыва.
    Шаги:
      1. Открыть страницу «Управление расписанием».
      2. Заполнить поля формы указанными данными.
      3. Нажать «Создать слоты».
    Ожидаемый результат: форма не принимается, пользователь остаётся на странице
    «Управление расписанием». Показано сообщение
    «Время должно быть кратно 30 минутам: минуты 00 или 30, без секунд.».
    Введённые значения полей (поликлиника, врач, дата, начало, окончание) сохранены.
    Источник правила: README «Правила данных» / «Управление расписанием» (границы
    не выровнены по 30 минутам — ввод отклоняется целиком); openspec/specs/
    schedule-management/spec.md, сценарий «Граница не кратна 30 минутам».
    """
    day = future_day(20)
    open_manage(page)
    fill_schedule(page, day=day, start="09:10", end="11:00")
    # Отключаем браузерную проверку step у time-полей, чтобы проверить серверную валидацию.
    page.locator("form").evaluate("form => { form.noValidate = true; }")
    submit_schedule(page)

    expect(page.get_by_role("heading", name="Управление расписанием")).to_be_visible()
    expect(
        page.get_by_text("Время должно быть кратно 30 минутам: минуты 00 или 30, без секунд.")
    ).to_be_visible()
    expect(page.get_by_label("Начало интервала *")).to_have_attribute("aria-invalid", "true")
    expect(page.get_by_label("Поликлиника *")).to_have_value(CLINIC_ID)
    expect(page.get_by_label("Врач *")).to_have_value(DOCTOR_ID)
    expect(page.get_by_label("Дата приёма *")).to_have_value(day)
    expect(page.get_by_label("Начало интервала *")).to_have_value("09:10")
    expect(page.get_by_label("Окончание интервала *")).to_have_value("11:00")

    # Слоты не созданы: на эту дату у врача не было расписания.
    open_schedule(page, day=day)
    expect(doctor_rows(page)).to_have_count(0)


def test_tc3_create_adjacent_30_minute_slot(server: str, page: Page) -> None:
    """TC-3 Создание соседнего интервала ровно на 30 минут (граничный).

    Предусловие: приложение запущено с демо-данными; у врача «Соколова Анна Сергеевна»
    (Поликлиника №01) на завтра (МСК) уже есть демо-слоты 09:00, 09:30, 10:00, 10:30,
    14:00, 14:30 (последний из утреннего окна заканчивается в 11:00).
    Данные: поликлиника «Поликлиника №01 · ул. Учебная, д. 1», врач
    «Соколова Анна Сергеевна · Терапевт», дата = завтра (МСК), интервал 11:00–11:30
    (ровно 30 минут, начинается встык с концом существующего слота 10:30–11:00),
    без перерыва.
    Шаги:
      1. Открыть страницу «Управление расписанием».
      2. Заполнить поля формы указанными данными.
      3. Нажать «Создать слоты».
    Ожидаемый результат: открывается страница расписания выбранной поликлиники на
    выбранную дату, показано уведомление «Создано слотов: 1». В расписании врача
    появился слот 11:00–11:30 со статусом «Свободно»; существующий соседний слот
    10:30–11:00 также отображается.
    Источник правила: README «Правила данных» (соседние интервалы, где конец одного
    равен началу другого, разрешены); openspec/specs/schedule-management/spec.md,
    сценарий «Соседний интервал».
    """
    day = future_day(1)
    open_manage(page)
    fill_schedule(page, day=day, start="11:00", end="11:30")
    submit_schedule(page)

    expect(page).to_have_url(
        f"/?clinic_id={CLINIC_ID}&date={day}&notice=schedule_created&created=1"
    )
    expect(page.get_by_role("status")).to_contain_text("Создано слотов: 1")

    new_slot = slot_row(page, "11:00", "11:30")
    expect(new_slot).to_be_visible()
    expect(new_slot).to_contain_text("Свободно")

    adjacent = slot_row(page, "10:30", "11:00")
    expect(adjacent).to_be_visible()
    expect(adjacent).to_contain_text("Свободно")

    # Было 6 демо-слотов, добавился ровно 1.
    expect(doctor_rows(page)).to_have_count(7)


def test_tc4_reject_overlapping_interval_and_keep_existing_slots(server: str, page: Page) -> None:
    """TC-4 Отклонение пересекающегося интервала без частичного создания (негативный).

    Предусловие: приложение запущено с демо-данными; у врача «Соколова Анна Сергеевна»
    (Поликлиника №01) на завтра (МСК) уже есть демо-слот 10:00–10:30.
    Данные: поликлиника «Поликлиника №01 · ул. Учебная, д. 1», врач
    «Соколова Анна Сергеевна · Терапевт», дата = завтра (МСК), интервал 10:00–11:00,
    без перерыва.
    Шаги:
      1. Открыть страницу «Управление расписанием».
      2. Заполнить поля формы указанными данными.
      3. Нажать «Создать слоты».
      4. Открыть расписание выбранной поликлиники на эту дату.
    Ожидаемый результат: после шага 3 форма не принимается, пользователь остаётся на
    странице «Управление расписанием». Показано сообщение
    «Этот интервал пересекается с уже существующим расписанием врача.» Введённые
    значения (поликлиника, врач, дата, начало, окончание) сохранены. После шага 4 в
    расписании у врача «Соколова Анна Сергеевна» на выбранную дату по-прежнему
    отображается ровно 6 демо-слотов (09:00, 09:30, 10:00, 10:30, 14:00, 14:30),
    новые слоты не созданы.
    Источник правила: tasks/task1.md п. 4; README «Управление расписанием»
    (пересечение отклоняется целиком, существующие слоты не меняются); openspec/specs/
    schedule-management/spec.md, сценарий «Пересечение с существующим слотом».
    """
    day = future_day(1)
    open_manage(page)
    fill_schedule(page, day=day, start="10:00", end="11:00")
    submit_schedule(page)

    expect(page.get_by_role("heading", name="Управление расписанием")).to_be_visible()
    alert = page.get_by_role("alert")
    expect(alert).to_contain_text(
        "Этот интервал пересекается с уже существующим расписанием врача."
    )
    expect(page.get_by_label("Поликлиника *")).to_have_value(CLINIC_ID)
    expect(page.get_by_label("Врач *")).to_have_value(DOCTOR_ID)
    expect(page.get_by_label("Дата приёма *")).to_have_value(day)
    expect(page.get_by_label("Начало интервала *")).to_have_value("10:00")
    expect(page.get_by_label("Окончание интервала *")).to_have_value("11:00")

    # Существующее расписание не изменилось: у врача на завтра по-прежнему 6 демо-слотов.
    open_schedule(page, day=day)
    expect(doctor_rows(page)).to_have_count(6)
    expect(slot_row(page, "10:00", "10:30")).to_be_visible()
    expect(slot_row(page, "11:00", "11:30")).to_have_count(0)
