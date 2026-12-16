"""Системные тесты управления расписанием"""

from playwright.sync_api import Locator, Page, expect

SUCCESS_NOTICE = "Расписание создано. Новые слоты доступны для записи."
OVERLAP_ERROR = "Интервал пересекается с существующим слотом врача: 10:30–11:00."
BREAK_INSIDE_ERROR = "Перерыв должен находиться внутри рабочего интервала."
BREAK_PAIR_ERROR = "Заполните оба поля перерыва или оставьте их пустыми."


def open_schedule_form(page: Page) -> tuple[str, str]:
    """Открывает форму управления и возвращает дату по умолчанию и id поликлиники."""
    page.goto("/schedule/manage")
    day = page.get_by_label("Дата").input_value()
    clinic_id = page.get_by_label("Поликлиника", exact=True).input_value()
    assert day, "Форма управления расписанием должна предлагать дату по умолчанию."
    assert clinic_id, "Форма управления расписанием должна открываться с поликлиникой."
    return day, clinic_id


def fill_schedule_form(
    page: Page,
    *,
    day: str,
    work_start: str,
    work_end: str,
    break_start: str = "",
    break_end: str = "",
) -> str:
    """Заполняет форму и возвращает идентификатор выбранного врача."""
    doctor = page.get_by_label("Врач")
    doctor.select_option(index=1)
    page.get_by_label("Дата").fill(day)
    page.get_by_label("Начало работы").fill(work_start)
    page.get_by_label("Окончание работы").fill(work_end)
    page.get_by_label("Начало перерыва").fill(break_start)
    page.get_by_label("Окончание перерыва").fill(break_end)
    doctor_id = doctor.input_value()
    assert doctor_id, "Врач должен быть выбран до отправки формы."
    return doctor_id


def submit_schedule(page: Page) -> None:
    """Отправляет форму создания слотов."""
    page.get_by_role("button", name="Создать слоты").click()


def slot_row(page: Page, start: str, end: str) -> Locator:
    """Строка расписания с указанным временем слота."""
    return page.get_by_role("row").filter(has_text=f"{start} — {end}")


def test_tc_1_schedule_with_break_creates_bookable_slots(server: str, page: Page) -> None:
    """TC-1. Позитивный: создание расписания с перерывом.

    Предусловие: приложение запущено с демо-данными; у первого врача первой
    поликлиники на завтра заняты только 09:00–10:30 и 14:00–14:30.
    Данные: рабочий интервал 15:00–17:00, перерыв 16:00–16:30.
    Шаги: открыть «Управление расписанием», выбрать врача и дату, заполнить
    интервалы, нажать «Создать слоты», затем открыть запись на слот 15:00–15:30.
    Ожидаемый результат: сообщение об успехе; в расписании появились слоты
    15:00–15:30, 15:30–16:00 и 16:30–17:00 со статусом «Свободно»; слота
    16:00–16:30 нет; слот 15:00–15:30 открывается для записи пациента.
    Источник: tasks/task1.md — «Запись делится на получасовые слоты» и «Созданные
    слоты появляются в существующем расписании и доступны для записи»; README,
    разделы «Управление расписанием» и «Правила данных».
    """
    day, _ = open_schedule_form(page)
    fill_schedule_form(
        page,
        day=day,
        work_start="15:00",
        work_end="17:00",
        break_start="16:00",
        break_end="16:30",
    )
    submit_schedule(page)

    expect(page.get_by_role("status")).to_have_text(SUCCESS_NOTICE)
    for start, end in (("15:00", "15:30"), ("15:30", "16:00"), ("16:30", "17:00")):
        row = slot_row(page, start, end)
        expect(row).to_be_visible()
        expect(row.get_by_text("Свободно")).to_be_visible()
    expect(slot_row(page, "16:00", "16:30")).to_have_count(0)

    slot_row(page, "15:00", "15:30").get_by_role("link", name="Записать").click()
    expect(page.get_by_role("heading", name="Запись на приём")).to_be_visible()
    expect(page.get_by_text("15:00 — 15:30")).to_be_visible()


def test_tc_2_overlapping_schedule_is_rejected_without_partial_slots(
    server: str, page: Page
) -> None:
    """TC-2. Негативный: пересечение с существующими слотами.

    Предусловие: у первого врача первой поликлиники на завтра есть слоты
    09:00–10:30 и 14:00–14:30.
    Данные: рабочий интервал 10:30–15:30; часть будущих слотов (11:00–14:00)
    с существующими не пересекается.
    Шаги: отправить форму, затем открыть расписание этой поликлиники на выбранную
    дату.
    Ожидаемый результат: форма объясняет пересечение и сохраняет выбранного врача,
    дату, начало и окончание работы; запрос отклонён целиком — в расписании
    по-прежнему есть слот 14:00–14:30 и отсутствует слот 11:00–11:30.
    Источник: tasks/task1.md — «У врача не должно быть пересекающихся интервалов»
    и «Ошибка формы должна объяснять проблему»; README, «Правила данных» —
    проверка и создание всех слотов выполняются одной транзакцией.
    """
    day, clinic_id = open_schedule_form(page)
    doctor_id = fill_schedule_form(page, day=day, work_start="10:30", work_end="15:30")
    submit_schedule(page)

    expect(page.get_by_role("alert")).to_contain_text(OVERLAP_ERROR)
    expect(page.get_by_label("Врач")).to_have_value(doctor_id)
    expect(page.get_by_label("Дата")).to_have_value(day)
    expect(page.get_by_label("Начало работы")).to_have_value("10:30")
    expect(page.get_by_label("Окончание работы")).to_have_value("15:30")

    page.goto(f"/?clinic_id={clinic_id}&date={day}")
    expect(slot_row(page, "14:00", "14:30").first).to_be_visible()
    expect(slot_row(page, "11:00", "11:30")).to_have_count(0)


def test_tc_3_break_at_work_start_boundary(server: str, page: Page) -> None:
    """TC-3. Граничный: перерыв встык с началом работы и соседнее допустимое значение.

    Предусловие: приложение запущено с демо-данными; время после 14:30 свободно.
    Данные: рабочий интервал 15:00–17:00; сначала перерыв 15:00–15:30 (совпадает с
    началом работы), затем соседний допустимый перерыв 15:30–16:00.
    Шаги: открыть форму, выбрать врача и дату, указать интервал 15:00–17:00 и
    перерыв 15:00–15:30, отправить форму; проверить ошибку и сохранение значений;
    открыть расписание этой поликлиники на выбранную дату и убедиться, что слоты
    не созданы; вернуться в форму, снова выбрать врача и дату, указать интервал
    15:00–17:00 и перерыв 15:30–16:00, отправить форму.
    Ожидаемый результат: первая отправка отклонена с ошибкой «Перерыв должен
    находиться внутри рабочего интервала.», значения 15:00, 17:00, 15:00 и 15:30
    сохранены в форме; в расписании после ошибки отсутствуют все слоты интервала,
    включая 15:00–15:30; вторая отправка создаёт ровно слоты 15:00–15:30,
    16:00–16:30 и 16:30–17:00; слот 15:30–16:00 (время перерыва) отсутствует,
    повторных слотов нет.
    Источник: README, «Правила данных» — перерыв должен целиком находиться внутри
    рабочего интервала; tasks/task1.md — «Ошибка формы должна объяснять проблему»
    и «Запись делится на получасовые слоты».
    """
    day, clinic_id = open_schedule_form(page)
    fill_schedule_form(
        page,
        day=day,
        work_start="15:00",
        work_end="17:00",
        break_start="15:00",
        break_end="15:30",
    )
    submit_schedule(page)

    expect(page.get_by_role("alert")).to_contain_text(BREAK_INSIDE_ERROR)
    expect(page.get_by_label("Начало работы")).to_have_value("15:00")
    expect(page.get_by_label("Окончание работы")).to_have_value("17:00")
    expect(page.get_by_label("Начало перерыва")).to_have_value("15:00")
    expect(page.get_by_label("Окончание перерыва")).to_have_value("15:30")

    page.goto(f"/?clinic_id={clinic_id}&date={day}")
    expect(slot_row(page, "14:00", "14:30").first).to_be_visible()
    for start, end in (
        ("15:00", "15:30"),
        ("15:30", "16:00"),
        ("16:00", "16:30"),
        ("16:30", "17:00"),
    ):
        expect(slot_row(page, start, end)).to_have_count(0)

    page.goto("/schedule/manage")
    fill_schedule_form(
        page,
        day=day,
        work_start="15:00",
        work_end="17:00",
        break_start="15:30",
        break_end="16:00",
    )
    submit_schedule(page)

    expect(page.get_by_role("status")).to_have_text(SUCCESS_NOTICE)
    expect(page.get_by_role("alert")).to_have_count(0)
    for start, end in (("15:00", "15:30"), ("16:00", "16:30"), ("16:30", "17:00")):
        expect(slot_row(page, start, end)).to_have_count(1)
    expect(slot_row(page, "15:30", "16:00")).to_have_count(0)


def test_tc_4_single_break_field_is_rejected(server: str, page: Page) -> None:
    """TC-4. Негативный (дополнительный): заполнено только начало перерыва.

    Предусловие: приложение запущено с демо-данными; время после 14:30 свободно.
    Данные: рабочий интервал 15:00–17:00, начало перерыва 16:00, окончание пустое.
    Шаги: отправить форму, затем открыть расписание этой поликлиники на выбранную
    дату.
    Ожидаемый результат: ошибка «Заполните оба поля перерыва или оставьте их
    пустыми.»; начало перерыва 16:00 осталось в форме, окончание пустое; слоты
    не созданы — в расписании отсутствуют все четыре слота интервала:
    15:00–15:30, 15:30–16:00, 16:00–16:30 и 16:30–17:00.
    Источник: tasks/task1.md — поле «Необязательный перерыв: начало и окончание»;
    README, «Правила данных» — «Перерыв необязателен: либо оба его поля (начало и
    окончание) заполнены, либо оба пусты»; OpenSpec «Проверка перерыва», сценарий
    «Заполнено только одно поле перерыва» — «система не создаёт слоты и просит
    заполнить оба поля перерыва или очистить оба».
    """
    day, clinic_id = open_schedule_form(page)
    fill_schedule_form(
        page,
        day=day,
        work_start="15:00",
        work_end="17:00",
        break_start="16:00",
    )
    submit_schedule(page)

    expect(page.get_by_role("alert")).to_contain_text(BREAK_PAIR_ERROR)
    expect(page.get_by_label("Начало перерыва")).to_have_value("16:00")
    expect(page.get_by_label("Окончание перерыва")).to_have_value("")

    page.goto(f"/?clinic_id={clinic_id}&date={day}")
    expect(slot_row(page, "14:00", "14:30").first).to_be_visible()
    for start, end in (
        ("15:00", "15:30"),
        ("15:30", "16:00"),
        ("16:00", "16:30"),
        ("16:30", "17:00"),
    ):
        expect(slot_row(page, start, end)).to_have_count(0)
