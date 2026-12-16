"""Общие модели и правила ввода для API, HTML-форм и хранилища."""

from datetime import UTC, date, datetime, time, timedelta, timezone
from enum import StrEnum
from typing import Annotated

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    computed_field,
    field_validator,
)

LOCAL_TIMEZONE = timezone(timedelta(hours=3), name="МСК")
NAME_MAX_LENGTH = 120
NOTE_MAX_LENGTH = 4000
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


class ScheduleCreate(InputModel):
    clinic_id: EntityId
    doctor_id: EntityId
    date: date
    work_start: time
    work_end: time
    break_start: time | None = None
    break_end: time | None = Field(default=None, validate_default=True)

    @field_validator("date")
    @classmethod
    def validate_schedule_date(cls, value: date) -> date:
        if value < local_today():
            raise ValueError("Нельзя создавать расписание на прошедшую дату.")
        return value

    @field_validator("work_start", "work_end", "break_start", "break_end")
    @classmethod
    def validate_time_step(cls, value: time | None) -> time | None:
        if value is not None and (value.minute % 30 != 0 or value.second or value.microsecond):
            raise ValueError("Время должно быть кратно 30 минутам.")
        return value

    @field_validator("work_start")
    @classmethod
    def validate_start_not_in_past(cls, value: time, info: ValidationInfo) -> time:
        schedule_date = info.data.get("date")
        if schedule_date == local_today():
            start = datetime.combine(schedule_date, value, LOCAL_TIMEZONE)
            if start <= datetime.now(LOCAL_TIMEZONE):
                raise ValueError(
                    "Для сегодняшней даты начало рабочего интервала должно быть в будущем."
                )
        return value

    @field_validator("work_end")
    @classmethod
    def validate_work_end(cls, value: time, info: ValidationInfo) -> time:
        work_start = info.data.get("work_start")
        if work_start is not None and work_start >= value:
            raise ValueError("Окончание рабочего интервала должно быть позже начала.")
        return value

    @field_validator("break_end")
    @classmethod
    def validate_break(cls, value: time | None, info: ValidationInfo) -> time | None:
        break_start = info.data.get("break_start")
        if (break_start is None) != (value is None):
            raise ValueError("Укажите обе границы перерыва или оставьте оба поля пустыми.")
        work_start = info.data.get("work_start")
        work_end = info.data.get("work_end")
        if (
            value is not None
            and break_start is not None
            and (
                work_start is None
                or work_end is None
                or not work_start < break_start < value < work_end
            )
        ):
            raise ValueError(
                "Перерыв должен иметь ненулевую длительность и находиться строго внутри "
                "рабочего интервала."
            )
        return value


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
