# Задание 1. Управление расписанием врача

Добавлена страница «Управление расписанием»: регистратор выбирает поликлинику,
врача этой поликлиники, дату, рабочий интервал и необязательный перерыв.
Интервал автоматически делится на получасовые слоты. Перерыв исключается,
пересечения с существующими слотами врача запрещены, существующие записи
пациентов не меняются.

Фича описана и реализована по OpenSpec SDD:

- `openspec/changes/add-schedule-management/proposal.md` — зачем и что меняется;
- `openspec/changes/add-schedule-management/specs/schedule-management/spec.md` — требования и сценарии;
- `openspec/changes/add-schedule-management/design.md` — технические решения;
- `openspec/changes/add-schedule-management/tasks.md` — план и статус работ.

Промпты, с которыми выполнялась задача, находятся в [prompts.md](prompts.md).

## Запуск

```powershell
.\.venv\Scripts\python.exe -m app --demo
```

Откройте http://127.0.0.1:8000/schedule/manage или нажмите «Управление расписанием»
в меню.

## Скриншоты

### Форма управления расписанием

![Форма управления расписанием](01-schedule-management.png)

### Созданные слоты в расписании

![Созданные слоты в расписании](02-schedule-created.png)

### Понятная ошибка при пересечении

![Ошибка пересечения](03-schedule-error.png)

## Проверки

```powershell
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m ruff format --check .
```
