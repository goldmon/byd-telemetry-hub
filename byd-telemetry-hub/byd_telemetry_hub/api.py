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
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel

from pathlib import Path

from fastapi.responses import FileResponse

from .config import AppConfig
from .db import Database
from .field_notes import annotate
from .gpx_export import export_trip
from .merger import merge_charge_sync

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


class MeasuredIn(BaseModel):
    """Web 录入实测充电值（看板表单 → 编辑已有充电记录）。

    两档 charger_type：home=家用充电桩 / dc=直流公共桩（用户从未用过公共交流）。
    measured_wall_kwh=墙侧实测度数，measured_cost_yuan=实测金额（可选）。
    """
    measured_wall_kwh: float
    measured_cost_yuan: Optional[float] = None
    charger_type: str


def _downsample(pts: list[list], max_points: int = 1500) -> list[list]:
    """等间隔降采样（保留首尾），避免大数据量下 SVG path 过大。"""
    if len(pts) <= max_points:
        return pts
    step = (len(pts) - 1) / (max_points - 1)
    out = [pts[0]]
    for i in range(1, max_points - 1):
        out.append(pts[round(i * step)])
    out.append(pts[-1])
    return out


def create_app(config: AppConfig, db: Database) -> FastAPI:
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

        # 车机 BMS 校准已写入账本（bms_charged_kwh / CAR_VERIFIED）；通知统一走邮件通道。
        _LOGGER.info(
            "vin=%s car-side calibration merged: %d record(s) updated",
            vin[-6:], len(result["charge_ids"]),
        )
        return result

    @app.get("/api/v1/charges", dependencies=[Depends(_check_token)])
    async def list_charges(vin: str = Query(...)) -> dict[str, Any]:
        vin = _require_vin(vin)
        rows = db.list_recent(vin)
        return {"vin": vin, "count": len(rows), "charges": rows}

    @app.post("/api/v1/charges/{log_id}/measured")
    async def set_measured(log_id: int, payload: MeasuredIn) -> dict[str, Any]:
        """Web 录入实测充电值（编辑已有记录；看板表单用，局域网信任模型无 token）。

        校验：measured>0；charger_type ∈ {home,dc}；有效率（电池侧÷实测）物理
        不可能（>1.05 或 <0.5）拒绝；偏离档位常见范围返回 warning（不拦截，SOC
        读数有噪声）。与看板 latest/stats 同源信任——如需公网暴露请自行加鉴权。
        """
        log = db.get_charge(log_id)
        if not log:
            raise HTTPException(status_code=404, detail="charge log not found")
        ctype = (payload.charger_type or "").strip().lower()
        if ctype not in ("home", "dc"):
            raise HTTPException(status_code=422, detail="charger_type 必须是 home 或 dc")
        if payload.measured_wall_kwh is None or payload.measured_wall_kwh <= 0:
            raise HTTPException(status_code=422, detail="measured_wall_kwh 必须大于 0")

        # 有效率校验：电池存入度 = ΔSOC% × 容量；eff = 电池侧 ÷ 实测墙侧
        warning = None
        vc = config.vehicles.get(log["vin"])
        battery = getattr(vc, "battery_kwh", None) if vc else None
        s_soc, e_soc = log.get("start_soc"), log.get("end_soc")
        if battery and s_soc is not None and e_soc is not None:
            batt_stored = (e_soc - s_soc) / 100.0 * battery
            if batt_stored > 0:
                eff = batt_stored / payload.measured_wall_kwh
                if eff > 1.05 or eff < 0.5:
                    raise HTTPException(status_code=422, detail=(
                        f"有效率 {eff:.2f} 物理不可能（电池侧 {batt_stored:.1f} kWh ÷ 实测 "
                        f"{payload.measured_wall_kwh} kWh），请核对实测度数"))
                lo, hi = (0.75, 0.95) if ctype == "home" else (0.85, 1.02)
                if not (lo <= eff <= hi):
                    tier = "家充" if ctype == "home" else "直流"
                    warning = (f"有效率 {eff:.2f} 偏离{tier}常见范围 {lo}~{hi}"
                               f"（SOC 读数有噪声），请核对；如无误仍可保存")
        db.update_measured(log_id, payload.measured_wall_kwh,
                           payload.measured_cost_yuan, charger_type=ctype)
        return {"ok": True, "warning": warning}

    # ------------------------------------------------------------------
    # 网页看板（局域网只读工具，无 token；如需公网暴露请自行加鉴权）
    # ------------------------------------------------------------------
    @app.get("/dashboard")
    async def dashboard_page() -> FileResponse:
        # 看板页面禁止缓存：部署新版后浏览器必须拿到新文件（2026-12-26 曾因缓存看到旧版）
        return FileResponse(
            Path(__file__).parent / "static" / "dashboard.html",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/v1/latest")
    async def latest_all() -> dict[str, Any]:
        """每辆车最新快照 + 全字段中文备注（看板主数据源）。"""
        out: dict[str, Any] = {}
        for vin, vc in config.vehicles.items():
            row = db.latest_snapshot(vin) or {}
            raw = row.get("raw_json")
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except ValueError:
                    raw = {}
            raw = raw or {}
            rt = raw.get("realtime") or {}
            st = db.get_charge_state(vin) or {}

            def _f(key: str, cast=float):
                v = rt.get(key)
                try:
                    return None if v in (None, "", "-999", "-1") else cast(v)
                except (TypeError, ValueError):
                    return None

            fuel = _f("oilPercent")
            out[vin] = {
                "name": vc.name,
                "timestamp": row.get("timestamp"),
                "soc_pct": row.get("soc_pct"),
                "fuel_pct": fuel if (fuel is None or 0 <= fuel <= 100) else None,
                "odometer_km": row.get("odometer_km"),
                "speed_kmh": _f("speed"),
                "ev_range_km": row.get("ev_range_km"),
                "lat": row.get("lat"),
                "lon": row.get("lon"),
                "is_charging": None if row.get("is_charging") is None else bool(row["is_charging"]),
                "charging_session": (
                    {
                        "start_time": st.get("start_time_official") or st.get("start_time"),
                        "start_soc": st.get("start_soc"),
                        "last_soc": st.get("last_soc"),
                        "power_kw": st.get("power_kw"),
                    }
                    if st.get("is_charging") else None
                ),
                "fields": annotate(rt) if rt else [],
            }
        return out

    @app.get("/api/v1/stats")
    async def stats_all(range: str = Query("24h", pattern="^(24h|7d|30d|all)$")) -> dict[str, Any]:
        """统计区块：充电历史、加油事件（从快照油位跳变重算）、SOC/油量趋势、数据健康。

        ``range`` 控制趋势窗口：24h / 7d / 30d / all。趋势点数超过上限时自动
        等间隔降采样（保留首尾），保证大数据量下 SVG 不至于过大。
        """
        # range → 起始时间（UTC ISO，与快照 timestamp 同格式）
        now_utc = datetime.now(timezone.utc)
        span = {"24h": timedelta(hours=24), "7d": timedelta(days=7),
                "30d": timedelta(days=30)}.get(range)
        since = (now_utc - span).strftime("%Y-%m-%dT%H:%M:%SZ") if span else None

        out: dict[str, Any] = {}
        for vin, vc in config.vehicles.items():
            with db._lock:
                cnt, first_ts, last_ts = db._conn.execute(
                    "SELECT COUNT(*), MIN(timestamp), MAX(timestamp) FROM cloud_snapshots WHERE vin=?",
                    (vin,),
                ).fetchone()
                where = "WHERE vin=?" + (" AND timestamp >= ?" if since else "")
                args = (vin, since) if since else (vin,)
                rows = list(db._conn.execute(
                    "SELECT timestamp, soc_pct, raw_json FROM cloud_snapshots "
                    + where + " ORDER BY timestamp ASC, id ASC",
                    args,
                ))
            # --- 趋势（升序）+ 加油事件 ---
            trend: list[list] = []
            fuel_trend: list[list] = []
            refuels: list[dict[str, Any]] = []
            prev_fuel: float | None = None
            for ts, soc, rj in rows:
                trend.append([ts, soc])
                try:
                    rt = (json.loads(rj) if isinstance(rj, str) else (rj or {})).get("realtime") or {}
                except ValueError:
                    rt = {}
                o = rt.get("oilPercent")
                try:
                    f = None if o in (None, "", "-1") else float(o)
                except (TypeError, ValueError):
                    f = None
                if f is not None and 0 <= f <= 100:
                    fuel_trend.append([ts, f])
                    if prev_fuel is not None and f - prev_fuel >= 15.0:
                        refuels.append({"ts": ts, "from_pct": round(prev_fuel), "to_pct": round(f)})
                    prev_fuel = f
            trend = _downsample(trend)
            fuel_trend = _downsample(fuel_trend)
            refuels = list(reversed(refuels))[:10]

            out[vin] = {
                "name": vc.name,
                "snapshots": {"count": cnt, "first_ts": first_ts, "last_ts": last_ts},
                "charges_total": db.count_charges(vin),
                "charges_recent": db.list_recent(vin)[:20],
                "current_odo": (db.latest_snapshot(vin) or {}).get("odometer_km"),
                "trips_recent": db.list_trips(vin, 10),
                "refuels": refuels,
                "range": range,
                "soc_trend": trend,
                "fuel_trend": fuel_trend,
            }
        return out

    return app
