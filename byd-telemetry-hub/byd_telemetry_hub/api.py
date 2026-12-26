"""Module 2: FastAPI endpoints for head-unit uploads (X-API-Token protected).

* POST /api/v1/car/trip        — one trip at engine-off (idempotent by trip_id,
                                 GPX export per vehicle directory)
* POST /api/v1/car/charge_sync — BMS cumulative charge delta at ignition-on
                                 (triggers the dual-source merge engine)
* GET  /healthz                — unauthenticated liveness probe
* GET  /api/v1/charges         — read-only inspection helper

The head-unit side is a later milestone; these endpoints are implemented and
fully covered by tests now so integration is drop-in.
"""

from __future__ import annotations

import json
import logging
import secrets
from typing import Any, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel

from .config import AppConfig
from .db import Database
from .gpx_export import export_trip
from .merger import merge_charge_sync
from .notifier import Notifier, build_charge_message, send_with_retry

_LOGGER = logging.getLogger(__name__)


# NOTE: request models must live at module level — with `from __future__ import
# annotations` FastAPI resolves string annotations against module globals only.
class TripIn(BaseModel):
    vin: str
    trip_id: str
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    start_odo: Optional[float] = None
    end_odo: Optional[float] = None
    distance_km: Optional[float] = None
    bms_energy_kwh: Optional[float] = None
    fuel_used_l: Optional[float] = None
    avg_speed: Optional[float] = None
    gps_track: list[dict[str, Any]] = []


class ChargeSyncIn(BaseModel):
    vin: str
    odometer_km: Optional[float] = None
    start_soc: Optional[float] = None
    end_soc: Optional[float] = None
    bms_charged_kwh: float
    timestamp: Optional[str] = None


def create_app(config: AppConfig, db: Database, notifier: Notifier) -> FastAPI:
    app = FastAPI(title="BYD Telemetry Hub", version="0.1.0")

    def _check_token(x_api_token: Optional[str] = Header(default=None)) -> None:
        if not x_api_token or not secrets.compare_digest(x_api_token, config.api.token):
            raise HTTPException(status_code=401, detail="invalid X-API-Token")

    def _require_vin(vin: str) -> str:
        vin = (vin or "").strip().upper()
        if vin not in config.vehicles:
            raise HTTPException(
                status_code=400,
                detail=f"vin {vin!r} is not configured in config.yaml vehicles",
            )
        return vin

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/api/v1/car/trip", dependencies=[Depends(_check_token)])
    async def car_trip(trip: TripIn) -> dict[str, Any]:
        vin = _require_vin(trip.vin)
        if not trip.trip_id or len(trip.trip_id) > 64:
            raise HTTPException(status_code=422, detail="trip_id must be 1..64 chars")

        inserted = db.upsert_trip(
            trip_id=trip.trip_id,
            vin=vin,
            start_time=trip.start_time,
            end_time=trip.end_time,
            start_odo=trip.start_odo,
            end_odo=trip.end_odo,
            distance_km=trip.distance_km,
            bms_energy_kwh=trip.bms_energy_kwh,
            fuel_used_l=trip.fuel_used_l,
            avg_speed=trip.avg_speed,
            gps_track_json=json.dumps(trip.gps_track or [], ensure_ascii=False),
        )

        gpx_path: str | None = None
        if inserted and trip.gps_track:
            try:
                path = export_trip(config.storage.gpx_dir, vin, trip.trip_id, trip.gps_track)
                gpx_path = str(path) if path else None
            except ValueError as exc:  # unsafe id — reject loudly
                raise HTTPException(status_code=422, detail=str(exc)) from exc

        return {"duplicated": not inserted, "gpx_path": gpx_path}

    @app.post("/api/v1/car/charge_sync", dependencies=[Depends(_check_token)])
    async def car_charge_sync(payload: ChargeSyncIn) -> dict[str, Any]:
        vin = _require_vin(payload.vin)
        try:
            result = merge_charge_sync(
                db,
                vin,
                {
                    "odometer_km": payload.odometer_km,
                    "start_soc": payload.start_soc,
                    "end_soc": payload.end_soc,
                    "bms_charged_kwh": payload.bms_charged_kwh,
                    "timestamp": payload.timestamp,
                },
                config.vehicles[vin],
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        # Push precise 车机精准版 cards for every affected record (this vin only).
        pushed_ids: list[int] = []
        vc = config.vehicles[vin]
        for log_id in result["charge_ids"]:
            row = db.get_charge(log_id) or {}
            title, content = build_charge_message(vc.name, row, "车机精准版")
            ok = await send_with_retry(notifier, title, content)
            if ok:
                db.mark_pushed([log_id])
                pushed_ids.append(log_id)
        result["pushed"] = pushed_ids
        return result

    @app.get("/api/v1/charges", dependencies=[Depends(_check_token)])
    async def list_charges(vin: str = Query(...)) -> dict[str, Any]:
        vin = _require_vin(vin)
        rows = db.list_recent(vin)
        return {"vin": vin, "count": len(rows), "charges": rows}

    return app
