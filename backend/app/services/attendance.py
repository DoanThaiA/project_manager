"""Chấm công theo IP: so IP với mạng công ty, tính phút đi muộn / về sớm / giờ làm theo ca của user, công OT."""

import ipaddress
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal

from fastapi import HTTPException, status
from sqlalchemy import cast, func, select
from sqlalchemy.dialects.postgresql import INET
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models import (
    AttendanceNetwork,
    AttendanceOtRequest,
    AttendanceRecord,
    AttendanceShift,
    AttendanceShiftDay,
    User,
)

# Việt Nam không có giờ mùa hè: múi giờ cố định, không cần dữ liệu tzdata (Windows, image slim)
VN_TZ = timezone(timedelta(hours=7))

# Dải quá rộng thì cả một nhà mạng chấm được -> chặn
MIN_PREFIX = {4: 24, 6: 48}

# Làm thêm giờ (docs/ATTENDANCE.md mục 2.6): chỉ chiều T7 và chủ nhật, công OT x2 (200% lương ngày nghỉ hằng tuần)
OT_WEEKDAYS = {6, 7}
OT_MULTIPLIER = Decimal(2)
MINUTES_PER_CREDIT = 480  # 1 công = 8 giờ (ca Hành chính 08:00 - 17:30, nghỉ trưa 1h30)
OT_BREAK = (time(12), time(13, 30))  # nghỉ trưa không tính OT: OT cả ngày CN 08:00 - 17:30 = 8 giờ = 2 công


def local(at: datetime) -> datetime:
    return at.astimezone(VN_TZ)


def work_date_of(at: datetime) -> date:
    return local(at).date()


def at_time(day: date, t: time) -> datetime:
    return datetime.combine(day, t, tzinfo=VN_TZ)


def schedule_of(shift: AttendanceShift, day: date) -> AttendanceShiftDay | None:
    """Lịch của ca trong ngày `day` (theo thứ); None = ngày nghỉ của ca."""
    return next((d for d in shift.days if d.weekday == day.isoweekday()), None)


def is_work_day(day: date, shift: AttendanceShift) -> bool:
    return schedule_of(shift, day) is not None


def _minutes(delta: timedelta) -> int:
    return max(0, int(delta.total_seconds() // 60))


def late_minutes(day: date, check_in: datetime, sched: AttendanceShiftDay | None) -> int:
    """Ngày nghỉ (không có lịch) thì không tính muộn."""
    return _minutes(check_in - at_time(day, sched.start_time)) if sched else 0


def early_leave_minutes(day: date, check_out: datetime, sched: AttendanceShiftDay | None) -> int:
    return _minutes(at_time(day, sched.end_time) - check_out) if sched else 0


def worked_minutes(day: date, check_in: datetime, check_out: datetime, sched: AttendanceShiftDay | None) -> int:
    """Giờ ra - giờ vào, trừ phần trùng giờ nghỉ trưa của ngày đó (nếu có)."""
    total = check_out - check_in
    if sched is None or sched.break_start is None or sched.break_end is None:
        return _minutes(total)
    overlap = min(check_out, at_time(day, sched.break_end)) - max(check_in, at_time(day, sched.break_start))
    return _minutes(total - max(overlap, timedelta(0)))


def _minutes_outside_break(day: date, begin: datetime, finish: datetime) -> int:
    """Số phút trong [begin, finish] trừ phần trùng giờ nghỉ trưa OT_BREAK."""
    if finish <= begin:
        return 0
    lunch = min(finish, at_time(day, OT_BREAK[1])) - max(begin, at_time(day, OT_BREAK[0]))
    return _minutes(finish - begin - max(lunch, timedelta(0)))


def ot_planned_minutes(day: date, start: time, end: time) -> int:
    """Số phút OT của khung đăng ký nếu làm đủ (trừ nghỉ trưa)."""
    return _minutes_outside_break(day, at_time(day, start), at_time(day, end))


def ot_minutes(record: AttendanceRecord, ot: AttendanceOtRequest, shift: AttendanceShift) -> int:
    """Phút có mặt trong khung OT đã duyệt, trừ nghỉ trưa; thiếu check-out = 0. Vào muộn / về sớm trong số
    phút cho phép của ca vẫn tính đủ khung (như đi muộn trong số phút cho phép không bị tính là muộn)."""
    if record.check_out_at is None:
        return 0
    day = record.work_date
    start, end = at_time(day, ot.start_time), at_time(day, ot.end_time)
    begin, finish = max(record.check_in_at, start), min(record.check_out_at, end)
    if finish <= begin:
        return 0
    if begin - start <= timedelta(minutes=shift.late_grace_minutes):
        begin = start
    if end - finish <= timedelta(minutes=shift.early_grace_minutes):
        finish = end
    return _minutes_outside_break(day, begin, finish)


def ot_credit(minutes: int, multiplier: Decimal) -> Decimal:
    """Công OT = số giờ OT / 8 x hệ số: chiều T7 đủ 4 giờ x2 = 1 công, CN đủ 8 giờ x2 = 2 công."""
    return (Decimal(minutes) * multiplier / MINUTES_PER_CREDIT).quantize(Decimal("0.01"), ROUND_HALF_UP)


def ot_error(day: date, start: time, end: time, shift: AttendanceShift) -> str | None:
    """Lý do khung OT không hợp lệ (None = hợp lệ): chỉ T7 / CN, không trùng giờ làm của ca, không nằm trọn
    trong giờ nghỉ trưa."""
    if day.isoweekday() not in OT_WEEKDAYS:
        return "Chỉ đăng ký OT cho chiều thứ 7 và chủ nhật"
    if not start < end:
        return "Giờ kết thúc OT phải sau giờ bắt đầu"
    sched = schedule_of(shift, day)
    if sched and start < sched.end_time and sched.start_time < end:
        return (
            f"Khung OT trùng giờ làm của ca {shift.name} ({sched.start_time:%H:%M} - {sched.end_time:%H:%M}): "
            f"hãy bắt đầu từ {sched.end_time:%H:%M}"
        )
    if ot_planned_minutes(day, start, end) == 0:
        return "Khung OT nằm trọn trong giờ nghỉ trưa"
    return None


def recompute(record: AttendanceRecord, shift: AttendanceShift, ot: AttendanceOtRequest | None) -> None:
    """Tính lại số phút + số công từ giờ vào / ra hiện tại của bản ghi, theo lịch của ca trong ngày đó.
    Công: có đủ giờ vào + giờ về trong ngày làm việc của ca thì được công của ngày (đi muộn / về sớm không trừ).
    Công OT: theo đơn OT đã duyệt của ngày đó (`ot`, None = không có OT)."""
    sched = schedule_of(shift, record.work_date)
    record.shift_id = shift.id
    record.late_minutes = late_minutes(record.work_date, record.check_in_at, sched)
    if record.check_out_at is None:
        record.early_leave_minutes, record.worked_minutes, record.credit = 0, None, Decimal(0)
    else:
        record.early_leave_minutes = early_leave_minutes(record.work_date, record.check_out_at, sched)
        record.worked_minutes = worked_minutes(record.work_date, record.check_in_at, record.check_out_at, sched)
        record.credit = sched.credit if sched else Decimal(0)
    apply_ot(record, shift, ot)


def apply_ot(record: AttendanceRecord, shift: AttendanceShift, ot: AttendanceOtRequest | None) -> None:
    """Chỉ tính lại phần OT (khi đơn OT được duyệt / từ chối / huỷ): giữ nguyên công ngày thường đã tính lúc chấm."""
    record.ot_minutes = ot_minutes(record, ot, shift) if ot else 0
    record.ot_credit = ot_credit(record.ot_minutes, ot.multiplier) if ot else Decimal(0)


async def approved_ot(db: AsyncSession, user_id: int, day: date) -> AttendanceOtRequest | None:
    """Đơn OT đã duyệt của user trong ngày (mỗi ngày tối đa một đơn còn hiệu lực)."""
    return await db.scalar(
        select(AttendanceOtRequest).where(
            AttendanceOtRequest.user_id == user_id,
            AttendanceOtRequest.work_date == day,
            AttendanceOtRequest.status == "approved",
        )
    )


def flags(record: AttendanceRecord, today: date, shift: AttendanceShift) -> dict[str, bool]:
    """Trạng thái suy ra khi đọc (không lưu), nên đổi số phút cho phép không làm dữ liệu cũ sai."""
    return {
        "is_late": record.late_minutes > shift.late_grace_minutes,
        "is_early_leave": record.check_out_at is not None and record.early_leave_minutes > shift.early_grace_minutes,
        "missing_checkout": record.check_out_at is None and record.work_date < today,
    }


class Shifts:
    """Toàn bộ ca (vài dòng, kèm lịch) nạp một lần cho mỗi request: tra theo id, ca mặc định, ca của user."""

    def __init__(self, shifts: list[AttendanceShift]):
        self.by_id = {s.id: s for s in shifts}
        self.default = next(s for s in shifts if s.is_default)

    def of_user(self, user: User) -> AttendanceShift:
        return self.by_id.get(user.attendance_shift_id) or self.default

    def of_record(self, record: AttendanceRecord) -> AttendanceShift:
        return self.by_id.get(record.shift_id) or self.default


async def load_shifts(db: AsyncSession) -> Shifts:
    return Shifts(list(await db.scalars(select(AttendanceShift).order_by(AttendanceShift.id))))


async def match_network(db: AsyncSession, ip: str | None) -> AttendanceNetwork | None:
    """Mạng công ty đang bật chứa IP này (hẹp nhất trước)."""
    if ip is None:
        return None
    return await db.scalar(
        select(AttendanceNetwork)
        .where(AttendanceNetwork.is_active, AttendanceNetwork.cidr.op(">>=")(cast(ip, INET)))
        .order_by(func.masklen(AttendanceNetwork.cidr).desc())
        .limit(1)
    )


def normalize_cidr(value: str) -> str:
    """'113.161.10.20' -> '113.161.10.20/32'; '1.2.3.4/24' -> '1.2.3.0/24'. Chặn dải quá rộng / IP nội bộ."""
    try:
        net = ipaddress.ip_network(value.strip(), strict=False)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"IP / dải IP không hợp lệ: {value}") from exc
    if net.prefixlen < MIN_PREFIX[net.version]:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"Dải IP quá rộng: IPv{net.version} tối thiểu /{MIN_PREFIX[net.version]}",
        )
    # Server không bao giờ thấy IP nội bộ của client thật; máy dev bật ATTENDANCE_ALLOW_PRIVATE_NETWORKS để test
    if not net.is_global and not settings.attendance_allow_private_networks:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"{net} là IP nội bộ, hãy nhập IP công cộng của văn phòng",
        )
    return str(net)


def network_of_ip(ip: str) -> str:
    """IP đang dùng -> CIDR để thêm vào danh sách: IPv4 /32, IPv6 /64 (mỗi máy một địa chỉ trong cùng prefix)."""
    addr = ipaddress.ip_address(ip)
    prefix = 32 if addr.version == 4 else 64
    return str(ipaddress.ip_network(f"{addr}/{prefix}", strict=False))
