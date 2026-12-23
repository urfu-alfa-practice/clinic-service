"""JSON API использует те же операции и правила, что и браузерный интерфейс."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Query, Response

from app.models import (
    ApiEntityId,
    Appointment,
    AppointmentCreate,
    AssignDoctor,
    Assignment,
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
    RoomDetail,
    Slot,
    VisitComplete,
    WorkingHours,
    WorkingHoursUpdate,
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

    @router.get(
        "/clinics/{clinic_id}/working-hours",
        operation_id="getClinicWorkingHours",
        tags=["Отделения"],
        summary="Рабочие часы поликлиники",
    )
    def get_clinic_working_hours(clinic_id: ApiEntityId) -> WorkingHours:
        return repository.get_clinic_working_hours(clinic_id)

    @router.put(
        "/clinics/{clinic_id}/working-hours",
        operation_id="setClinicWorkingHours",
        tags=["Отделения"],
        summary="Задать рабочие часы поликлиники",
    )
    def set_clinic_working_hours(clinic_id: ApiEntityId, data: WorkingHoursUpdate) -> WorkingHours:
        return repository.set_clinic_working_hours(clinic_id, data)

    @router.post(
        "/clinics/{clinic_id}/departments",
        status_code=201,
        operation_id="createDepartment",
        tags=["Отделения"],
        summary="Добавить отделение в поликлинику",
    )
    def create_department(
        clinic_id: ApiEntityId, data: DepartmentCreate, response: Response
    ) -> Department:
        department = repository.create_department(clinic_id, data)
        response.headers["Location"] = f"/api/departments/{department.id}"
        return department

    @router.get(
        "/clinics/{clinic_id}/departments",
        operation_id="listDepartments",
        tags=["Отделения"],
        summary="Список отделений поликлиники",
    )
    def list_departments(clinic_id: ApiEntityId) -> list[Department]:
        return repository.list_departments(clinic_id)

    @router.post(
        "/departments/{department_id}/rooms",
        status_code=201,
        operation_id="createRoom",
        tags=["Отделения"],
        summary="Добавить кабинет в отделение",
    )
    def create_room(department_id: ApiEntityId, data: RoomCreate, response: Response) -> Room:
        room = repository.create_room(department_id, data)
        response.headers["Location"] = f"/api/rooms/{room.id}"
        return room

    @router.get(
        "/departments/{department_id}",
        operation_id="getDepartment",
        tags=["Отделения"],
        summary="Карточка отделения с кабинетами и врачами",
    )
    def get_department(department_id: ApiEntityId) -> DepartmentDetail:
        return repository.get_department(department_id)

    @router.get(
        "/rooms/{room_id}",
        operation_id="getRoom",
        tags=["Отделения"],
        summary="Карточка кабинета с назначениями",
    )
    def get_room(room_id: ApiEntityId) -> RoomDetail:
        return repository.get_room(room_id)

    @router.post(
        "/rooms/{room_id}/assignments",
        status_code=201,
        operation_id="assignDoctorToRoom",
        tags=["Отделения"],
        summary="Назначить врача на слот расписания в кабинет",
    )
    def assign_doctor_to_room(
        room_id: ApiEntityId, data: AssignDoctor, response: Response
    ) -> Assignment:
        assignment = repository.assign_doctor_to_room(room_id, data)
        response.headers["Location"] = f"/api/rooms/{assignment.room_id}"
        return assignment

    return router
