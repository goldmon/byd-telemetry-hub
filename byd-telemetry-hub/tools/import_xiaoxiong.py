"""Import historical charge sessions from a 小熊油耗 (Little Bear Fuel) xlsx export.

Usage (on the Pi, inside byd-telemetry-hub):
    ~/byd-telemetry-hub/venv/bin/python tools/import_xiaoxiong.py \
        小熊油耗-1507954-2026-12-27.xlsx byd_telemetry.db [--dry-run] [--force]

The export has one sheet per vehicle ("海鸥-油耗记录", "宋L-油耗记录"). Each row is
one energy event: 充电 (charge) or 加油 (refuel, Song L DM-i only). We import
charge rows only; refuel rows are skipped (no refuel ledger table yet).

Mapping per charge row:
    日期时间          -> start_time (Beijing -> UTC ISO)
    总里程            -> odometer_km
    充能前/后剩余电量  -> start_soc / end_soc (fraction -> %)
    充能量            -> measured_wall_kwh   (grid-metered, the ground truth)
    机显金额          -> measured_cost_yuan  (grid-metered cost)
    备注              -> notes
    wall_charged_kwh  -> estimate ΔSOC×capacity÷efficiency (for comparison)

Dedup: a row whose VIN + Beijing-date matches an existing CLOUD_ONLY charge_log
is treated as the same session — its measured_* fields are filled if empty and
the row is NOT inserted again. Use --force to overwrite measured values.

Idempotent: re-running skips rows already imported (source_type='XIAOXIONG').
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import openpyxl

# sheet name prefix -> (vin, battery_kwh, name)
SHEETS: dict[str, tuple[str, float, str]] = {
    "海鸥": ("LGXCE4CC2S0385319", 30.08, "海鸥智驾版"),
    "宋L": ("LC0C74C44T5089597", 26.6, "宋L DM-i"),
}
DEFAULT_EFFICIENCY = 0.85
BJ = timezone(timedelta(hours=8))


def _f(v) -> float | None:
    """Parse a cell value (xlsx stores numbers as strings) to float."""
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _bj_to_utc(ts: str) -> str | None:
    """'2026-12-24 13:08:00' (Beijing) -> '2026-12-24T05:08:00Z'."""
    try:
        dt = datetime.strptime(ts.strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJ)
    except ValueError:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _bj_date_utc(utc_iso: str) -> str:
    """UTC ISO -> Beijing date string (for dedup matching)."""
    dt = datetime.strptime(utc_iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return dt.astimezone(BJ).strftime("%Y-%m-%d")


def parse_sheet(ws, vin: str, battery: float, name: str, efficiency: float):
    """Yield parsed charge-session dicts from one worksheet."""
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return
    header = [str(h) if h is not None else "" for h in rows[0]]

    def col(*names: str) -> int | None:
        for n in names:
            for i, h in enumerate(header):
                if n in h:
                    return i
        return None

    c_dt = col("日期时间")
    c_odo = col("总里程")
    c_type = col("充能类型")          # Song L only: 充电/加油
    c_price = col("机显单价")
    c_kwh = col("充能量")
    c_cost = col("机显金额")
    c_soc0 = col("充能前剩余电量")
    c_soc1 = col("充能后剩余电量")
    c_station = col("充电站名称", "加油站/充电站名称")
    c_note = col("备注")
    if c_dt is None or c_kwh is None:
        raise SystemExit(f"sheet {ws.title!r}: missing 日期时间/充能量 columns")

    for r in rows[1:]:
        if r[c_dt] is None:
            continue
        # refuel rows (Song L DM-i): skip — no refuel ledger yet
        if c_type is not None and str(r[c_type] or "").strip() not in ("", "充电"):
            continue
        kwh = _f(r[c_kwh]) if c_kwh is not None else None
        if kwh is None or kwh <= 0:
            continue
        note = str(r[c_note]) if (c_note is not None and r[c_note]) else ""
        # monthly aggregates (e.g. "家中充电桩12月份", 112 kWh, SOC 0->100): skip
        if "月份" in note or (kwh > 40 and _f(r[c_soc0] if c_soc0 is not None else None) == 0):
            continue
        soc0 = _f(r[c_soc0]) if c_soc0 is not None else None
        soc1 = _f(r[c_soc1]) if c_soc1 is not None else None
        # start_soc == 0 is a placeholder (user didn't record the pre-charge SOC);
        # treat as unknown so it doesn't pollute efficiency / estimates.
        start_soc = round(soc0 * 100, 1) if (soc0 is not None and soc0 > 0) else None
        end_soc = round(soc1 * 100, 1) if (soc1 is not None and soc1 > 0) else None
        if start_soc is not None and end_soc is not None and end_soc <= start_soc:
            print(f"  skip (end<=start soc): {r[c_dt]} {name} {kwh} kWh", file=sys.stderr)
            continue
        utc = _bj_to_utc(str(r[c_dt]))
        if utc is None:
            print(f"  skip (bad date): {r[c_dt]!r}", file=sys.stderr)
            continue
        # estimate wall-side kWh for comparison with the measured value
        est_wall = None
        if start_soc is not None and end_soc is not None:
            est_wall = round((end_soc - start_soc) / 100.0 * battery / efficiency, 2)
        # 充电类型分类（用户 2026-12-27 确认）：三档效率物理含义不同，不可混算。
        #   dc     直流快充：单价 > 0.56 元/度（桩端计直流侧电量，绕过车载充电机，效率天然高 ~0.95+）
        #   home   家充交流：单价 <= 0.45 且无站名且备注无公共关键词（谷电价）
        #   pub_ac 公共交流：其余
        price = _f(r[c_price]) if c_price is not None else None
        station = str(r[c_station]) if (c_station is not None and r[c_station]) else ""
        if price is not None and price > 0.56:
            cat = "dc"
        elif (price is not None and price <= 0.45 and not station
              and not any(k in note for k in ("服务区", "充电站", "亚朵", "吾悦", "国网", "高速", "停车区", "闪充"))):
            cat = "home"
        else:
            cat = "pub_ac"
        yield {
            "charge_id": str(uuid.uuid4()),
            "vin": vin,
            "name": name,
            "start_time": utc,
            "bj_date": _bj_date_utc(utc),
            "odometer_km": _f(r[c_odo]) if c_odo is not None else None,
            "start_soc": start_soc,
            "end_soc": end_soc,
            "measured_wall_kwh": round(kwh, 2),
            "measured_cost_yuan": round(_f(r[c_cost]), 2) if (c_cost is not None and _f(r[c_cost]) is not None) else None,
            "wall_charged_kwh": est_wall,
            "notes": note or None,
            "battery": battery,
            "price": price,
            "cat": cat,
        }


def import_xlsx(xlsx_path: Path, db_path: Path, dry_run: bool = False, force: bool = False):
    wb = openpyxl.load_workbook(xlsx_path, read_only=True)
    con = sqlite3.connect(db_path)
    stats = {"imported": 0, "matched": 0, "skipped": 0}
    # efficiencies[(vin, scope)] where scope in home/pub_ac/dc/all
    efficiencies: dict[tuple[str, str], list[float]] = {}
    outliers: list[str] = []

    for sheet_name, (vin, battery, name) in SHEETS.items():
        ws = next((w for w in wb.worksheets if w.title.startswith(sheet_name)), None)
        if ws is None:
            print(f"WARNING: sheet for {sheet_name!r} not found", file=sys.stderr)
            continue
        for sess in parse_sheet(ws, vin, battery, name, DEFAULT_EFFICIENCY):
            # dedup against existing CLOUD_ONLY rows (same VIN + Beijing date)
            existing = con.execute(
                "SELECT id, measured_wall_kwh, measured_cost_yuan, notes FROM charge_logs "
                "WHERE vin=? AND source_type='CLOUD_ONLY' AND date(start_time,'+8 hours')=?",
                (vin, sess["bj_date"]),
            ).fetchone()
            if existing:
                eid, emeas, emcost, enotes = existing
                fill_meas = emeas is None or force
                fill_notes = not enotes and sess["notes"]
                if fill_meas or fill_notes:
                    if not dry_run:
                        con.execute(
                            "UPDATE charge_logs SET measured_wall_kwh=?, measured_cost_yuan=?, notes=? "
                            "WHERE id=?",
                            (sess["measured_wall_kwh"] if fill_meas else emeas,
                             sess["measured_cost_yuan"] if fill_meas else emcost,
                             sess["notes"] if fill_notes else enotes, eid),
                        )
                    stats["matched"] += 1
                    print(f"  matched existing #{eid}: {sess['bj_date']} {name} "
                          f"{sess['measured_wall_kwh']} kWh")
                else:
                    stats["skipped"] += 1
                continue
            # skip if already imported from this xlsx (idempotent re-run)
            dup = con.execute(
                "SELECT id FROM charge_logs WHERE vin=? AND source_type='XIAOXIONG' "
                "AND date(start_time,'+8 hours')=? AND ABS(measured_wall_kwh-?)<0.01",
                (vin, sess["bj_date"], sess["measured_wall_kwh"]),
            ).fetchone()
            if dup:
                stats["skipped"] += 1
                continue
            if not dry_run:
                con.execute(
                    """INSERT INTO charge_logs
                       (charge_id, vin, start_time, end_time, odometer_km,
                        start_lat, start_lon, end_lat, end_lon,
                        start_soc, end_soc, bms_charged_kwh, wall_charged_kwh,
                        source_type, cost_yuan, notes,
                        measured_wall_kwh, measured_cost_yuan)
                       VALUES (?,?,?,?,?,NULL,NULL,NULL,NULL,?,?,NULL,?,
                               'XIAOXIONG',NULL,?,?,?)""",
                    (sess["charge_id"], vin, sess["start_time"], sess["start_time"],
                     sess["odometer_km"], sess["start_soc"], sess["end_soc"],
                     sess["wall_charged_kwh"], sess["notes"],
                     sess["measured_wall_kwh"], sess["measured_cost_yuan"]),
                )
            stats["imported"] += 1
            # efficiency calibration: battery-side / wall-side (measured)
            if (sess["start_soc"] is not None and sess["end_soc"] is not None
                    and sess["measured_wall_kwh"] and sess["measured_wall_kwh"] >= 3):
                d_batt = (sess["end_soc"] - sess["start_soc"]) / 100.0 * battery
                eff = d_batt / sess["measured_wall_kwh"]
                if 0.5 <= eff <= 1.05:  # sanity window
                    scope = sess["cat"]
                    efficiencies.setdefault((vin, scope), []).append(eff)
                    efficiencies.setdefault((vin, "all"), []).append(eff)
                    # 离群提示：交流偏低(<0.75)/虚高(>0.97)；直流应≥0.85；任何类型>1.0 物理不可能
                    cat_name = {"home": "家充交流", "pub_ac": "公共交流", "dc": "直流"}[scope]
                    suspicious = (eff > 1.0 or (scope == "dc" and eff < 0.85)
                                  or (scope != "dc" and (eff < 0.75 or eff > 0.97)))
                    if suspicious:
                        outliers.append(f"{sess['bj_date']} {name} {cat_name} "
                                        f"eff={eff:.3f} ({sess['measured_wall_kwh']} kWh, "
                                        f"SOC {sess['start_soc']:.0f}->{sess['end_soc']:.0f})")
    if not dry_run:
        con.commit()
    con.close()
    print(f"\n== import summary == {stats}")
    for (vin, scope), effs in sorted(efficiencies.items()):
        if not effs:
            continue
        name = next(v[2] for v in SHEETS.values() if v[0] == vin)
        scope_name = {"home": "家充交流", "pub_ac": "公共交流", "dc": "直流快充", "all": "全部"}[scope]
        effs_sorted = sorted(effs)
        n = len(effs_sorted)
        mean = sum(effs) / n
        median = effs_sorted[n // 2]
        print(f"{name} [{scope_name}]: {n} 条  mean={mean:.3f} median={median:.3f} "
              f"min={effs_sorted[0]:.3f} max={effs_sorted[-1]:.3f}")
    if outliers:
        print(f"\n-- 离群值（eff<0.75 或 >0.97，{len(outliers)} 条，建议人工复核）--")
        for o in outliers:
            print("  " + o)
    return stats, efficiencies


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("xlsx", type=Path)
    ap.add_argument("db", type=Path)
    ap.add_argument("--dry-run", action="store_true", help="parse & report, write nothing")
    ap.add_argument("--force", action="store_true", help="overwrite measured_* on matched rows")
    args = ap.parse_args()
    import_xlsx(args.xlsx, args.db, dry_run=args.dry_run, force=args.force)


if __name__ == "__main__":
    main()