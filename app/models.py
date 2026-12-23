"""Общие модели и правила ввода для API, HTML-форм и хранилища."""

import re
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


def check_day_format(value: object) -> date | str:
    """Проверяем формат, а существование даты проверит Pydantic."""
    if type(value) is date:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return value
    raise ValueError("Укажите существующую дату.")


ScheduleDate = Annotated[date, BeforeValidator(check_day_format)]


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


ClockTime = Annotated[str, Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")]
Name = Annotated[str, Field(min_length=1, max_length=NAME_MAX_LENGTH)]


def minutes_since_midnight(value: str) -> int:
    boundary = time.fromisoformat(value)
    return boundary.hour * 60 + boundary.minute


def clock_time(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


class Hours(InputModel):
    model_config = ConfigDict(str_strip_whitespace=False)

    opens_at: ClockTime = Field(examples=["09:00"])
    closes_at: ClockTime = Field(examples=["15:00"])

    @model_validator(mode="after")
    def validate_order(self) -> "Hours":
        if self.opens_at >= self.closes_at:
            raise ValueError("Закрытие должно быть позже открытия.")
        return self

    def covers(self, start: datetime, end: datetime) -> bool:
        day = start.astimezone(LOCAL_TIMEZONE).date()
        opening = datetime.combine(day, time.fromisoformat(self.opens_at), LOCAL_TIMEZONE)
        closing = datetime.combine(day, time.fromisoformat(self.closes_at), LOCAL_TIMEZONE)
        return opening <= start and end <= closing


class DepartmentCreate(InputModel):
    name: Name = Field(examples=["Консультативное"])


class Department(DepartmentCreate):
    id: EntityId
    clinic_id: EntityId


class ClinicDepartments(BaseModel):
    clinic_id: EntityId
    hours: Hours
    departments: list[Department]


class RoomCreate(InputModel):
    number: str = Field(min_length=1, max_length=20, examples=["101"])
    specialties: list[Name] = Field(
        min_length=1,
        examples=[["Терапевт", "Кардиолог"]],
        json_schema_extra={"uniqueItems": True},
    )

    @field_validator("specialties")
    @classmethod
    def validate_specialties(cls, values: list[str]) -> list[str]:
        if any("\x00" in item for item in values):
            raise ValueError("Нулевой символ в тексте недопустим.")
        if len({item.casefold() for item in values}) != len(values):
            raise ValueError("Специализации кабинета не должны повторяться.")
        return values


class Room(RoomCreate):
    id: EntityId
    department_id: EntityId


class AssignmentCreate(InputModel):
    slot_id: EntityId = Field(strict=True, examples=[13])


class Assignment(BaseModel):
    slot_id: EntityId
    room_id: EntityId
    doctor_id: EntityId
    doctor_name: str
    specialty: str
    starts_at: datetime
    ends_at: datetime


class RoomView(Room):
    assignments: list[Assignment]


class DepartmentView(Department):
    day: date = Field(alias="date")
    rooms: list[RoomView]


class Error(BaseModel):
    detail: str


class ScheduleIntervalCreate(InputModel):
    clinic_id: EntityId
    doctor_id: EntityId
    day: ScheduleDate = Field(alias="date")
    start_time: time
    end_time: time
    break_start: time | None = None
    break_end: time | None = None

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

    def fits_schedule_grid(self) -> bool:
        start = self.starts_at.astimezone(LOCAL_TIMEZONE)
        end = self.ends_at.astimezone(LOCAL_TIMEZONE)
        return (
            start.date() == end.date()
            and end - start == SLOT_DURATION
            and start.minute in (0, 30)
            and start.second == start.microsecond == 0
        )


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
