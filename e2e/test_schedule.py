from playwright.sync_api import Page, expect


def test_add_work_interval_from_schedule_management(server: str, page: Page) -> None:
    page.goto("/")
    page.get_by_role("link", name="Управление расписанием").click()
    clinic = page.get_by_label("Поликлиника", exact=True)
    clinic.select_option(index=1)
    page.get_by_role("button", name="Выбрать поликлинику").click()
    expect(clinic).to_have_value("2")

    doctor = page.get_by_label("Врач")
    doctor.select_option(index=1)
    page.get_by_label("Начало работы").fill("18:00")
    page.get_by_label("Окончание работы").fill("20:00")
    page.get_by_label("Начало перерыва").fill("18:30")
    page.get_by_label("Окончание перерыва").fill("19:30")
    page.get_by_role("button", name="Добавить рабочий интервал").click()

    expect(page.get_by_role("status")).to_contain_text("Слоты доступны для записи")
    for start in ("18:00", "19:30"):
        row = page.get_by_role("row").filter(has_text=start)
        expect(row.get_by_role("link", name="Записать")).to_be_visible()
    for start in ("18:30", "19:00"):
        expect(page.get_by_role("row").filter(has_text=f"{start} —")).to_have_count(0)
