"""JSON API использует те же операции и правила, что и браузерный интерфейс."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Query, Response

from app.models import (
    Appointment,
    AppointmentCreate,
    Assignment,
    AssignmentCreate,
    AssignmentView,
    Clinic,
    ClinicHours,
    ClinicHoursView,
    Department,
    DepartmentCreate,
    DepartmentView,
    Doctor,
    EntityId,
    IntervalView,
    Patient,
    PatientCard,
    PatientCreate,
    Room,
    RoomCreate,
    ScheduleIntervalCreate,
    Slot,
    VisitComplete,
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

    # --- Отделения: операции из контракта docs/design/departments.openapi.yaml ------------------

    @router.put(
        "/clinics/{clinic_id}/working-hours",
        tags=["Отделения"],
        summary="Задать рабочие часы поликлиники",
    )
    def set_clinic_working_hours(clinic_id: EntityId, data: ClinicHours) -> ClinicHoursView:
        return repository.set_clinic_hours(clinic_id, data)

    @router.post(
        "/schedule-intervals",
        status_code=201,
        tags=["Расписание", "Отделения"],
        summary="Создать рабочий интервал врача (та же операция, что в HTML-форме)",
    )
    def create_schedule_interval(data: ScheduleIntervalCreate, response: Response) -> IntervalView:
        repository.create_schedule_interval(data)
        response.headers["Location"] = (
            f"/api/slots?clinic_id={data.clinic_id}&date={data.day.isoformat()}"
        )
        return IntervalView(
            clinic_id=data.clinic_id,
            doctor_id=data.doctor_id,
            date=data.day,
            start_time=data.start_time,
            end_time=data.end_time,
            break_start=data.break_start,
            break_end=data.break_end,
        )

    @router.get(
        "/clinics/{clinic_id}/departments",
        tags=["Отделения"],
        summary="Список отделений поликлиники",
    )
    def list_departments(clinic_id: EntityId) -> list[Department]:
        return repository.list_departments(clinic_id)

    @router.post(
        "/clinics/{clinic_id}/departments",
        status_code=201,
        tags=["Отделения"],
        summary="Добавить отделение",
    )
    def add_department(
        clinic_id: EntityId, data: DepartmentCreate, response: Response
    ) -> Department:
        department = repository.create_department(clinic_id, data)
        response.headers["Location"] = f"/api/departments/{department.id}"
        return department

    @router.get(
        "/departments/{department_id}",
        tags=["Отделения"],
        summary="Отделение с кабинетами и принимающими в них врачами",
    )
    def get_department(
        department_id: EntityId, day: Annotated[date | None, Query(alias="date")] = None
    ) -> DepartmentView:
        return repository.get_department_view(department_id, day or local_today())

    @router.post(
        "/departments/{department_id}/rooms",
        status_code=201,
        tags=["Отделения"],
        summary="Добавить кабинет со специализациями",
    )
    def add_room(department_id: EntityId, data: RoomCreate, response: Response) -> Room:
        room = repository.add_room(department_id, data)
        response.headers["Location"] = f"/api/rooms/{room.id}"
        return room

    @router.get("/rooms/{room_id}", tags=["Отделения"], summary="Кабинет")
    def get_room(room_id: EntityId) -> Room:
        return repository.get_room(room_id)

    @router.get(
        "/rooms/{room_id}/assignments",
        tags=["Отделения"],
        summary="Кто и когда принимает в кабинете",
    )
    def list_room_assignments(
        room_id: EntityId, day: Annotated[date, Query(alias="date")]
    ) -> list[AssignmentView]:
        return repository.list_room_assignments(room_id, day)

    @router.post(
        "/rooms/{room_id}/assignments",
        status_code=201,
        tags=["Отделения"],
        summary="Назначить врача в кабинет на интервал времени",
    )
    def assign_doctor(room_id: EntityId, data: AssignmentCreate, response: Response) -> Assignment:
        assignment = repository.assign_doctor(room_id, data)
        response.headers["Location"] = (
            f"/api/rooms/{room_id}/assignments?date={assignment.day.isoformat()}"
        )
        return assignment

    return router
