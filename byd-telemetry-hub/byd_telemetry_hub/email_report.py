"""Email report for completed charging sessions (SMTP over SSL, e.g. QQ mail).

Sent once per closed charge session with the full start→end summary:
times, SOC delta, odometer, charging location (with map link), estimated
energy, and every cloud snapshot captured during the session.
"""

from __future__ import annotations

import asyncio
import logging
import smtplib
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr
from typing import Any

from .config import EmailSettings
from .tariff import format_splits, session_cost

_LOGGER = logging.getLogger(__name__)

_BJ = timezone(timedelta(hours=8))  # BYD CN vehicles / users on Beijing time


def _bj(iso_utc: str | None) -> str:
    """UTC ISO (…Z) → 'YYYY-MM-DD HH:MM' in Beijing time; '' when missing."""
    if not iso_utc:
        return ""
    try:
        dt = datetime.strptime(iso_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return (dt + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M")
    except ValueError:  # pragma: no cover - defensive
        return iso_utc


def _duration_h(start_iso: str | None, end_iso: str | None) -> str:
    try:
        a = datetime.strptime(start_iso, "%Y-%m-%dT%H:%M:%SZ")
        b = datetime.strptime(end_iso, "%Y-%m-%dT%H:%M:%SZ")
        mins = max(0, int((b - a).total_seconds() // 60))
        return f"{mins // 60}小时{mins % 60:02d}分" if mins else "不足1分钟"
    except (TypeError, ValueError):  # pragma: no cover - defensive
        return ""


def build_charge_report_email(
    vehicle_name: str,
    rec: dict[str, Any],
    snapshots: list[dict[str, Any]],
    fuel_pct: float | None = None,
    fuel_range_km: float | None = None,
) -> tuple[str, str]:
    """Return (subject, plain-text body) for a closed charge session."""
    start = _bj(rec.get("start_time"))
    end = _bj(rec.get("end_time"))
    s_soc = rec.get("start_soc")
    e_soc = rec.get("end_soc")
    delta = round(e_soc - s_soc, 1) if (s_soc is not None and e_soc is not None) else None
    wall = rec.get("wall_charged_kwh")

    soc_txt = f"{s_soc:.0f}% → {e_soc:.0f}%" if (s_soc is not None and e_soc is not None) else "—"
    cost = rec.get("cost_yuan")
    subject = f"[BYD充电账本] {vehicle_name} {soc_txt}" + (
        f" · 约{wall:.1f}度" if wall is not None else ""
    ) + (f" · 约{cost:.1f}元" if cost is not None else "")

    lines: list[str] = [
        f"车辆：{vehicle_name}",
        f"开始时间：{start or '—'}",
        f"结束时间：{end or '—'}",
        f"充电时长：{_duration_h(rec.get('start_time'), rec.get('end_time')) or '—'}",
        f"电量变化：{soc_txt}" + (f"（+{delta:.1f}%）" if delta is not None else ""),
    ]

    odo = rec.get("odometer_km")
    lines.append(f"充电时里程：{odo:.0f} km" if odo is not None else "充电时里程：—")
    if fuel_pct is not None:  # PHEV only (BEVs report no tank level)
        fr = f"（燃油续航约 {fuel_range_km:.0f} km）" if fuel_range_km else ""
        lines.append(f"当前油量：{fuel_pct:.0f}%{fr}")
    lat, lon = rec.get("start_lat"), rec.get("start_lon")
    if lat and lon:
        map_url = f"http://uri.amap.com/marker?position={lon},{lat}&name=充电地点"
        lines.append(f"充电地点：{lat:.5f}, {lon:.5f}（高德地图：{map_url}）")

    est_parts = []
    if wall is not None:
        eff_note = "按电池容量与效率估算的市电度数"
        est_parts.append(f"估算充入电量（市电）：约 {wall:.2f} kWh（{eff_note}）")
    bms = rec.get("bms_charged_kwh")
    if bms is not None:
        est_parts.append(f"BMS 实测电池度数：{bms:.2f} kWh")
    # --- 电费估算（山东五段式分时电价；明细按会话在各价段的分钟占比分摊）---
    if cost is not None and wall is not None and rec.get("start_time") and rec.get("end_time"):
        try:
            s = datetime.strptime(rec["start_time"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) + timedelta(hours=8)
            e = datetime.strptime(rec["end_time"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) + timedelta(hours=8)
            _c, splits = session_cost(s, e, wall)
            est_parts.append(f"本次电费估算：约 {cost:.2f} 元（山东分时电价；{format_splits(splits)}）")
        except (ValueError, KeyError):
            est_parts.append(f"本次电费估算：约 {cost:.2f} 元（山东分时电价）")
    lines.extend(est_parts or ["估算充入电量：—"])

    # --- per-poll detail during the session (all info from start to end) ---
    if snapshots:
        lines += ["", f"会话期间云端快照（共 {len(snapshots)} 条，北京时间）："]
        for s in snapshots:
            soc = s.get("soc_pct")
            chg = "充电中" if s.get("is_charging") else ("—" if s.get("is_charging") is None else "未充电")
            lines.append(
                f"  {_bj(s.get('timestamp'))}  SOC {soc:.0f}%  {chg}"
                if soc is not None
                else f"  {_bj(s.get('timestamp'))}  SOC —  {chg}"
            )

    return subject, "\n".join(lines)


def build_refuel_email(
    vehicle_name: str,
    prev_pct: float,
    new_pct: float,
    odo_km: float | None,
    soc_pct: float | None,
    ev_range_km: float | None,
    lat: float | None,
    lon: float | None,
    iso_ts: str,
    tank_l: float | None = None,
) -> tuple[str, str]:
    """(subject, body) for a detected refuel event (fuel level jumped up)."""
    delta_pct = new_pct - prev_pct
    soc_txt = f"{soc_pct:.0f}%" if soc_pct is not None else "—"
    subject = (
        f"[BYD加油提醒] {vehicle_name} 油量 {prev_pct:.0f}%→{new_pct:.0f}% · SOC {soc_txt}"
    )

    lines: list[str] = [
        f"车辆：{vehicle_name}",
        f"检测时间：{_bj(iso_ts) or '—'}（北京时间）",
        f"油量变化：{prev_pct:.0f}% → {new_pct:.0f}%（+{delta_pct:.0f} 个百分点）",
    ]
    if tank_l:
        lines.append(f"估算加注量：约 {delta_pct / 100.0 * tank_l:.1f} L（按油箱容量 {tank_l:g} L 折算，仅供参考）")
    odo_txt = f"{odo_km:.0f} km" if odo_km is not None else "—"
    lines.append(f"加油时里程：{odo_txt}")

    ev_txt = f"（纯电续航约 {ev_range_km:.0f} km）" if ev_range_km else ""
    lines.append(f"当前电量：{soc_txt}{ev_txt}")

    if lat and lon:
        map_url = f"http://uri.amap.com/marker?position={lon},{lat}&name=加油地点"
        lines.append(f"加油地点：{lat:.5f}, {lon:.5f}（高德地图：{map_url}）")
    return subject, "\n".join(lines)


def _send_sync(settings: EmailSettings, subject: str, body: str) -> None:
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = formataddr((str(Header("BYD充电账本", "utf-8")), settings.sender_email))
    msg["To"] = ", ".join(settings.receiver_emails)
    with smtplib.SMTP_SSL(settings.smtp_server, settings.smtp_port, timeout=30) as smtp:
        smtp.login(settings.sender_email, settings.sender_password)
        smtp.sendmail(settings.sender_email, list(settings.receiver_emails), msg.as_string())


async def send_charge_email(
    settings: EmailSettings, subject: str, body: str
) -> bool:
    """Best-effort async send (blocking SMTP runs in a worker thread)."""
    try:
        await asyncio.to_thread(_send_sync, settings, subject, body)
        _LOGGER.info("charge report email sent to %s", ", ".join(settings.receiver_emails))
        return True
    except Exception as exc:  # noqa: BLE001 - mail must never break the ledger
        _LOGGER.warning("charge report email failed: %s", str(exc).splitlines()[0][:120])
        return False
