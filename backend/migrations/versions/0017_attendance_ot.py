"""Đăng ký làm thêm giờ (OT) chiều T7 / chủ nhật: duyệt rồi mới tính, công OT nhân hệ số (x2) cộng vào công

- attendance_ot_requests: nhân viên đăng ký khung giờ OT cho một ngày T7 / CN (không trùng giờ làm của ca),
  quản lý (attendance.manage) duyệt / từ chối. Mỗi người mỗi ngày chỉ một đơn đang chờ / đã duyệt.
  multiplier lưu hệ số lúc đăng ký (mặc định 2 = 200% lương) để đổi chính sách sau này không làm sai đơn cũ.
- attendance_records.ot_minutes / ot_credit: số phút OT thực tế (giờ có mặt nằm trong khung đã duyệt, trừ nghỉ
  trưa) và công OT = ot_minutes / 480 * multiplier (1 công = 8 giờ). Tính lại khi check-out, khi admin sửa công,
  khi đơn được duyệt / từ chối / huỷ. Tổng công = credit + ot_credit.

Revision ID: 0017
Revises: 0016
Create Date: 2026-11-21
"""

from collections.abc import Sequence

from alembic import context, op
from sqlalchemy.util import await_only

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def run_sql(sql: str) -> None:
    """Nhiều câu lệnh -> chạy qua kết nối asyncpg gốc, như 0001."""
    if context.is_offline_mode():
        op.execute(sql)
        return
    await_only(op.get_bind().connection.driver_connection.execute(sql))


def upgrade() -> None:
    run_sql("""
CREATE TABLE attendance_ot_requests (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id      bigint       NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    work_date    date         NOT NULL,
    start_time   time         NOT NULL,
    end_time     time         NOT NULL,
    multiplier   numeric(3,2) NOT NULL DEFAULT 2,
    reason       text         NOT NULL,
    status       varchar(10)  NOT NULL DEFAULT 'pending',
    reviewed_by  bigint REFERENCES users(id) ON DELETE SET NULL,
    reviewed_at  timestamptz,
    review_note  text,
    created_at   timestamptz  NOT NULL DEFAULT now(),
    updated_at   timestamptz  NOT NULL DEFAULT now(),
    CONSTRAINT ck_attendance_ot_requests_status CHECK (status IN ('pending', 'approved', 'rejected', 'cancelled')),
    CONSTRAINT ck_attendance_ot_requests_time CHECK (start_time < end_time),
    CONSTRAINT ck_attendance_ot_requests_multiplier CHECK (multiplier >= 1),
    CONSTRAINT ck_attendance_ot_requests_reject_note CHECK (status <> 'rejected' OR review_note IS NOT NULL)
);
COMMENT ON TABLE attendance_ot_requests IS 'Đăng ký làm thêm giờ (chiều T7 / chủ nhật), quản lý duyệt';
COMMENT ON COLUMN attendance_ot_requests.multiplier IS 'Hệ số công OT lúc đăng ký (2 = x2 công / 200% lương)';
COMMENT ON COLUMN attendance_ot_requests.status IS 'pending | approved | rejected | cancelled';
-- Mỗi người mỗi ngày chỉ một đơn còn hiệu lực
CREATE UNIQUE INDEX uq_attendance_ot_requests_active ON attendance_ot_requests(user_id, work_date)
    WHERE status IN ('pending', 'approved');
CREATE INDEX idx_attendance_ot_requests_date ON attendance_ot_requests(work_date);
CREATE INDEX idx_attendance_ot_requests_pending ON attendance_ot_requests(created_at) WHERE status = 'pending';

CREATE TRIGGER trg_attendance_ot_requests_updated_at BEFORE UPDATE ON attendance_ot_requests
    FOR EACH ROW EXECUTE FUNCTION fn_set_updated_at();
CREATE TRIGGER trg_attendance_ot_requests_audit AFTER INSERT OR UPDATE OR DELETE ON attendance_ot_requests
    FOR EACH ROW EXECUTE FUNCTION fn_audit_log();

ALTER TABLE attendance_records
    ADD COLUMN ot_minutes int NOT NULL DEFAULT 0 CHECK (ot_minutes >= 0),
    ADD COLUMN ot_credit numeric(4,2) NOT NULL DEFAULT 0 CHECK (ot_credit >= 0);
COMMENT ON COLUMN attendance_records.ot_minutes IS 'Số phút OT: giờ có mặt trong khung OT đã duyệt, trừ nghỉ trưa';
COMMENT ON COLUMN attendance_records.ot_credit IS 'Công OT = ot_minutes / 480 * hệ số của đơn OT (đã nhân x2)';
""")


def downgrade() -> None:
    run_sql("""
ALTER TABLE attendance_records DROP COLUMN ot_credit, DROP COLUMN ot_minutes;
DROP TABLE attendance_ot_requests;
""")
