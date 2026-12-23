"""JSON API использует те же операции и правила, что и браузерный интерфейс."""

from datetime import date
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
    DepartmentDetail,
    Doctor,
    EntityId,
    Patient,
    PatientCard,
    PatientCreate,
    Room,
    RoomCreate,
    Slot,
    VisitComplete,
    WorkHours,
    local_today,
)
from app.repository import ClinicRepository

DEPARTMENT_TAG = ["Отделения"]
NOT_FOUND = {404: {"model": ApiError}}
DEPARTMENT_ERRORS = NOT_FOUND | {409: {"model": ApiError}}
LOCATION_HEADER = {
    "Location": {"required": True, "schema": {"type": "string", "format": "uri-reference"}}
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
        "/clinics/{clinic_id}/work-hours",
        operation_id="getClinicWorkHours",
        tags=DEPARTMENT_TAG,
        responses=NOT_FOUND,
    )
    def get_clinic_work_hours(clinic_id: EntityId) -> WorkHours:
        return repository.get_clinic_work_hours(clinic_id)

    @router.put(
        "/clinics/{clinic_id}/work-hours",
        operation_id="setClinicWorkHours",
        tags=DEPARTMENT_TAG,
        responses=DEPARTMENT_ERRORS,
    )
    def set_clinic_work_hours(clinic_id: EntityId, data: WorkHours) -> WorkHours:
        return repository.set_clinic_work_hours(clinic_id, data)

    @router.get(
        "/clinics/{clinic_id}/departments",
        operation_id="listDepartments",
        tags=DEPARTMENT_TAG,
        responses=NOT_FOUND,
    )
    def list_departments(clinic_id: EntityId) -> list[Department]:
        return repository.list_departments(clinic_id)

    @router.post(
        "/clinics/{clinic_id}/departments",
        operation_id="createDepartment",
        tags=DEPARTMENT_TAG,
        status_code=201,
        responses=DEPARTMENT_ERRORS | {201: {"headers": LOCATION_HEADER}},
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
        tags=DEPARTMENT_TAG,
        responses=NOT_FOUND,
    )
    def get_department(
        department_id: EntityId, day: Annotated[date | None, Query(alias="date")] = None
    ) -> DepartmentDetail:
        return repository.get_department(department_id, day or local_today())

    @router.post(
        "/departments/{department_id}/rooms",
        operation_id="createRoom",
        tags=DEPARTMENT_TAG,
        status_code=201,
        responses=DEPARTMENT_ERRORS | {201: {"headers": LOCATION_HEADER}},
    )
    def create_room(department_id: EntityId, data: RoomCreate, response: Response) -> Room:
        room = repository.create_room(department_id, data)
        response.headers["Location"] = f"/api/rooms/{room.id}"
        return room

    @router.post(
        "/rooms/{room_id}/assignments",
        operation_id="createRoomAssignment",
        tags=DEPARTMENT_TAG,
        status_code=201,
        responses=DEPARTMENT_ERRORS | {201: {"headers": LOCATION_HEADER}},
    )
    def create_room_assignment(
        room_id: EntityId, data: AssignmentCreate, response: Response
    ) -> Assignment:
        assignment = repository.create_room_assignment(room_id, data)
        response.headers["Location"] = f"/api/room-assignments/{assignment.id}"
        return assignment

    return router
