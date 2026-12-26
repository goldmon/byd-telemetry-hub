"""Dual-source smart merge & multi-charge split engine.

Handles the "head-unit App opened days later" scenario: when a
``/api/v1/car/charge_sync`` payload arrives for one VIN, it is matched
against that VIN's uncalibrated ``CLOUD_ONLY`` charge_logs rows only —
never across vehicles.

Case A (exactly 1 pending)  -> overwrite with precise car-side values.
Case B (>=2 pending)        -> split the reported total BMS kWh by SOC-delta
                               weights, with a tail-difference correction so
                               ``sum(bms_i) == bms_total`` exactly.
Case C (0 pending)          -> underground-parking blind spot: create a fresh
                               CAR_VERIFIED row from car-side data alone.

Only the *last* pending record receives the precise odometer value — the
head unit reports only its current total mileage, so intermediate records
keep their cloud-side odometer (explicit assumption A2).
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from .config import VehicleConfig
from .db import Database, utcnow_iso

_LOGGER = logging.getLogger(__name__)


def merge_charge_sync(
    db: Database, vin: str, payload: dict[str, Any], vehicle_cfg: VehicleConfig
) -> dict[str, Any]:
    """Apply one car-side charge sync for *vin*. Returns a result summary."""
    eff = vehicle_cfg.charge_efficiency
    bms_total = float(payload["bms_charged_kwh"])
    if bms_total <= 0:
        raise ValueError("bms_charged_kwh must be > 0")

    odo_raw = payload.get("odometer_km")
    odometer = round(float(odo_raw), 1) if odo_raw is not None else None
    ts = str(payload.get("timestamp") or utcnow_iso())
    start_soc = payload.get("start_soc")
    end_soc = payload.get("end_soc")

    pending = db.list_pending(vin)  # CLOUD_ONLY, oldest first — vin-scoped only

    if not pending:
        # ---- Case C: cloud missed the whole charge (e.g. no signal in garage)
        wall = round(bms_total / eff, 2)
        log_id = db.create_charge_log(
            charge_id=str(uuid.uuid4()),
            vin=vin,
            start_time=ts,
            end_time=ts,
            odometer_km=odometer,
            start_soc=float(start_soc) if start_soc is not None else None,
            end_soc=float(end_soc) if end_soc is not None else None,
            bms_charged_kwh=bms_total,
            wall_charged_kwh=wall,
            source_type="CAR_VERIFIED",
        )
        _LOGGER.info("merge case C (vin=%s): created fresh CAR_VERIFIED id=%d", vin[-6:], log_id)
        return {"case": "C", "charge_ids": [log_id], "records": [_row_view(db, log_id)]}

    if len(pending) == 1:
        # ---- Case A: single pending record -> precise overwrite
        row = pending[0]
        wall = round(bms_total / eff, 2)
        db.update_verified(row["id"], bms_charged_kwh=bms_total, wall_charged_kwh=wall, odometer_km=odometer)
        _LOGGER.info("merge case A (vin=%s): verified id=%d", vin[-6:], row["id"])
        return {"case": "A", "charge_ids": [row["id"]], "records": [_row_view(db, row["id"])]}

    # ---- Case B: multiple pending records -> weighted split by SOC delta
    deltas = [(r.get("end_soc") or 0.0) - (r.get("start_soc") or 0.0) for r in pending]
    total_delta = sum(deltas)
    if total_delta <= 0:
        # Defensive: degenerate data — collapse into one CAR_VERIFIED record.
        _LOGGER.warning(
            "merge case B-degenerate (vin=%s): non-positive SOC delta, collapsing %d rows",
            vin[-6:], len(pending),
        )
        first, last = pending[0], pending[-1]
        wall = round(bms_total / eff, 2)
        log_id = db.create_charge_log(
            charge_id=str(uuid.uuid4()),
            vin=vin,
            start_time=first.get("start_time"),
            end_time=last.get("end_time"),
            odometer_km=odometer if odometer is not None else last.get("odometer_km"),
            start_soc=first.get("start_soc"),
            end_soc=last.get("end_soc"),
            bms_charged_kwh=bms_total,
            wall_charged_kwh=wall,
            source_type="CAR_VERIFIED",
        )
        for r in pending:  # replaced by the collapsed record
            db.delete_charge(r["id"])
        return {"case": "B", "charge_ids": [log_id], "records": [_row_view(db, log_id)]}

    allocated_sum = 0.0
    ids: list[int] = []
    for i, row in enumerate(pending):
        is_last = i == len(pending) - 1
        if is_last:
            bms_i = round(bms_total - allocated_sum, 2)  # tail-difference correction
        else:
            weight = deltas[i] / total_delta
            bms_i = round(bms_total * weight, 2)
            allocated_sum += bms_i
        wall_i = round(bms_i / eff, 2)
        odo_i = odometer if is_last else None  # only the last row gets precise mileage
        db.update_verified(row["id"], bms_charged_kwh=bms_i, wall_charged_kwh=wall_i, odometer_km=odo_i)
        ids.append(row["id"])

    _LOGGER.info(
        "merge case B (vin=%s): split %.2f kWh across %d records", vin[-6:], bms_total, len(ids)
    )
    return {"case": "B", "charge_ids": ids, "records": [_row_view(db, i) for i in ids]}


def _row_view(db: Database, log_id: int) -> dict[str, Any]:
    row = db.get_charge(log_id) or {}
    return {k: row.get(k) for k in ("id", "vin", "odometer_km", "start_soc", "end_soc",
                                    "bms_charged_kwh", "wall_charged_kwh", "source_type")}
