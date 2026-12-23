"""JSON API использует те же операции и правила, что и браузерный интерфейс."""

from datetime import date, timedelta
from typing import Annotated

from fastapi import APIRouter, Query, Response

from app.models import (
    ApiError,
    Appointment,
    AppointmentCreate,
    Assignment,
    AssignmentCreate,
    Clinic,
    Department,
    DepartmentCreate,
    DepartmentView,
    Doctor,
    EntityId,
    Patient,
    PatientCard,
    PatientCreate,
    Room,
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

    router.include_router(departments_router(repository))
    return router


def departments_router(repository: ClinicRepository) -> APIRouter:
    router = APIRouter(
        tags=["Отделения"], responses={404: {"model": ApiError, "description": "Объект не найден"}}
    )
    conflict = {409: {"model": ApiError, "description": "Конфликт с текущим состоянием"}}
    created = {
        **conflict,
        201: {
            "headers": {
                "Location": {
                    "schema": {"type": "string", "format": "uri-reference"},
                    "required": True,
                }
            }
        },
    }

    @router.get(
        "/clinics/{clinic_id}/working-hours",
        operation_id="getWorkingHours",
        summary="Рабочие часы поликлиники",
    )
    def get_working_hours(clinic_id: EntityId) -> WorkingHours:
        return repository.get_working_hours(clinic_id)

    @router.put(
        "/clinics/{clinic_id}/working-hours",
        operation_id="setWorkingHours",
        summary="Задать часы по МСК",
        responses=conflict,
    )
    def set_working_hours(clinic_id: EntityId, data: WorkingHours) -> WorkingHours:
        return repository.set_working_hours(clinic_id, data)

    @router.get(
        "/clinics/{clinic_id}/departments",
        operation_id="listDepartments",
        summary="Отделения поликлиники",
    )
    def list_departments(clinic_id: EntityId) -> list[Department]:
        return repository.list_departments(clinic_id)

    @router.post(
        "/clinics/{clinic_id}/departments",
        status_code=201,
        operation_id="createDepartment",
        summary="Создать отделение",
        responses=created,
    )
    def create_department(
        clinic_id: EntityId, data: DepartmentCreate, response: Response
    ) -> Department:
        department = repository.create_department(clinic_id, data)
        response.headers["Location"] = f"/api/departments/{department.id}"
        return department

    @router.post(
        "/departments/{department_id}/rooms",
        status_code=201,
        operation_id="createRoom",
        summary="Добавить кабинет",
        responses=created,
    )
    def create_room(department_id: EntityId, data: RoomCreate, response: Response) -> Room:
        room = repository.create_room(department_id, data)
        response.headers["Location"] = f"/api/rooms/{room.id}"
        return room

    @router.post(
        "/rooms/{room_id}/assignments",
        status_code=201,
        operation_id="assignSlot",
        summary="Назначить врача на слот",
        responses=created,
    )
    def assign_slot(room_id: EntityId, data: AssignmentCreate, response: Response) -> Assignment:
        assignment = repository.assign_slot(room_id, data.slot_id)
        response.headers["Location"] = f"/api/rooms/{room_id}/assignments/{data.slot_id}"
        return assignment

    @router.get(
        "/departments/{department_id}",
        operation_id="getDepartment",
        summary="Кабинеты и врачи на дату по МСК",
    )
    def get_department(
        department_id: EntityId, day: Annotated[date | None, Query(alias="date")] = None
    ) -> DepartmentView:
        return repository.get_department(department_id, day or local_today() + timedelta(days=1))

    return router
