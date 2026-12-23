"""JSON API использует те же операции и правила, что и браузерный интерфейс."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Query, Response
from pydantic import BaseModel

from app.models import (
    Appointment,
    AppointmentCreate,
    Clinic,
    Department,
    DepartmentCreate,
    DepartmentDetail,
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
    local_today,
)
from app.repository import ClinicRepository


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

    router.include_router(create_department_router(repository))
    return router


class ErrorResponse(BaseModel):
    detail: str


def create_department_router(repository: ClinicRepository) -> APIRouter:
    router = APIRouter(prefix="/clinics/{clinic_id}", tags=["Отделения"])
    department_path = "/departments/{department_id}"
    room_path = department_path + "/rooms/{room_id}"
    assignment_path = room_path + "/assignments"
    not_found = {404: {"model": ErrorResponse, "description": "Ресурс не найден"}}
    conflict = {409: {"model": ErrorResponse, "description": "Конфликт с текущими данными"}}
    created = {
        201: {
            "headers": {
                "Location": {
                    "required": True,
                    "schema": {"type": "string", "format": "uri-reference"},
                }
            }
        }
    }

    @router.get(
        "/working-hours",
        operation_id="getClinicWorkingHours",
        responses=not_found,
        summary="Получить недельный график работы поликлиники",
    )
    def get_working_hours(clinic_id: EntityId) -> WorkingHours:
        return repository.get_working_hours(clinic_id)

    @router.put(
        "/working-hours",
        operation_id="replaceClinicWorkingHours",
        responses=not_found | conflict,
        summary="Заменить недельный график работы поликлиники",
    )
    def replace_working_hours(clinic_id: EntityId, data: WorkingHours) -> WorkingHours:
        return repository.replace_working_hours(clinic_id, data)

    @router.get(
        "/departments",
        operation_id="listDepartments",
        responses=not_found,
        summary="Получить список отделений поликлиники",
    )
    def list_departments(clinic_id: EntityId) -> list[Department]:
        return repository.list_departments(clinic_id)

    @router.post(
        "/departments",
        operation_id="createDepartment",
        status_code=201,
        responses=created | not_found | conflict,
        summary="Создать отделение",
    )
    def create_department(
        clinic_id: EntityId, data: DepartmentCreate, response: Response
    ) -> Department:
        department = repository.create_department(clinic_id, data)
        response.headers["Location"] = f"/api/clinics/{clinic_id}/departments/{department.id}"
        return department

    @router.get(
        department_path,
        operation_id="getDepartment",
        responses=not_found,
        summary="Показать кабинеты и назначения отделения на дату по МСК",
    )
    def get_department(
        clinic_id: EntityId,
        department_id: EntityId,
        day: Annotated[date | None, Query(alias="date")] = None,
    ) -> DepartmentDetail:
        return repository.get_department(clinic_id, department_id, day or local_today())

    @router.post(
        department_path + "/rooms",
        operation_id="createRoom",
        status_code=201,
        responses=created | not_found | conflict,
        summary="Создать кабинет со специализациями",
    )
    def create_room(
        clinic_id: EntityId, department_id: EntityId, data: RoomCreate, response: Response
    ) -> Room:
        room = repository.create_room(clinic_id, department_id, data)
        department_url = f"/api/clinics/{clinic_id}/departments/{department_id}"
        response.headers["Location"] = f"{department_url}/rooms/{room.id}"
        return room

    @router.get(
        room_path,
        operation_id="getRoom",
        responses=not_found,
        summary="Получить карточку кабинета",
    )
    def get_room(clinic_id: EntityId, department_id: EntityId, room_id: EntityId) -> Room:
        return repository.get_room(clinic_id, department_id, room_id)

    @router.post(
        assignment_path,
        operation_id="assignRoomSlot",
        status_code=201,
        responses=created | not_found | conflict,
        summary="Назначить слот врача в кабинет",
    )
    def assign_room_slot(
        clinic_id: EntityId,
        department_id: EntityId,
        room_id: EntityId,
        data: RoomAssignmentCreate,
        response: Response,
    ) -> RoomAssignment:
        assignment = repository.assign_room_slot(clinic_id, department_id, room_id, data.slot_id)
        room_url = f"/api/clinics/{clinic_id}/departments/{department_id}/rooms/{room_id}"
        response.headers["Location"] = f"{room_url}/assignments/{assignment.slot_id}"
        return assignment

    @router.get(
        assignment_path + "/{slot_id}",
        operation_id="getRoomAssignment",
        responses=not_found,
        summary="Получить назначение слота в кабинете",
    )
    def get_room_assignment(
        clinic_id: EntityId, department_id: EntityId, room_id: EntityId, slot_id: EntityId
    ) -> RoomAssignment:
        return repository.get_room_assignment(clinic_id, department_id, room_id, slot_id)

    return router
