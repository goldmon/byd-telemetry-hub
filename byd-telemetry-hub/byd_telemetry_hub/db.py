"""SQLite storage layer (byd_telemetry.db).

All timestamps are stored as UTC ISO-8601 strings ("YYYY-MM-DDTHH:MM:SSZ")
so lexicographic comparison is chronological. Display conversion to local
time happens in the presentation layers only (email report / API responses).

Every query that touches per-vehicle data is filtered by ``vin`` — the two
BYD vehicles are strictly isolated and never merged across VINs.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS cloud_snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  vin TEXT NOT NULL,
  timestamp TEXT NOT NULL,
  odometer_km REAL,
  soc_pct REAL,
  ev_range_km REAL,
  fuel_range_km REAL,
  is_charging INTEGER,          -- 1 / 0 / NULL(unknown)
  lat REAL,
  lon REAL,
  raw_json TEXT
);
CREATE INDEX IF NOT EXISTS ix_snapshots_vin_ts ON cloud_snapshots(vin, timestamp);

CREATE TABLE IF NOT EXISTS car_trips (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  trip_id TEXT NOT NULL UNIQUE, -- idempotency key from the head unit
  vin TEXT NOT NULL,
  start_time TEXT,
  end_time TEXT,
  start_odo REAL,
  end_odo REAL,
  distance_km REAL,
  bms_energy_kwh REAL,
  fuel_used_l REAL,
  avg_speed REAL,
  gps_track_json TEXT
);
CREATE INDEX IF NOT EXISTS ix_trips_vin ON car_trips(vin);

CREATE TABLE IF NOT EXISTS charge_logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  charge_id TEXT NOT NULL UNIQUE,
  vin TEXT NOT NULL,
  start_time TEXT,
  end_time TEXT,
  odometer_km REAL,             -- 充电时里程（车辆静止，开始=结束）
  start_lat REAL,               -- 开始充电时纬度（充电地点）
  start_lon REAL,               -- 开始充电时经度
  end_lat REAL,                 -- 结束充电时纬度
  end_lon REAL,                 -- 结束充电时经度
  start_soc REAL,
  end_soc REAL,
  bms_charged_kwh REAL,         -- NULL until car-side calibration arrives
  wall_charged_kwh REAL,        -- meter-side (billed) kWh estimate/measurement
  source_type TEXT NOT NULL     -- CLOUD_ONLY | CAR_VERIFIED
);
CREATE INDEX IF NOT EXISTS ix_charge_vin_time ON charge_logs(vin, start_time);

-- Internal state machine persistence (survives process restarts).
CREATE TABLE IF NOT EXISTS charge_state (
  vin TEXT PRIMARY KEY,
  is_charging INTEGER,          -- 1 / 0 / NULL(unknown)
  start_soc REAL,
  last_soc REAL,
  start_time TEXT,
  start_odometer REAL,          -- 开始充电时里程（结束充电时写入 charge_logs）
  start_lat REAL,               -- 开始充电时纬度（充电地点）
  start_lon REAL,               -- 开始充电时经度
  start_time_official TEXT,     -- 云端报告的精确开始时间（chargeTime，UTC ISO）
  power_kw REAL,                -- 会话开始时充电功率（用于反推起始 SOC）
  last_fuel_pct REAL,           -- 最近一次观测到的油量 %（PHEV；加油检测用）
  last_fuel_odo REAL,           -- 该次观测时的里程
  updated_at TEXT
);
"""


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_minus_minutes(minutes: float) -> str:
    dt = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# Sentinel meaning "keep the existing column value" in set_charge_state.
class _Keep:
    def __repr__(self) -> str:  # pragma: no cover - cosmetic only
        return "<KEEP>"


_KEEP = _Keep()


class Database:
    """Thin thread-safe wrapper around a single SQLite connection."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        # RLock: some methods (e.g. set_charge_state) call other locked helpers.
        self._lock = threading.RLock()
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        """Idempotent column additions for databases created before a schema change."""
        def cols(table: str) -> set[str]:
            return {r[1] for r in self._conn.execute(f"PRAGMA table_info({table})")}

        for col in ("start_odometer", "start_lat", "start_lon",
                    "start_time_official", "power_kw",
                    "last_fuel_pct", "last_fuel_odo"):
            if col not in cols("charge_state"):
                self._conn.execute(f"ALTER TABLE charge_state ADD COLUMN {col} REAL")
        # 里程合并为单列后，清理早期版本加过的 start_odometer_km
        if "start_odometer_km" in cols("charge_logs"):
            try:
                self._conn.execute("ALTER TABLE charge_logs DROP COLUMN start_odometer_km")
            except sqlite3.OperationalError:  # pragma: no cover - SQLite < 3.35
                pass
        for col in ("start_lat", "start_lon", "end_lat", "end_lon", "cost_yuan"):
            if col not in cols("charge_logs"):
                self._conn.execute(f"ALTER TABLE charge_logs ADD COLUMN {col} REAL")
        # 微信推送通道已移除（邮件取代），清理历史索引与列
        self._conn.execute("DROP INDEX IF EXISTS ix_charge_pending")
        if "pushed_to_wechat" in cols("charge_logs"):
            try:
                self._conn.execute("ALTER TABLE charge_logs DROP COLUMN pushed_to_wechat")
            except sqlite3.OperationalError:  # pragma: no cover - SQLite < 3.35
                pass

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------
    # cloud_snapshots
    # ------------------------------------------------------------------
    def insert_snapshot(
        self,
        vin: str,
        timestamp: str,
        odometer_km: float | None,
        soc_pct: float | None,
        ev_range_km: float | None,
        fuel_range_km: float | None,
        is_charging: bool | None,
        lat: float | None = None,
        lon: float | None = None,
        raw_json: dict[str, Any] | None = None,
    ) -> int:
        charging_val = None if is_charging is None else (1 if is_charging else 0)
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO cloud_snapshots
                   (vin, timestamp, odometer_km, soc_pct, ev_range_km, fuel_range_km,
                    is_charging, lat, lon, raw_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    vin,
                    timestamp,
                    odometer_km,
                    soc_pct,
                    ev_range_km,
                    fuel_range_km,
                    charging_val,
                    lat,
                    lon,
                    json.dumps(raw_json or {}, ensure_ascii=False, default=str),
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def latest_snapshot(self, vin: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM cloud_snapshots WHERE vin=? ORDER BY timestamp DESC, id DESC LIMIT 1",
                (vin,),
            ).fetchone()
        return dict(row) if row else None

    def snapshots_between(
        self, vin: str, t_from: str | None, t_to: str | None
    ) -> list[dict[str, Any]]:
        """Cloud snapshots within [t_from, t_to] (UTC ISO), ascending."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT timestamp, soc_pct, odometer_km, is_charging, lat, lon FROM cloud_snapshots\n"
                "WHERE vin=? AND (? IS NULL OR timestamp >= ?) AND (? IS NULL OR timestamp <= ?)\n"
                "ORDER BY timestamp ASC, id ASC",
                (vin, t_from, t_from, t_to, t_to),
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # car_trips
    # ------------------------------------------------------------------
    def upsert_trip(
        self,
        trip_id: str,
        vin: str,
        start_time: str | None,
        end_time: str | None,
        start_odo: float | None,
        end_odo: float | None,
        distance_km: float | None,
        bms_energy_kwh: float | None,
        fuel_used_l: float | None,
        avg_speed: float | None,
        gps_track_json: str | None,
    ) -> bool:
        """Insert a trip; returns False when ``trip_id`` already existed (idempotent)."""
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO car_trips
                   (trip_id, vin, start_time, end_time, start_odo, end_odo, distance_km,
                    bms_energy_kwh, fuel_used_l, avg_speed, gps_track_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(trip_id) DO NOTHING""",
                (
                    trip_id,
                    vin,
                    start_time,
                    end_time,
                    start_odo,
                    end_odo,
                    distance_km,
                    bms_energy_kwh,
                    fuel_used_l,
                    avg_speed,
                    gps_track_json,
                ),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def count_trips(self, vin: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM car_trips WHERE vin=?", (vin,)
            ).fetchone()
        return int(row["n"])

    # ------------------------------------------------------------------
    # charge_logs
    # ------------------------------------------------------------------
    def create_charge_log(
        self,
        charge_id: str,
        vin: str,
        start_time: str | None,
        end_time: str | None,
        odometer_km: float | None,
        start_soc: float | None,
        end_soc: float | None,
        bms_charged_kwh: float | None,
        wall_charged_kwh: float | None,
        source_type: str,
        cost_yuan: float | None = None,
        start_lat: float | None = None,
        start_lon: float | None = None,
        end_lat: float | None = None,
        end_lon: float | None = None,
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO charge_logs
                   (charge_id, vin, start_time, end_time, odometer_km,
                    start_lat, start_lon, end_lat, end_lon,
                    start_soc, end_soc, bms_charged_kwh, wall_charged_kwh,
                    source_type, cost_yuan)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    charge_id,
                    vin,
                    start_time,
                    end_time,
                    odometer_km,
                    start_lat,
                    start_lon,
                    end_lat,
                    end_lon,
                    start_soc,
                    end_soc,
                    bms_charged_kwh,
                    wall_charged_kwh,
                    source_type,
                    cost_yuan,
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def get_charge(self, log_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM charge_logs WHERE id=?", (log_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_pending(self, vin: str) -> list[dict[str, Any]]:
        """Uncalibrated CLOUD_ONLY records for one VIN, oldest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM charge_logs WHERE vin=? AND source_type='CLOUD_ONLY' "
                "ORDER BY start_time ASC, id ASC",
                (vin,),
            ).fetchall()
        return [dict(r) for r in rows]

    def update_verified(
        self,
        log_id: int,
        bms_charged_kwh: float | None,
        wall_charged_kwh: float | None,
        odometer_km: float | None = None,  # None => keep existing value
    ) -> None:
        with self._lock:
            if odometer_km is None:
                self._conn.execute(
                    """UPDATE charge_logs SET bms_charged_kwh=?, wall_charged_kwh=?,
                       source_type='CAR_VERIFIED' WHERE id=?""",
                    (bms_charged_kwh, wall_charged_kwh, log_id),
                )
            else:
                self._conn.execute(
                    """UPDATE charge_logs SET bms_charged_kwh=?, wall_charged_kwh=?,
                       odometer_km=?, source_type='CAR_VERIFIED' WHERE id=?""",
                    (bms_charged_kwh, wall_charged_kwh, odometer_km, log_id),
                )
            self._conn.commit()

    def delete_charge(self, log_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM charge_logs WHERE id=?", (log_id,))
            self._conn.commit()

    def count_charges(self, vin: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM charge_logs WHERE vin=?", (vin,)
            ).fetchone()
        return int(row["n"])

    def list_recent(self, vin: str, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM charge_logs WHERE vin=? ORDER BY start_time DESC, id DESC LIMIT ?",
                (vin, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # charge_state (internal state machine persistence)
    # ------------------------------------------------------------------
    def update_fuel_tracking(
        self, vin: str, pct: float, odo_km: float | None
    ) -> float | None:
        """Record the latest fuel level for *vin*; return the previous value.

        Returns ``None`` on first sight (no baseline yet). Atomic under the RLock;
        used by the poller to detect refuel events (a large upward jump).
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT last_fuel_pct FROM charge_state WHERE vin=?", (vin,)
            ).fetchone()
            prev: float | None = (
                float(row["last_fuel_pct"]) if row and row["last_fuel_pct"] is not None else None
            )
            now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if row:
                self._conn.execute(
                    "UPDATE charge_state SET last_fuel_pct=?, last_fuel_odo=? WHERE vin=?",
                    (pct, odo_km, vin),
                )
            else:
                self._conn.execute(
                    "INSERT INTO charge_state (vin, is_charging, updated_at) VALUES (?, NULL, ?)",
                    (vin, now),
                )
                self._conn.execute(
                    "UPDATE charge_state SET last_fuel_pct=?, last_fuel_odo=? WHERE vin=?",
                    (pct, odo_km, vin),
                )
            self._conn.commit()
        return prev

    def get_charge_state(self, vin: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM charge_state WHERE vin=?", (vin,)
            ).fetchone()
        return dict(row) if row else None

    def set_charge_state(
        self,
        vin: str,
        is_charging: bool | None,
        start_soc: float | None = _KEEP,  # type: ignore[valid-type]
        last_soc: float | None = _KEEP,   # type: ignore[valid-type]
        start_time: str | None = _KEEP,   # type: ignore[valid-type]
        start_odometer: float | None = _KEEP,  # type: ignore[valid-type]
        start_lat: float | None = _KEEP,       # type: ignore[valid-type]
        start_lon: float | None = _KEEP,       # type: ignore[valid-type]
        start_time_official: str | None = _KEEP,  # type: ignore[valid-type]
        power_kw: float | None = _KEEP,          # type: ignore[valid-type]
    ) -> None:
        """Upsert the per-vin charging state. ``_KEEP`` sentinel keeps old value."""
        with self._lock:
            existing = self.get_charge_state(vin)
            cur_is = None if is_charging is None else (1 if is_charging else 0)
            new_start_soc = (
                start_soc
                if start_soc is not _KEEP and start_soc is not None
                else (existing or {}).get("start_soc")
            )
            new_last_soc = (
                last_soc
                if last_soc is not _KEEP and last_soc is not None
                else (existing or {}).get("last_soc")
            )
            new_start_time = (
                start_time
                if start_time is not _KEEP and start_time is not None
                else (existing or {}).get("start_time")
            )
            def keep(new_val: Any, key: str) -> Any:
                if new_val is not _KEEP and new_val is not None:
                    return new_val
                return (existing or {}).get(key)

            new_start_odometer = keep(start_odometer, "start_odometer")
            new_start_lat = keep(start_lat, "start_lat")
            new_start_lon = keep(start_lon, "start_lon")
            new_official = keep(start_time_official, "start_time_official")
            new_power_kw = keep(power_kw, "power_kw")
            self._conn.execute(
                """INSERT INTO charge_state (vin, is_charging, start_soc, last_soc, start_time,
                    start_odometer, start_lat, start_lon, start_time_official, power_kw,
                    updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(vin) DO UPDATE SET
                     is_charging=excluded.is_charging,
                     start_soc=excluded.start_soc,
                     last_soc=excluded.last_soc,
                     start_time=excluded.start_time,
                     start_odometer=excluded.start_odometer,
                     start_lat=excluded.start_lat,
                     start_lon=excluded.start_lon,
                     start_time_official=excluded.start_time_official,
                     power_kw=excluded.power_kw,
                     updated_at=excluded.updated_at""",
                (vin, cur_is, new_start_soc, new_last_soc, new_start_time,
                 new_start_odometer, new_start_lat, new_start_lon,
                 new_official, new_power_kw, utcnow_iso()),
            )
            self._conn.commit()
