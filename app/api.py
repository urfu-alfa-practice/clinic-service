"""JSON API использует те же операции и правила, что и браузерный интерфейс."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Query, Response

from app.models import (
    Appointment,
    AppointmentCreate,
    Clinic,
    ClinicStructure,
    Department,
    DepartmentCreate,
    Doctor,
    EntityId,
    ErrorResponse,
    OpeningHours,
    OpeningHoursUpdate,
    Patient,
    PatientCard,
    PatientCreate,
    Room,
    RoomAssignment,
    RoomAssignmentCreate,
    RoomAssignmentRemoved,
    RoomCreate,
    Slot,
    VisitComplete,
)
from app.repository import ClinicRepository


def create_api_router(repository: ClinicRepository) -> APIRouter:
    router = APIRouter(prefix="/api")
    error_responses = {
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    }
    read_error_responses = {
        404: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    }

    @router.get(
        "/clinics/{clinic_id}/departments",
        operation_id="getClinicStructure",
        response_model=ClinicStructure,
        responses=read_error_responses,
        tags=["Структура поликлиники"],
        summary="Получить структуру поликлиники",
    )
    def get_clinic_structure(clinic_id: EntityId) -> ClinicStructure:
        return repository.get_clinic_structure(clinic_id)

    @router.post(
        "/clinics/{clinic_id}/departments",
        operation_id="addDepartment",
        status_code=201,
        response_model=Department,
        responses=error_responses,
        tags=["Структура поликлиники"],
        summary="Создать отделение",
    )
    def add_department(clinic_id: EntityId, data: DepartmentCreate) -> Department:
        return repository.create_department(clinic_id, data)

    @router.post(
        "/departments/{department_id}/rooms",
        operation_id="addRoom",
        status_code=201,
        response_model=Room,
        responses=error_responses,
        tags=["Структура поликлиники"],
        summary="Создать кабинет со специализациями",
    )
    def add_room(department_id: EntityId, data: RoomCreate) -> Room:
        return repository.create_room(department_id, data)

    @router.get(
        "/rooms/{room_id}/assignments",
        operation_id="listRoomAssignments",
        response_model=list[RoomAssignment],
        responses=read_error_responses,
        tags=["Структура поликлиники"],
        summary="Получить расписание кабинета",
    )
    def list_room_assignments(room_id: EntityId) -> list[RoomAssignment]:
        return repository.list_room_assignments(room_id)

    @router.post(
        "/rooms/{room_id}/assignments",
        operation_id="assignRoomSlot",
        status_code=201,
        response_model=RoomAssignment,
        responses=error_responses,
        tags=["Структура поликлиники"],
        summary="Назначить существующий слот врача в кабинет",
    )
    def assign_room_slot(room_id: EntityId, data: RoomAssignmentCreate) -> RoomAssignment:
        return repository.assign_room_slot(room_id, data)

    @router.put(
        "/clinics/{clinic_id}/opening-hours",
        operation_id="setClinicOpeningHours",
        response_model=OpeningHours,
        responses=read_error_responses,
        tags=["Структура поликлиники"],
        summary="Полностью заменить недельные часы работы поликлиники",
    )
    def set_clinic_opening_hours(clinic_id: EntityId, data: OpeningHoursUpdate) -> OpeningHours:
        return repository.set_clinic_opening_hours(clinic_id, data)

    @router.delete(
        "/room-assignments/{slot_id}",
        operation_id="removeRoomAssignment",
        response_model=RoomAssignmentRemoved,
        responses=read_error_responses,
        tags=["Структура поликлиники"],
        summary="Снять назначение слота с кабинета",
    )
    def remove_room_assignment(slot_id: EntityId) -> RoomAssignmentRemoved:
        return repository.remove_room_assignment(slot_id)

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

    return router
