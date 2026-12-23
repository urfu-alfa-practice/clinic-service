"""JSON API использует те же операции и правила, что и браузерный интерфейс."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Query, Response
from pydantic import BaseModel

from app.models import (
    Appointment,
    AppointmentCreate,
    Assignment,
    AssignmentCreate,
    CalendarDate,
    Clinic,
    Department,
    DepartmentCreate,
    DepartmentView,
    Doctor,
    EntityId,
    Hours,
    Patient,
    PatientCard,
    PatientCreate,
    Room,
    RoomCreate,
    Slot,
    VisitComplete,
    local_today,
)
from app.repository import ClinicRepository


class Error(BaseModel):
    detail: str


READ_ERRORS = {404: {"model": Error, "description": "Объект не найден"}}
WRITE_ERRORS = {
    **READ_ERRORS,
    403: {"model": Error, "description": "Запрос с другого сайта"},
    409: {"model": Error, "description": "Конфликт с текущими данными"},
}
CREATE_RESPONSES = {
    **WRITE_ERRORS,
    201: {
        "headers": {
            "Location": {
                "description": "Адрес созданного объекта",
                "required": True,
                "schema": {"type": "string", "format": "uri-reference"},
            }
        }
    },
}


def create_api_router(repository: ClinicRepository) -> APIRouter:
    router = APIRouter(prefix="/api")

    @router.get("/clinics", tags=["Расписание"], summary="Поликлиники")
    def list_clinics() -> list[Clinic]:
        return repository.list_clinics()

    @router.get("/doctors", tags=["Расписание"], summary="Врачи поликлиники")
    def list_doctors(clinic_id: EntityId) -> list[Doctor]:
        return repository.list_doctors(clinic_id)

    @router.get(
        "/slots", tags=["Расписание"], summary="Расписание на дату (по московскому времени)"
    )
    def list_slots(clinic_id: EntityId, day: Annotated[date, Query(alias="date")]) -> list[Slot]:
        return repository.list_slots(clinic_id, day)

    @router.get("/patients", tags=["Пациенты"], summary="Пациенты")
    def list_patients() -> list[Patient]:
        return repository.list_patients()

    @router.post("/patients", status_code=201, tags=["Пациенты"], summary="Создать пациента")
    def create_patient(data: PatientCreate, response: Response) -> Patient:
        patient = repository.create_patient(data)
        response.headers["Location"] = f"/api/patients/{patient.id}"
        return patient

    @router.get("/patients/{patient_id}", tags=["Пациенты"], summary="Медицинская карта пациента")
    def patient_card(patient_id: EntityId) -> PatientCard:
        return PatientCard(
            patient=repository.get_patient(patient_id),
            appointments=repository.list_appointments(patient_id=patient_id),
            lab_results=repository.list_lab_results(patient_id),
        )

    @router.get("/appointments", tags=["Приёмы"], summary="Все записи на приём")
    def list_appointments() -> list[Appointment]:
        return repository.list_appointments()

    @router.post("/appointments", status_code=201, tags=["Приёмы"], summary="Записать пациента")
    def book(data: AppointmentCreate, response: Response) -> Appointment:
        appointment = repository.book(data)
        response.headers["Location"] = f"/api/appointments/{appointment.id}"
        return appointment

    @router.get("/appointments/{appointment_id}", tags=["Приёмы"], summary="Карточка приёма")
    def get_appointment(appointment_id: EntityId) -> Appointment:
        return repository.get_appointment(appointment_id)

    @router.post(
        "/appointments/{appointment_id}/cancel", tags=["Приёмы"], summary="Отменить запись"
    )
    def cancel(appointment_id: EntityId) -> Appointment:
        return repository.cancel(appointment_id)

    @router.post(
        "/appointments/{appointment_id}/complete",
        tags=["Приёмы"],
        summary="Завершить приём с заметкой",
    )
    def complete(appointment_id: EntityId, data: VisitComplete) -> Appointment:
        return repository.complete(appointment_id, data)

    @router.get(
        "/clinics/{clinic_id}/hours",
        operation_id="getHours",
        tags=["Часы работы"],
        summary="Получить часы работы по МСК",
        responses=READ_ERRORS,
    )
    def get_hours(clinic_id: EntityId) -> Hours:
        return repository.get_hours(clinic_id)

    @router.put(
        "/clinics/{clinic_id}/hours",
        operation_id="setHours",
        tags=["Часы работы"],
        summary="Задать ежедневные часы работы по МСК",
        responses=WRITE_ERRORS,
    )
    def set_hours(clinic_id: EntityId, data: Hours) -> Hours:
        return repository.set_hours(clinic_id, data)

    @router.get(
        "/clinics/{clinic_id}/departments",
        operation_id="listDepartments",
        tags=["Отделения"],
        summary="Список отделений поликлиники",
        responses=READ_ERRORS,
    )
    def list_departments(clinic_id: EntityId) -> list[Department]:
        return repository.list_departments(clinic_id)

    @router.post(
        "/clinics/{clinic_id}/departments",
        operation_id="createDepartment",
        tags=["Отделения"],
        summary="Создать отделение",
        status_code=201,
        responses=CREATE_RESPONSES,
    )
    def create_department(
        clinic_id: EntityId, data: DepartmentCreate, response: Response
    ) -> Department:
        department = repository.create_department(clinic_id, data)
        response.headers["Location"] = f"/api/departments/{department.id}"
        return department

    @router.get(
        "/departments/{department_id}",
        operation_id="getDepartment",
        tags=["Отделения"],
        summary="Кабинеты и врачи на дату по МСК",
        responses=READ_ERRORS,
    )
    def get_department(
        department_id: EntityId,
        day: Annotated[CalendarDate, Query(alias="date", default_factory=local_today)],
    ) -> DepartmentView:
        return repository.get_department(department_id, day)

    @router.post(
        "/departments/{department_id}/rooms",
        operation_id="createRoom",
        tags=["Кабинеты"],
        summary="Добавить кабинет со специализациями",
        status_code=201,
        responses=CREATE_RESPONSES,
    )
    def create_room(department_id: EntityId, data: RoomCreate, response: Response) -> Room:
        room = repository.create_room(department_id, data)
        response.headers["Location"] = f"/api/rooms/{room.id}"
        return room

    @router.get(
        "/rooms/{room_id}",
        operation_id="getRoom",
        tags=["Кабинеты"],
        summary="Получить кабинет",
        responses=READ_ERRORS,
    )
    def get_room(room_id: EntityId) -> Room:
        return repository.get_room(room_id)

    @router.post(
        "/rooms/{room_id}/assignments",
        operation_id="assignSlot",
        tags=["Назначения"],
        summary="Назначить врача в кабинет на один слот",
        status_code=201,
        responses=CREATE_RESPONSES,
    )
    def assign_slot(room_id: EntityId, data: AssignmentCreate, response: Response) -> Assignment:
        assignment = repository.assign_slot(room_id, data.slot_id)
        response.headers["Location"] = f"/api/assignments/{assignment.slot_id}"
        return assignment

    @router.get(
        "/assignments/{slot_id}",
        operation_id="getAssignment",
        tags=["Назначения"],
        summary="Получить назначение по слоту",
        responses=READ_ERRORS,
    )
    def get_assignment(slot_id: EntityId) -> Assignment:
        return repository.get_assignment(slot_id)

    return router
