"""Module 1: cloud polling for both vehicles + per-VIN charging state machine.

Runs under APScheduler every ``poll.interval_minutes`` (default 10). Each
cycle fetches one snapshot per configured VIN, stores it in
``cloud_snapshots``, and advances that vehicle's independent charging state
machine (persisted in the internal ``charge_state`` table so restarts do not
lose "charging started" context):

* False -> True : remember start_soc / start_time.
*  True -> True : refresh last_soc.
*  True -> False: close the charge — create a CLOUD_ONLY row with an
                  estimated wall kWh = ((end-start)/100) * battery_kwh / eff.
* unknown (None, asleep car): never triggers a transition.

On close, an email report with the full session summary is sent to the
configured recipients (see :mod:`.email_report`); WeChat push was removed —
the mail channel carries all notification duties now.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from .byd_cloud_client import AbstractCloudClient, CloudSnapshot
from .config import AppConfig
from .db import _KEEP, Database
from .tariff import session_cost
from .email_report import (
    build_charge_report_email,
    build_refuel_email,
    send_charge_email,
)

_LOGGER = logging.getLogger(__name__)

# 油量单轮跳升超过该百分点即判定为加油（传感器噪声 ±1~2pp，真实加油通常 +30pp 以上）
REFUEL_JUMP_PCT = 15.0


class Poller:
    def __init__(self, client: AbstractCloudClient, db: Database, config: AppConfig):
        self._client = client
        self._db = db
        self._config = config
        # 车辆列表（账号级、内容静态）缓存：启动时 + 每 N 小时才取一次；
        # 失败不阻塞数据轮询，仅跳过本轮 VIN 校验。
        self._last_vehicle_list_ok: datetime | None = None
        # GPS 事件驱动门控：记录每辆车最近一次真正取到坐标的时刻
        self._last_gps_fetch: dict[str, datetime] = {}
        # 可观测性：单车连续失败计数（用于升级告警/恢复通知）
        self._consec_errors: dict[str, int] = {}
        self._list_consec_errors = 0

    # ------------------------------------------------------------------
    async def poll_once(self) -> dict[str, Any]:
        """One polling cycle for all configured vehicles. Never raises."""
        t0 = time.monotonic()
        summary: dict[str, Any] = {}
        now = datetime.now(timezone.utc)

        # 车辆列表只用于校验“VIN 是否属于该账号”：最多每 N 小时取一次；
        # 失败（如 code=224 限流）时用配置里的 VIN 继续轮询——绝不阻塞数据采集。
        available: set[str] | None = None
        refresh_due = self._last_vehicle_list_ok is None or (
            now - self._last_vehicle_list_ok
        ) >= timedelta(hours=self._config.poll.vehicle_list_refresh_hours)
        if refresh_due:
            try:
                available = {v.vin.upper() for v in await self._client.list_vehicles()}
                self._last_vehicle_list_ok = now
            except Exception as exc:  # noqa: BLE001 - cloud down must not kill the loop
                self._list_consec_errors += 1
                n = self._list_consec_errors
                if n == 3 or n % 15 == 0:
                    _LOGGER.warning(
                        "BYD vehicle list fetch failed %d consecutive refreshes (%s) — continuing with configured VINs",
                        n, str(exc).splitlines()[0][:80],
                    )
                else:
                    _LOGGER.debug("vehicle list fetch failed: %s", exc)
            else:
                if self._list_consec_errors > 0:
                    _LOGGER.info("vehicle list fetch recovered after %d failures", self._list_consec_errors)
                self._list_consec_errors = 0

        for vin, vc in self._config.vehicles.items():
            if available is not None and vin.upper() not in available:
                _LOGGER.warning(
                    "vin=%s configured but NOT returned by the BYD account — skipped this cycle",
                    vin[-6:],
                )
                summary[vin] = {"status": "not_in_account"}
                continue
            want_gps = self._gps_due(vin, now)
            want_charging = self._charging_due(vin)
            try:
                snap = await self._client.fetch_snapshot(
                    vin, fetch_gps=want_gps, fetch_charging=want_charging
                )
            except Exception as exc:  # noqa: BLE001 - one car failing must not block the other
                self._consec_errors[vin] = self._consec_errors.get(vin, 0) + 1
                n = self._consec_errors[vin]
                if n == 3 or n % 15 == 0:
                    _LOGGER.warning(
                        "snapshot fetch failed for vin=%s: %d consecutive cycles (~%d min): %s",
                        vin[-6:], n, n * max(1, self._config.poll.interval_minutes),
                        str(exc).splitlines()[0][:80],
                    )
                else:
                    _LOGGER.debug("snapshot fetch failed (vin=%s): %s", vin[-6:], exc)
                summary[vin] = {"status": "error", "detail": str(exc)}
                continue
            if want_gps and snap.lat is not None:
                self._last_gps_fetch[vin] = now

            self._db.insert_snapshot(
                vin=vin,
                timestamp=snap.timestamp,
                odometer_km=snap.odometer_km,
                soc_pct=snap.soc_pct,
                ev_range_km=snap.ev_range_km,
                fuel_range_km=snap.fuel_range_km,
                is_charging=snap.is_charging,
                lat=snap.lat,
                lon=snap.lon,
                raw_json=snap.raw_json,
            )
            await self._track_fuel(vin, snap)
            closed = await self._advance_state_machine(vin, snap)
            if self._consec_errors.get(vin):
                _LOGGER.info("vin=%s recovered after %d failed cycles", vin[-6:], self._consec_errors[vin])
            self._consec_errors.pop(vin, None)
            summary[vin] = {
                "status": "ok",
                "soc_pct": snap.soc_pct,
                "is_charging": snap.is_charging,
                "charge_closed": closed is not None,
            }

        # 每轮一行摘要：成功/失败都有迹可查，事后排查不用翻 DEBUG
        parts = []
        for vin in self._config.vehicles:
            s = summary.get(vin, {})
            soc = "?" if s.get("soc_pct") is None else f"{s['soc_pct']:.0f}%"
            chg = {True: "充", False: "停", None: "?"}.get(s.get("is_charging"), "?")
            parts.append(f"{self._config.vehicles[vin].name}={s.get('status', 'skip')}({soc},{chg})")
        _LOGGER.info(
            "poll cycle %s in %.1fs", ", ".join(parts), time.monotonic() - t0
        )
        return summary

    # ------------------------------------------------------------------
    def _prev_speed(self, vin: str) -> float | None:
        """上一轮快照里的车速（realtime.speed）；无数据/无效值返回 None。"""
        row = self._db.latest_snapshot(vin) or {}
        raw_json = row.get("raw_json")
        if isinstance(raw_json, str):
            try:
                rt = json.loads(raw_json).get("realtime") or {}
                s = rt.get("speed")
                if s is not None and str(s) != "-999":
                    return float(s)
            except (ValueError, TypeError):  # pragma: no cover - defensive
                pass
        return None

    def _gps_due(self, vin: str, now: datetime) -> bool:
        """事件驱动 GPS 门控：上一轮在行驶（speed>0）则每轮都取；否则最多每 N 分钟一次。

        代价：起步后的第一个点会晚一个周期出现，可接受。
        """
        last = self._last_gps_fetch.get(vin)
        idle_s = self._config.poll.gps_idle_minutes * 60
        if last is None or (now - last).total_seconds() >= idle_s:
            return True
        speed = self._prev_speed(vin)
        return bool(speed is not None and speed > 0)

    def _charging_due(self, vin: str) -> bool:
        """充电端点门控（仅对 realtime 给不出充电状态的车生效，如海鸥）：

        - 活跃充电会话中 → 每轮都查：拔枪后立刻开走也能在 2 分钟内检测到结束；
        - 非充电且上一轮在行驶 → 跳过本轮：行驶中不可能插/拔枪，跳过后该字段为
          unknown(None)，状态机不会误判。宋L 的充电状态从 realtime 免费获得，不受影响。
        """
        st = self._db.get_charge_state(vin) or {}
        if bool(st.get("is_charging")):
            return True
        speed = self._prev_speed(vin)
        return speed is None or speed <= 0

    # ------------------------------------------------------------------
    async def _advance_state_machine(self, vin: str, snap: CloudSnapshot) -> int | None:
        """Advance the per-vin charging state machine. Returns new charge id or None."""
        db = self._db
        vc = self._config.vehicles[vin]

        st = db.get_charge_state(vin)
        prev_raw = (st or {}).get("is_charging")
        prev: bool | None = None if prev_raw is None else bool(prev_raw)

        cur = snap.is_charging  # True / False / None(unknown)
        if cur is None and prev:
            # 海鸥特例（2026-12-26 实测）：拔枪后 smart-charge 端点持续报
            # chargingState=15 → unknown，会话将永远关不掉。物理兜底：
            # connectState==0 = 充电枪已拔出——车不可能在无枪状态下活跃充电，
            # 因此直接关闭会话（仅在已有活跃会话时生效，无误判风险）。
            raw = snap.raw_json if isinstance(snap.raw_json, dict) else {}
            chg = raw.get("charging")
            if isinstance(chg, dict) and chg.get("connectState") == 0:
                _LOGGER.info(
                    "vin=%s active session but connectState=0 (gun removed) — closing",
                    vin[-6:],
                )
                return await self._close_charge(vin, vc.battery_kwh, vc.charge_efficiency, st or {}, snap)
            # 2026-12-26：满电后云端报 unknown(15) 但枪仍插着——会话保持期间
            # last_soc 必须持续跟随最新快照，否则看板徽章会卡在旧值。
            if snap.soc_pct is not None:
                db.set_charge_state(vin, True, last_soc=snap.soc_pct)
            return None  # 连枪状态都没有——继续等待
        if cur is None:
            return None  # asleep/unknown — never guess transitions

        if cur and not prev:
            def _utc(ts: str) -> datetime:
                return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)

            start_time_official = None  # type: ignore[assignment]
            power_kw: float | None = None
            try:
                info = await self._client.fetch_charge_info(vin) or {}
                ct = str(info.get("chargeTime") or "")
                if len(ct) == 5 and ct[2] == ":" and ct[:2].isdigit() and ct[3:].isdigit():
                    det = _utc(snap.timestamp)
                    local = det + timedelta(hours=8)  # BYD CN reports Beijing time (UTC+8)
                    cand = local.replace(hour=int(ct[:2]), minute=int(ct[3:5]),
                                         second=0, microsecond=0) - timedelta(hours=8)
                    if timedelta(0) <= det - cand <= timedelta(minutes=10):
                        start_time_official = cand.strftime("%Y-%m-%dT%H:%M:%SZ")
                p = info.get("chargingPower")
                try:
                    power_kw = float(p) if str(p) not in ("", "-1", "0", "None") else None
                except (TypeError, ValueError):
                    pass
            except Exception as exc:  # noqa: BLE001 - official time is best-effort enrichment
                _LOGGER.debug("charge info fetch failed (vin=%s): %s",
                              vin[-6:], str(exc).splitlines()[0][:80])

            est_soc = snap.soc_pct
            if start_time_official and power_kw and vc.battery_kwh and snap.soc_pct is not None:
                delay_min = (_utc(snap.timestamp) - _utc(start_time_official)).total_seconds() / 60.0
                est_soc = round(snap.soc_pct - power_kw / vc.battery_kwh * 100.0 * delay_min, 1)

            db.set_charge_state(
                vin, True,
                start_soc=est_soc, last_soc=snap.soc_pct,
                start_time=snap.timestamp, start_odometer=snap.odometer_km,
                start_lat=snap.lat, start_lon=snap.lon,
                start_time_official=start_time_official, power_kw=power_kw,
            )
            _LOGGER.info("vin=%s charging STARTED (soc=%.1f%%)", vin[-6:], snap.soc_pct or -1)
        elif cur and prev:
            db.set_charge_state(vin, True, last_soc=snap.soc_pct if snap.soc_pct is not None else _KEEP)
        elif not cur and prev:
            return await self._close_charge(vin, vc.battery_kwh, vc.charge_efficiency, st or {}, snap)
        # False -> False: nothing to do.
        return None

    async def _close_charge(
        self, vin: str, battery_kwh: float | None, efficiency: float,
        st: dict[str, Any], snap: CloudSnapshot,
    ) -> int | None:
        db = self._db
        start_soc = st.get("start_soc")
        end_soc = snap.soc_pct if snap.soc_pct is not None else st.get("last_soc")

        # 拔枪后立刻开走时，检测时刻的 SOC 已被行驶消耗——回退到充电中最后确认值。
        start_odo = st.get("start_odometer")
        if (snap.odometer_km is not None and start_odo is not None
                and snap.odometer_km > start_odo):
            end_soc = st.get("last_soc") or end_soc

        if start_soc is None or end_soc is None or end_soc <= start_soc:
            _LOGGER.warning(
                "vin=%s charging ended but delta invalid (start=%s, end=%s) — no charge log created",
                vin[-6:], start_soc, end_soc,
            )
        else:
            wall = (
                round(((end_soc - start_soc) / 100.0) * battery_kwh / efficiency, 2)
                if battery_kwh is not None
                else None
            )
            # --- 电费估算（山东五段式分时电价，见 tariff.py / docs/tariff_shandong.md）---
            cost_yuan: float | None = None
            if wall is not None and st.get("start_time"):
                try:
                    s_utc = datetime.strptime(st["start_time"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                    e_utc = datetime.strptime(snap.timestamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                    cost_yuan, _splits = session_cost(
                        s_utc + timedelta(hours=8),  # 电价时段按北京时间
                        e_utc + timedelta(hours=8), wall,
                    )
                except ValueError:
                    pass  # 时间格式异常时跳过计费，不影响关账
            charge_id = str(uuid.uuid4())
            log_id = db.create_charge_log(
                charge_id=charge_id,
                vin=vin,
                start_time=st.get("start_time_official") or st.get("start_time"),
                end_time=snap.timestamp,
                odometer_km=st.get("start_odometer") or snap.odometer_km,
                start_lat=st.get("start_lat"), start_lon=st.get("start_lon"),
                end_lat=snap.lat, end_lon=snap.lon,
                start_soc=start_soc,
                end_soc=end_soc,
                bms_charged_kwh=None,  # unknown until car-side calibration arrives
                wall_charged_kwh=wall,
                source_type="CLOUD_ONLY",
                cost_yuan=cost_yuan,
            )
            _LOGGER.info(
                "vin=%s charging CLOSED: soc %.0f%% -> %.0f%%, est wall=%.2f kWh (id=%d)",
                vin[-6:], start_soc, end_soc, wall if wall is not None else -1, log_id,
            )

            # --- 邮件报告（尽力而为，失败不影响账本）---
            es = self._config.email
            if es.enabled:
                row = db.get_charge(log_id) or {}
                snaps = db.snapshots_between(
                    vin, st.get("start_time_official") or st.get("start_time"), snap.timestamp,
                )
                name = self._config.vehicles[vin].name if vin in self._config.vehicles else vin
                subject, body = build_charge_report_email(
                    name, row, snaps,
                    fuel_pct=snap.fuel_pct, fuel_range_km=snap.fuel_range_km,
                )
                await send_charge_email(es, subject, body)
        db.set_charge_state(vin, False, last_soc=snap.soc_pct)
        return log_id

    # ------------------------------------------------------------------
    async def _track_fuel(self, vin: str, snap: CloudSnapshot) -> None:
        """Persist the latest fuel level; on a large upward jump send a refuel email.

        BEVs report no tank level (fuel_pct is None) and are skipped. The baseline
        survives restarts via charge_state.last_fuel_pct.
        """
        if snap.fuel_pct is None:
            return
        prev = self._db.update_fuel_tracking(vin, snap.fuel_pct, snap.odometer_km)
        if prev is None or (snap.fuel_pct - prev) < REFUEL_JUMP_PCT:
            return
        vc = self._config.vehicles.get(vin)
        name = vc.name if vc else vin
        _LOGGER.info(
            "vin=%s refuel detected: fuel %.0f%% -> %.0f%% (odo=%s km, soc=%s)",
            vin[-6:], prev, snap.fuel_pct,
            f"{snap.odometer_km:.0f}" if snap.odometer_km is not None else "?",
            f"{snap.soc_pct:.0f}%" if snap.soc_pct is not None else "?",
        )
        es = self._config.email
        if not es.enabled:
            return
        subject, body = build_refuel_email(
            vehicle_name=name,
            prev_pct=prev,
            new_pct=snap.fuel_pct,
            odo_km=snap.odometer_km,
            soc_pct=snap.soc_pct,
            ev_range_km=snap.ev_range_km,
            lat=snap.lat,
            lon=snap.lon,
            iso_ts=snap.timestamp,
            tank_l=getattr(vc, "fuel_tank_l", None) if vc else None,
        )
        await send_charge_email(es, subject, body)

