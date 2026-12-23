"""JSON API использует те же операции и правила, что и браузерный интерфейс."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Query, Response
from pydantic import BaseModel

from app.models import (
    Appointment,
    AppointmentCreate,
    CalendarDay,
    Clinic,
    Department,
    DepartmentCreate,
    DepartmentDetails,
    Doctor,
    EntityId,
    Patient,
    PatientCard,
    PatientCreate,
    Room,
    RoomAssignment,
    RoomAssignmentCreate,
    RoomCreate,
    Slot,
    VisitComplete,
    WorkingHours,
    WorkingHoursInput,
    local_today,
)
from app.repository import ClinicRepository


class DepartmentError(BaseModel):
    detail: str


DEPARTMENT_TAGS = ["Отделения"]
DEPARTMENT_NOT_FOUND = {404: {"model": DepartmentError, "description": "Сущность не найдена"}}
DEPARTMENT_CONFLICT = {
    **DEPARTMENT_NOT_FOUND,
    409: {"model": DepartmentError, "description": "Конфликт с текущим состоянием"},
}
DEPARTMENT_CREATED = {
    **DEPARTMENT_CONFLICT,
    201: {
        "headers": {"Location": {"schema": {"type": "string", "format": "uri-reference"}}},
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

    @router.get(
        "/clinics/{clinic_id}/working-hours",
        tags=DEPARTMENT_TAGS,
        operation_id="getClinicWorkingHours",
        summary="Получить рабочие часы поликлиники",
        responses=DEPARTMENT_NOT_FOUND,
    )
    def get_working_hours(clinic_id: EntityId) -> WorkingHours:
        return repository.get_working_hours(clinic_id)

    @router.put(
        "/clinics/{clinic_id}/working-hours",
        tags=DEPARTMENT_TAGS,
        operation_id="setClinicWorkingHours",
        summary="Задать рабочие часы поликлиники",
        responses=DEPARTMENT_CONFLICT,
    )
    def set_working_hours(clinic_id: EntityId, data: WorkingHoursInput) -> WorkingHours:
        return repository.set_working_hours(clinic_id, data)

    @router.get(
        "/clinics/{clinic_id}/departments",
        tags=DEPARTMENT_TAGS,
        operation_id="listDepartments",
        summary="Получить список отделений поликлиники",
        responses=DEPARTMENT_NOT_FOUND,
    )
    def list_departments(clinic_id: EntityId) -> list[Department]:
        return repository.list_departments(clinic_id)

    @router.post(
        "/clinics/{clinic_id}/departments",
        status_code=201,
        tags=DEPARTMENT_TAGS,
        operation_id="createDepartment",
        summary="Добавить отделение в поликлинику",
        responses=DEPARTMENT_CREATED,
    )
    def create_department(
        clinic_id: EntityId, data: DepartmentCreate, response: Response
    ) -> Department:
        department = repository.create_department(clinic_id, data)
        response.headers["Location"] = f"/api/departments/{department.id}"
        return department

    @router.get(
        "/departments/{department_id}",
        tags=DEPARTMENT_TAGS,
        operation_id="getDepartment",
        summary="Получить отделение с кабинетами и назначениями на дату",
        responses=DEPARTMENT_NOT_FOUND,
    )
    def get_department(
        department_id: EntityId, day: Annotated[CalendarDay | None, Query(alias="date")] = None
    ) -> DepartmentDetails:
        return repository.get_department(department_id, day or local_today())

    @router.post(
        "/departments/{department_id}/rooms",
        status_code=201,
        tags=DEPARTMENT_TAGS,
        operation_id="createRoom",
        summary="Добавить кабинет со специализациями",
        responses=DEPARTMENT_CREATED,
    )
    def create_room(department_id: EntityId, data: RoomCreate, response: Response) -> Room:
        room = repository.create_room(department_id, data)
        response.headers["Location"] = f"/api/departments/{department_id}/rooms/{room.id}"
        return room

    @router.get(
        "/departments/{department_id}/rooms/{room_id}",
        tags=DEPARTMENT_TAGS,
        operation_id="getRoom",
        summary="Получить кабинет и его специализации",
        responses=DEPARTMENT_NOT_FOUND,
    )
    def get_room(department_id: EntityId, room_id: EntityId) -> Room:
        return repository.get_room(department_id, room_id)

    @router.post(
        "/departments/{department_id}/rooms/{room_id}/assignments",
        status_code=201,
        tags=DEPARTMENT_TAGS,
        operation_id="assignRoomSlot",
        summary="Назначить существующий слот врача в кабинет",
        responses=DEPARTMENT_CREATED,
    )
    def assign_room_slot(
        department_id: EntityId, room_id: EntityId, data: RoomAssignmentCreate, response: Response
    ) -> RoomAssignment:
        assignment = repository.assign_room_slot(department_id, room_id, data.slot_id)
        response.headers["Location"] = (
            f"/api/departments/{department_id}/rooms/{room_id}/assignments/{assignment.slot_id}"
        )
        return assignment

    @router.get(
        "/departments/{department_id}/rooms/{room_id}/assignments/{slot_id}",
        tags=DEPARTMENT_TAGS,
        operation_id="getRoomAssignment",
        summary="Получить назначение слота в кабинет",
        responses=DEPARTMENT_NOT_FOUND,
    )
    def get_room_assignment(
        department_id: EntityId, room_id: EntityId, slot_id: EntityId
    ) -> RoomAssignment:
        return repository.get_room_assignment(department_id, room_id, slot_id)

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

    return router
