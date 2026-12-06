"""Самопроверка бота: тест-кейсы TC-1..TC-3 (черновая ветка, не для master)."""

from playwright.sync_api import Page, expect


def test_tc1_main_page_button(server: str, page: Page) -> None:
    """TC-1, позитивный: на главной странице видна кнопка «Новый пациент»."""
    page.goto("/")
    expect(page.get_by_role("link", name="Новый пациент")).to_be_visible()


def test_tc2_invalid_phone_error(server: str, page: Page) -> None:
    """TC-2, негативный: телефон «не телефон» даёт понятную ошибку и сохраняет ФИО."""
    page.goto("/patients/new")
    page.get_by_label("Фамилия, имя и отчество").fill("Тестов Тест")
    page.get_by_label("Дата рождения").fill("1990-05-12")
    page.get_by_label("Телефон").fill("не телефон")
    page.get_by_role("button", name="Создать медицинскую карту").click()
    message = "Укажите от 7 до 15 цифр; допустимы +, пробелы, скобки и дефисы."
    expect(page.get_by_text(message)).to_be_visible()
    expect(page.get_by_label("Фамилия, имя и отчество")).to_have_value("Тестов Тест")


def test_tc3_max_phone_accepted(server: str, page: Page) -> None:
    """TC-3, граничный: телефон из 15 цифр (верхняя граница) принимается."""
    page.goto("/patients/new")
    page.get_by_label("Фамилия, имя и отчество").fill("Граница Тест")
    page.get_by_label("Дата рождения").fill("1990-05-12")
    page.get_by_label("Телефон").fill("123456789012345")
    page.get_by_role("button", name="Создать медицинскую карту").click()
    expect(page.get_by_text("Пациент добавлен.")).to_be_visible()
