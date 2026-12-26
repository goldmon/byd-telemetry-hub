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

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from .byd_cloud_client import AbstractCloudClient, CloudSnapshot
from .config import AppConfig
from .db import _KEEP, Database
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

    # ------------------------------------------------------------------
    async def poll_once(self) -> dict[str, Any]:
        """One polling cycle for all configured vehicles. Never raises."""
        summary: dict[str, Any] = {}
        try:
            available = {v.vin.upper() for v in await self._client.list_vehicles()}
        except Exception as exc:  # noqa: BLE001 - cloud down must not kill the loop
            _LOGGER.error("BYD vehicle list fetch failed: %s", exc)
            return {"error": str(exc)}

        for vin, vc in self._config.vehicles.items():
            if vin.upper() not in available:
                _LOGGER.warning(
                    "vin=%s configured but NOT returned by the BYD account — skipped this cycle",
                    vin[-6:],
                )
                summary[vin] = {"status": "not_in_account"}
                continue
            try:
                snap = await self._client.fetch_snapshot(vin)
            except Exception as exc:  # noqa: BLE001 - one car failing must not block the other
                _LOGGER.warning("snapshot fetch failed (vin=%s): %s", vin[-6:], exc)
                summary[vin] = {"status": "error", "detail": str(exc)}
                continue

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
            summary[vin] = {
                "status": "ok",
                "soc_pct": snap.soc_pct,
                "is_charging": snap.is_charging,
                "charge_closed": closed is not None,
            }
        return summary

    # ------------------------------------------------------------------
    async def _advance_state_machine(self, vin: str, snap: CloudSnapshot) -> int | None:
        """Advance the per-vin charging state machine. Returns new charge id or None."""
        db = self._db
        vc = self._config.vehicles[vin]

        st = db.get_charge_state(vin)
        prev_raw = (st or {}).get("is_charging")
        prev: bool | None = None if prev_raw is None else bool(prev_raw)

        cur = snap.is_charging  # True / False / None(unknown)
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

