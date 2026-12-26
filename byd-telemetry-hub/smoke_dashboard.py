import sys, tempfile
from pathlib import Path
sys.path.insert(0, ".")
from tests.test_pipeline import make_env, VIN_A, VIN_B

env = make_env(Path(tempfile.mkdtemp()))
db = env["db"]

rt_a = {"elecPercent": 80, "oilPercent": 42, "totalMileage": 9517, "speed": 0,
        "energyConsumption": "15.5", "leftFrontTirepressure": 230, "networkType": "4G"}
for i in range(6):
    fuel = 42 if i < 4 else 88   # +46pp jump -> refuel detection
    db.insert_snapshot(vin=VIN_A, timestamp=f"2026-12-26T0{i}:00:00Z", odometer_km=9517.0,
                       soc_pct=80.0+i, ev_range_km=None, fuel_range_km=None, is_charging=False,
                       raw_json={"realtime": {**rt_a, "oilPercent": fuel}})
db.insert_snapshot(vin=VIN_B, timestamp="2026-12-26T05:00:00Z", odometer_km=300.0,
                   soc_pct=99.0, ev_range_km=None, fuel_range_km=None, is_charging=False,
                   raw_json={"realtime": {"elecPercent": 99, "speed": 0}})

db.create_charge_log(charge_id="smoke-1", vin=VIN_A, start_time="2026-12-25T10:00:00Z",
                     end_time="2026-12-25T13:00:00Z", odometer_km=9500.0, start_lat=None, start_lon=None,
                     end_lat=None, end_lon=None, start_soc=20.0, end_soc=80.0,
                     bms_charged_kwh=None, wall_charged_kwh=13.67, source_type="CLOUD_ONLY")
db.set_charge_state(VIN_B, True, start_soc=50.0, last_soc=99.0, start_time="2026-12-26T04:00:00Z", power_kw=6.4)

from fastapi.testclient import TestClient
http = TestClient(env["app"])

r = http.get("/dashboard"); assert r.status_code == 200 and "BYD" in r.text, "page missing"
lat = http.get("/api/v1/latest").json()
assert set(lat) == {VIN_A, VIN_B}
fa = lat[VIN_A]["fields"]
assert len(fa) == 7 and all("name_zh" in f for f in fa), f"annotate broken: {len(fa)}"
assert lat[VIN_A]["fuel_pct"] == 88.0 and lat[VIN_B]["charging_session"]["power_kw"] == 6.4
st = http.get("/api/v1/stats").json()
assert st[VIN_A]["refuels"][0]["to_pct"] == 88, f"refuel not detected: {st[VIN_A]['refuels']}"
assert len(st[VIN_A]["charges_recent"]) == 1 and st[VIN_B]["soc_trend_24h"], "stats missing"
t = st[VIN_A]["soc_trend_24h"]
assert t[0][0] < t[-1][0], f"trend must be chronological old->new, got {t[0][0]} .. {t[-1][0]}"
print("SMOKE OK:", len(fa), "annotated fields | refuels:", st[VIN_A]["refuels"], "| charges:", st[VIN_A]["charges_total"])
