"""Разбор тест-кейсов из body issue: какие блоки TC заполнены, какие поля пропущены.

Используется workflow-ом qa-check; путь до файла с текстом issue передаётся аргументом.
"""

import re
import sys

FIELDS = (
    "Название",
    "Тип",
    "Предусловие и данные",
    "Шаги",
    "Ожидаемый результат",
    "Источник правила",
)


def parse(path: str) -> list[str]:
    """Возвращает по строке на кейс TC-1..TC-3: заполнен, не найден или список пропусков."""
    with open(path, encoding="utf-8") as handle:
        body = handle.read()
    report = []
    for number in (1, 2, 3):
        match = re.search(rf"ID:\s*TC-{number}\b(.*?)(?=\nID:\s*TC-|\Z)", body, re.S)
        if match is None:
            report.append(f"TC-{number}: блок не найден в issue")
            continue
        missing = [field for field in FIELDS if not re.search(rf"{field}:\s*\S", match.group(1))]
        if missing:
            report.append(f"TC-{number}: не заполнены поля — {', '.join(missing)}")
        else:
            report.append(f"TC-{number}: заполнен")
    return report


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("использование: qa_collect.py <issue.md>", file=sys.stderr)
        raise SystemExit(2)
    for line in parse(sys.argv[1]):
        print(line)
