"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { addDays, format, getISODay, isAfter, parseISO, startOfDay, startOfMonth, subMonths } from "date-fns";
import { vi } from "date-fns/locale";
import { Clock, LogIn, LogOut, Plus, Wifi, WifiOff } from "lucide-react";
import Link from "next/link";
import { useState } from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Field, Input, Textarea } from "@/components/ui/form";
import { Card, CardHeader, Empty, Spinner, Table } from "@/components/ui/misc";
import { Modal } from "@/components/ui/modal";
import { useToast } from "@/components/ui/toast";
import { api } from "@/lib/api";
import type { Tone } from "@/lib/labels";
import type {
  AttendanceOtRequest,
  AttendanceOtStatus,
  AttendanceRecord,
  AttendanceShiftDay,
  AttendanceToday,
} from "@/lib/types";
import { cn } from "@/lib/utils";

/** "2026-11-02T08:11:03+07:00" -> "08:11". */
export function fmtTime(v?: string | null) {
  return v ? format(parseISO(v), "HH:mm") : "—";
}

/** "08:00:00" -> "08:00". */
export function fmtClock(v: string) {
  return v.slice(0, 5);
}

/** 475 -> "7h55", 11 -> "11 phút". */
export function fmtMinutes(m?: number | null) {
  if (m === null || m === undefined) return "—";
  if (m < 60) return `${m} phút`;
  return `${Math.floor(m / 60)}h${String(m % 60).padStart(2, "0")}`;
}

/** 0.5 -> "0,5". */
export function fmtCredit(v?: number | null) {
  return (v ?? 0).toLocaleString("vi-VN", { maximumFractionDigits: 2 });
}

const WEEKDAY_LABEL = ["", "T2", "T3", "T4", "T5", "T6", "T7", "CN"];

/** Lịch của ca, gộp các thứ liền nhau cùng giờ: "T2–T6 08:00–17:30 · T7 08:00–12:00". */
export function fmtSchedule(days: AttendanceShiftDay[]) {
  const key = (d: AttendanceShiftDay) => `${fmtClock(d.start_time)}–${fmtClock(d.end_time)}`;
  const groups: { from: number; to: number; hours: string }[] = [];
  for (const d of [...days].sort((a, b) => a.weekday - b.weekday)) {
    const last = groups.at(-1);
    if (last && last.hours === key(d) && last.to === d.weekday - 1) last.to = d.weekday;
    else groups.push({ from: d.weekday, to: d.weekday, hours: key(d) });
  }
  return groups
    .map((g) => `${WEEKDAY_LABEL[g.from]}${g.to > g.from ? `–${WEEKDAY_LABEL[g.to]}` : ""} ${g.hours}`)
    .join(" · ");
}

/** Ô ngày trong bảng công: "T2  02/11" (thứ viết tắt, cột thứ cố định để ngày thẳng hàng). */
export function DayLabel({ date }: { date: string }) {
  const day = parseISO(date);
  return (
    <span className="inline-flex items-baseline gap-1.5 whitespace-nowrap tabular-nums">
      <span className="w-6 text-xs font-medium text-ink-3">{WEEKDAY_LABEL[getISODay(day)]}</span>
      {format(day, "dd/MM")}
    </span>
  );
}

export function RecordBadges({ record }: { record: AttendanceRecord }) {
  const ok = !record.is_late && !record.is_early_leave && !record.missing_checkout;
  return (
    <span className="inline-flex flex-wrap gap-1">
      {record.is_late && <Badge tone="amber">Muộn {fmtMinutes(record.late_minutes)}</Badge>}
      {record.is_early_leave && <Badge tone="orange">Về sớm {fmtMinutes(record.early_leave_minutes)}</Badge>}
      {record.missing_checkout && <Badge tone="red">Thiếu check-out</Badge>}
      {ok && <Badge tone="green">Đúng giờ</Badge>}
      {record.ot_minutes > 0 && (
        <Badge tone="violet">
          OT {fmtMinutes(record.ot_minutes)} · +{fmtCredit(record.ot_credit)} công
        </Badge>
      )}
      {record.source === "admin" && (
        <span title={record.adjusted_reason ?? undefined}>
          <Badge tone="gray">Đã chỉnh</Badge>
        </span>
      )}
    </span>
  );
}

/** Thẻ chấm công trên trang Tổng quan: check-in / check-out từ mạng công ty. */
export function AttendanceCard() {
  const qc = useQueryClient();
  const toast = useToast();
  const today = useQuery({
    queryKey: ["attendance", "today"],
    queryFn: async () => (await api.get<AttendanceToday>("/attendance/me/today")).data,
    refetchOnWindowFocus: true, // đổi Wi-Fi rồi quay lại tab: cập nhật trạng thái mạng
  });
  const punch = useMutation({
    mutationFn: async (action: "check-in" | "check-out") =>
      (await api.post<AttendanceRecord>(`/attendance/${action}`)).data,
    onSuccess: (record, action) => {
      toast.success(
        action === "check-in" ? `Đã check-in lúc ${fmtTime(record.check_in_at)}` : `Đã check-out lúc ${fmtTime(record.check_out_at)}`,
      );
      qc.invalidateQueries({ queryKey: ["attendance"] });
    },
    onError: (e) => {
      toast.error(e);
      qc.invalidateQueries({ queryKey: ["attendance", "today"] });
    },
  });

  const data = today.data;
  const record = data?.record;
  return (
    <Card className="mb-6">
      <CardHeader
        title={data ? `Chấm công hôm nay · ${data.shift.name}` : "Chấm công hôm nay"}
        action={
          <Link href="/attendance" className="text-[13px] font-medium text-brand hover:underline">
            Lịch công
          </Link>
        }
      />
      {today.isPending ? (
        <Spinner />
      ) : !data ? (
        <p className="px-4 py-4 text-sm text-ink-3">Không tải được trạng thái chấm công.</p>
      ) : (
        <div className="flex flex-wrap items-center gap-4 px-4 py-4">
          <div className="grid min-w-0 flex-1 grid-cols-2 gap-4 sm:max-w-sm">
            <div>
              <p className="text-[13px] text-ink-3">
                Giờ vào · {data.schedule ? `ca ${fmtClock(data.schedule.start_time)}` : "ngày nghỉ"}
              </p>
              <p className="text-2xl font-semibold tabular-nums">{fmtTime(record?.check_in_at)}</p>
            </div>
            <div>
              <p className="text-[13px] text-ink-3">
                Giờ về · {data.schedule ? `ca ${fmtClock(data.schedule.end_time)}` : "ngày nghỉ"}
              </p>
              <p className="text-2xl font-semibold tabular-nums">{fmtTime(record?.check_out_at)}</p>
            </div>
            {record && (
              <div className="col-span-2">
                <RecordBadges record={record} />
              </div>
            )}
            {data.ot && (
              <p className="col-span-2 flex flex-wrap items-center gap-1.5 text-[13px] text-ink-2">
                <Clock className="size-3.5 text-violet-600" />
                OT hôm nay {fmtClock(data.ot.start_time)}–{fmtClock(data.ot.end_time)}
                <OtStatusBadge status={data.ot.status} />
                {data.ot.status === "approved" && <span className="text-ink-3">· check-out sau khi làm xong OT</span>}
              </p>
            )}
          </div>

          <div className="flex w-full flex-col gap-2 sm:w-auto sm:items-end">
            <div className="flex gap-2">
              <Button
                variant="primary"
                className="h-11 flex-1 px-5 sm:flex-none"
                icon={<LogIn className="size-4" />}
                disabled={!data.can_check_in}
                loading={punch.isPending && punch.variables === "check-in"}
                onClick={() => punch.mutate("check-in")}
              >
                Check-in
              </Button>
              <Button
                className="h-11 flex-1 px-5 sm:flex-none"
                icon={<LogOut className="size-4" />}
                disabled={!data.can_check_out}
                loading={punch.isPending && punch.variables === "check-out"}
                onClick={() => punch.mutate("check-out")}
              >
                Check-out
              </Button>
            </div>
            <p
              className={cn(
                "flex items-center gap-1.5 text-xs",
                data.network ? "text-ink-3" : "rounded-md bg-amber-50 px-2 py-1 text-amber-800",
              )}
            >
              {data.network ? <Wifi className="size-3.5" /> : <WifiOff className="size-3.5" />}
              {data.network
                ? `Mạng: ${data.network.name} · IP ${data.ip}`
                : `Không ở mạng công ty (IP ${data.ip ?? "không xác định"}) — kết nối Wi-Fi văn phòng để chấm công`}
            </p>
          </div>
        </div>
      )}
    </Card>
  );
}

// ---------------------------------------------------------------- Làm thêm giờ (OT)

export const OT_STATUS: Record<AttendanceOtStatus, { label: string; tone: Tone }> = {
  pending: { label: "Chờ duyệt", tone: "amber" },
  approved: { label: "Đã duyệt", tone: "green" },
  rejected: { label: "Từ chối", tone: "red" },
  cancelled: { label: "Đã huỷ", tone: "gray" },
};

export function OtStatusBadge({ status }: { status: AttendanceOtStatus }) {
  return <Badge tone={OT_STATUS[status].tone}>{OT_STATUS[status].label}</Badge>;
}

// Giống backend (services/attendance.py): nghỉ trưa 12:00 – 13:30 không tính, 1 công = 8 giờ, OT x2
const OT_BREAK = [12 * 60, 13 * 60 + 30];
const OT_MULTIPLIER = 2;
const MINUTES_PER_CREDIT = 480;

function toMinutes(hhmm: string) {
  return Number(hhmm.slice(0, 2)) * 60 + Number(hhmm.slice(3, 5));
}

/** Số phút OT nếu làm đủ khung "13:30"–"17:30" (trừ nghỉ trưa). */
export function otPlannedMinutes(start: string, end: string) {
  const s = toMinutes(start);
  const e = toMinutes(end);
  if (!(s < e)) return 0;
  return e - s - Math.max(0, Math.min(e, OT_BREAK[1]) - Math.max(s, OT_BREAK[0]));
}

/** 240 phút -> 1 công (4 giờ / 8 x 2). */
export function otCredit(minutes: number) {
  return Math.round(((minutes * OT_MULTIPLIER) / MINUTES_PER_CREDIT) * 100) / 100;
}

/** Khung giờ OT: "13:30–17:30". */
export function fmtOtWindow(ot: Pick<AttendanceOtRequest, "start_time" | "end_time">) {
  return `${fmtClock(ot.start_time)}–${fmtClock(ot.end_time)}`;
}

const OT_PRESETS = [
  { label: "Chiều T7", weekday: 6, start: "13:30", end: "17:30" },
  { label: "Sáng CN", weekday: 7, start: "08:00", end: "12:00" },
  { label: "Chiều CN", weekday: 7, start: "13:30", end: "17:30" },
  { label: "Cả ngày CN", weekday: 7, start: "08:00", end: "17:30" },
];

/** Ngày gần nhất (từ hôm nay) rơi vào thứ `weekday` (ISO: 6 = T7, 7 = CN). */
function nextWeekday(weekday: number) {
  const today = startOfDay(new Date());
  return addDays(today, (weekday - getISODay(today) + 7) % 7);
}

/** Đơn còn huỷ được: đang chờ duyệt, hoặc đã duyệt cho ngày chưa tới. */
export function canCancelOt(ot: AttendanceOtRequest) {
  return ot.status === "pending" || (ot.status === "approved" && isAfter(parseISO(ot.work_date), new Date()));
}

function OtRequestModal({ onClose }: { onClose: () => void }) {
  const qc = useQueryClient();
  const toast = useToast();
  const [form, setForm] = useState({
    work_date: format(nextWeekday(6), "yyyy-MM-dd"),
    start_time: "13:30",
    end_time: "17:30",
    reason: "",
  });
  const set = <K extends keyof typeof form>(k: K, v: (typeof form)[K]) => setForm((f) => ({ ...f, [k]: v }));
  const weekday = form.work_date ? getISODay(parseISO(form.work_date)) : 0;
  const weekend = weekday === 6 || weekday === 7;
  const minutes = otPlannedMinutes(form.start_time, form.end_time);

  const save = useMutation({
    mutationFn: async () => api.post("/attendance/ot-requests", { ...form, reason: form.reason.trim() }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["attendance"] });
      toast.success("Đã gửi đăng ký OT, chờ quản lý duyệt");
      onClose();
    },
    onError: toast.error,
  });
  const valid = weekend && minutes > 0 && form.reason.trim().length >= 3;

  return (
    <Modal
      open
      onClose={onClose}
      size="sm"
      title="Đăng ký OT"
      description="Chiều thứ 7 và chủ nhật · được duyệt thì tính x2 công"
      footer={
        <>
          <Button onClick={onClose}>Huỷ</Button>
          <Button variant="primary" loading={save.isPending} disabled={!valid} onClick={() => save.mutate()}>
            Gửi đăng ký
          </Button>
        </>
      }
    >
      <div className="mb-4 flex flex-wrap gap-1.5">
        {OT_PRESETS.map((p) => {
          const active = weekday === p.weekday && form.start_time === p.start && form.end_time === p.end;
          return (
            <Button
              key={p.label}
              size="sm"
              variant={active ? "primary" : undefined}
              onClick={() =>
                setForm((f) => ({
                  ...f,
                  start_time: p.start,
                  end_time: p.end,
                  work_date: weekday === p.weekday ? f.work_date : format(nextWeekday(p.weekday), "yyyy-MM-dd"),
                }))
              }
            >
              {p.label} {p.start}–{p.end}
            </Button>
          );
        })}
      </div>
      <div className="grid gap-4 sm:grid-cols-2">
        <Field
          label="Ngày"
          required
          className="sm:col-span-2"
          hint={
            form.work_date && !weekend
              ? "Chỉ đăng ký OT cho thứ 7 và chủ nhật"
              : form.work_date
                ? format(parseISO(form.work_date), "EEEE dd/MM/yyyy", { locale: vi })
                : undefined
          }
        >
          {(id) => (
            <Input
              id={id}
              type="date"
              value={form.work_date}
              min={format(startOfMonth(subMonths(new Date(), 1)), "yyyy-MM-dd")}
              aria-invalid={!!form.work_date && !weekend}
              onChange={(e) => set("work_date", e.target.value)}
            />
          )}
        </Field>
        <Field label="Từ" required>
          {(id) => <Input id={id} type="time" value={form.start_time} onChange={(e) => set("start_time", e.target.value)} />}
        </Field>
        <Field label="Đến" required>
          {(id) => <Input id={id} type="time" value={form.end_time} onChange={(e) => set("end_time", e.target.value)} />}
        </Field>
        <Field label="Việc cần làm thêm" required className="sm:col-span-2">
          {(id) => (
            <Textarea
              id={id}
              rows={2}
              value={form.reason}
              placeholder="VD: Triển khai bản cập nhật cho khách ABC"
              onChange={(e) => set("reason", e.target.value)}
            />
          )}
        </Field>
      </div>
      <p className="mt-4 rounded-lg bg-violet-50 px-3 py-2 text-[13px] text-violet-900">
        {minutes > 0 ? (
          <>
            Làm đủ khung: <b>{fmtMinutes(minutes)}</b> × 2 = <b>+{fmtCredit(otCredit(minutes))} công</b>. Tính theo giờ có
            mặt thực tế (check-in / check-out từ mạng công ty), trừ nghỉ trưa 12:00–13:30.
          </>
        ) : (
          "Giờ kết thúc phải sau giờ bắt đầu và ngoài giờ nghỉ trưa."
        )}
      </p>
    </Modal>
  );
}

/** Đơn OT của tôi trong tháng + nút đăng ký (trang Chấm công của tôi). */
export function MyOtCard({ month }: { month: string }) {
  const qc = useQueryClient();
  const toast = useToast();
  const [adding, setAdding] = useState(false);
  const requests = useQuery({
    queryKey: ["attendance", "ot", "me", month],
    queryFn: async () =>
      (await api.get<AttendanceOtRequest[]>("/attendance/ot-requests/me", { params: { month } })).data,
  });
  const cancel = useMutation({
    mutationFn: (id: number) => api.post(`/attendance/ot-requests/${id}/cancel`),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["attendance"] });
      toast.success("Đã huỷ đăng ký OT");
    },
    onError: toast.error,
  });

  return (
    <Card className="mb-6">
      <CardHeader
        title="Làm thêm giờ (OT) · chiều T7, chủ nhật x2 công"
        action={
          <Button size="sm" variant="primary" icon={<Plus className="size-4" />} onClick={() => setAdding(true)}>
            Đăng ký OT
          </Button>
        }
      />
      {requests.isPending ? (
        <Spinner />
      ) : !requests.data?.length ? (
        <Empty
          title="Chưa đăng ký OT trong tháng này"
          description="Đăng ký trước khi làm; quản lý duyệt rồi giờ OT mới được cộng x2 vào công."
        />
      ) : (
        <Table>
          <thead>
            <tr>
              <th>Ngày</th>
              <th>Khung giờ</th>
              <th>Công OT</th>
              <th>Việc làm thêm</th>
              <th>Trạng thái</th>
              <th className="w-16" />
            </tr>
          </thead>
          <tbody>
            {requests.data.map((r) => (
              <tr key={r.id}>
                <td>
                  <DayLabel date={r.work_date} />
                </td>
                <td className="whitespace-nowrap tabular-nums">{fmtOtWindow(r)}</td>
                <td className="whitespace-nowrap tabular-nums">
                  {r.ot_credit !== null && r.ot_credit !== undefined ? (
                    <>
                      +{fmtCredit(r.ot_credit)}
                      <span className="block text-xs text-ink-3">
                        {fmtMinutes(r.ot_minutes)} · dự kiến +{fmtCredit(r.planned_credit)}
                      </span>
                    </>
                  ) : (
                    <span className={cn((r.status === "rejected" || r.status === "cancelled") && "text-ink-3 line-through")}>
                      dự kiến +{fmtCredit(r.planned_credit)}
                    </span>
                  )}
                </td>
                <td className="max-w-80 min-w-48 text-ink-2">{r.reason}</td>
                <td>
                  <OtStatusBadge status={r.status} />
                  {r.review_note && <span className="mt-0.5 block text-xs text-ink-3">{r.review_note}</span>}
                </td>
                <td className="text-right">
                  {canCancelOt(r) && (
                    <Button
                      size="sm"
                      variant="ghost"
                      loading={cancel.isPending && cancel.variables === r.id}
                      onClick={() =>
                        confirm(`Huỷ đăng ký OT ngày ${format(parseISO(r.work_date), "dd/MM")}?`) && cancel.mutate(r.id)
                      }
                    >
                      Huỷ
                    </Button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </Table>
      )}
      {adding && <OtRequestModal onClose={() => setAdding(false)} />}
    </Card>
  );
}
