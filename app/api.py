"""JSON API использует те же операции и правила, что и браузерный интерфейс."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Query, Response

from app import models as m
from app.models import (
    Appointment,
    AppointmentCreate,
    Clinic,
    Doctor,
    EntityId,
    Patient,
    PatientCard,
    PatientCreate,
    Slot,
    VisitComplete,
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

    departments = APIRouter(
        tags=["Отделения"], responses={404: {"description": "Объект не найден"}}
    )
    conflict = {409: {"description": "Конфликт с текущим состоянием"}}

    @departments.get("/clinics/{clinic_id}/hours", operation_id="getHours")
    def get_hours(clinic_id: EntityId) -> m.Hours:
        return repository.get_hours(clinic_id)

    @departments.put("/clinics/{clinic_id}/hours", operation_id="setHours", responses=conflict)
    def set_hours(clinic_id: EntityId, data: m.Hours) -> m.Hours:
        return repository.set_hours(clinic_id, data)

    @departments.get("/clinics/{clinic_id}/departments", operation_id="listDepartments")
    def list_departments(clinic_id: EntityId) -> list[m.Department]:
        return repository.list_departments(clinic_id)

    @departments.post(
        "/clinics/{clinic_id}/departments",
        operation_id="createDepartment",
        status_code=201,
        responses=conflict,
    )
    def create_department(
        clinic_id: EntityId, data: m.DepartmentInput, response: Response
    ) -> m.Department:
        department = repository.create_department(clinic_id, data)
        response.headers["Location"] = f"/api/departments/{department.id}"
        return department

    @departments.get("/departments/{department_id}", operation_id="getDepartment")
    def get_department(
        department_id: EntityId, day: Annotated[date | None, Query(alias="date")] = None
    ) -> m.DepartmentView:
        return repository.get_department(department_id, day or m.local_today())

    @departments.post(
        "/departments/{department_id}/rooms",
        operation_id="createRoom",
        status_code=201,
        responses=conflict,
    )
    def create_room(department_id: EntityId, data: m.RoomInput, response: Response) -> m.Room:
        room = repository.create_room(department_id, data)
        response.headers["Location"] = f"/api/departments/{department_id}#room-{room.id}"
        return room

    @departments.post(
        "/rooms/{room_id}/assignments",
        operation_id="assignSlot",
        status_code=201,
        responses=conflict,
    )
    def assign_slot(room_id: EntityId, data: m.AssignmentInput, response: Response) -> m.Assignment:
        department_id, assignment = repository.assign_slot(room_id, data.slot_id)
        response.headers["Location"] = (
            f"/api/departments/{department_id}?date={assignment.starts_at.date()}"
            f"#slot-{data.slot_id}"
        )
        return assignment

    router.include_router(departments)
    return router
