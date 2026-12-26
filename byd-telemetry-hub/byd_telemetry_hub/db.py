"""SQLite storage layer (byd_telemetry.db).

All timestamps are stored as UTC ISO-8601 strings ("YYYY-MM-DDTHH:MM:SSZ")
so lexicographic comparison is chronological. Display conversion to local
time happens in the notifier layer only.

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
  odometer_km REAL,
  start_soc REAL,
  end_soc REAL,
  bms_charged_kwh REAL,         -- NULL until car-side calibration arrives
  wall_charged_kwh REAL,        -- meter-side (billed) kWh estimate/measurement
  source_type TEXT NOT NULL,    -- CLOUD_ONLY | CAR_VERIFIED
  pushed_to_wechat INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_charge_vin_time ON charge_logs(vin, start_time);
CREATE INDEX IF NOT EXISTS ix_charge_pending ON charge_logs(vin, source_type, pushed_to_wechat);

-- Internal state machine persistence (survives process restarts).
CREATE TABLE IF NOT EXISTS charge_state (
  vin TEXT PRIMARY KEY,
  is_charging INTEGER,          -- 1 / 0 / NULL(unknown)
  start_soc REAL,
  last_soc REAL,
  start_time TEXT,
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
            self._conn.commit()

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
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO charge_logs
                   (charge_id, vin, start_time, end_time, odometer_km, start_soc, end_soc,
                    bms_charged_kwh, wall_charged_kwh, source_type, pushed_to_wechat)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)""",
                (
                    charge_id,
                    vin,
                    start_time,
                    end_time,
                    odometer_km,
                    start_soc,
                    end_soc,
                    bms_charged_kwh,
                    wall_charged_kwh,
                    source_type,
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

    def pending_for_flush(self, cutoff_iso: str) -> list[dict[str, Any]]:
        """CLOUD_ONLY records older than *cutoff_iso* that were never pushed."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM charge_logs WHERE source_type='CLOUD_ONLY' AND pushed_to_wechat=0 "
                "AND end_time IS NOT NULL AND end_time <= ? ORDER BY end_time ASC",
                (cutoff_iso,),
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

    def mark_pushed(self, log_ids: list[int]) -> None:
        if not log_ids:
            return
        marks = ",".join("?" for _ in log_ids)
        with self._lock:
            self._conn.execute(
                f"UPDATE charge_logs SET pushed_to_wechat=1 WHERE id IN ({marks})",
                list(log_ids),
            )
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
            self._conn.execute(
                """INSERT INTO charge_state (vin, is_charging, start_soc, last_soc, start_time, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(vin) DO UPDATE SET
                     is_charging=excluded.is_charging,
                     start_soc=excluded.start_soc,
                     last_soc=excluded.last_soc,
                     start_time=excluded.start_time,
                     updated_at=excluded.updated_at""",
                (vin, cur_is, new_start_soc, new_last_soc, new_start_time, utcnow_iso()),
            )
            self._conn.commit()
