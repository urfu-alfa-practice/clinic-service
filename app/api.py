"""JSON API использует те же операции и правила, что и браузерный интерфейс."""

from datetime import date, timedelta
from typing import Annotated

from fastapi import APIRouter, Query, Response

from app.models import (
    LOCAL_TIMEZONE,
    Appointment,
    AppointmentCreate,
    Assignment,
    AssignmentCreate,
    Clinic,
    ClinicDepartments,
    Department,
    DepartmentCreate,
    DepartmentView,
    Doctor,
    EntityId,
    Error,
    Hours,
    Patient,
    PatientCard,
    PatientCreate,
    Room,
    RoomCreate,
    ScheduleDate,
    Slot,
    VisitComplete,
    local_today,
)
from app.repository import ClinicRepository

NOT_FOUND = {404: {"model": Error, "description": "Объект не найден"}}
WRITE_ERRORS = {
    **NOT_FOUND,
    409: {"model": Error, "description": "Конфликт с текущим состоянием данных"},
}
CREATED = {
    **WRITE_ERRORS,
    201: {
        "headers": {
            "Location": {
                "description": "Адрес в карточке отделения",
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

    @router.put(
        "/clinics/{clinic_id}/hours",
        operation_id="setClinicHours",
        tags=["Отделения"],
        summary="Установить ежедневные часы работы поликлиники по МСК",
        responses=WRITE_ERRORS,
    )
    def set_clinic_hours(clinic_id: EntityId, data: Hours) -> Hours:
        return repository.set_clinic_hours(clinic_id, data)

    @router.post(
        "/clinics/{clinic_id}/departments",
        operation_id="createDepartment",
        tags=["Отделения"],
        summary="Добавить отделение в поликлинику",
        status_code=201,
        responses=CREATED,
    )
    def create_department(
        clinic_id: EntityId, data: DepartmentCreate, response: Response
    ) -> Department:
        department = repository.create_department(clinic_id, data)
        response.headers["Location"] = f"/api/departments/{department.id}"
        return department

    @router.get(
        "/clinics/{clinic_id}/departments",
        operation_id="listDepartments",
        tags=["Отделения"],
        summary="Показать часы и все отделения поликлиники",
        responses=NOT_FOUND,
    )
    def list_departments(clinic_id: EntityId) -> ClinicDepartments:
        return repository.list_departments(clinic_id)

    @router.post(
        "/departments/{department_id}/rooms",
        operation_id="createRoom",
        tags=["Отделения"],
        summary="Добавить кабинет со специализациями",
        status_code=201,
        responses=CREATED,
    )
    def create_room(department_id: EntityId, data: RoomCreate, response: Response) -> Room:
        room = repository.create_room(department_id, data)
        response.headers["Location"] = f"/api/departments/{department_id}#room-{room.id}"
        return room

    @router.post(
        "/rooms/{room_id}/assignments",
        operation_id="assignSlotToRoom",
        tags=["Отделения"],
        summary="Назначить врача в кабинет на один слот расписания",
        status_code=201,
        responses=CREATED,
    )
    def assign_slot_to_room(
        room_id: EntityId, data: AssignmentCreate, response: Response
    ) -> Assignment:
        department_id, assignment = repository.assign_slot_to_room(room_id, data.slot_id)
        day = assignment.starts_at.astimezone(LOCAL_TIMEZONE).date()
        response.headers["Location"] = (
            f"/api/departments/{department_id}?date={day}#slot-{data.slot_id}"
        )
        return assignment

    @router.get(
        "/departments/{department_id}",
        operation_id="getDepartment",
        tags=["Отделения"],
        summary="Показать кабинеты и приём врачей на дату по МСК",
        responses=NOT_FOUND,
    )
    def get_department(
        department_id: EntityId,
        day: Annotated[
            ScheduleDate,
            Query(alias="date", default_factory=lambda: local_today() + timedelta(days=1)),
        ],
    ) -> DepartmentView:
        return repository.get_department(department_id, day)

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
