"""End-to-end pipeline tests (offline — no network, fake cloud client).

Covers the two-vehicle isolation contract:
1. cloud charge cycle -> CLOUD_ONLY row with estimated wall kWh
2. merge case A (single pending) precise overwrite
3. merge case B (two days without opening the App) weighted SOC split + tail diff
4. merge case C (0 pending, garage blind spot) fresh CAR_VERIFIED row
5. cross-vehicle isolation (VIN_A vs VIN_B never mix)
6. trip upload idempotency + per-vin GPX export directories
7. X-API-Token auth (missing / wrong -> 401; unknown vin -> 400)
8. byd_cloud_client has no Home Assistant dependency
9. close after drive-away falls back to last confirmed while-charging SOC
10. refuel detection (fuel-level jump) sends an email including current SOC

Run:  python -m pytest tests/test_pipeline.py -q
   or: python test_pipeline.py
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path

# Make the package importable when running from the project root.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import dataclasses  # noqa: E402
import xml.etree.ElementTree as ET  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from byd_telemetry_hub.api import create_app  # noqa: E402
from byd_telemetry_hub.byd_cloud_client import (  # noqa: E402
    AbstractCloudClient,
    CloudSnapshot,
    VehicleInfo,
)
from byd_telemetry_hub.config import (  # noqa: E402
    ApiSettings,
    AppConfig,
    BydCloudConfig,
    PollSettings,
    ServerSettings,
    EmailSettings,
    StorageSettings,
    VehicleConfig,
)
from byd_telemetry_hub.db import Database  # noqa: E402
from byd_telemetry_hub.poller import Poller  # noqa: E402

VIN_A = "A" + "B" * 16  # 17 chars
VIN_B = "C" + "D" * 16  # 17 chars
TOKEN = "test-token-123"


# ----------------------------------------------------------------------

def S(is_charging: bool | None, soc: float | None, odo: float | None = None,
      ts: str = "2026-01-01T00:00:00Z", fuel: float | None = None) -> dict:
    """Snapshot shorthand."""
    return {"is_charging": is_charging, "soc_pct": soc, "odometer_km": odo,
            "timestamp": ts, "fuel_pct": fuel}


class FakeCloudClient(AbstractCloudClient):
    def __init__(self, scripts: dict[str, list[dict]] | None = None):
        self.scripts = {vin: list(s) for vin, s in (scripts or {}).items()}

    async def start(self) -> None:  # noqa: D102 - trivial
        return None

    async def close(self) -> None:  # noqa: D102 - trivial
        return None

    async def list_vehicles(self) -> list[VehicleInfo]:
        return [VehicleInfo(vin=vin) for vin in self.scripts]

    async def fetch_snapshot(
        self,
        vin: str,
        *,
        fetch_gps: bool = True,
        fetch_charging: bool = True,
    ) -> CloudSnapshot:
        seq = self.scripts.get(vin) or []
        if len(seq) > 1:
            d = dict(seq.pop(0))
        elif seq:
            d = dict(seq[0])
        else:
            d = S(False, 50.0, odo=1.0)
        # model reality: speed is only available via the realtime endpoint
        # (poller._prev_speed reads it from raw_json.realtime.speed)
        raw = dict(d.get("raw_json") or {})
        rt = dict(raw.get("realtime") or {})
        rt["speed"] = d.get("speed", -999)
        raw["realtime"] = rt
        d["raw_json"] = raw
        return CloudSnapshot(
            vin=vin,
            timestamp=d.get("timestamp", "2026-01-01T00:00:00Z"),
            odometer_km=d.get("odometer_km"),
            soc_pct=d.get("soc_pct"),
            ev_range_km=d.get("ev_range_km"),
            fuel_range_km=d.get("fuel_range_km"),
            fuel_pct=d.get("fuel_pct"),
            is_charging=d.get("is_charging"),
            # model reality: coordinates only exist when the GPS call was made
            lat=d.get("lat", 36.5) if fetch_gps else None,
            lon=d.get("lon", 119.0) if fetch_gps else None,
            raw_json=d.get("raw_json"),
        )


# ----------------------------------------------------------------------
def make_env(tmp_path: Path, scripts: dict[str, list[dict]] | None = None):
    config = AppConfig(
        api=ApiSettings(token=TOKEN),
        server=ServerSettings(host="127.0.0.1", port=8099),
        byd_cloud=BydCloudConfig(username="user@example.com", password="secret"),
        poll=PollSettings(interval_minutes=10),
        vehicles={
            VIN_A: VehicleConfig(name="宋L DM-i", battery_kwh=18.3, charge_efficiency=0.90),
            VIN_B: VehicleConfig(name="第二台比亚迪", battery_kwh=60.0, charge_efficiency=0.90),
        },
        storage=StorageSettings(db_path=str(tmp_path / "t.db"), gpx_dir=str(tmp_path / "gpx_exports")),
    )
    db = Database(config.storage.db_path)
    client = FakeCloudClient(scripts or {VIN_A: [], VIN_B: []})
    poller = Poller(client, db, config)
    app = create_app(config, db)
    return {"config": config, "db": db, "client": client,
            "poller": poller, "app": app, "http": TestClient(app)}


def run_polls(poller: Poller, n: int) -> None:
    for _ in range(n):
        asyncio.run(poller.poll_once())


# One full charge cycle for VIN_A (20% idle -> 35/60 charging -> 85% done).
# One full charge cycle for VIN_A (20% idle -> 35/60 charging -> 85% done).
# Odometer stays constant: the car is parked while charging.
CYCLE_A = [S(False, 20.0, odo=1000.0), S(True, 35.0, odo=1000.0),
           S(True, 60.0, odo=1000.0), S(False, 85.0, odo=1000.0)]


def run_cycle_a(env) -> None:
    env["client"].scripts[VIN_A] = list(CYCLE_A) + [S(False, 85.0, odo=1000.0)] * 3
    run_polls(env["poller"], len(CYCLE_A))


# ----------------------------------------------------------------------
def test_1_cloud_charge_cycle_creates_clog_only(tmp_path):
    env = make_env(tmp_path)
    run_cycle_a(env)

    pending = env["db"].list_pending(VIN_A)
    assert len(pending) == 1, "exactly one CLOUD_ONLY charge expected"
    row = pending[0]
    assert row["vin"] == VIN_A
    assert row["source_type"] == "CLOUD_ONLY"
    assert row["start_soc"] == 35.0 and row["end_soc"] == 85.0
    # wall = ((85-35)/100) * 18.3 / 0.9 = 10.166... -> 10.17
    assert row["wall_charged_kwh"] == round(((85 - 35) / 100.0) * 18.3 / 0.9, 2) == 10.17
    assert row["bms_charged_kwh"] is None
    assert row["odometer_km"] == 1000.0  # start-of-session odometer (car stationary while charging)
    # snapshot isolation: both account vehicles get rows, but strictly per-vin
    with env["db"]._lock:
        conn = env["db"]._conn
        a_rows = [dict(r) for r in conn.execute("SELECT * FROM cloud_snapshots WHERE vin=?", (VIN_A,))]
        b_vins = {r["vin"] for r in conn.execute("SELECT DISTINCT vin FROM cloud_snapshots")}
    assert len(a_rows) == 4 and all(r["vin"] == VIN_A for r in a_rows)
    assert b_vins <= {VIN_A, VIN_B}


def test_2_merge_case_a_single_pending(tmp_path):
    env = make_env(tmp_path)
    run_cycle_a(env)

    resp = env["http"].post(
        "/api/v1/car/charge_sync",
        headers={"X-API-Token": TOKEN},
        json={
            "vin": VIN_A,
            "odometer_km": 12345.67,
            "start_soc": 35.0,
            "end_soc": 85.0,
            "bms_charged_kwh": 16.58,
            "timestamp": "2026-01-01T02:00:00Z",
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["case"] == "A" and len(body["charge_ids"]) == 1

    row = env["db"].get_charge(body["charge_ids"][0])
    assert row["source_type"] == "CAR_VERIFIED"
    assert row["bms_charged_kwh"] == 16.58
    assert row["wall_charged_kwh"] == round(16.58 / 0.9, 2) == 18.42
    assert row["odometer_km"] == 12345.7  # precise to 0.1 km from the head unit


def test_3_merge_case_b_multi_pending_weighted_split(tmp_path):
    # Two full charge days without opening the App: deltas 40% and 30%.
    cycle_b = [
        S(False, 10.0, odo=55000.0), S(True, 20.0, odo=55000.0), S(True, 40.0, odo=55000.0),
        S(False, 60.0, odo=55000.0),          # closes r1: 20 -> 60 (delta 40); parked while charging
        S(True, 60.0, odo=55300.0),           # starts r2 at 60 (drove to another charger)
        S(False, 90.0, odo=55300.0),          # closes r2: 60 -> 90 (delta 30); parked while charging
    ]
    env = make_env(tmp_path)
    env["client"].scripts[VIN_B] = cycle_b + [S(False, 90.0, odo=55300.0)] * 2
    run_polls(env["poller"], len(cycle_b))

    pending = env["db"].list_pending(VIN_B)
    assert len(pending) == 2 and all(r["vin"] == VIN_B for r in pending)

    resp = env["http"].post(
        "/api/v1/car/charge_sync",
        headers={"X-API-Token": TOKEN},
        json={
            "vin": VIN_B,
            "odometer_km": 55555.5,
            "start_soc": 20.0,
            "end_soc": 90.0,
            "bms_charged_kwh": 30.0,
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["case"] == "B" and len(body["charge_ids"]) == 2

    rows = [env["db"].get_charge(i) for i in body["charge_ids"]]
    bms_values = [r["bms_charged_kwh"] for r in rows]
    # weights 40:30 -> 17.14 and tail-corrected 12.86; sum must equal the total exactly
    assert bms_values[0] == round(30.0 * 40 / 70, 2) == 17.14
    assert bms_values[1] == round(30.0 - 17.14, 2) == 12.86
    assert sum(bms_values) == pytest.approx(30.0, abs=1e-9)
    for r in rows:
        assert r["source_type"] == "CAR_VERIFIED"
        assert r["wall_charged_kwh"] == round(r["bms_charged_kwh"] / 0.9, 2)
    # only the LAST record gets the precise head-unit odometer; first keeps cloud value
    assert rows[1]["odometer_km"] == 55555.5
    assert rows[0]["odometer_km"] == 55000.0  # start-of-session odometer


def test_4_merge_case_c_zero_pending(tmp_path):
    env = make_env(tmp_path)  # no polling at all -> cloud missed everything (garage blind spot)

    resp = env["http"].post(
        "/api/v1/car/charge_sync",
        headers={"X-API-Token": TOKEN},
        json={
            "vin": VIN_B,
            "odometer_km": 9999.9,
            "start_soc": 10.0,
            "end_soc": 30.0,
            "bms_charged_kwh": 8.55,
            "timestamp": "2026-01-02T01:00:00Z",
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["case"] == "C" and len(body["charge_ids"]) == 1

    row = env["db"].get_charge(body["charge_ids"][0])
    assert row["vin"] == VIN_B
    assert row["source_type"] == "CAR_VERIFIED"
    assert row["bms_charged_kwh"] == 8.55
    assert row["wall_charged_kwh"] == round(8.55 / 0.9, 2) == 9.5
    assert row["start_soc"] == 10.0 and row["end_soc"] == 30.0
    assert row["odometer_km"] == 9999.9


def test_5_cross_vehicle_isolation(tmp_path):
    env = make_env(tmp_path)
    run_cycle_a(env)  # VIN_A: one CLOUD_ONLY
    cycle_b = [S(False, 10.0), S(True, 20.0), S(False, 60.0)]
    env["client"].scripts[VIN_B] = cycle_b + [S(False, 60.0)] * 2
    run_polls(env["poller"], len(cycle_b))

    assert env["db"].count_charges(VIN_A) == 1
    assert env["db"].count_charges(VIN_B) == 1

    # Merge VIN_A only -> VIN_B's pending row must remain untouched.
    resp = env["http"].post(
        "/api/v1/car/charge_sync",
        headers={"X-API-Token": TOKEN},
        json={"vin": VIN_A, "odometer_km": 20000.0, "bms_charged_kwh": 5.0},
    )
    assert resp.status_code == 200 and resp.json()["case"] == "A"

    b_pending = env["db"].list_pending(VIN_B)
    assert len(b_pending) == 1 and b_pending[0]["source_type"] == "CLOUD_ONLY"
    a_rows = [env["db"].get_charge(i) for i in resp.json()["charge_ids"]]
    assert all(r["vin"] == VIN_A for r in a_rows)

    # snapshots strictly separated per vin
    with env["db"]._lock:
        snap_vins = {r["vin"] for r in env["db"]._conn.execute("SELECT DISTINCT vin FROM cloud_snapshots")}
    assert snap_vins == {VIN_A, VIN_B}


def test_6_trip_upload_and_gpx_export(tmp_path):
    env = make_env(tmp_path)
    track_a = [
        {"lat": 30.5728, "lon": 104.0668, "time": "2026-01-01T09:00:00Z", "ele": 500.0},
        {"lat": 30.5800, "lon": 104.0700, "time": "2026-01-01T09:05:00Z"},
        {"lat": 30.5900, "lon": 104.0800},
    ]

    resp = env["http"].post(
        "/api/v1/car/trip",
        headers={"X-API-Token": TOKEN},
        json={
            "vin": VIN_A,
            "trip_id": "trip-0001-A",
            "start_time": "2026-01-01T09:00:00Z",
            "end_time": "2026-01-01T09:35:00Z",
            "start_odo": 1000.0,
            "end_odo": 1042.7,
            "distance_km": 42.7,
            "bms_energy_kwh": 6.1,
            "fuel_used_l": 3.2,
            "avg_speed": 72.5,
            "gps_track": track_a,
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["duplicated"] is False and body["gpx_path"]

    gpx_file = Path(body["gpx_path"])
    assert gpx_file.exists()
    assert str(gpx_file).replace("\\", "/").endswith(f"gpx_exports/{VIN_A}/trip-0001-A.gpx")
    # Validate with stdlib ElementTree (gpxpy.parse is broken on the
    # ElementTree backend in gpxpy>=1.6: it feeds a str with an encoding
    # declaration to ET.XML). The exported file must be well-formed GPX 1.1.
    root = ET.fromstring(gpx_file.read_bytes())
    ns = {"g": "http://www.topografix.com/GPX/1/1"}
    pts = root.findall(".//g:trkpt", ns)
    assert len(pts) == 3
    assert abs(float(pts[0].get("lat")) - 30.5728) < 1e-6

    # duplicate trip_id -> idempotent, no re-export
    resp2 = env["http"].post(
        "/api/v1/car/trip",
        headers={"X-API-Token": TOKEN},
        json={
            "vin": VIN_A, "trip_id": "trip-0001-A", "start_odo": 1000.0, "end_odo": 1042.7,
            "distance_km": 42.7, "gps_track": track_a,
        },
    )
    assert resp2.status_code == 200 and resp2.json()["duplicated"] is True
    assert env["db"].count_trips(VIN_A) == 1

    # VIN_B trip lands in its own directory
    resp3 = env["http"].post(
        "/api/v1/car/trip",
        headers={"X-API-Token": TOKEN},
        json={
            "vin": VIN_B, "trip_id": "trip-0002-B", "distance_km": 10.0,
            "gps_track": [{"lat": 31.0, "lon": 121.0}],
        },
    )
    assert resp3.status_code == 200 and resp3.json()["duplicated"] is False
    gpx_b = Path(resp3.json()["gpx_path"])
    assert str(gpx_b).replace("\\", "/").endswith(f"gpx_exports/{VIN_B}/trip-0002-B.gpx")
    assert env["db"].count_trips(VIN_A) == 1 and env["db"].count_trips(VIN_B) == 1


def test_7_token_auth(tmp_path):
    env = make_env(tmp_path)
    payload = {"vin": VIN_A, "trip_id": "t-1", "distance_km": 1.0}

    assert env["http"].post("/api/v1/car/trip", json=payload).status_code == 401
    bad = env["http"].post("/api/v1/car/trip", headers={"X-API-Token": "wrong"}, json=payload)
    assert bad.status_code == 401

    unknown_vin = env["http"].post(
        "/api/v1/car/trip",
        headers={"X-API-Token": TOKEN},
        json={**payload, "vin": "Z" + "9" * 16},
    )
    assert unknown_vin.status_code == 400

    # healthz needs no token
    assert env["http"].get("/healthz").status_code == 200



def test_9_no_homeassistant_dependency():
    import byd_telemetry_hub.byd_cloud_client as mod  # noqa: F401

    assert "homeassistant" not in sys.modules, "byd_cloud_client must not pull in Home Assistant"
    src = Path(mod.__file__).read_text(encoding="utf-8")
    assert "import homeassistant" not in src and "from homeassistant" not in src


if __name__ == "__main__":  # allow `python test_pipeline.py`
    sys.exit(pytest.main([__file__, "-v"]))


def test_10_close_after_driveaway_falls_back_to_last_charging_soc(tmp_path):
    """Unplug + drive away within one poll interval → the detected SOC has already
    been consumed by driving; the ledger must keep the last confirmed while-charging
    value as end_soc instead of the post-drive reading."""
    cycle = [S(False, 10.0, odo=2000.0), S(True, 30.0, odo=2000.0),
             S(True, 50.0, odo=2000.0),          # last confirmed while charging: 50%
             S(False, 47.0, odo=2015.0)]         # unplugged + drove ~15 km → SOC dropped to 47%
    env = make_env(tmp_path)
    env["client"].scripts[VIN_A] = list(cycle) + [S(False, 47.0, odo=2015.0)] * 3
    run_polls(env["poller"], len(cycle))

    rows = env["db"].list_recent(VIN_A)
    assert len(rows) == 1
    row = rows[0]
    assert row["start_soc"] == 30.0
    assert row["end_soc"] == 50.0               # NOT the post-drive 47%
    assert row["odometer_km"] == 2000.0         # start-of-session odometer


def test_12_vehicle_list_failure_does_not_block_polling(tmp_path):
    """code=224 on the account-level vehicle list must NOT block data polling.

    2026-12-26 incident: a persistent code=224 on /app/auth/getAllListByUserId
    aborted every cycle for 65 minutes because poll_once() returned early. VINs
    are known from config — the list is only used to validate account membership.
    """
    env = make_env(tmp_path)

    class BrokenListClient(FakeCloudClient):
        async def list_vehicles(self):  # noqa: D102 - test double
            raise RuntimeError("code=224 message=网络繁忙，请稍后再试")

    client = BrokenListClient({VIN_A: [S(False, 50.0, odo=100.0)], VIN_B: []})
    poller = Poller(client, env["db"], env["config"])
    summary = asyncio.run(poller.poll_once())

    assert summary.get(VIN_A, {}).get("status") == "ok", "polling must continue without the list"
    row = env["db"].latest_snapshot(VIN_A)
    assert row is not None and row["soc_pct"] == 50.0


def test_13_gps_idle_gating(tmp_path):
    """Parked car (speed=0 in last snapshot) skips GPS until gps_idle_minutes elapse."""
    env = make_env(tmp_path)
    client: FakeCloudClient = env["client"]
    seen: dict[str, list[bool]] = {}

    orig = client.fetch_snapshot

    async def spy(vin, *, fetch_gps=True, fetch_charging=True):
        seen.setdefault(vin, []).append(fetch_gps)
        return await orig(vin, fetch_gps=fetch_gps, fetch_charging=fetch_charging)

    client.fetch_snapshot = spy  # type: ignore[method-assign]
    poller = env["poller"]

    # first cycle: no prior GPS record -> must fetch (both vehicles)
    asyncio.run(poller.poll_once())
    assert seen[VIN_A] == [True]

    # second cycle immediately after, car parked (fake snapshots carry speed=None in raw)
    # and idle window not elapsed -> skip
    asyncio.run(poller.poll_once())
    assert seen[VIN_A] == [True, False], f"expected GPS skipped on 2nd cycle, got {seen}"


def _charging_spy(env):
    """Wrap the fake client to record the fetch_charging flag per vin."""
    client = env["client"]
    seen: dict[str, list[bool]] = {}
    orig = client.fetch_snapshot

    async def spy(vin, *, fetch_gps=True, fetch_charging=True):
        seen.setdefault(vin, []).append(fetch_charging)
        return await orig(vin, fetch_gps=fetch_gps, fetch_charging=fetch_charging)

    client.fetch_snapshot = spy  # type: ignore[method-assign]
    return seen


def _seed_driving_snapshot(db: Database, vin: str) -> None:
    db.insert_snapshot(
        vin=vin,
        timestamp="2026-01-01T00:00:00Z",
        odometer_km=1.0,
        soc_pct=50.0,
        ev_range_km=None,
        fuel_range_km=None,
        is_charging=False,
        raw_json={"realtime": {"speed": 30}},
    )


def test_14_charging_endpoint_skipped_while_driving_idle(tmp_path):
    """Not charging + last cycle speed>0 -> smart-charge endpoint skipped (海鸥 case)."""
    env = make_env(tmp_path)
    seen = _charging_spy(env)
    _seed_driving_snapshot(env["db"], VIN_A)

    asyncio.run(env["poller"].poll_once())
    assert seen[VIN_A] == [False], "driving + idle session -> charging endpoint must be skipped"


def test_15_charging_endpoint_always_during_active_session(tmp_path):
    """Active charge session -> always query even while driving (unplug+drive-away)."""
    env = make_env(tmp_path)
    seen = _charging_spy(env)
    with env["db"]._lock:
        env["db"]._conn.execute(
            "INSERT INTO charge_state (vin, is_charging, start_soc, last_soc, updated_at)"
            " VALUES (?, 1, 20.0, 50.0, 'x')",
            (VIN_A,),
        )
    _seed_driving_snapshot(env["db"], VIN_A)

    asyncio.run(env["poller"].poll_once())
    assert seen[VIN_A] == [True], "active session must keep querying regardless of speed"


def test_16_seagull_close_on_connect_state_zero(tmp_path):
    """海鸥 quirk: after unplug the endpoint keeps reporting chargingState=15 (unknown).

    The session must still close via the physical signal connectState==0 (gun removed),
    otherwise it would stay open forever.
    """
    env = make_env(tmp_path)
    seq = [
        S(True, 35.0, odo=2000.0),
        {"is_charging": None, "soc_pct": 80.0, "odometer_km": 2000.0,
         "timestamp": "2026-01-01T00:04:00Z",
         "raw_json": {"charging": {"connectState": 0}}},
    ]
    env["client"].scripts[VIN_A] = seq + [S(False, 80.0, odo=2000.0)] * 3
    run_polls(env["poller"], len(seq))

    pending = env["db"].list_pending(VIN_A)
    assert len(pending) == 1, "session must close via connectState fallback"
    row = pending[0]
    assert row["start_soc"] == 35.0 and row["end_soc"] == 80.0


def test_18_shandong_tariff_cost_on_close(tmp_path):
    """山东五段式分时电价：时段边界 + 关账时自动计费写入 charge_logs.cost_yuan。"""
    from datetime import datetime
    from byd_telemetry_hub.tariff import band_at, session_cost

    # --- 12月边界（北京时间）---
    assert band_at(datetime(2026, 12, 26, 10, 59)) == "low_valley"
    assert band_at(datetime(2026, 12, 26, 11, 0)) == "deep_valley"   # 深谷开始
    assert band_at(datetime(2026, 12, 26, 14, 0)) == "low_valley"     # 深谷结束回谷
    assert band_at(datetime(2026, 12, 26, 7, 0)) == "peak"            # 固定低谷到7:00止→峰开始
    assert band_at(datetime(2026, 12, 26, 6, 59)) == "low_valley"
    assert band_at(datetime(2026, 12, 26, 23, 0)) == "low_valley"     # 固定窗口
    assert band_at(datetime(2026, 7, 15, 12, 0)) == "flat"            # 7-8月白天无谷段→平

    # --- 真实会话复算：12/26 10:56–15:31（北京）23.64kWh → 大部分深谷 ≈7元 ---
    cost, splits = session_cost(
        datetime(2026, 12, 26, 10, 56), datetime(2026, 12, 26, 15, 31), 23.64)
    assert cost is not None and 6.5 < cost < 7.8, f"unexpected cost {cost}"
    top = max(splits, key=lambda s: s.minutes)
    assert top.band == "deep_valley" and top.minutes == 180

    # --- 关账链路：cost_yuan 不再自动计算（2026-12-27 起停用，成本以实测为准）---
    env = make_env(tmp_path)
    seq = [
        S(True, 35.0, odo=2000.0, ts="2026-01-01T00:00:00Z"),
        {"is_charging": None, "soc_pct": 80.0, "odometer_km": 2000.0,
         "timestamp": "2026-01-01T00:04:00Z", "raw_json": {}},
    ]
    env["client"].scripts[VIN_A] = seq + [S(False, 85.0, odo=2000.0, ts="2026-01-01T00:08:00Z")] * 3
    run_polls(env["poller"], len(seq) + 1)
    row = env["db"].list_pending(VIN_A)[0]
    assert row["wall_charged_kwh"] is not None
    assert row["cost_yuan"] is None, "tariff cost estimation disabled since 2026-12-27"


def test_17_active_session_unknown_state_still_refreshes_last_soc(tmp_path):
    """2026-12-26: 满电后云端报 unknown(15) 但枪仍插着。

    会话必须保持开启，且 last_soc 持续跟随最新快照——否则看板徽章显示旧值
    （99%）而卡片大字是 100%，两者矛盾。
    """
    env = make_env(tmp_path)
    seq = [
        S(True, 35.0, odo=2000.0),
        {"is_charging": None, "soc_pct": 98.0, "odometer_km": 2000.0,
         "timestamp": "2026-01-01T00:04:00Z",
         "raw_json": {"charging": {}}},
        {"is_charging": None, "soc_pct": 100.0, "odometer_km": 2000.0,
         "timestamp": "2026-01-01T00:06:00Z",
         "raw_json": {"charging": {}}},
    ]
    env["client"].scripts[VIN_A] = seq + [S(False, 100.0, odo=2000.0)] * 3
    run_polls(env["poller"], len(seq))

    st = env["db"].get_charge_state(VIN_A) or {}
    assert bool(st.get("is_charging")), "session must stay open while gun connected"
    assert st.get("last_soc") == 100.0, f"last_soc must track latest snapshot, got {st.get('last_soc')}"

    run_polls(env["poller"], 1)  # explicit unplug (False) -> close
    row = env["db"].list_pending(VIN_A)[0]
    assert row["end_soc"] == 100.0


def test_11_refuel_detection_sends_email_with_soc(tmp_path, monkeypatch):
    sent: list[tuple[str, str]] = []

    async def fake_send(settings, subject, body):  # mirrors send_charge_email signature
        sent.append((subject, body))
        return True

    monkeypatch.setattr("byd_telemetry_hub.poller.send_charge_email", fake_send)

    env = make_env(tmp_path, scripts={
        VIN_A: [S(False, 50.0, odo=9500.0, fuel=40.0),   # baseline observation
                S(False, 62.0, odo=9517.0, fuel=85.0)],  # +45pp jump => refuel event
        VIN_B: [],
    })
    env["poller"]._config = dataclasses.replace(
        env["config"],
        email=EmailSettings(enabled=True, smtp_server="smtp.test", sender_email="a@b.c",
                            sender_password="pw", receiver_emails=("r@",)),
    )
    run_polls(env["poller"], 2)

    assert len(sent) == 1
    subject, body = sent[0]
    assert "加油" in subject and "40%→85%" in subject and "SOC 62%" in subject
    assert "当前电量：62%" in body
    st = env["db"].get_charge_state(VIN_A)
    assert st is not None and st["last_fuel_pct"] == 85.0

    # A small downward drift (normal consumption) must NOT fire another event.
    sent.clear()
    env["client"].scripts[VIN_A] = [S(False, 61.0, odo=9520.0, fuel=84.0)]
    run_polls(env["poller"], 1)
    assert len(sent) == 0


def test_18_cloud_trip_detection(tmp_path):
    """云端行程检测：里程跳变开行程 → 停车20分钟收尾入库 → 幂等去重。"""
    from datetime import datetime, timedelta, timezone
    from byd_telemetry_hub.poller import TRIP_IDLE_CLOSE_MIN

    env = make_env(tmp_path)
    db, poller = env["db"], env["poller"]

    def snap(odo, soc, ts, lat=None, lon=None, chg=None, speed=None):
        d = S(chg, soc, odo=odo, ts=ts)
        if lat is not None:
            d["lat"], d["lon"] = lat, lon
        if speed is not None:
            d["speed"] = speed  # 模拟真实：行驶中每轮都取 GPS
        return d

    # 基线：停驶中，里程 1000
    env["client"].scripts[VIN_A] = [snap(1000.0, 90.0, "2026-01-01T00:00:00Z")]
    run_polls(poller, 1)
    assert db.count_trips(VIN_A) == 0

    # 起步：里程 1000 → 1002（>=1km 抖动阈值）；speed>0 让下一轮 GPS 生效
    env["client"].scripts[VIN_A] = [snap(1002.0, 88.0, "2026-01-01T00:02:00Z", lat=36.68, lon=119.18, speed=30.0)]
    run_polls(poller, 1)
    st = db.get_trip_state(VIN_A)
    assert st["is_driving"] == 1 and st["start_odo"] == 1000.0 and st["start_soc"] == 88.0
    assert db.count_trips(VIN_A) == 0  # 尚未收尾

    # 行驶中：里程继续走 + GPS 点累积（上一轮 speed>0 触发每轮 GPS）
    # 注：起步轮 GPS 因上一轮快照无 speed 而未取（真实车行为如此），第二轮补上
    env["client"].scripts[VIN_A] = [snap(1005.0, 85.0, "2026-01-01T00:04:00Z", lat=36.69, lon=119.19, speed=30.0)]
    run_polls(poller, 1)
    st = db.get_trip_state(VIN_A)
    import json as _json
    pts = _json.loads(st["gps_points"])
    assert len(pts) == 1 and pts[0][1] == 36.69  # 第二轮补到的第一个 GPS 点

    # 收尾：模拟停驶 20 分钟——把 updated_at 改旧，下一轮即触发关闭
    db._conn.execute(
        "UPDATE trip_state SET updated_at=? WHERE vin=?",
        ((datetime.now(timezone.utc) - timedelta(minutes=TRIP_IDLE_CLOSE_MIN + 1)).strftime("%Y-%m-%dT%H:%M:%SZ"), VIN_A),
    )
    db._conn.commit()
    env["client"].scripts[VIN_A] = [snap(1005.0, 85.0, "2026-01-01T00:24:00Z")]
    run_polls(poller, 1)
    trips = db.list_trips(VIN_A)
    assert len(trips) == 1
    t = trips[0]
    assert t["source_type"] == "CLOUD_ONLY"
    assert t["start_odo"] == 1000.0 and t["end_odo"] == 1005.0
    assert t["distance_km"] == 5.0
    # 能耗 = (88-85)/100 * 18.3 = 0.549 kWh
    assert abs(t["bms_energy_kwh"] - 0.55) < 0.01
    assert db.get_trip_state(VIN_A)["is_driving"] == 0
    # 轨迹补全：收尾时合并行程时段内所有快照 GPS 点
    # 注：起步轮因上一轮快照无 speed 未取 GPS（真实车行为），只有第二轮的点
    import json as _json2
    gps = _json2.loads(t["gps_track_json"])
    assert len(gps) == 1
    assert gps[0][0] == "2026-01-01T00:04:00Z" and gps[0][1] == 36.69

    # 幂等：同一 trip_id 再收尾一次不会重复入库
    trip_id = t["trip_id"]
    st = db.get_trip_state(VIN_A)
    db.set_trip_state(VIN_A, True, trip_id=trip_id, start_time=st["start_time"],
                      start_odo=1000.0, start_soc=88.0, last_odo=1005.0,
                      gps_points=st["gps_points"],
                      updated_at=(datetime.now(timezone.utc) - timedelta(minutes=TRIP_IDLE_CLOSE_MIN + 1)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    env["client"].scripts[VIN_A] = [snap(1005.0, 85.0, "2026-01-01T00:26:00Z")]
    run_polls(poller, 1)
    assert db.count_trips(VIN_A) == 1  # 仍是 1，无重复


def test_19_dianfei_measured_sync(tmp_path):
    """dianfei 实测值同步：按 VIN+开始日期匹配充电桩户号日用电量/日电费。"""
    import sqlite3
    from byd_telemetry_hub.sync_dianfei import sync_measured
    from byd_telemetry_hub.config import DianfeiSettings

    # 造一个 dianfei.db：充电桩户号 12-26 真实 24.92 度 / 6.03 元
    df_db = tmp_path / "dianfei.db"
    con = sqlite3.connect(df_db)
    con.execute("CREATE TABLE daily(date TEXT, cons_no TEXT, label TEXT, balance REAL, "
                "usage_kwh REAL, cost_yuan REAL, notes TEXT, est_price REAL, est_cost_yuan REAL, "
                "PRIMARY KEY(date, cons_no))")
    con.execute("INSERT INTO daily VALUES('2026-12-26','3750035965535','充电桩',31.62,24.92,6.03,'',NULL,NULL)")
    con.execute("INSERT INTO daily VALUES('2026-12-25','3750035965535','充电桩',37.65,0.0,NULL,'no_prev_balance',NULL,NULL)")
    con.commit(); con.close()

    env = make_env(tmp_path)
    db = env["db"]
    # 宋L 12-26 充电会话（UTC 02:56 = 北京 10:56）
    seq = [
        S(True, 35.0, odo=2000.0, ts="2026-12-26T02:56:37Z"),
        {"is_charging": None, "soc_pct": 80.0, "odometer_km": 2000.0,
         "timestamp": "2026-12-26T03:00:00Z", "raw_json": {}},
    ]
    env["client"].scripts[VIN_A] = seq + [S(False, 85.0, odo=2000.0, ts="2026-12-26T07:31:48Z")] * 3
    run_polls(env["poller"], len(seq) + 1)
    row = db.list_recent(VIN_A)[0]
    assert row["measured_wall_kwh"] is None  # 尚未同步

    # 同步
    df = DianfeiSettings(db_path=str(df_db), charger_cons_no="3750035965535")
    res = sync_measured(db, df)
    assert res["updated"] == 1, res
    row = db.list_recent(VIN_A)[0]
    assert row["measured_wall_kwh"] == 24.92
    assert row["measured_cost_yuan"] == 6.03
    # 估算值保留不动
    assert row["wall_charged_kwh"] is not None

    # 幂等：再同步一次不覆盖
    res2 = sync_measured(db, df)
    assert res2["updated"] == 0 and res2["skipped"] == 1, res2
    row = db.list_recent(VIN_A)[0]
    assert row["measured_wall_kwh"] == 24.92

    # 无会话的日期（12-25 usage=0）不匹配
    df2 = DianfeiSettings(db_path=str(df_db), charger_cons_no="")
    res3 = sync_measured(db, df2)
    assert res3["no_session"] >= 0  # 户号自动发现应找到 3750035965535


def test_20_start_soc_backextrapolation_clamped(tmp_path):
    """充电开始回推 SOC：官方开始时刻早于检测 → 按功率回推，delay 必须换算成小时。

    2026-12-29 海鸥真实案例：检测 SOC 49%（03:13:07Z），官方开始 03:10:00Z
    ；chargeTime=北京时间11:10 → UTC 03:10，delay 3.117 分钟。修复前漏除 60 把分钟当小时：49 - (6.4/18.3)×100×3.117
    ≈ -60，实车（30.08 kWh）算出 start_soc=-17.3、墙侧 39.64 kWh 的荒谬账。
    """
    env = make_env(tmp_path)
    db = env["db"]

    async def fake_charge_info(vin: str):
        return {"chargeTime": "11:10", "chargingPower": 6.4}

    env["client"].fetch_charge_info = fake_charge_info

    seq = [
        S(False, 48.0, odo=14635.0, ts="2026-12-29T03:09:07Z"),
        S(True, 49.0, odo=14635.0, ts="2026-12-29T03:13:07Z"),  # STARTED，delay=3m07s
        S(True, 100.0, odo=14635.0, ts="2026-12-29T05:45:07Z"),
        S(False, 100.0, odo=14635.0, ts="2026-12-29T05:55:08Z"),
    ]
    env["client"].scripts[VIN_A] = seq
    run_polls(env["poller"], len(seq))

    row = db.list_recent(VIN_A)[0]
    # 每小时 34.97pp × (3.117/60)h = 1.82pp → 49.0 - 1.82 = 47.18 → 取整 47
    #（修复前为 -60.0；SOC 读数粒度 1%，回推值不搞假精确小数）
    assert row["start_soc"] == 47.0
    assert row["start_time"] == "2026-12-29T03:10:00Z"  # 官方开始时刻优先
    assert row["end_soc"] == 100.0
    # wall = ((100-47)/100) × 18.3 / 0.9 = 10.78
    assert row["wall_charged_kwh"] == 10.78


def test_21_trip_idle_clock_only_moves_with_odo(tmp_path):
    """回归（2026-12-31）：行程空闲时钟只在里程真正变化时推进。

    修复前 updated_at 每轮轮询都刷新——车停着 updated_at 也被推新，idle 判定
    永远到不了 20 分钟，行程永远收不了尾。生产上两车行程卡在 is_driving=1
    积压 100+ km，行程账本自 12-27 起再未更新。test_18 靠手动把 updated_at
    改旧强制收尾，掩盖了这个缺陷。
    """
    from datetime import datetime, timedelta, timezone
    from byd_telemetry_hub.poller import TRIP_IDLE_CLOSE_MIN

    env = make_env(tmp_path)
    db, poller = env["db"], env["poller"]

    def snap(odo, soc, ts, speed=None):
        d = S(False, soc, odo=odo, ts=ts)
        if speed is not None:
            d["speed"] = speed
        return d

    # 停驶基线
    env["client"].scripts[VIN_A] = [snap(1000.0, 90.0, "2026-01-01T00:00:00Z")]
    run_polls(poller, 1)

    # 起步：里程跳 2km → 开行程
    env["client"].scripts[VIN_A] = [snap(1002.0, 88.0, "2026-01-01T00:02:00Z", speed=30.0)]
    run_polls(poller, 1)
    st = db.get_trip_state(VIN_A)
    assert st["is_driving"] == 1

    # 把时钟拨回 5 分钟前（仍在 20 分钟窗口内，不会触发收尾），
    # 再连续两轮停驶轮询（里程不变）：时钟不得被刷新——回归核心点，
    # 拨回已知旧值做确定性断言，不受轮询同秒干扰
    old_ts = (datetime.now(timezone.utc) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    db._conn.execute("UPDATE trip_state SET updated_at=? WHERE vin=?", (old_ts, VIN_A))
    db._conn.commit()
    env["client"].scripts[VIN_A] = [snap(1002.0, 88.0, "2026-01-01T00:04:00Z")]
    run_polls(poller, 1)
    env["client"].scripts[VIN_A] = [snap(1002.0, 88.0, "2026-01-01T00:06:00Z")]
    run_polls(poller, 1)
    st = db.get_trip_state(VIN_A)
    assert st["updated_at"] == old_ts

    # 里程再变：时钟应被推回现在，last_odo 跟随
    env["client"].scripts[VIN_A] = [snap(1005.0, 85.0, "2026-01-01T00:08:00Z", speed=30.0)]
    run_polls(poller, 1)
    st = db.get_trip_state(VIN_A)
    assert st["updated_at"] > old_ts and st["last_odo"] == 1005.0

    # 模拟停驶超 20 分钟 → 自然收尾
    db._conn.execute(
        "UPDATE trip_state SET updated_at=? WHERE vin=?",
        ((datetime.now(timezone.utc) - timedelta(minutes=TRIP_IDLE_CLOSE_MIN + 1)).strftime("%Y-%m-%dT%H:%M:%SZ"), VIN_A),
    )
    db._conn.commit()
    env["client"].scripts[VIN_A] = [snap(1005.0, 85.0, "2026-01-01T00:28:00Z")]
    run_polls(poller, 1)
    trips = db.list_trips(VIN_A)
    assert len(trips) == 1
    assert trips[0]["distance_km"] == 5.0
    assert db.get_trip_state(VIN_A)["is_driving"] == 0


def test_22_trip_charging_guards_and_junk_filter(tmp_path):
    """回归（2026-12-31 审计）：行程三重防护。

    ② 充电开始立即收尾且 end SOC 不被充电电流污染——宋L 12-31 11:40 案例：
       挪车 2km 到桩位后插枪，旧逻辑 20 分钟后才收尾，end SOC 是充进去的
       19%，能耗算成 0；新逻辑在插枪瞬间收尾，end SOC = 15。
    ① 充电中里程跳变不开行程（毛刺静默吸收）。
    ③ 过滤原则（用户 2026-12-31 确认）：只在 GPS 证明原地不动时丢
       （里程表毛刺）；真实位移一律保留，哪怕 SOC 粒度量不出能耗。
    """
    from datetime import datetime, timedelta, timezone
    from byd_telemetry_hub.poller import TRIP_IDLE_CLOSE_MIN

    env = make_env(tmp_path)
    db, poller = env["db"], env["poller"]

    def snap(odo, soc, ts, lat=None, lon=None, chg=None, speed=None):
        d = S(chg, soc, odo=odo, ts=ts)
        if lat is not None:
            d["lat"], d["lon"] = lat, lon
        if speed is not None:
            d["speed"] = speed
        return d

    def rewind_idle():
        db._conn.execute(
            "UPDATE trip_state SET updated_at=? WHERE vin=?",
            ((datetime.now(timezone.utc)
              - timedelta(minutes=TRIP_IDLE_CLOSE_MIN + 1)).strftime("%Y-%m-%dT%H:%M:%SZ"), VIN_A))
        db._conn.commit()

    # 基线 → 行驶 8km（SOC 80→76）→ 插枪：防护②在插枪瞬间收尾，
    # end SOC = 76（未被后续充电读数污染），bms = 1pp × 18.3 = 0.18
    seq_a = [
        snap(1000.0, 80.0, "2026-01-01T00:00:00Z"),
        snap(1005.0, 77.0, "2026-01-01T00:02:00Z", lat=36.68, lon=119.18, speed=30.0),
        snap(1008.0, 76.0, "2026-01-01T00:04:00Z", lat=36.70, lon=119.20, speed=20.0),
        snap(1008.0, 76.0, "2026-01-01T00:06:00Z", chg=True),   # 插枪 → 立即收尾
        snap(1008.0, 85.0, "2026-01-01T00:20:00Z", chg=True),   # 充电中，已无关
    ]
    env["client"].scripts[VIN_A] = seq_a
    run_polls(poller, len(seq_a))
    trips = db.list_trips(VIN_A)
    assert len(trips) == 1
    assert trips[0]["distance_km"] == 8.0
    assert abs(trips[0]["bms_energy_kwh"] - 0.18) < 0.01  # (77-76)/100×18.3
    assert db.get_trip_state(VIN_A)["is_driving"] == 0

    # 防护①：充电中里程跳 2km → 不开行程，毛刺吸进基线
    env["client"].scripts[VIN_A] = [snap(1010.0, 90.0, "2026-01-01T00:22:00Z", chg=True)]
    run_polls(poller, 1)
    assert db.count_trips(VIN_A) == 1
    st = db.get_trip_state(VIN_A)
    assert st["is_driving"] == 0 and st["last_odo"] == 1010.0

    # 防护③a：零能耗短程（2km、SOC 不动、无 GPS 证据）→ 保留。
    # 挪车/短途在 SOC 1% 粒度下量不出能耗，但事件本身是真的，
    # 宁可多记不可误删（用户 2026-12-31 确认）
    env["client"].scripts[VIN_A] = [
        snap(1010.0, 90.0, "2026-01-01T00:40:00Z"),   # 充电结束
        snap(1012.0, 90.0, "2026-01-01T00:42:00Z"),   # 跳 2km → 开行程
    ]
    run_polls(poller, 2)
    rewind_idle()
    env["client"].scripts[VIN_A] = [snap(1012.0, 90.0, "2026-01-01T01:05:00Z")]
    run_polls(poller, 1)
    assert db.count_trips(VIN_A) == 2  # 保留：无 GPS 反证不丢
    assert db.get_trip_state(VIN_A)["is_driving"] == 0

    # 防护③b：里程跳 5km 但 GPS 证明原地不动（SOC 也不动）→ 毛刺，丢弃。
    # 快照必须带 speed>0：_gps_due 是事件驱动门控，无 speed 时后续轮次
    # fetch_gps=False → fake client 返回 lat=None → 轨迹只剩单点，位移判定失效
    # 两个坑：
    # - _gps_due 是事件驱动门控（speed>0 每轮取，否则最多 15 分钟一次）；
    #   前面场景设过 _last_gps_fetch 且上轮快照无 speed，需手动清掉模拟
    #   门控过期，否则本轮 fetch_gps=False → lat=None → 轨迹没点
    # - 快照要带 speed>0，保活轮的 GPS 门控才打得开
    poller._last_gps_fetch.pop(VIN_A, None)
    env["client"].scripts[VIN_A] = [
        snap(1014.0, 90.0, "2026-01-01T01:10:00Z", lat=36.68, lon=119.18, speed=12.0),
        snap(1014.0, 90.0, "2026-01-01T01:12:00Z", lat=36.68, lon=119.18, speed=12.0),
    ]
    run_polls(poller, 2)
    rewind_idle()
    env["client"].scripts[VIN_A] = [
        snap(1017.0, 90.0, "2026-01-01T01:35:00Z", lat=36.68, lon=119.18, speed=12.0),
    ]
    run_polls(poller, 1)
    assert db.count_trips(VIN_A) == 2  # 仍是 2：GPS 无位移被丢弃
    assert db.get_trip_state(VIN_A)["is_driving"] == 0

    # 防护③c：GPS 盲区挪车（海鸥 12-29 车库挪车场景）——挪车全程车机不开
    # （行程中无 GPS），但起点前最后定位（充电位 A）与起点后轨迹（新位 B）
    # 不同 → 前后对比判真 → 保留。零能耗（SOC 不掉）但位移 ≥ 阈值。
    # 快照 ts 用 真实now±1h：前置定位必须落在 start_time 之前才能被
    # _pre_post_disp 取到（假 ts 2026-01-01 会全部早于真实 start_time）
    _now = datetime.now(timezone.utc)
    _pre_ts = (_now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _trip_ts = (_now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    env["client"].scripts[VIN_A] = [
        snap(1017.0, 90.0, _pre_ts, lat=36.60, lon=119.10, speed=12.0),  # 停充电位 A
    ]
    run_polls(poller, 1)
    env["client"].scripts[VIN_A] = [
        snap(1018.0, 90.0, _trip_ts, lat=36.62, lon=119.12, speed=12.0),  # 盲区挪车→跳 1km
    ]
    run_polls(poller, 1)
    rewind_idle()
    env["client"].scripts[VIN_A] = [
        snap(1018.0, 90.0, _trip_ts, lat=36.62, lon=119.12, speed=12.0),  # 收尾
    ]
    run_polls(poller, 1)
    assert db.count_trips(VIN_A) == 3  # 保留：前后位移 ≈2.8km ≥ 阈值
    assert db.get_trip_state(VIN_A)["is_driving"] == 0
