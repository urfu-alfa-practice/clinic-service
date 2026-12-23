"""Общие модели и правила ввода для API, HTML-форм и хранилища."""

from datetime import UTC, date, datetime, time, timedelta, timezone
from enum import StrEnum
from typing import Annotated

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    computed_field,
    field_validator,
    model_validator,
)

LOCAL_TIMEZONE = timezone(timedelta(hours=3), name="МСК")
NAME_MAX_LENGTH = 120
NOTE_MAX_LENGTH = 4000
SLOT_DURATION = timedelta(minutes=30)
SCHEDULE_START_IN_PAST = "Рабочий интервал должен начинаться в будущем."
EntityId = Annotated[int, Field(ge=1, le=2**63 - 1)]


def local_today() -> date:
    return datetime.now(LOCAL_TIMEZONE).date()


class InputModel(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    @field_validator("*", mode="before")
    @classmethod
    def reject_null_character(cls, value: object) -> object:
        if isinstance(value, str) and "\x00" in value:
            raise ValueError("Нулевой символ в тексте недопустим.")
        return value


class PatientCreate(InputModel):
    full_name: str = Field(min_length=1, max_length=NAME_MAX_LENGTH)
    birth_date: date
    phone: str = Field(default="", max_length=30)

    @field_validator("birth_date")
    @classmethod
    def validate_birth_date(cls, value: date) -> date:
        if value > local_today():
            raise ValueError("Дата рождения не может быть в будущем.")
        return value

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str) -> str:
        if value and (
            any(char not in "+0123456789 ()-" for char in value)
            or not 7 <= sum(char.isdigit() for char in value) <= 15
        ):
            raise ValueError("Укажите от 7 до 15 цифр; допустимы +, пробелы, скобки и дефисы.")
        return value


class Patient(PatientCreate):
    id: EntityId
    created_at: datetime


class Clinic(BaseModel):
    id: EntityId
    name: str
    address: str


class Doctor(BaseModel):
    id: EntityId
    clinic_id: EntityId
    full_name: str
    specialty: str


class ScheduleIntervalCreate(InputModel):
    clinic_id: EntityId
    doctor_id: EntityId
    day: date = Field(alias="date")
    start_time: time
    end_time: time
    break_start: time | None = None
    break_end: time | None = None

    @field_validator("day", mode="before")
    @classmethod
    def parse_day(cls, value: object) -> date:
        if type(value) is date:
            return value
        if isinstance(value, str):
            try:
                day = date.fromisoformat(value)
            except ValueError:
                pass
            else:
                if day.isoformat() == value:
                    return day
        raise ValueError("Укажите существующую дату.")

    @field_validator("start_time", "end_time", "break_start", "break_end", mode="before")
    @classmethod
    def parse_time(cls, value: object) -> time | None:
        if value is None or isinstance(value, time):
            return value
        if isinstance(value, str):
            try:
                boundary = time.fromisoformat(value)
            except ValueError:
                pass
            else:
                if boundary.isoformat(timespec="minutes") == value and len(value) == 5:
                    return boundary
        raise ValueError("Укажите время в формате ЧЧ:ММ.")

    @field_validator("break_start", "break_end", mode="before")
    @classmethod
    def empty_break_time(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("start_time", "end_time", "break_start", "break_end")
    @classmethod
    def validate_step(cls, value: time | None) -> time | None:
        if value is not None and (
            value.minute not in (0, 30) or value.second or value.microsecond or value.tzinfo
        ):
            raise ValueError("Выберите границу получаса — :00 или :30.")
        return value

    @model_validator(mode="after")
    def validate_interval(self) -> "ScheduleIntervalCreate":
        if self.start_time >= self.end_time:
            raise ValueError("Окончание должно быть позже начала в пределах одной даты.")
        if self.break_start is not None and self.break_end is not None:
            if not self.start_time < self.break_start < self.break_end < self.end_time:
                raise ValueError(
                    "Перерыв должен начинаться и заканчиваться внутри рабочего интервала."
                )
        elif self.break_start is not None or self.break_end is not None:
            raise ValueError("Укажите и начало, и окончание перерыва.")
        if self.starts_at <= datetime.now(LOCAL_TIMEZONE):
            raise ValueError(SCHEDULE_START_IN_PAST)
        return self

    @property
    def starts_at(self) -> datetime:
        return datetime.combine(self.day, self.start_time, LOCAL_TIMEZONE)

    @property
    def ends_at(self) -> datetime:
        return datetime.combine(self.day, self.end_time, LOCAL_TIMEZONE)

    def slot_bounds(self) -> list[tuple[datetime, datetime]]:
        sections = [(self.starts_at, self.ends_at)]
        if self.break_start is not None and self.break_end is not None:
            sections = [
                (self.starts_at, datetime.combine(self.day, self.break_start, LOCAL_TIMEZONE)),
                (datetime.combine(self.day, self.break_end, LOCAL_TIMEZONE), self.ends_at),
            ]
        slots = []
        for start, end in sections:
            while start < end:
                next_start = start + SLOT_DURATION
                slots.append((start, next_start))
                start = next_start
        return slots


class Slot(BaseModel):
    id: EntityId
    doctor_id: EntityId
    doctor_name: str
    specialty: str
    clinic_id: EntityId
    clinic_name: str
    starts_at: datetime
    ends_at: datetime
    appointment_id: EntityId | None = None

    @computed_field
    @property
    def is_available(self) -> bool:
        return self.appointment_id is None and self.starts_at > datetime.now(UTC)


class AppointmentStatus(StrEnum):
    SCHEDULED = "scheduled"
    COMPLETED = "completed"
    CANCELLED = "cancelled"

    @property
    def label(self) -> str:
        return {
            self.SCHEDULED: "Запланирован",
            self.COMPLETED: "Завершён",
            self.CANCELLED: "Отменён",
        }[self]


class AppointmentCreate(InputModel):
    slot_id: EntityId
    patient_id: EntityId


class VisitComplete(InputModel):
    note: str = Field(min_length=1, max_length=NOTE_MAX_LENGTH)


class Appointment(BaseModel):
    id: EntityId
    slot_id: EntityId
    patient_id: EntityId
    patient_name: str
    doctor_name: str
    specialty: str
    clinic_id: EntityId
    clinic_name: str
    starts_at: datetime
    ends_at: datetime
    status: AppointmentStatus
    note: str
    created_at: datetime
    completed_at: datetime | None


class LabResult(BaseModel):
    id: EntityId
    patient_id: EntityId
    study_name: str
    result: str
    received_at: datetime


class PatientCard(BaseModel):
    patient: Patient
    appointments: list[Appointment]
    lab_results: list[LabResult]


WORKING_TIME_ERROR = "Укажите время в формате ЧЧ:ММ с шагом 30 минут."
ROOM_NUMBER_MAX_LENGTH = 20
ID_ERROR = "Идентификатор должен быть положительным числом."


def validate_api_id(value: object) -> int:
    if isinstance(value, bool):
        raise ValueError(ID_ERROR)
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.isascii() and value.isdigit():
        number = int(value)
    else:
        raise ValueError(ID_ERROR)
    if not 1 <= number <= 2**63 - 1:
        raise ValueError(ID_ERROR)
    return number


ApiEntityId = Annotated[int, BeforeValidator(validate_api_id), Field(ge=1, le=2**63 - 1)]


def parse_working_time(value: object) -> str:
    if isinstance(value, str):
        text = value.strip()
        if (
            len(text) == 5
            and text[2] == ":"
            and text[:2].isascii()
            and text[:2].isdigit()
            and text[3:] in {"00", "30"}
            and 0 <= int(text[:2]) <= 23
        ):
            return text
    raise ValueError(WORKING_TIME_ERROR)


class WorkingDay(InputModel):
    weekday: int = Field(ge=1, le=7)
    opens_at: str
    closes_at: str

    @field_validator("opens_at", "closes_at", mode="before")
    @classmethod
    def validate_boundary(cls, value: object) -> str:
        return parse_working_time(value)

    @model_validator(mode="after")
    def validate_order(self) -> "WorkingDay":
        if self.opens_at >= self.closes_at:
            raise ValueError("Время закрытия должно быть позже времени открытия.")
        return self


class WorkingHoursUpdate(InputModel):
    days: list[WorkingDay] = Field(min_length=1, max_length=7)

    @field_validator("days", mode="before")
    @classmethod
    def validate_not_empty(cls, value: object) -> object:
        if isinstance(value, list) and not value:
            raise ValueError("Укажите хотя бы один рабочий день.")
        return value

    @field_validator("days")
    @classmethod
    def validate_unique_weekdays(cls, value: list[WorkingDay]) -> list[WorkingDay]:
        seen: set[int] = set()
        for day in value:
            if day.weekday in seen:
                raise ValueError("День недели указан дважды.")
            seen.add(day.weekday)
        return value


class WorkingHours(BaseModel):
    clinic_id: EntityId
    days: list[WorkingDay]


class DepartmentCreate(InputModel):
    name: str = Field(min_length=1, max_length=NAME_MAX_LENGTH)

    @field_validator("name", mode="before")
    @classmethod
    def validate_name(cls, value: object) -> object:
        if isinstance(value, str):
            text = value.strip()
            if "\x00" in text:
                raise ValueError("Нулевой символ в тексте недопустим.")
            if not 1 <= len(text) <= NAME_MAX_LENGTH:
                raise ValueError(
                    f"Название отделения должно содержать от 1 до {NAME_MAX_LENGTH} символов."
                )
            return text
        return value


class Department(BaseModel):
    id: EntityId
    clinic_id: EntityId
    name: str
    created_at: datetime


class RoomCreate(InputModel):
    number: str = Field(min_length=1, max_length=ROOM_NUMBER_MAX_LENGTH)
    specialties: list[Annotated[str, Field(min_length=1, max_length=NAME_MAX_LENGTH)]] = Field(
        min_length=1
    )

    @field_validator("number", mode="before")
    @classmethod
    def validate_number(cls, value: object) -> object:
        if isinstance(value, str):
            text = value.strip()
            if "\x00" in text:
                raise ValueError("Нулевой символ в тексте недопустим.")
            if not 1 <= len(text) <= ROOM_NUMBER_MAX_LENGTH:
                raise ValueError(
                    f"Номер кабинета должен содержать от 1 до {ROOM_NUMBER_MAX_LENGTH} символов."
                )
            return text
        return value

    @field_validator("specialties", mode="before")
    @classmethod
    def validate_specialties(cls, value: object) -> object:
        if not isinstance(value, list):
            return value
        if not value:
            raise ValueError("Укажите хотя бы одну специализацию кабинета.")
        result: list[object] = []
        seen: set[str] = set()
        for item in value:
            if isinstance(item, str):
                text = item.strip()
                if "\x00" in text:
                    raise ValueError("Нулевой символ в тексте недопустим.")
                if not 1 <= len(text) <= NAME_MAX_LENGTH:
                    raise ValueError(
                        f"Название специализации должно содержать от 1 до {NAME_MAX_LENGTH} символов."
                    )
                key = text.casefold()
                if key in seen:
                    raise ValueError("Специализация кабинета указана дважды.")
                seen.add(key)
                result.append(text)
            else:
                result.append(item)
        return result


class Room(BaseModel):
    id: EntityId
    department_id: EntityId
    number: str
    specialties: list[str]
    created_at: datetime


class Assignment(BaseModel):
    id: EntityId
    room_id: EntityId
    slot_id: EntityId
    doctor_id: EntityId
    doctor_name: str
    doctor_specialty: str
    starts_at: datetime
    ends_at: datetime
    local_date: date
    created_at: datetime


class RoomDetail(Room):
    assignments: list[Assignment]


class DepartmentDetail(Department):
    rooms: list[RoomDetail]


class AssignDoctor(InputModel):
    doctor_id: ApiEntityId
    slot_id: ApiEntityId
