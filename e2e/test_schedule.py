from playwright.sync_api import Locator, Page, expect


def open_schedule_form(page: Page) -> None:
    page.get_by_role("link", name="Управление расписанием").click()


def set_work_interval(page: Page, start: str, end: str) -> None:
    page.get_by_label("Врач").select_option(index=1)
    page.get_by_label("Начало работы").fill(start)
    page.get_by_label("Окончание работы").fill(end)


def save_interval(page: Page) -> None:
    page.get_by_role("button", name="Добавить рабочий интервал").click()


def slot_row(page: Page, time_range: str) -> Locator:
    return page.get_by_role("row").filter(has=page.get_by_role("cell", name=time_range, exact=True))


def test_add_work_interval_from_schedule_management(server: str, page: Page) -> None:
    """TC-1 — Добавление интервала с перерывом.

    Предусловие: есть демо-данные. Данные: поликлиника №02, первый врач, завтра,
    работа 18:00–20:00, перерыв 18:30–19:30 (МСК).
    Шаги: открыть управление, применить поликлинику №02, заполнить и отправить форму.
    Ожидается: уведомление об успехе, два доступных слота и ни одного слота на перерыв.
    """
    page.goto("/")
    open_schedule_form(page)
    clinic = page.get_by_label("Поликлиника", exact=True)
    clinic.select_option(index=1)
    page.get_by_role("button", name="Выбрать поликлинику").click()
    expect(clinic).to_have_value("2")

    set_work_interval(page, "18:00", "20:00")
    page.get_by_label("Начало перерыва").fill("18:30")
    page.get_by_label("Окончание перерыва").fill("19:30")
    save_interval(page)

    expect(page.get_by_role("status")).to_contain_text("Слоты доступны для записи")
    for time_range in ("18:00 — 18:30", "19:30 — 20:00"):
        expect(slot_row(page, time_range).get_by_role("link", name="Записать")).to_be_visible()
    for time_range in ("18:30 — 19:00", "19:00 — 19:30"):
        expect(slot_row(page, time_range)).to_have_count(0)


def test_overlapping_work_interval_preserves_schedule(server: str, page: Page) -> None:
    """TC-2 — Пересекающийся интервал отклоняется целиком.

    Предусловие: демо-база. Данные: поликлиника №01, первый врач, завтра (МСК).
    Шаги: сохранить 18:00–19:00, попытаться сохранить 18:30–19:30 для того же врача
    и вернуться в расписание.
    Ожидается: сообщение о пересечении, оба введённых времени сохранены в форме,
    два исходных слота доступны, нового слота 19:00–19:30 нет.
    """
    page.goto("/")
    open_schedule_form(page)
    set_work_interval(page, "18:00", "19:00")
    save_interval(page)
    expect(page.get_by_role("status")).to_contain_text("Слоты доступны для записи")

    open_schedule_form(page)
    set_work_interval(page, "18:30", "19:30")
    save_interval(page)
    expect(page.get_by_role("alert")).to_contain_text(
        "Рабочий интервал пересекается с расписанием этого врача."
    )
    expect(page.get_by_label("Начало работы")).to_have_value("18:30")
    expect(page.get_by_label("Окончание работы")).to_have_value("19:30")

    page.get_by_role("link", name="Расписание", exact=True).click()
    for time_range in ("18:00 — 18:30", "18:30 — 19:00"):
        expect(slot_row(page, time_range).get_by_role("link", name="Записать")).to_be_visible()
    expect(slot_row(page, "19:00 — 19:30")).to_have_count(0)


def test_break_starts_on_or_one_slot_after_work_start(server: str, page: Page) -> None:
    """TC-3 — Начало перерыва на границе и на один шаг внутри.

    Предусловие: демо-база. Данные: поликлиника №01, первый врач, завтра (МСК).
    Шаги: отправить работу 18:00–20:00 с перерывом 18:00–19:00. После ошибки
    изменить только начало перерыва на 18:30 и снова отправить форму.
    Ожидается: сначала ошибка о границах перерыва, затем уведомление об успехе
    и три доступных слота. Слота 18:30–19:00 нет.
    """
    page.goto("/")
    open_schedule_form(page)
    set_work_interval(page, "18:00", "20:00")
    page.get_by_label("Начало перерыва").fill("18:00")
    page.get_by_label("Окончание перерыва").fill("19:00")
    save_interval(page)
    expect(page.get_by_role("alert")).to_contain_text("быть внутри работы")

    page.get_by_label("Начало перерыва").fill("18:30")
    save_interval(page)
    expect(page.get_by_role("status")).to_contain_text("Слоты доступны для записи")
    for time_range in ("18:00 — 18:30", "19:00 — 19:30", "19:30 — 20:00"):
        expect(slot_row(page, time_range).get_by_role("link", name="Записать")).to_be_visible()
    expect(slot_row(page, "18:30 — 19:00")).to_have_count(0)
