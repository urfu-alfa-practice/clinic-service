"""JSON API использует те же операции и правила, что и браузерный интерфейс."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Query, Response

from app.models import (
    Appointment,
    AppointmentCreate,
    AssignmentCreate,
    Clinic,
    ClinicWorkingHours,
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
    RoomCreate,
    RoomDetail,
    Slot,
    VisitComplete,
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
        tags=["Отделения"],
        summary="Рабочие часы поликлиники",
        operation_id="getClinicWorkingHours",
    )
    def get_clinic_working_hours(clinic_id: EntityId) -> ClinicWorkingHours:
        return repository.get_working_hours(clinic_id)

    @router.put(
        "/clinics/{clinic_id}/working-hours",
        tags=["Отделения"],
        summary="Задать рабочие часы поликлиники",
        operation_id="setClinicWorkingHours",
    )
    def set_clinic_working_hours(
        clinic_id: EntityId, data: WorkingHoursUpdate
    ) -> ClinicWorkingHours:
        return repository.set_working_hours(clinic_id, data)

    @router.get(
        "/clinics/{clinic_id}/departments",
        tags=["Отделения"],
        summary="Отделения поликлиники",
        operation_id="listDepartments",
    )
    def list_departments(clinic_id: EntityId) -> list[Department]:
        return repository.list_departments(clinic_id)

    @router.post(
        "/clinics/{clinic_id}/departments",
        status_code=201,
        tags=["Отделения"],
        summary="Добавить отделение в поликлинику",
        operation_id="createDepartment",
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
        tags=["Отделения"],
        summary="Добавить кабинет в отделение",
        operation_id="createRoom",
    )
    def create_room(department_id: EntityId, data: RoomCreate, response: Response) -> Room:
        room = repository.create_room(department_id, data)
        response.headers["Location"] = f"/api/rooms/{room.id}"
        return room

    @router.get(
        "/rooms/{room_id}",
        tags=["Отделения"],
        summary="Кабинет и назначения врачей в нём",
        operation_id="getRoom",
    )
    def get_room(room_id: EntityId) -> RoomDetail:
        return repository.get_room(room_id)

    @router.get(
        "/departments/{department_id}",
        tags=["Отделения"],
        summary="Отделение, его кабинеты и принимающие врачи",
        operation_id="getDepartment",
    )
    def get_department(department_id: EntityId) -> DepartmentDetail:
        return repository.get_department(department_id)

    @router.post(
        "/rooms/{room_id}/assignments",
        status_code=201,
        tags=["Отделения"],
        summary="Назначить существующий слот врача в кабинет",
        operation_id="assignDoctorToRoom",
    )
    def assign_doctor_to_room(
        room_id: EntityId, data: AssignmentCreate, response: Response
    ) -> RoomAssignment:
        assignment = repository.assign_doctor_to_room(room_id, data)
        response.headers["Location"] = f"/api/assignments/{assignment.id}"
        return assignment

    @router.get(
        "/assignments/{assignment_id}",
        tags=["Отделения"],
        summary="Назначение врача в кабинет",
        operation_id="getAssignment",
    )
    def get_assignment(assignment_id: EntityId) -> RoomAssignment:
        return repository.get_assignment(assignment_id)

    return router
