"""Teachers assigned to classrooms: lookups for the API and the assignment rules."""

from collections import defaultdict
from typing import Iterable
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.classroom import Classroom
from app.models.classroom_teacher import ClassroomTeacher
from app.models.edge_device import EdgeDevice
from app.models.school import School
from app.models.user import User
from app.services.school_access import ROOM_SCOPED_ROLES

ONLY_TEACHERS = "Only teachers are assigned to classrooms"
NO_SCHOOL = "This person is not assigned to a school"
UNKNOWN_CLASSROOM = "Every classroom must be an active classroom of this person's school"


async def classroom_ids_by_user(db: AsyncSession, user_ids: Iterable[int]) -> dict[int, list[UUID]]:
    ids = list(set(user_ids))
    if not ids:
        return {}
    rows = await db.execute(
        select(ClassroomTeacher.user_id, ClassroomTeacher.classroom_id)
        .join(Classroom, Classroom.id == ClassroomTeacher.classroom_id)
        .where(ClassroomTeacher.user_id.in_(ids))
        .order_by(Classroom.name)
    )
    found: dict[int, list[UUID]] = defaultdict(list)
    for user_id, classroom_id in rows.all():
        found[user_id].append(classroom_id)
    return dict(found)


async def teachers_by_classroom(
    db: AsyncSession, classroom_ids: Iterable[UUID]
) -> dict[UUID, list[dict]]:
    ids = list(set(classroom_ids))
    if not ids:
        return {}
    rows = await db.execute(
        select(ClassroomTeacher.classroom_id, User.id, User.email, User.full_name)
        .join(User, User.id == ClassroomTeacher.user_id)
        .where(ClassroomTeacher.classroom_id.in_(ids))
        .order_by(User.email)
    )
    found: dict[UUID, list[dict]] = defaultdict(list)
    for classroom_id, user_id, email, full_name in rows.all():
        found[classroom_id].append({"id": str(user_id), "email": email, "full_name": full_name})
    return dict(found)


async def set_teacher_classrooms(
    db: AsyncSession, teacher: User, classroom_ids: Iterable[UUID]
) -> tuple[list[UUID], list[UUID]]:
    """Replace a teacher's classrooms. Returns (added, removed). Does not commit."""

    if teacher.role not in ROOM_SCOPED_ROLES or teacher.is_super_admin:
        raise HTTPException(status_code=422, detail=ONLY_TEACHERS)
    if teacher.school_id is None:
        raise HTTPException(status_code=422, detail=NO_SCHOOL)
    wanted = set(classroom_ids)
    if wanted:
        valid = set(
            (
                await db.execute(
                    select(Classroom.id).where(
                        Classroom.id.in_(wanted),
                        Classroom.school_id == teacher.school_id,
                        Classroom.is_active.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        )
        if valid != wanted:
            raise HTTPException(status_code=422, detail=UNKNOWN_CLASSROOM)

    current = set(
        (
            await db.execute(
                select(ClassroomTeacher.classroom_id).where(ClassroomTeacher.user_id == teacher.id)
            )
        )
        .scalars()
        .all()
    )
    added = sorted(wanted - current, key=str)
    removed = sorted(current - wanted, key=str)
    await require_advisers_remain(db, teacher.id, removed)
    if removed:
        await db.execute(
            delete(ClassroomTeacher).where(
                ClassroomTeacher.user_id == teacher.id,
                ClassroomTeacher.classroom_id.in_(removed),
            )
        )
    db.add_all(
        ClassroomTeacher(user_id=teacher.id, classroom_id=item, school_id=teacher.school_id)
        for item in added
    )
    await db.flush()
    return added, removed


# --- Advisers and push coverage --------------------------------------------------------
# A classroom with a device must have an adviser (an assigned teacher), or its alerts
# would notify nobody: push goes only to advisers and counselors.


def no_adviser_message(classroom_name: str) -> str:
    return f"{classroom_name} has no adviser: alerts won't notify anyone"


async def classroom_has_adviser(db: AsyncSession, classroom_id: UUID) -> bool:
    found = await db.scalar(
        select(ClassroomTeacher.user_id)
        .join(User, User.id == ClassroomTeacher.user_id)
        .where(ClassroomTeacher.classroom_id == classroom_id, User.role.in_(ROOM_SCOPED_ROLES))
        .limit(1)
    )
    return found is not None


async def require_classroom_adviser(db: AsyncSession, classroom: Classroom) -> None:
    """Refuse putting a device into a classroom that has no adviser."""

    if not await classroom_has_adviser(db, classroom.id):
        raise HTTPException(
            status_code=409,
            detail=(
                f"{classroom.name} has no adviser. Assign a teacher to it before adding a "
                "device, otherwise its alerts won't notify anyone."
            ),
        )


async def require_advisers_remain(
    db: AsyncSession, teacher_id: int, classroom_ids: Iterable[UUID]
) -> None:
    """Refuse removing a teacher from rooms where they are the last adviser of a room
    that has a device. Call before the removal."""

    ids = list(set(classroom_ids))
    if not ids:
        return
    other_advisers = (
        select(ClassroomTeacher.classroom_id)
        .join(User, User.id == ClassroomTeacher.user_id)
        .where(
            ClassroomTeacher.classroom_id.in_(ids),
            ClassroomTeacher.user_id != teacher_id,
            User.role.in_(ROOM_SCOPED_ROLES),
        )
    )
    blocked = (
        (
            await db.execute(
                select(Classroom.name)
                .where(
                    Classroom.id.in_(ids),
                    Classroom.id.in_(select(EdgeDevice.classroom_id)),
                    Classroom.id.notin_(other_advisers),
                )
                .order_by(Classroom.name)
            )
        )
        .scalars()
        .all()
    )
    if blocked:
        raise HTTPException(
            status_code=409,
            detail=(
                f"{', '.join(blocked)} has a device and this teacher is its only adviser. "
                "Assign another adviser first, or move the device out."
            ),
        )


async def notification_warnings(db: AsyncSession, school_id: UUID | None) -> list[dict]:
    """Rooms with a device but no adviser, rooms with a device where no adviser or
    counselor has HIGH notifications on, and schools with no counselor."""

    advised = (
        select(ClassroomTeacher.classroom_id)
        .join(User, User.id == ClassroomTeacher.user_id)
        .where(User.role.in_(ROOM_SCOPED_ROLES))
    )
    rooms = select(Classroom).where(
        Classroom.id.in_(select(EdgeDevice.classroom_id)), Classroom.id.notin_(advised)
    )
    high_advised = advised.where(User.notify_high.is_(True))
    high_counselor_schools = select(User.school_id).where(
        User.role == "counselor", User.notify_high.is_(True), User.school_id.isnot(None)
    )
    silent_rooms = select(Classroom).where(
        Classroom.id.in_(select(EdgeDevice.classroom_id)),
        Classroom.id.notin_(high_advised),
        Classroom.school_id.notin_(high_counselor_schools),
    )
    counselors = select(User.school_id).where(User.role == "counselor")
    schools = select(School).where(
        School.is_active.is_(True), School.id.notin_(counselors.where(User.school_id.isnot(None)))
    )
    if school_id is not None:
        rooms = rooms.where(Classroom.school_id == school_id)
        silent_rooms = silent_rooms.where(Classroom.school_id == school_id)
        schools = schools.where(School.id == school_id)
    warnings = [
        {
            "type": "classroom_without_adviser",
            "school_id": room.school_id,
            "school_name": room.school.name,
            "classroom_id": room.id,
            "classroom_name": room.name,
            "message": no_adviser_message(room.name),
        }
        for room in (await db.execute(rooms.order_by(Classroom.name))).scalars().all()
    ]
    warnings += [
        {
            "type": "classroom_without_high_notifications",
            "school_id": room.school_id,
            "school_name": room.school.name,
            "classroom_id": room.id,
            "classroom_name": room.name,
            "message": f"{room.name}: nobody will be notified of threats",
        }
        for room in (await db.execute(silent_rooms.order_by(Classroom.name))).scalars().all()
    ]
    warnings += [
        {
            "type": "school_without_counselor",
            "school_id": school.id,
            "school_name": school.name,
            "classroom_id": None,
            "classroom_name": None,
            "message": (
                f"{school.name} has no counselor: HIGH and action-needed alerts reach "
                "only the room's adviser"
            ),
        }
        for school in (await db.execute(schools.order_by(School.name))).scalars().all()
    ]
    return warnings
