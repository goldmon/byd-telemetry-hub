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

    async def fetch_snapshot(self, vin: str) -> CloudSnapshot:
        seq = self.scripts.get(vin) or []
        if len(seq) > 1:
            d = dict(seq.pop(0))
        elif seq:
            d = dict(seq[0])
        else:
            d = S(False, 50.0, odo=1.0)
        return CloudSnapshot(
            vin=vin,
            timestamp=d.get("timestamp", "2026-01-01T00:00:00Z"),
            odometer_km=d.get("odometer_km"),
            soc_pct=d.get("soc_pct"),
            ev_range_km=d.get("ev_range_km"),
            fuel_range_km=d.get("fuel_range_km"),
            fuel_pct=d.get("fuel_pct"),
            is_charging=d.get("is_charging"),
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
