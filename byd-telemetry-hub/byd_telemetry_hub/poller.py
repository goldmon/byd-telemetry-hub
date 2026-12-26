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

A separate cheap tick calls :meth:`Poller.flush_pending_pushes` which pushes
"云端估算版" WeChat cards for CLOUD_ONLY rows older than ``grace_minutes``
(20) that the head unit has not calibrated yet.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from .byd_cloud_client import AbstractCloudClient, CloudSnapshot
from .config import AppConfig
from .db import _KEEP, Database, iso_minus_minutes
from .notifier import Notifier, build_charge_message, send_with_retry

_LOGGER = logging.getLogger(__name__)


class Poller:
    def __init__(self, client: AbstractCloudClient, db: Database, notifier: Notifier, config: AppConfig):
        self._client = client
        self._db = db
        self._notifier = notifier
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
            closed = self._advance_state_machine(vin, snap)
            summary[vin] = {
                "status": "ok",
                "soc_pct": snap.soc_pct,
                "is_charging": snap.is_charging,
                "charge_closed": closed is not None,
            }
        return summary

    # ------------------------------------------------------------------
    def _advance_state_machine(self, vin: str, snap: CloudSnapshot) -> int | None:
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
            db.set_charge_state(vin, True, start_soc=snap.soc_pct, last_soc=snap.soc_pct, start_time=snap.timestamp)
            _LOGGER.info("vin=%s charging STARTED (soc=%.1f%%)", vin[-6:], snap.soc_pct or -1)
        elif cur and prev:
            db.set_charge_state(vin, True, last_soc=snap.soc_pct if snap.soc_pct is not None else _KEEP)
        elif not cur and prev:
            return self._close_charge(vin, vc.battery_kwh, vc.charge_efficiency, st or {}, snap)
        # False -> False: nothing to do.
        return None

    def _close_charge(
        self, vin: str, battery_kwh: float | None, efficiency: float,
        st: dict[str, Any], snap: CloudSnapshot,
    ) -> int | None:
        db = self._db
        start_soc = st.get("start_soc")
        end_soc = snap.soc_pct if snap.soc_pct is not None else st.get("last_soc")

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
                start_time=st.get("start_time"),
                end_time=snap.timestamp,
                odometer_km=snap.odometer_km,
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
        db.set_charge_state(vin, False, last_soc=snap.soc_pct)
        return log_id

    # ------------------------------------------------------------------
    async def flush_pending_pushes(self, grace_minutes: int | None = None) -> list[int]:
        """Push 云端估算版 cards for stale uncalibrated CLOUD_ONLY rows. Returns pushed ids."""
        grace = grace_minutes if grace_minutes is not None else self._config.poll.grace_minutes
        cutoff = iso_minus_minutes(grace)
        pending = self._db.pending_for_flush(cutoff)
        pushed: list[int] = []
        for row in pending:
            vc = self._config.vehicles.get(row["vin"])
            name = vc.name if vc else row["vin"]
            title, content = build_charge_message(name, row, "云端估算版")
            ok = await send_with_retry(self._notifier, title, content)
            if ok:
                self._db.mark_pushed([row["id"]])
                pushed.append(row["id"])
        return pushed
