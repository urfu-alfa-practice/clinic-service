from datetime import UTC, datetime, timedelta

from playwright.sync_api import Page, expect

DOCTOR = "Соколова Анна Сергеевна"


def open_form(page: Page) -> None:
    day = (datetime.now(UTC) + timedelta(days=30, hours=3)).date().isoformat()

    page.goto(f"/schedule?clinic_id=1&doctor_id=1&date={day}")


def add_interval(
    page: Page,
    start: str,
    end: str,
    break_start: str = "",
    break_end: str = "",
) -> None:
    page.get_by_label("Начало интервала").fill(start)
    page.get_by_label("Окончание интервала").fill(end)
    page.get_by_label("Начало перерыва").fill(break_start)
    page.get_by_label("Окончание перерыва").fill(break_end)
    page.get_by_role("button", name="Добавить слоты").click()


def check_slots(page: Page, expected: list[str]) -> None:
    rows = page.get_by_role("row").filter(has_text=DOCTOR)

    expect(rows).to_have_count(len(expected))

    for index, interval in enumerate(expected):
        row = rows.nth(index)

        expect(row.get_by_role("cell").first).to_have_text(interval)
        expect(row.get_by_text("Свободно", exact=True)).to_be_visible()
        expect(
            page.get_by_role("row")
            .filter(has_text=DOCTOR)
            .nth(index)
            .get_by_role("link", name="Записать")
        ).to_be_visible()


def open_schedule(page: Page) -> None:
    page.get_by_role("link", name="Открыть расписание").first.click()


def test_tc1_interval_with_break(server: str, page: Page) -> None:
    """TC-1. Создание расписания с перерывом.

    Тип: позитивный.
    Предусловие: расписание врача на выбранную дату отсутствует.
    Данные: интервал 09:00–11:00, перерыв 09:30–10:00.
    Шаги: заполнить форму, добавить слоты, открыть расписание.
    Ожидаемый результат: три доступных слота без времени перерыва.
    Источник: README, раздел «Правила данных».
    """
    open_form(page)
    add_interval(page, "09:00", "11:00", "09:30", "10:00")

    expect(page.get_by_role("status")).to_contain_text("Добавлено слотов: 3")

    open_schedule(page)

    check_slots(
        page,
        [
            "09:00 — 09:30",
            "10:00 — 10:30",
            "10:30 — 11:00",
        ],
    )


def test_tc2_overlap_rejected(server: str, page: Page) -> None:
    """TC-2. Запрет пересечения рабочих интервалов.

    Тип: негативный.
    Предусловие: создан интервал 09:00–11:00.
    Данные: новый интервал 10:00–12:00.
    Шаги: заполнить форму и добавить слоты.
    Ожидаемый результат: ошибка, поля сохранены,
    исходные четыре слота не изменились.
    Источник: tasks/task1.md, раздел «Требования».
    """
    open_form(page)
    add_interval(page, "09:00", "11:00")

    expect(page.get_by_role("status")).to_contain_text("Добавлено слотов: 4")

    add_interval(page, "10:00", "12:00")

    expect(page.get_by_role("alert")).to_contain_text("пересекающееся время")
    expect(page.get_by_label("Начало интервала")).to_have_value("10:00")
    expect(page.get_by_label("Окончание интервала")).to_have_value("12:00")

    open_schedule(page)

    check_slots(
        page,
        [
            "09:00 — 09:30",
            "09:30 — 10:00",
            "10:00 — 10:30",
            "10:30 — 11:00",
        ],
    )


def test_tc3_minimum_interval(server: str, page: Page) -> None:
    """TC-3. Минимальный рабочий интервал.

    Тип: граничный.
    Предусловие: расписание врача на выбранную дату отсутствует.
    Данные: интервалы 09:00–09:00 и 09:00–09:30.
    Шаги: добавить нулевой интервал, затем получасовой.
    Ожидаемый результат: первый интервал отклонён,
    второй создаёт ровно один доступный слот.
    Источник: README и требования tasks/task1.md.
    """
    open_form(page)
    add_interval(page, "09:00", "09:00")

    expect(page.get_by_role("alert")).to_contain_text(
        "Окончание рабочего интервала должно быть позже начала"
    )

    expect(page.get_by_text("На эту дату слотов нет")).to_be_visible()

    add_interval(page, "09:00", "09:30")

    expect(page.get_by_role("status")).to_contain_text("Добавлено слотов: 1")

    open_schedule(page)
    check_slots(page, ["09:00 — 09:30"])


def test_tc4_adjacent_intervals(server: str, page: Page) -> None:
    """TC-4. Создание соседних интервалов.

    Тип: позитивный.
    Предусловие: создан интервал 09:00–11:00.
    Данные: новый интервал 11:00–12:00.
    Шаги: добавить соседний интервал, открыть расписание.
    Ожидаемый результат: шесть доступных слотов,
    существующие слоты сохранены.
    Источник: README, раздел «Правила данных».
    """
    open_form(page)
    add_interval(page, "09:00", "11:00")

    expect(page.get_by_role("status")).to_contain_text("Добавлено слотов: 4")

    add_interval(page, "11:00", "12:00")

    expect(page.get_by_role("status")).to_contain_text("Добавлено слотов: 2")

    open_schedule(page)

    check_slots(
        page,
        [
            "09:00 — 09:30",
            "09:30 — 10:00",
            "10:00 — 10:30",
            "10:30 — 11:00",
            "11:00 — 11:30",
            "11:30 — 12:00",
        ],
    )
