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
SLOT_MINUTES = 30
EntityId = Annotated[int, Field(ge=1, le=2**63 - 1)]


def local_today() -> date:
    return datetime.now(LOCAL_TIMEZONE).date()


def validate_half_hour(value: time) -> time:
    """Расписание раскладывается на получасовые слоты, поэтому время кратно 30 минутам."""
    if value.second or value.microsecond:
        raise ValueError("Укажите время без секунд.")
    if value.minute % SLOT_MINUTES:
        raise ValueError(f"Время должно быть кратно {SLOT_MINUTES} минутам.")
    return value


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
    """Рабочий интервал врача, который раскладывается на получасовые слоты."""

    # Проверяем и значения по умолчанию: иначе перерыв только с началом не отклонится.
    model_config = ConfigDict(validate_default=True)

    clinic_id: EntityId
    doctor_id: EntityId
    day: date
    work_start: time
    work_end: time
    break_start: time | None = None
    break_end: time | None = None

    @field_validator("break_start", "break_end", mode="before")
    @classmethod
    def empty_break_is_absent(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("day")
    @classmethod
    def validate_day(cls, value: date) -> date:
        if value < local_today():
            raise ValueError("Нельзя создать расписание на прошедшую дату.")
        return value

    @field_validator("work_start", "work_end")
    @classmethod
    def validate_work_time(cls, value: time) -> time:
        return validate_half_hour(value)

    @field_validator("work_end")
    @classmethod
    def validate_work_interval(cls, value: time, info: ValidationInfo) -> time:
        work_start = info.data.get("work_start")
        if work_start is not None and value <= work_start:
            raise ValueError("Окончание должно быть позже начала в пределах одной даты.")
        return value

    @field_validator("break_start")
    @classmethod
    def validate_break_start(cls, value: time | None, info: ValidationInfo) -> time | None:
        if value is None:
            return None
        validate_half_hour(value)
        work_start = info.data.get("work_start")
        work_end = info.data.get("work_end")
        if work_start is None or work_end is None:
            return value
        if not work_start <= value < work_end:
            raise ValueError("Перерыв должен находиться внутри рабочего интервала.")
        return value

    @field_validator("break_end")
    @classmethod
    def validate_break_end(cls, value: time | None, info: ValidationInfo) -> time | None:
        # Если начало перерыва не прошло проверку, его ошибка уже показана.
        if "break_start" not in info.data:
            return value
        break_start = info.data["break_start"]
        if value is None:
            if break_start is not None:
                raise ValueError("Укажите окончание перерыва или очистите начало.")
            return None
        validate_half_hour(value)
        if break_start is None:
            raise ValueError("Укажите начало перерыва.")
        if value <= break_start:
            raise ValueError("Окончание перерыва должно быть позже начала.")
        work_start = info.data.get("work_start")
        work_end = info.data.get("work_end")
        if work_start is None or work_end is None:
            return value
        if value > work_end:
            raise ValueError("Перерыв должен находиться внутри рабочего интервала.")
        if break_start <= work_start and value >= work_end:
            raise ValueError("В интервале не остаётся ни одного слота: перерыв занимает всё время.")
        return value

    def work_bounds(self) -> tuple[datetime, datetime]:
        """Рабочий интервал целиком, включая перерыв."""
        return (
            datetime.combine(self.day, self.work_start, LOCAL_TIMEZONE),
            datetime.combine(self.day, self.work_end, LOCAL_TIMEZONE),
        )

    def slot_bounds(self) -> list[tuple[datetime, datetime]]:
        """Получасовые границы в МСК; слоты, попавшие в перерыв, не создаются."""
        start, end = self.work_bounds()
        break_start = (
            datetime.combine(self.day, self.break_start, LOCAL_TIMEZONE)
            if self.break_start is not None
            else None
        )
        break_end = (
            datetime.combine(self.day, self.break_end, LOCAL_TIMEZONE)
            if self.break_end is not None
            else None
        )
        bounds = []
        current = start
        while current < end:
            slot_end = current + timedelta(minutes=SLOT_MINUTES)
            if break_start is None or slot_end <= break_start or current >= break_end:
                bounds.append((current, slot_end))
            current = slot_end
        return bounds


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
