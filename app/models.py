"""Общие модели и правила ввода для API, HTML-форм и хранилища."""

from datetime import UTC, date, datetime, time, timedelta, timezone
from enum import StrEnum
from typing import Annotated

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    computed_field,
    field_validator,
    model_validator,
)

LOCAL_TIMEZONE = timezone(timedelta(hours=3), name="МСК")
NAME_MAX_LENGTH = 120
NOTE_MAX_LENGTH = 4000
SLOT_MINUTES = 30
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


def _aligned_to_slots(value: time) -> bool:
    return value.second == 0 and value.microsecond == 0 and value.minute % SLOT_MINUTES == 0


class ScheduleCreate(InputModel):
    """Рабочий интервал врача, из которого создаются получасовые слоты."""

    clinic_id: EntityId
    doctor_id: EntityId
    day: date = Field(alias="date")
    starts_at: time
    ends_at: time
    break_starts_at: time | None = None
    break_ends_at: time | None = None

    @field_validator("starts_at", "ends_at")
    @classmethod
    def validate_interval_step(cls, value: time) -> time:
        if not _aligned_to_slots(value):
            raise ValueError(
                "Границы рабочего интервала должны быть кратны 30 минутам, например 09:00 или 09:30."
            )
        return value

    @field_validator("break_starts_at", "break_ends_at")
    @classmethod
    def validate_break_step(cls, value: time | None) -> time | None:
        if value is not None and not _aligned_to_slots(value):
            raise ValueError(
                "Границы перерыва должны быть кратны 30 минутам, например 10:00 или 10:30."
            )
        return value

    @field_validator("day")
    @classmethod
    def validate_day(cls, value: date) -> date:
        if value < local_today():
            raise ValueError("Дата не может быть в прошлом. Выберите сегодняшнюю или будущую дату.")
        return value

    @model_validator(mode="after")
    def validate_bounds(self) -> "ScheduleCreate":
        if self.ends_at == self.starts_at:
            raise ValueError("Длительность рабочего интервала должна быть больше нуля.")
        if self.ends_at < self.starts_at:
            raise ValueError(
                "Интервал не может переходить через полночь: окончание должно быть позже "
                "начала в тот же день."
            )
        if self.interval_start <= datetime.now(LOCAL_TIMEZONE):
            raise ValueError("Начало интервала уже прошло. Выберите более позднее время.")
        has_break_start = self.break_starts_at is not None
        has_break_end = self.break_ends_at is not None
        if has_break_start != has_break_end:
            raise ValueError("Укажите начало и окончание перерыва или оставьте оба поля пустыми.")
        if self.break_starts_at is not None and self.break_ends_at is not None:
            if self.break_ends_at <= self.break_starts_at:
                raise ValueError("Перерыв должен начинаться раньше, чем заканчиваться.")
            if not (self.starts_at < self.break_starts_at and self.break_ends_at < self.ends_at):
                raise ValueError(
                    "Перерыв должен находиться внутри рабочего интервала, "
                    "например 10:00–10:30 при интервале 09:00–11:00."
                )
        return self

    @property
    def interval_start(self) -> datetime:
        return datetime.combine(self.day, self.starts_at, LOCAL_TIMEZONE)

    @property
    def interval_end(self) -> datetime:
        return datetime.combine(self.day, self.ends_at, LOCAL_TIMEZONE)

    def slot_starts(self) -> list[datetime]:
        """Начала слотов по 30 минут, кроме времени перерыва."""
        if self.break_starts_at is None or self.break_ends_at is None:
            break_bounds = None
        else:
            break_bounds = (
                datetime.combine(self.day, self.break_starts_at, LOCAL_TIMEZONE),
                datetime.combine(self.day, self.break_ends_at, LOCAL_TIMEZONE),
            )
        starts = []
        current = self.interval_start
        while current < self.interval_end:
            if break_bounds is None or not (break_bounds[0] <= current < break_bounds[1]):
                starts.append(current)
            current += timedelta(minutes=SLOT_MINUTES)
        return starts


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
