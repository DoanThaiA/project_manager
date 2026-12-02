"""Đăng ký làm thêm giờ (OT) chiều T7 / chủ nhật: duyệt rồi mới tính công OT x2 (docs/ATTENDANCE.md mục 2.6)."""

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.db.session import AsyncSessionLocal
from app.models import ActivityLog
from app.services.attendance import VN_TZ, ot_credit, ot_error, ot_minutes, ot_planned_minutes, work_date_of

STAFF = "po.an"  # PROJECT_MANAGER: có attendance.checkin, test chấm công cũ không dùng
SAT, SUN = date(2026, 10, 10), date(2026, 10, 11)

# Ca Hành chính sau migration 0014: T2 - T6 08:00 - 17:30, T7 08:00 - 12:00, CN nghỉ
OFFICE = SimpleNamespace(
    name="Hành chính",
    late_grace_minutes=5,
    early_grace_minutes=0,
    days=[
        *(
            SimpleNamespace(weekday=w, start_time=time(8), end_time=time(17, 30), credit=Decimal(1))
            for w in range(1, 6)
        ),
        SimpleNamespace(weekday=6, start_time=time(8), end_time=time(12), credit=Decimal("0.5")),
    ],
)
MORNING_ONLY = SimpleNamespace(name="Ca sáng", late_grace_minutes=5, early_grace_minutes=0, days=OFFICE.days[:5])


def _vn(day: date, hh: int, mm: int) -> datetime:
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=VN_TZ)


def _record(day: date, check_in: tuple[int, int], check_out: tuple[int, int] | None):
    return SimpleNamespace(
        work_date=day, check_in_at=_vn(day, *check_in), check_out_at=check_out and _vn(day, *check_out)
    )


def _ot(start: time, end: time):
    return SimpleNamespace(start_time=start, end_time=end, multiplier=Decimal(2))


# ---------------------------------------------------------------- Tính toán


def test_ot_window_rules():
    assert ot_error(SAT, time(13, 30), time(17, 30), OFFICE) is None
    assert ot_error(SAT, time(12), time(17, 30), OFFICE) is None  # ngay sau giờ về T7
    assert ot_error(SUN, time(8), time(17, 30), OFFICE) is None
    assert "thứ 7 và chủ nhật" in ot_error(date(2026, 10, 12), time(18), time(21), OFFICE)  # thứ 2
    assert "trùng giờ làm" in ot_error(SAT, time(10), time(17, 30), OFFICE)  # sáng T7 là giờ làm của ca
    assert "nghỉ trưa" in ot_error(SAT, time(12), time(13, 30), OFFICE)
    assert ot_error(SAT, time(8), time(12), MORNING_ONLY) is None  # ca sáng nghỉ T7: OT cả sáng T7 được


def test_ot_credit_is_double_hours_over_eight():
    assert ot_planned_minutes(SAT, time(13, 30), time(17, 30)) == 240
    assert ot_planned_minutes(SUN, time(8), time(17, 30)) == 480  # trừ nghỉ trưa 12:00 - 13:30
    assert ot_credit(240, Decimal(2)) == Decimal("1.00")  # chiều T7 đủ 4 giờ x2 = 1 công
    assert ot_credit(480, Decimal(2)) == Decimal("2.00")  # CN đủ 8 giờ x2 = 2 công
    assert ot_credit(225, Decimal(2)) == Decimal("0.94")


def test_ot_minutes_follow_presence_in_window():
    afternoon = _ot(time(13, 30), time(17, 30))
    assert ot_minutes(_record(SAT, (8, 0), (17, 35)), afternoon, OFFICE) == 240  # cả ngày T7, về sau giờ OT
    assert ot_minutes(_record(SAT, (13, 34), (17, 30)), afternoon, OFFICE) == 240  # muộn trong 5 phút cho phép
    assert ot_minutes(_record(SAT, (13, 40), (17, 30)), afternoon, OFFICE) == 230
    assert ot_minutes(_record(SAT, (8, 0), (15, 30)), afternoon, OFFICE) == 120  # về sớm
    assert ot_minutes(_record(SAT, (8, 0), (12, 5)), afternoon, OFFICE) == 0  # không ở lại chiều
    assert ot_minutes(_record(SAT, (8, 0), None), afternoon, OFFICE) == 0  # thiếu check-out
    full_day = _ot(time(8), time(17, 30))
    assert ot_minutes(_record(SUN, (8, 10), (16, 30)), full_day, OFFICE) == 410  # 8h20 - 1h30 nghỉ trưa


# ---------------------------------------------------------------- API


def _weekend_dates(today: date) -> tuple[date, date, date]:
    """T7 + CN tuần trước (đã qua, luôn trong tháng này / tháng trước) và CN tuần sau (chưa tới)."""
    monday = today - timedelta(days=today.weekday())
    return monday - timedelta(days=2), monday - timedelta(days=1), monday + timedelta(days=13)


@pytest.fixture(scope="module")
async def ids(client, login):
    async def user_id(username: str) -> int:
        return (await client.get("/auth/me", headers=await login(username))).json()["id"]

    return SimpleNamespace(staff=await user_id(STAFF), admin=await user_id("admin"))


async def _record_of(client, headers, user_id: int, day: date) -> dict:
    params = {"user_id": user_id, "from": day.isoformat(), "to": day.isoformat()}
    return (await client.get("/attendance/records", params=params, headers=headers)).json()["items"][0]


async def test_register_approve_and_credit(client, login, ids):
    staff, admin = await login(STAFF), await login("admin")
    sat, sun, _ = _weekend_dates(work_date_of(datetime.now(VN_TZ)))

    def ot(day: date, start: str, end: str) -> dict:
        return {"work_date": day.isoformat(), "start_time": start, "end_time": end, "reason": "Triển khai bản mới"}

    for bad in (ot(sat - timedelta(days=5), "18:00", "21:00"), ot(sat, "10:00", "17:30"), ot(sat, "17:30", "13:30")):
        assert (await client.post("/attendance/ot-requests", json=bad, headers=staff)).status_code == 422, bad
    too_old = date(sat.year - 1, sat.month, 1)
    resp = await client.post("/attendance/ot-requests", json=ot(too_old, "13:30", "17:30"), headers=staff)
    assert resp.status_code == 422 and "tháng trước" in resp.json()["detail"]

    created = await client.post("/attendance/ot-requests", json=ot(sat, "13:30", "17:30"), headers=staff)
    assert created.status_code == 201, created.text
    req = created.json()
    assert (req["status"], req["multiplier"], req["planned_minutes"], req["planned_credit"]) == ("pending", 2, 240, 1)
    dup = await client.post("/attendance/ot-requests", json=ot(sat, "14:00", "17:00"), headers=staff)
    assert dup.status_code == 409

    # Quên chấm T7, quản lý thêm công: chưa duyệt OT thì chỉ có 0,5 công ngày thường
    body = {"user_id": ids.staff, "work_date": sat.isoformat(), "adjusted_reason": "Quên chấm công"}
    rec = await client.post(
        "/attendance/records", json={**body, "check_in_time": "08:00", "check_out_time": "17:35"}, headers=admin
    )
    assert rec.status_code == 201, rec.text
    assert (rec.json()["credit"], rec.json()["ot_minutes"], rec.json()["ot_credit"]) == (0.5, 0, 0)

    assert (await client.post(f"/attendance/ot-requests/{req['id']}/approve", headers=staff)).status_code == 403
    approved = await client.post(f"/attendance/ot-requests/{req['id']}/approve", json={"note": "OK"}, headers=admin)
    assert approved.status_code == 200, approved.text
    a = approved.json()
    assert (a["status"], a["reviewer"]["username"], a["ot_minutes"], a["ot_credit"]) == ("approved", "admin", 240, 1)
    day = await _record_of(client, admin, ids.staff, sat)
    assert (day["credit"], day["ot_minutes"], day["ot_credit"]) == (0.5, 240, 1)  # T7: 0,5 + OT 1 = 1,5 công
    again = await client.post(f"/attendance/ot-requests/{req['id']}/approve", headers=admin)
    assert again.status_code == 409

    # CN: duyệt trước, công OT tính khi có giờ về; vào muộn 10 phút, về 16:30
    sun_req = (await client.post("/attendance/ot-requests", json=ot(sun, "08:00", "17:30"), headers=staff)).json()
    assert sun_req["planned_credit"] == 2
    await client.post(f"/attendance/ot-requests/{sun_req['id']}/approve", headers=admin)
    rec = await client.post(
        "/attendance/records",
        json={**body, "work_date": sun.isoformat(), "check_in_time": "08:10", "check_out_time": "16:30"},
        headers=admin,
    )
    assert rec.status_code == 201, rec.text
    assert (rec.json()["credit"], rec.json()["ot_minutes"], rec.json()["ot_credit"]) == (0, 410, 1.71)

    # Tổng hợp tháng: công OT cộng vào tổng công
    for month in {sat.strftime("%Y-%m"), sun.strftime("%Y-%m")}:
        rows = (await client.get("/attendance/summary", params={"month": month}, headers=admin)).json()["rows"]
        row = next(r for r in rows if r["user"]["id"] == ids.staff)
        assert row["ot_credit"] > 0
        assert row["total_credit"] == pytest.approx(row["credit"] + row["ot_credit"])
        mine = (await client.get("/attendance/me/records", params={"month": month}, headers=staff)).json()
        assert (mine["ot_credit"], mine["total_credit"]) == (row["ot_credit"], row["total_credit"])
    csv_resp = await client.get("/attendance/summary/export", params={"month": sat.strftime("%Y-%m")}, headers=admin)
    assert "Công OT (x2)" in csv_resp.text and "Tổng công" in csv_resp.text

    # Thu hồi đơn CN đã duyệt: bắt buộc lý do, công OT ngày đó về 0, công ngày thường giữ nguyên
    no_note = await client.post(f"/attendance/ot-requests/{sun_req['id']}/reject", json={}, headers=admin)
    assert no_note.status_code == 422
    revoked = await client.post(
        f"/attendance/ot-requests/{sun_req['id']}/reject", json={"note": "Không có kế hoạch OT"}, headers=admin
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["status"] == "rejected" and revoked.json()["ot_credit"] is None
    day = await _record_of(client, admin, ids.staff, sun)
    assert (day["ot_minutes"], day["ot_credit"]) == (0, 0)

    # Sửa giờ về T7 -> tính lại công OT theo đơn đã duyệt
    fixed = await client.patch(
        f"/attendance/records/{(await _record_of(client, admin, ids.staff, sat))['id']}",
        json={"check_out_time": "15:30", "adjusted_reason": "Về sớm có việc"},
        headers=admin,
    )
    assert (fixed.json()["ot_minutes"], fixed.json()["ot_credit"]) == (120, 0.5)

    # Danh sách: nhân viên thấy đơn của mình; quản lý lọc theo trạng thái
    mine = (await client.get("/attendance/ot-requests/me", headers=staff)).json()
    assert {r["id"] for r in mine} >= {req["id"], sun_req["id"]}
    pending = (await client.get("/attendance/ot-requests", params={"status": "approved"}, headers=admin)).json()
    assert req["id"] in [r["id"] for r in pending["items"]]
    assert all(r["status"] == "approved" for r in pending["items"])
    assert (await client.get("/attendance/ot-requests", headers=staff)).status_code == 403

    # Nhật ký hệ thống ghi việc đăng ký / duyệt
    async with AsyncSessionLocal() as db:
        actions = set(
            await db.scalars(
                select(ActivityLog.action).where(
                    ActivityLog.entity_type == "attendance_ot_requests", ActivityLog.entity_id == req["id"]
                )
            )
        )
    assert {"create", "status_change"} <= actions


async def test_cancel_and_self_approval(client, login, ids):
    staff, admin = await login(STAFF), await login("admin")
    sat, _, next_sun = _weekend_dates(work_date_of(datetime.now(VN_TZ)))
    body = {"work_date": next_sun.isoformat(), "start_time": "08:00", "end_time": "12:00", "reason": "Trực hệ thống"}

    created = (await client.post("/attendance/ot-requests", json=body, headers=staff)).json()
    assert created["planned_credit"] == 1
    other = await client.post(f"/attendance/ot-requests/{created['id']}/cancel", headers=await login("dev.cuong"))
    assert other.status_code == 404  # không huỷ đơn của người khác
    cancelled = await client.post(f"/attendance/ot-requests/{created['id']}/cancel", headers=staff)
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
    assert (await client.post(f"/attendance/ot-requests/{created['id']}/approve", headers=admin)).status_code == 409

    # Huỷ rồi đăng ký lại được; đơn đã duyệt cho ngày chưa tới vẫn huỷ được
    again = await client.post(
        "/attendance/ot-requests", json={**body, "start_time": "13:30", "end_time": "17:30"}, headers=staff
    )
    assert again.status_code == 201, again.text
    await client.post(f"/attendance/ot-requests/{again.json()['id']}/approve", headers=admin)
    assert (await client.post(f"/attendance/ot-requests/{again.json()['id']}/cancel", headers=staff)).status_code == 200

    # Đơn đã duyệt của ngày đã qua: không tự huỷ được
    past = next(
        r
        for r in (await client.get("/attendance/ot-requests/me", headers=staff)).json()
        if r["work_date"] == sat.isoformat()
    )
    assert past["status"] == "approved"
    assert (await client.post(f"/attendance/ot-requests/{past['id']}/cancel", headers=staff)).status_code == 409

    # Người duyệt không tự duyệt đơn của mình
    own = await client.post("/attendance/ot-requests", json=body, headers=admin)
    assert own.status_code == 201, own.text
    assert (await client.post(f"/attendance/ot-requests/{own.json()['id']}/approve", headers=admin)).status_code == 403


async def test_admin_adds_weekend_record_with_or_without_ot(client, login):
    """Quản lý thêm công T7 / CN: có khung OT -> OT đã duyệt, x2 công; không có -> không được công OT."""
    admin = await login("admin")
    uid = (await client.get("/auth/me", headers=await login("qa.dung"))).json()["id"]
    sat, sun, _ = _weekend_dates(work_date_of(datetime.now(VN_TZ)))
    sat, sun = sat - timedelta(days=7), sun - timedelta(days=7)
    base = {"user_id": uid, "adjusted_reason": "Làm cuối tuần, quên chấm"}

    # CN không OT: không được công
    no_ot = await client.post(
        "/attendance/records",
        json={**base, "work_date": sun.isoformat(), "check_in_time": "08:00", "check_out_time": "17:30"},
        headers=admin,
    )
    assert no_ot.status_code == 201, no_ot.text
    assert (no_ot.json()["credit"], no_ot.json()["ot_credit"]) == (0, 0)

    # Sửa lại, ghi nhận OT cả ngày CN: x2 -> 2 công, có đơn OT đã duyệt
    fixed = await client.patch(
        f"/attendance/records/{no_ot.json()['id']}",
        json={"adjusted_reason": "Có OT triển khai", "ot_start_time": "08:00", "ot_end_time": "17:30"},
        headers=admin,
    )
    assert fixed.status_code == 200, fixed.text
    assert (fixed.json()["ot_minutes"], fixed.json()["ot_credit"]) == (480, 2)
    reqs = (await client.get("/attendance/ot-requests", params={"user_id": uid}, headers=admin)).json()["items"]
    sun_req = next(r for r in reqs if r["work_date"] == sun.isoformat())
    assert (sun_req["status"], sun_req["reviewer"]["username"]) == ("approved", "admin")

    # T7 kèm OT chiều ngay khi thêm: 0,5 công buổi sáng theo ca + OT 1
    with_ot = await client.post(
        "/attendance/records",
        json={
            **base,
            "work_date": sat.isoformat(),
            "check_in_time": "08:00",
            "check_out_time": "17:30",
            "ot_start_time": "13:30",
            "ot_end_time": "17:30",
        },
        headers=admin,
    )
    assert with_ot.status_code == 201, with_ot.text
    assert (with_ot.json()["credit"], with_ot.json()["ot_credit"]) == (0.5, 1)

    # Khung OT sai (trùng giờ làm T7, ngày thường, thiếu giờ kết thúc) -> 422; không tự ghi OT cho mình
    for bad in (
        {"ot_start_time": "10:00", "ot_end_time": "17:30"},
        {"ot_start_time": "13:30"},
    ):
        resp = await client.patch(
            f"/attendance/records/{with_ot.json()['id']}", json={"adjusted_reason": "sai giờ", **bad}, headers=admin
        )
        assert resp.status_code == 422, bad
    monday = sat - timedelta(days=5)
    weekday = await client.post(
        "/attendance/records",
        json={
            **base,
            "work_date": monday.isoformat(),
            "check_in_time": "08:00",
            "ot_start_time": "18:00",
            "ot_end_time": "20:00",
        },
        headers=admin,
    )
    assert weekday.status_code == 422
    admin_id = (await client.get("/auth/me", headers=admin)).json()["id"]
    own = await client.post(
        "/attendance/records",
        json={
            **base,
            "user_id": admin_id,
            "work_date": sun.isoformat(),
            "check_in_time": "08:00",
            "ot_start_time": "08:00",
            "ot_end_time": "12:00",
        },
        headers=admin,
    )
    assert own.status_code == 403


def test_month_bonus_when_full_standard_is_23():
    """Tháng kết thúc có đúng 23 công chuẩn (T2-T6 1 công, T7 0,5) -> +1 công chuẩn và +1 công chấm."""
    from types import SimpleNamespace as NS

    from app.api.v1.endpoints.attendance import _month_bonus

    shift = NS(days=OFFICE.days)  # T2-T6 1 công, T7 0,5 công, CN nghỉ
    nov_start, nov_end = date(2026, 11, 1), date(2026, 11, 30)
    assert _month_bonus(shift, nov_start, nov_end, date(2026, 12, 2), date(2020, 1, 1)) == 1.0
    # Tháng chưa kết thúc: không cộng
    assert _month_bonus(shift, nov_start, nov_end, date(2026, 11, 15), date(2020, 1, 1)) == 0.0
    # Tháng đủ 25 công chuẩn (tháng 12/2026): không cộng
    assert _month_bonus(shift, date(2026, 12, 1), date(2026, 12, 31), date(2027, 1, 5), date(2020, 1, 1)) == 0.0
