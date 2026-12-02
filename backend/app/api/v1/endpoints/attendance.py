"""Chấm công theo IP mạng công ty: check-in / check-out chỉ được chấp nhận từ IP văn phòng (docs/ATTENDANCE.md).
Kèm đăng ký làm thêm giờ (OT) chiều T7 / chủ nhật: duyệt rồi mới tính công OT (x2)."""

import csv
import io
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import and_, cast, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import CIDR
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import client_ip, get_current_user, has_permission, oauth2_scheme, require_permission
from app.core.security import PAT_PREFIX
from app.db.session import get_db
from app.models import (
    AttendanceEvent,
    AttendanceNetwork,
    AttendanceOtRequest,
    AttendanceRecord,
    AttendanceShift,
    AttendanceShiftDay,
    Permission,
    User,
    UserRole,
    role_permissions,
)
from app.models.enums import UserStatus
from app.schemas.attendance import (
    CheckBody,
    DayOut,
    EventOut,
    MonthOut,
    MyIpOut,
    NetworkBrief,
    NetworkCreate,
    NetworkFromCurrentIp,
    NetworkOut,
    NetworkUpdate,
    OtApprove,
    OtReject,
    OtRequestCreate,
    OtRequestOut,
    OtStatus,
    RecordCreate,
    RecordOut,
    RecordUpdate,
    ShiftAssign,
    ShiftBrief,
    ShiftDay,
    ShiftIn,
    ShiftOut,
    SummaryOut,
    SummaryRow,
    TodayOut,
    UserShiftOut,
)
from app.schemas.common import Page
from app.schemas.user import UserBrief
from app.services.attendance import (
    OT_MULTIPLIER,
    Shifts,
    apply_ot,
    approved_ot,
    at_time,
    flags,
    is_work_day,
    late_minutes,
    load_shifts,
    match_network,
    network_of_ip,
    normalize_cidr,
    ot_credit,
    ot_error,
    ot_planned_minutes,
    recompute,
    schedule_of,
    work_date_of,
)
from app.services.common import not_found

router = APIRouter()

MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"
REJECT_MESSAGES = {
    "api_token": "Không chấm công bằng token truy cập (PAT), hãy đăng nhập trên web",
    "outside_network": "Bạn đang không dùng mạng công ty (IP {ip}). Hãy kết nối Wi-Fi văn phòng rồi thử lại.",
}


# ---------------------------------------------------------------- Tiện ích


async def _db_now(db: AsyncSession) -> datetime:
    """Giờ chấm lấy theo database, không theo máy client."""
    return await db.scalar(select(func.now()))


def _month_range(month: str) -> tuple[date, date]:
    start = date(int(month[:4]), int(month[5:7]), 1)
    end = (start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    return start, end


async def _user_briefs(db: AsyncSession, ids: set[int]) -> dict[int, UserBrief]:
    if not ids:
        return {}
    users = await db.scalars(select(User).where(User.id.in_(ids)))
    return {u.id: UserBrief.model_validate(u) for u in users}


async def _record_outs(
    db: AsyncSession, records: list[AttendanceRecord], today: date, shifts: Shifts, with_user: bool = False
) -> list[RecordOut]:
    network_ids = {r.check_in_network_id for r in records} | {r.check_out_network_id for r in records}
    network_ids.discard(None)
    networks = {}
    if network_ids:
        rows = await db.scalars(select(AttendanceNetwork).where(AttendanceNetwork.id.in_(network_ids)))
        networks = {n.id: NetworkBrief.model_validate(n) for n in rows}
    users = await _user_briefs(db, {r.user_id for r in records}) if with_user else {}
    return [
        RecordOut.model_validate(r).model_copy(
            update={
                **flags(r, today, shifts.of_record(r)),
                "shift": ShiftBrief.model_validate(shifts.of_record(r)),
                "user": users.get(r.user_id),
                "check_in_network": networks.get(r.check_in_network_id),
                "check_out_network": networks.get(r.check_out_network_id),
            }
        )
        for r in records
    ]


async def _record_out(db: AsyncSession, record: AttendanceRecord, today: date, shifts: Shifts) -> RecordOut:
    return (await _record_outs(db, [record], today, shifts, with_user=True))[0]


# Tháng đủ 23 công chuẩn (đã kết thúc) được cộng 1 công chuẩn và 1 công chấm cho mỗi người
MONTH_BONUS_STANDARD = 23
MONTH_BONUS_CREDIT = 1.0


def _month_bonus(shift: AttendanceShift, start: date, end: date, today: date, since: date) -> float:
    """1 công nếu cả tháng (từ ngày vào làm) có đúng 23 công chuẩn theo ca của người đó; chỉ xét tháng đã kết thúc."""
    if end > today:
        return 0.0
    standard = 0.0
    day = max(start, since)
    while day <= end:
        if sched := schedule_of(shift, day):
            standard += float(sched.credit)
        day += timedelta(days=1)
    return MONTH_BONUS_CREDIT if round(standard, 2) == MONTH_BONUS_STANDARD else 0.0


def _tally(
    records: list[AttendanceRecord], start: date, end: date, today: date, since: date, shifts: Shifts, user: User
) -> dict:
    """Tổng hợp một người trong [start, end]. Ngày làm việc / vắng / công chuẩn tính theo ca hiện tại của người đó
    (từ ngày tạo tài khoản); đi muộn / về sớm / công thực tế theo bản ghi (đã tính lúc chấm)."""
    shift = shifts.of_user(user)
    by_date = {r.work_date for r in records}
    work_days: list[date] = []
    expected_credit = 0.0
    day = max(start, since)
    while day <= end and day <= today:  # tính cả hôm nay; vắng chỉ tính các ngày đã qua
        if sched := schedule_of(shift, day):
            work_days.append(day)
            expected_credit += float(sched.credit)
        day += timedelta(days=1)
    absent = [d for d in work_days if d < today and d not in by_date]
    marks = [flags(r, today, shifts.of_record(r)) for r in records]
    bonus = _month_bonus(shift, start, end, today, since)
    return {
        "work_days": len(work_days),
        "present_days": len(records),
        "late_count": sum(m["is_late"] for m in marks),
        "late_minutes": sum(r.late_minutes for r, m in zip(records, marks, strict=True) if m["is_late"]),
        "early_leave_count": sum(m["is_early_leave"] for m in marks),
        "early_leave_minutes": sum(
            r.early_leave_minutes for r, m in zip(records, marks, strict=True) if m["is_early_leave"]
        ),
        "missing_checkout_count": sum(m["missing_checkout"] for m in marks),
        "absent_days": len(absent),
        "absent": set(absent),
        "worked_minutes": sum(r.worked_minutes or 0 for r in records),
        "credit": float(sum(r.credit for r in records)) + bonus,
        "bonus_credit": bonus,
        "ot_minutes": sum(r.ot_minutes for r in records),
        "ot_credit": float(sum(r.ot_credit for r in records)),
        "total_credit": float(sum(r.credit + r.ot_credit for r in records)) + bonus,
        "expected_credit": expected_credit + bonus,
    }


async def _reject_if_needed(
    db: AsyncSession,
    request: Request,
    user: User,
    action: str,
    token: str,
    ip: str | None,
    network: AttendanceNetwork | None,
) -> None:
    """Dùng PAT / ngoài mạng công ty -> ghi event bị từ chối rồi trả 403."""
    reason = "api_token" if token.startswith(PAT_PREFIX) else "outside_network" if network is None else None
    if reason is None:
        return
    _log_event(db, request, user, action, False, ip, network, reason)
    await db.commit()
    raise HTTPException(status.HTTP_403_FORBIDDEN, REJECT_MESSAGES[reason].format(ip=ip or "không xác định"))


def _log_event(
    db: AsyncSession,
    request: Request,
    user: User,
    action: str,
    accepted: bool,
    ip: str | None,
    network: AttendanceNetwork | None,
    reason: str | None = None,
) -> None:
    db.add(
        AttendanceEvent(
            user_id=user.id,
            action=action,
            accepted=accepted,
            reason=reason,
            ip=ip,
            network_id=network.id if network else None,
            user_agent=request.headers.get("user-agent"),
        )
    )


async def _today_record(db: AsyncSession, user_id: int, day: date, lock: bool = False) -> AttendanceRecord | None:
    stmt = select(AttendanceRecord).where(AttendanceRecord.user_id == user_id, AttendanceRecord.work_date == day)
    if lock:
        stmt = stmt.with_for_update()
    return await db.scalar(stmt)


# ---------------------------------------------------------------- Nhân viên


@router.get("/my-ip", response_model=MyIpOut, summary="IP server thấy + mạng công ty khớp (kiểm tra cấu hình)")
async def my_ip(request: Request, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    ip = client_ip(request)
    network = await match_network(db, ip)
    out = MyIpOut(ip=ip, network=NetworkBrief.model_validate(network) if network else None)
    if await has_permission(db, user, "attendance.manage"):
        out.x_forwarded_for = request.headers.get("x-forwarded-for")
        out.client_host = request.client.host if request.client else None
    return out


@router.get("/me/today", response_model=TodayOut, summary="Trạng thái chấm công hôm nay của tôi")
async def my_today(
    request: Request,
    user: User = Depends(require_permission("attendance.checkin")),
    db: AsyncSession = Depends(get_db),
):
    ip = client_ip(request)
    network = await match_network(db, ip)
    day = work_date_of(await _db_now(db))
    record = await _today_record(db, user.id, day)
    shifts = await load_shifts(db)
    # Đã chấm thì hiện ca ghi trên bản ghi hôm nay, chưa chấm thì ca hiện tại của user
    shift = shifts.of_record(record) if record else shifts.of_user(user)
    sched = schedule_of(shift, day)
    ot = await db.scalar(
        select(AttendanceOtRequest).where(
            AttendanceOtRequest.user_id == user.id,
            AttendanceOtRequest.work_date == day,
            AttendanceOtRequest.status.in_(("pending", "approved")),
        )
    )
    return TodayOut(
        work_date=day,
        is_work_day=sched is not None,
        ip=ip,
        network=NetworkBrief.model_validate(network) if network else None,
        shift=ShiftOut.model_validate(shift),
        schedule=ShiftDay.model_validate(sched) if sched else None,
        record=await _record_out(db, record, day, shifts) if record else None,
        ot=(await _ot_outs(db, [ot]))[0] if ot else None,
        can_check_in=network is not None and record is None,
        can_check_out=network is not None and record is not None,
    )


@router.post(
    "/check-in",
    response_model=RecordOut,
    summary="Check-in (chỉ từ mạng công ty)",
    description="Đã check-in hôm nay thì trả bản ghi cũ, giữ giờ vào đầu tiên.",
)
async def check_in(
    request: Request,
    body: CheckBody | None = None,
    token: str = Depends(oauth2_scheme),
    user: User = Depends(require_permission("attendance.checkin")),
    db: AsyncSession = Depends(get_db),
):
    ip = client_ip(request)
    network = await match_network(db, ip)
    await _reject_if_needed(db, request, user, "check_in", token, ip, network)

    now = await _db_now(db)
    day = work_date_of(now)
    shifts = await load_shifts(db)
    shift = shifts.of_user(user)
    # Bấm đúp / hai tab cùng lúc: chỉ một bản ghi, giữ giờ vào đầu tiên
    await db.execute(
        pg_insert(AttendanceRecord)
        .values(
            user_id=user.id,
            work_date=day,
            shift_id=shift.id,
            check_in_at=now,
            check_in_ip=ip,
            check_in_network_id=network.id,
            late_minutes=late_minutes(day, now, schedule_of(shift, day)),
            note=body.note if body else None,
        )
        .on_conflict_do_nothing(constraint="uq_attendance_records_user_date")
    )
    _log_event(db, request, user, "check_in", True, ip, network)
    await db.commit()
    return await _record_out(db, await _today_record(db, user.id, day), day, shifts)


@router.post(
    "/check-out",
    response_model=RecordOut,
    summary="Check-out (chỉ từ mạng công ty)",
    description="Check-out nhiều lần thì giữ lần cuối. Chưa check-in hôm nay -> 409.",
)
async def check_out(
    request: Request,
    body: CheckBody | None = None,
    token: str = Depends(oauth2_scheme),
    user: User = Depends(require_permission("attendance.checkin")),
    db: AsyncSession = Depends(get_db),
):
    ip = client_ip(request)
    network = await match_network(db, ip)
    await _reject_if_needed(db, request, user, "check_out", token, ip, network)

    now = await _db_now(db)
    day = work_date_of(now)
    record = await _today_record(db, user.id, day, lock=True)
    if record is None:
        _log_event(db, request, user, "check_out", False, ip, network, "not_checked_in")
        await db.commit()
        raise HTTPException(status.HTTP_409_CONFLICT, "Hôm nay bạn chưa check-in")

    record.check_out_at, record.check_out_ip, record.check_out_network_id = now, ip, network.id
    if body and body.note:
        record.note = body.note
    shifts = await load_shifts(db)
    recompute(record, shifts.of_record(record), await approved_ot(db, user.id, day))
    _log_event(db, request, user, "check_out", True, ip, network)
    await db.commit()
    return await _record_out(db, record, day, shifts)


@router.get("/me/records", response_model=MonthOut, summary="Lịch công một tháng của tôi")
async def my_records(
    month: str = Query(pattern=MONTH_PATTERN, description="YYYY-MM"),
    user: User = Depends(require_permission("attendance.checkin")),
    db: AsyncSession = Depends(get_db),
):
    start, end = _month_range(month)
    today = work_date_of(await _db_now(db))
    records = list(
        await db.scalars(
            select(AttendanceRecord)
            .where(AttendanceRecord.user_id == user.id, AttendanceRecord.work_date.between(start, end))
            .order_by(AttendanceRecord.work_date)
        )
    )
    shifts = await load_shifts(db)
    shift = shifts.of_user(user)
    outs = {r.work_date: r for r in await _record_outs(db, records, today, shifts)}
    tally = _tally(records, start, end, today, work_date_of(user.created_at), shifts, user)
    days = []
    day = start
    while day <= end:
        days.append(
            DayOut(date=day, is_work_day=is_work_day(day, shift), absent=day in tally["absent"], record=outs.get(day))
        )
        day += timedelta(days=1)
    tally.pop("absent")
    tally.pop("work_days")
    return MonthOut(month=month, shift=ShiftBrief.model_validate(shift), days=days, **tally)


# ---------------------------------------------------------------- Mạng công ty


async def _ensure_cidr_free(db: AsyncSession, cidr: str, exclude_id: int | None = None) -> None:
    cond = [AttendanceNetwork.cidr == cast(cidr, CIDR)]
    if exclude_id:
        cond.append(AttendanceNetwork.id != exclude_id)
    if await db.scalar(select(exists().where(*cond))):
        raise HTTPException(status.HTTP_409_CONFLICT, f"Mạng {cidr} đã có trong danh sách")


@router.get("/networks", response_model=list[NetworkOut], summary="Mạng công ty được phép chấm công")
async def list_networks(
    _: User = Depends(require_permission("attendance.manage")),
    db: AsyncSession = Depends(get_db),
):
    return list(await db.scalars(select(AttendanceNetwork).order_by(AttendanceNetwork.name, AttendanceNetwork.id)))


@router.post("/networks", response_model=NetworkOut, status_code=status.HTTP_201_CREATED)
async def create_network(
    body: NetworkCreate,
    user: User = Depends(require_permission("attendance.manage")),
    db: AsyncSession = Depends(get_db),
):
    cidr = normalize_cidr(body.cidr)
    await _ensure_cidr_free(db, cidr)
    network = AttendanceNetwork(**body.model_dump(exclude={"cidr"}), cidr=cidr, created_by=user.id)
    db.add(network)
    await db.commit()
    return network


@router.post(
    "/networks/current-ip",
    response_model=NetworkOut,
    status_code=status.HTTP_201_CREATED,
    summary="Thêm IP tôi đang dùng (bấm khi đang ở văn phòng)",
    description="IPv4 -> /32, IPv6 -> /64.",
)
async def create_network_from_current_ip(
    request: Request,
    body: NetworkFromCurrentIp,
    user: User = Depends(require_permission("attendance.manage")),
    db: AsyncSession = Depends(get_db),
):
    ip = client_ip(request)
    if ip is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Không xác định được IP của bạn")
    if existing := await match_network(db, ip):
        raise HTTPException(status.HTTP_409_CONFLICT, f"IP {ip} đã thuộc mạng '{existing.name}'")
    cidr = normalize_cidr(network_of_ip(ip))
    await _ensure_cidr_free(db, cidr)
    network = AttendanceNetwork(name=body.name, note=body.note, cidr=cidr, created_by=user.id)
    db.add(network)
    await db.commit()
    return network


@router.patch("/networks/{network_id}", response_model=NetworkOut)
async def update_network(
    network_id: int,
    body: NetworkUpdate,
    _: User = Depends(require_permission("attendance.manage")),
    db: AsyncSession = Depends(get_db),
):
    network = await db.get(AttendanceNetwork, network_id)
    if network is None:
        raise not_found("mạng")
    values = body.model_dump(exclude_unset=True)
    if values.get("cidr") is not None:
        values["cidr"] = normalize_cidr(values["cidr"])
        await _ensure_cidr_free(db, values["cidr"], exclude_id=network_id)
    for field, value in values.items():
        if value is not None or field == "note":
            setattr(network, field, value)
    await db.commit()
    await db.refresh(network)
    return network


@router.delete("/networks/{network_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_network(
    network_id: int,
    _: User = Depends(require_permission("attendance.manage")),
    db: AsyncSession = Depends(get_db),
):
    network = await db.get(AttendanceNetwork, network_id)
    if network is None:
        raise not_found("mạng")
    await db.delete(network)
    await db.commit()


# ---------------------------------------------------------------- Ca làm việc


async def _ensure_shift_name_free(db: AsyncSession, name: str, exclude_id: int | None = None) -> None:
    cond = [AttendanceShift.name == name]
    if exclude_id:
        cond.append(AttendanceShift.id != exclude_id)
    if await db.scalar(select(exists().where(*cond))):
        raise HTTPException(status.HTTP_409_CONFLICT, f"Đã có ca tên '{name}'")


async def _make_default(db: AsyncSession, shift_id: int | None) -> None:
    """Bỏ cờ mặc định của các ca khác (chỉ một ca mặc định)."""
    stmt = update(AttendanceShift).where(AttendanceShift.is_default).values(is_default=False)
    if shift_id:
        stmt = stmt.where(AttendanceShift.id != shift_id)
    await db.execute(stmt)


def _day_values(day: ShiftDay) -> dict:
    return {**day.model_dump(), "credit": Decimal(str(day.credit))}  # numeric(3,2): truyền Decimal, không truyền float


async def _shift_out(db: AsyncSession, shift: AttendanceShift) -> ShiftOut:
    count = await db.scalar(select(func.count()).where(User.attendance_shift_id == shift.id, User.deleted_at.is_(None)))
    return ShiftOut.model_validate(shift).model_copy(update={"user_count": count or 0})


@router.get("/shifts", response_model=list[ShiftOut], summary="Các ca làm việc")
async def list_shifts(
    _: User = Depends(require_permission("attendance.view")),
    db: AsyncSession = Depends(get_db),
):
    counts = dict(
        (
            await db.execute(
                select(User.attendance_shift_id, func.count())
                .where(User.attendance_shift_id.is_not(None), User.deleted_at.is_(None))
                .group_by(User.attendance_shift_id)
            )
        ).all()
    )
    shifts = await db.scalars(select(AttendanceShift).order_by(AttendanceShift.is_default.desc(), AttendanceShift.name))
    return [ShiftOut.model_validate(s).model_copy(update={"user_count": counts.get(s.id, 0)}) for s in shifts]


@router.post("/shifts", response_model=ShiftOut, status_code=status.HTTP_201_CREATED)
async def create_shift(
    body: ShiftIn,
    _: User = Depends(require_permission("attendance.manage")),
    db: AsyncSession = Depends(get_db),
):
    await _ensure_shift_name_free(db, body.name)
    if body.is_default:
        await _make_default(db, None)
    shift = AttendanceShift(
        **body.model_dump(exclude={"days"}), days=[AttendanceShiftDay(**_day_values(d)) for d in body.days]
    )
    db.add(shift)
    await db.commit()
    return await _shift_out(db, shift)


@router.put(
    "/shifts/{shift_id}",
    response_model=ShiftOut,
    summary="Sửa ca",
    description=(
        "Gửi đủ các trường, kể cả lịch: thứ không có trong `days` thành ngày nghỉ. Chỉ áp dụng cho lần chấm sau: "
        "số phút muộn / về sớm / công của bản ghi cũ đã tính lúc chấm, không đổi."
    ),
)
async def update_shift(
    shift_id: int,
    body: ShiftIn,
    _: User = Depends(require_permission("attendance.manage")),
    db: AsyncSession = Depends(get_db),
):
    shift = await db.get(AttendanceShift, shift_id)
    if shift is None:
        raise not_found("ca làm việc")
    await _ensure_shift_name_free(db, body.name, exclude_id=shift_id)
    if shift.is_default and not body.is_default:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "Phải có một ca mặc định: hãy chọn ca khác làm mặc định"
        )
    if body.is_default and not shift.is_default:
        await _make_default(db, shift_id)
    for field, value in body.model_dump(exclude={"days"}).items():
        setattr(shift, field, value)
    # Sửa tại chỗ theo thứ (không xoá rồi tạo lại cùng khoá chính)
    existing = {d.weekday: d for d in shift.days}
    for day in body.days:
        if row := existing.pop(day.weekday, None):
            for field, value in _day_values(day).items():
                setattr(row, field, value)
        else:
            shift.days.append(AttendanceShiftDay(**_day_values(day)))
    for row in existing.values():
        shift.days.remove(row)
    await db.commit()
    return await _shift_out(db, shift)


@router.delete("/shifts/{shift_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_shift(
    shift_id: int,
    _: User = Depends(require_permission("attendance.manage")),
    db: AsyncSession = Depends(get_db),
):
    shift = await db.get(AttendanceShift, shift_id)
    if shift is None:
        raise not_found("ca làm việc")
    if shift.is_default:
        raise HTTPException(status.HTTP_409_CONFLICT, "Không xoá được ca mặc định")
    if await db.scalar(select(exists().where(AttendanceRecord.shift_id == shift_id))):
        raise HTTPException(status.HTTP_409_CONFLICT, "Ca đã có bản ghi chấm công, không xoá được")
    await db.delete(shift)  # user đang gán ca này -> về ca mặc định (FK ON DELETE SET NULL)
    await db.commit()


@router.put(
    "/users/{user_id}/shift",
    response_model=UserShiftOut,
    summary="Gán ca cho nhân viên (null = ca mặc định)",
    description="Có hiệu lực từ hôm nay (công hôm nay đã chấm được tính lại theo ca mới); ngày trước giữ ca lúc chấm.",
)
async def assign_shift(
    user_id: int,
    body: ShiftAssign,
    _: User = Depends(require_permission("attendance.manage")),
    db: AsyncSession = Depends(get_db),
):
    target = await db.get(User, user_id)
    if target is None or target.deleted_at is not None:
        raise not_found("người dùng")
    shifts = await load_shifts(db)
    if body.shift_id is not None:
        _shift_by_id(shifts, body.shift_id)
    target.attendance_shift_id = body.shift_id
    # Có hiệu lực từ hôm nay: đã chấm trước khi đổi ca thì tính lại công hôm nay theo ca mới
    if record := await _today_record(db, user_id, work_date_of(await _db_now(db))):
        recompute(record, shifts.of_user(target), await approved_ot(db, user_id, record.work_date))
    await db.commit()
    return UserShiftOut(
        user_id=user_id,
        assigned_shift_id=body.shift_id,
        shift=ShiftBrief.model_validate(shifts.of_user(target)),
    )


# ---------------------------------------------------------------- Bảng công


@router.get("/records", response_model=Page[RecordOut], summary="Bảng công của mọi người")
async def list_records(
    from_: date | None = Query(default=None, alias="from"),
    to: date | None = None,
    user_id: int | None = None,
    flag: Literal["late", "early_leave", "missing_checkout"] | None = None,
    page: int = Query(default=1, ge=1),
    size: int = Query(default=50, ge=1, le=200),
    _: User = Depends(require_permission("attendance.view")),
    db: AsyncSession = Depends(get_db),
):
    today = work_date_of(await _db_now(db))
    stmt = (
        select(AttendanceRecord)
        .join(User, User.id == AttendanceRecord.user_id)
        .join(AttendanceShift, AttendanceShift.id == AttendanceRecord.shift_id)
    )
    if from_:
        stmt = stmt.where(AttendanceRecord.work_date >= from_)
    if to:
        stmt = stmt.where(AttendanceRecord.work_date <= to)
    if user_id:
        stmt = stmt.where(AttendanceRecord.user_id == user_id)
    if flag == "late":
        stmt = stmt.where(AttendanceRecord.late_minutes > AttendanceShift.late_grace_minutes)
    elif flag == "early_leave":
        stmt = stmt.where(
            AttendanceRecord.check_out_at.is_not(None),
            AttendanceRecord.early_leave_minutes > AttendanceShift.early_grace_minutes,
        )
    elif flag == "missing_checkout":
        stmt = stmt.where(AttendanceRecord.check_out_at.is_(None), AttendanceRecord.work_date < today)

    total = await db.scalar(select(func.count()).select_from(stmt.subquery()))
    records = list(
        await db.scalars(
            stmt.order_by(AttendanceRecord.work_date.desc(), User.full_name).limit(size).offset((page - 1) * size)
        )
    )
    items = await _record_outs(db, records, today, await load_shifts(db), with_user=True)
    return {"items": items, "total": total or 0, "page": page, "size": size}


def _shift_by_id(shifts: Shifts, shift_id: int) -> AttendanceShift:
    if shift_id not in shifts.by_id:
        raise not_found("ca làm việc")
    return shifts.by_id[shift_id]


def _check_times(record: AttendanceRecord) -> None:
    if record.check_out_at is not None and record.check_out_at < record.check_in_at:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Giờ về phải sau giờ vào")


async def _admin_ot(
    db: AsyncSession,
    admin: User,
    user_id: int,
    day: date,
    start: time | None,
    end: time | None,
    reason: str,
    shift: AttendanceShift,
) -> AttendanceOtRequest | None:
    """OT áp dụng khi quản lý thêm / sửa công. Không nhập khung OT: dùng đơn OT đã duyệt của ngày đó (nếu có),
    ngày T7 / CN không có OT thì không có công OT. Có khung OT (chỉ T7 / CN): ghi nhận OT đã duyệt luôn (x2 công),
    sửa đơn đang chờ / đã duyệt của ngày đó hoặc tạo đơn mới."""
    if start is None or end is None:
        return await approved_ot(db, user_id, day)
    if user_id == admin.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Không tự ghi nhận OT cho chính mình")
    if error := ot_error(day, start, end, shift):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, error)
    ot = await db.scalar(
        select(AttendanceOtRequest)
        .where(
            AttendanceOtRequest.user_id == user_id,
            AttendanceOtRequest.work_date == day,
            AttendanceOtRequest.status.in_(("pending", "approved")),
        )
        .with_for_update()
    )
    if ot is None:
        ot = AttendanceOtRequest(user_id=user_id, work_date=day, multiplier=OT_MULTIPLIER, reason=reason)
        db.add(ot)
    ot.start_time, ot.end_time = start, end
    if ot.status != "approved" or ot.reviewed_by is None:
        ot.reviewed_at = await _db_now(db)
    ot.status, ot.reviewed_by = "approved", admin.id
    ot.review_note = f"Quản lý ghi nhận khi chỉnh công: {reason}"
    return ot


@router.post(
    "/records",
    response_model=RecordOut,
    status_code=status.HTTP_201_CREATED,
    summary="Thêm công cho ngày nhân viên quên chấm (bắt buộc lý do)",
)
async def create_record(
    body: RecordCreate,
    admin: User = Depends(require_permission("attendance.manage")),
    db: AsyncSession = Depends(get_db),
):
    today = work_date_of(await _db_now(db))
    if body.work_date > today:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Không thêm công cho ngày trong tương lai")
    target = await db.get(User, body.user_id)
    if target is None or target.deleted_at is not None:
        raise not_found("người dùng")
    if await _today_record(db, body.user_id, body.work_date):
        raise HTTPException(status.HTTP_409_CONFLICT, "Ngày này đã có công, hãy sửa bản ghi có sẵn")
    shifts = await load_shifts(db)
    shift = _shift_by_id(shifts, body.shift_id) if body.shift_id else shifts.of_user(target)
    record = AttendanceRecord(
        user_id=body.user_id,
        work_date=body.work_date,
        check_in_at=at_time(body.work_date, body.check_in_time),
        check_out_at=at_time(body.work_date, body.check_out_time) if body.check_out_time else None,
        note=body.note,
        source="admin",
        adjusted_by=admin.id,
        adjusted_reason=body.adjusted_reason,
    )
    _check_times(record)
    ot = await _admin_ot(
        db, admin, body.user_id, body.work_date, body.ot_start_time, body.ot_end_time, body.adjusted_reason, shift
    )
    recompute(record, shift, ot)
    db.add(record)
    await db.commit()
    return await _record_out(db, record, today, shifts)


@router.patch("/records/{record_id}", response_model=RecordOut, summary="Sửa giờ vào / về (bắt buộc lý do)")
async def update_record(
    record_id: int,
    body: RecordUpdate,
    admin: User = Depends(require_permission("attendance.manage")),
    db: AsyncSession = Depends(get_db),
):
    record = await db.get(AttendanceRecord, record_id)
    if record is None:
        raise not_found("bản ghi chấm công")
    fields = body.model_fields_set
    if body.check_in_time is not None:
        record.check_in_at = at_time(record.work_date, body.check_in_time)
    if "check_out_time" in fields:
        record.check_out_at = at_time(record.work_date, body.check_out_time) if body.check_out_time else None
    if "note" in fields:
        record.note = body.note
    record.source, record.adjusted_by, record.adjusted_reason = "admin", admin.id, body.adjusted_reason
    shifts = await load_shifts(db)
    shift = _shift_by_id(shifts, body.shift_id) if body.shift_id else shifts.of_record(record)
    _check_times(record)
    ot = await _admin_ot(
        db, admin, record.user_id, record.work_date, body.ot_start_time, body.ot_end_time, body.adjusted_reason, shift
    )
    recompute(record, shift, ot)
    await db.commit()
    return await _record_out(db, record, work_date_of(await _db_now(db)), shifts)


@router.delete("/records/{record_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_record(
    record_id: int,
    _: User = Depends(require_permission("attendance.manage")),
    db: AsyncSession = Depends(get_db),
):
    record = await db.get(AttendanceRecord, record_id)
    if record is None:
        raise not_found("bản ghi chấm công")
    await db.delete(record)
    await db.commit()


# ---------------------------------------------------------------- Làm thêm giờ (OT)


async def _ot_outs(db: AsyncSession, requests: list[AttendanceOtRequest]) -> list[OtRequestOut]:
    """Kèm người đăng ký / người duyệt, công OT nếu làm đủ khung, và công OT thực tế của đơn đã duyệt
    (theo bản ghi chấm công của ngày đó)."""
    if not requests:
        return []
    users = await _user_briefs(db, {r.user_id for r in requests} | {r.reviewed_by for r in requests if r.reviewed_by})
    approved = [r for r in requests if r.status == "approved"]
    records: dict[tuple[int, date], AttendanceRecord] = {}
    if approved:
        rows = await db.scalars(
            select(AttendanceRecord).where(
                AttendanceRecord.user_id.in_({r.user_id for r in approved}),
                AttendanceRecord.work_date.in_({r.work_date for r in approved}),
            )
        )
        records = {(x.user_id, x.work_date): x for x in rows}
    outs = []
    for r in requests:
        planned = ot_planned_minutes(r.work_date, r.start_time, r.end_time)
        rec = records.get((r.user_id, r.work_date)) if r.status == "approved" else None
        outs.append(
            OtRequestOut.model_validate(r).model_copy(
                update={
                    "user": users.get(r.user_id),
                    "reviewer": users.get(r.reviewed_by) if r.reviewed_by else None,
                    "planned_minutes": planned,
                    "planned_credit": float(ot_credit(planned, r.multiplier)),
                    "ot_minutes": rec.ot_minutes if rec else None,
                    "ot_credit": float(rec.ot_credit) if rec else None,
                }
            )
        )
    return outs


async def _get_ot(db: AsyncSession, request_id: int) -> AttendanceOtRequest:
    ot = await db.get(AttendanceOtRequest, request_id, with_for_update=True)
    if ot is None:
        raise not_found("đơn OT")
    return ot


async def _apply_ot_to_day(db: AsyncSession, ot: AttendanceOtRequest) -> None:
    """Đơn đổi trạng thái -> tính lại công OT của ngày đó nếu đã chấm (giữ nguyên công ngày thường).
    Mỗi ngày chỉ có tối đa một đơn chờ / đã duyệt, nên đơn này không còn hiệu lực = ngày đó không có OT."""
    if record := await _today_record(db, ot.user_id, ot.work_date, lock=True):
        shifts = await load_shifts(db)
        apply_ot(record, shifts.of_record(record), ot if ot.status == "approved" else None)


@router.post(
    "/ot-requests",
    response_model=OtRequestOut,
    status_code=status.HTTP_201_CREATED,
    summary="Đăng ký OT (chiều T7 / chủ nhật)",
    description=(
        "Khung OT không được trùng giờ làm của ca trong ngày đó (T7 ca Hành chính: bắt đầu từ 12:00). Quản lý duyệt "
        "rồi mới tính công: số giờ có mặt trong khung (trừ nghỉ trưa 12:00 - 13:30) / 8 x 2. Đăng ký được cho tháng "
        "này và tháng trước (quên đăng ký trước khi làm)."
    ),
)
async def create_ot_request(
    body: OtRequestCreate,
    user: User = Depends(require_permission("attendance.checkin")),
    db: AsyncSession = Depends(get_db),
):
    today = work_date_of(await _db_now(db))
    earliest = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
    if body.work_date < earliest:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Chỉ đăng ký OT cho tháng này và tháng trước")
    shifts = await load_shifts(db)
    # Ngày đã chấm công thì theo ca ghi trên bản ghi, chưa chấm thì theo ca hiện tại
    record = await _today_record(db, user.id, body.work_date)
    shift = shifts.of_record(record) if record else shifts.of_user(user)
    if error := ot_error(body.work_date, body.start_time, body.end_time, shift):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, error)
    duplicate = HTTPException(
        status.HTTP_409_CONFLICT,
        f"Ngày {body.work_date:%d/%m} bạn đã có đơn OT đang chờ duyệt hoặc đã duyệt; muốn đổi giờ thì huỷ đơn cũ trước",
    )
    active = exists().where(
        AttendanceOtRequest.user_id == user.id,
        AttendanceOtRequest.work_date == body.work_date,
        AttendanceOtRequest.status.in_(("pending", "approved")),
    )
    if await db.scalar(select(active)):
        raise duplicate
    ot = AttendanceOtRequest(user_id=user.id, **body.model_dump(), multiplier=OT_MULTIPLIER)
    db.add(ot)
    try:
        await db.commit()
    except IntegrityError as exc:  # hai request cùng lúc: unique index uq_attendance_ot_requests_active
        await db.rollback()
        raise duplicate from exc
    return (await _ot_outs(db, [ot]))[0]


@router.get("/ot-requests/me", response_model=list[OtRequestOut], summary="Đơn OT của tôi")
async def my_ot_requests(
    month: str | None = Query(default=None, pattern=MONTH_PATTERN, description="YYYY-MM; bỏ trống = tất cả"),
    user: User = Depends(require_permission("attendance.checkin")),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(AttendanceOtRequest).where(AttendanceOtRequest.user_id == user.id)
    if month:
        stmt = stmt.where(AttendanceOtRequest.work_date.between(*_month_range(month)))
    rows = await db.scalars(stmt.order_by(AttendanceOtRequest.work_date.desc(), AttendanceOtRequest.id.desc()))
    return await _ot_outs(db, list(rows))


@router.get("/ot-requests", response_model=Page[OtRequestOut], summary="Đơn OT của mọi người")
async def list_ot_requests(
    month: str | None = Query(default=None, pattern=MONTH_PATTERN, description="YYYY-MM (theo ngày OT)"),
    status_: OtStatus | None = Query(default=None, alias="status"),
    user_id: int | None = None,
    page: int = Query(default=1, ge=1),
    size: int = Query(default=50, ge=1, le=200),
    _: User = Depends(require_permission("attendance.view")),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(AttendanceOtRequest)
    if month:
        stmt = stmt.where(AttendanceOtRequest.work_date.between(*_month_range(month)))
    if status_:
        stmt = stmt.where(AttendanceOtRequest.status == status_)
    if user_id:
        stmt = stmt.where(AttendanceOtRequest.user_id == user_id)
    total = await db.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = await db.scalars(
        stmt.order_by(AttendanceOtRequest.work_date.desc(), AttendanceOtRequest.id.desc())
        .limit(size)
        .offset((page - 1) * size)
    )
    return {"items": await _ot_outs(db, list(rows)), "total": total or 0, "page": page, "size": size}


@router.post(
    "/ot-requests/{request_id}/cancel",
    response_model=OtRequestOut,
    summary="Huỷ đơn OT của tôi",
    description="Huỷ được đơn đang chờ duyệt, hoặc đơn đã duyệt cho ngày chưa tới.",
)
async def cancel_ot_request(
    request_id: int,
    user: User = Depends(require_permission("attendance.checkin")),
    db: AsyncSession = Depends(get_db),
):
    ot = await _get_ot(db, request_id)
    if ot.user_id != user.id:
        raise not_found("đơn OT")
    today = work_date_of(await _db_now(db))
    if not (ot.status == "pending" or (ot.status == "approved" and ot.work_date > today)):
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Chỉ huỷ được đơn đang chờ duyệt, hoặc đơn đã duyệt cho ngày chưa tới"
        )
    ot.status = "cancelled"
    await _apply_ot_to_day(db, ot)
    await db.commit()
    return (await _ot_outs(db, [ot]))[0]


@router.post(
    "/ot-requests/{request_id}/approve",
    response_model=OtRequestOut,
    summary="Duyệt đơn OT",
    description="Ngày OT đã chấm công thì công OT được tính ngay; chưa chấm thì tính lúc check-out.",
)
async def approve_ot_request(
    request_id: int,
    body: OtApprove | None = None,
    admin: User = Depends(require_permission("attendance.manage")),
    db: AsyncSession = Depends(get_db),
):
    ot = await _get_ot(db, request_id)
    if ot.status != "pending":
        raise HTTPException(status.HTTP_409_CONFLICT, "Đơn OT này đã được xử lý")
    if ot.user_id == admin.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Không tự duyệt đơn OT của mình")
    ot.status, ot.reviewed_by, ot.reviewed_at = "approved", admin.id, await _db_now(db)
    ot.review_note = body.note if body else None
    await _apply_ot_to_day(db, ot)
    await db.commit()
    return (await _ot_outs(db, [ot]))[0]


@router.post(
    "/ot-requests/{request_id}/reject",
    response_model=OtRequestOut,
    summary="Từ chối đơn OT (bắt buộc lý do)",
    description="Từ chối được cả đơn đã duyệt (thu hồi): công OT của ngày đó về 0.",
)
async def reject_ot_request(
    request_id: int,
    body: OtReject,
    admin: User = Depends(require_permission("attendance.manage")),
    db: AsyncSession = Depends(get_db),
):
    ot = await _get_ot(db, request_id)
    if ot.status not in ("pending", "approved"):
        raise HTTPException(status.HTTP_409_CONFLICT, "Đơn OT này đã bị từ chối hoặc đã huỷ")
    if ot.user_id == admin.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Không tự xử lý đơn OT của mình")
    ot.status, ot.reviewed_by, ot.reviewed_at, ot.review_note = "rejected", admin.id, await _db_now(db), body.note
    await _apply_ot_to_day(db, ot)
    await db.commit()
    return (await _ot_outs(db, [ot]))[0]


# ---------------------------------------------------------------- Tổng hợp


async def _summary(db: AsyncSession, month: str) -> SummaryOut:
    start, end = _month_range(month)
    today = work_date_of(await _db_now(db))
    # Người phải chấm công: có quyền attendance.checkin qua vai trò hệ thống (đang hoạt động), hoặc có công trong tháng
    has_checkin_role = exists().where(
        UserRole.user_id == User.id,
        role_permissions.c.role_id == UserRole.role_id,
        Permission.id == role_permissions.c.permission_id,
        Permission.code == "attendance.checkin",
    )
    in_month = and_(AttendanceRecord.work_date >= start, AttendanceRecord.work_date <= end)
    has_record = exists().where(AttendanceRecord.user_id == User.id, in_month)
    users = list(
        await db.scalars(
            select(User)
            .where(
                User.deleted_at.is_(None),
                or_(and_(has_checkin_role, User.status == UserStatus.active), has_record),
            )
            .order_by(User.full_name)
        )
    )
    by_user: dict[int, list[AttendanceRecord]] = {u.id: [] for u in users}
    for r in await db.scalars(select(AttendanceRecord).where(in_month, AttendanceRecord.user_id.in_(list(by_user)))):
        by_user[r.user_id].append(r)

    shifts = await load_shifts(db)
    rows = []
    for u in users:
        tally = _tally(by_user[u.id], start, end, today, work_date_of(u.created_at), shifts, u)
        tally.pop("absent")
        rows.append(
            SummaryRow(
                user=UserBrief.model_validate(u),
                shift=ShiftBrief.model_validate(shifts.of_user(u)),
                assigned_shift_id=u.attendance_shift_id,
                **tally,
            )
        )
    return SummaryOut(month=month, rows=rows)


@router.get("/summary", response_model=SummaryOut, summary="Tổng hợp công theo người trong tháng")
async def summary(
    month: str = Query(pattern=MONTH_PATTERN, description="YYYY-MM"),
    _: User = Depends(require_permission("attendance.view")),
    db: AsyncSession = Depends(get_db),
):
    return await _summary(db, month)


@router.get("/summary/export", summary="Tải tổng hợp tháng dạng CSV (mở bằng Excel)")
async def export_summary(
    month: str = Query(pattern=MONTH_PATTERN, description="YYYY-MM"),
    _: User = Depends(require_permission("attendance.view")),
    db: AsyncSession = Depends(get_db),
) -> Response:
    data = await _summary(db, month)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Tài khoản",
            "Họ tên",
            "Ca",
            "Ngày làm việc",
            "Ngày có mặt",
            "Vắng",
            "Đi muộn (lần)",
            "Đi muộn (phút)",
            "Về sớm (lần)",
            "Về sớm (phút)",
            "Thiếu check-out",
            "Giờ làm",
            "Công chuẩn",
            "Công",
            "Giờ OT",
            "Công OT (x2)",
            "Tổng công",
        ]
    )
    for r in data.rows:
        writer.writerow(
            [
                r.user.username,
                r.user.full_name,
                r.shift.name,
                r.work_days,
                r.present_days,
                r.absent_days,
                r.late_count,
                r.late_minutes,
                r.early_leave_count,
                r.early_leave_minutes,
                r.missing_checkout_count,
                round(r.worked_minutes / 60, 1),
                r.expected_credit,
                r.credit,
                round(r.ot_minutes / 60, 1),
                r.ot_credit,
                r.total_credit,
            ]
        )
    # BOM để Excel nhận đúng UTF-8 (tiếng Việt có dấu)
    return Response(
        content="﻿" + buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="cham-cong-{month}.csv"'},
    )


@router.get("/events", response_model=Page[EventOut], summary="Log các lần bấm chấm công (kể cả bị từ chối)")
async def list_events(
    user_id: int | None = None,
    accepted: bool | None = None,
    page: int = Query(default=1, ge=1),
    size: int = Query(default=50, ge=1, le=200),
    _: User = Depends(require_permission("attendance.manage")),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(AttendanceEvent)
    if user_id:
        stmt = stmt.where(AttendanceEvent.user_id == user_id)
    if accepted is not None:
        stmt = stmt.where(AttendanceEvent.accepted == accepted)
    total = await db.scalar(select(func.count()).select_from(stmt.subquery()))
    events = list(await db.scalars(stmt.order_by(AttendanceEvent.id.desc()).limit(size).offset((page - 1) * size)))
    users = await _user_briefs(db, {e.user_id for e in events})
    items = [EventOut.model_validate(e).model_copy(update={"user": users.get(e.user_id)}) for e in events]
    return {"items": items, "total": total or 0, "page": page, "size": size}
