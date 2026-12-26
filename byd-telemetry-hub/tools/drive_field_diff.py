"""One-shot drive field-diff: find the last odometer jump in cloud_snapshots,
diff every realtime field before vs after it, and email the report.

Purpose: identify which raw fields carry the app's "最近能耗 (度+升)/百公里"
values by observing what actually changes across a real drive.

Usage:
  python tools/drive_field_diff.py            # dry run: print to stdout only
  python tools/drive_field_diff.py --once     # scheduled mode: email report,
                                              # write marker, remove own cron line

Idempotent per (vin, post-drive odometer) via .drive_diff_markers.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import sys

ROOT = Path(__file__).resolve().parent.parent  # project root on the Pi
sys.path.insert(0, str(ROOT))
DB_PATH = ROOT / "byd_telemetry.db"
MARKER_FILE = ROOT / ".drive_diff_markers"
BJ = timezone(timedelta(hours=8))

# Fields most likely to carry the app's recent fuel consumption value.
FUEL_CANDIDATES = (
    "energyConsumption", "totalOil", "oilPercent", "oilEndurance",
    "hevMileage", "ccyhgcl", "ccyqgcl", "cczhgcl", "cczqgcl",
    "totalPower", "gl", "recent50kmEnergy", "nearestEnergyConsumption",
)


def _bj(iso: str) -> str:
    try:
        dt = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return (dt + timedelta(hours=8)).strftime("%m-%d %H:%M")
    except ValueError:
        return iso


def _load_rows(vin: str, lookback_h: int = 72) -> list[dict]:
    db = sqlite3.connect(DB_PATH)
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=lookback_h)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = []
    for ts, rj in db.execute(
        "SELECT timestamp, raw_json FROM cloud_snapshots WHERE vin=? AND raw_json IS NOT NULL "
        "AND timestamp >= ? ORDER BY id ASC", (vin, cutoff),
    ):
        rt = (json.loads(rj) or {}).get("realtime") or {}
        if not rt:
            continue
        rows.append({"ts": ts, **rt})
    db.close()
    return rows


def _find_drive(rows: list[dict]) -> tuple[int, int] | None:
    """Return (idx_A, idx_B) of the last completed drive, or None.

    A = final stable frame before the most recent odometer increase;
    B = latest frame back at speed 0 with the new odometer (or overall
    latest if still driving).
    """
    if len(rows) < 2:
        return None
    # last odo-increase transition within the window
    jump = None
    for i in range(1, len(rows)):
        a, b = rows[i - 1].get("totalMileage"), rows[i].get("totalMileage")
        if isinstance(a, (int, float)) and isinstance(b, (int, float)) and b > a:
            jump = i
    if jump is None:
        return None
    a_idx = jump - 1
    new_odo = rows[jump].get("totalMileage")
    b_idx = len(rows) - 1
    for i in range(len(rows) - 1, jump - 1, -1):
        if rows[i].get("speed", 0) == 0 and rows[i].get("totalMileage") == new_odo:
            b_idx = i
            break
    return a_idx, b_idx


def _diff(a: dict, b: dict) -> list[tuple[str, object, object]]:
    keys = sorted(set(a) | set(b))
    out = []
    for k in keys:
        va, vb = a.get(k), b.get(k)
        if va != vb and not (k == "time" or k.startswith("requestSerial")):
            out.append((k, va, vb))
    return out


async def _email(vin_tag: str, subject: str, body: str) -> bool:
    from byd_telemetry_hub.config import load_config
    from byd_telemetry_hub.email_report import send_charge_email

    cfg = load_config(str(ROOT / "config.yaml"))
    if not cfg.email.enabled:
        print("[skip] email disabled in config")
        return False
    return await send_charge_email(cfg.email, subject, body)


def _already_done(vin: str, odo_b) -> bool:
    if MARKER_FILE.exists():
        return f"{vin}:{odo_b}" in MARKER_FILE.read_text(encoding="utf-8")
    return False


def _mark_done(vin: str, odo_b) -> None:
    with MARKER_FILE.open("a", encoding="utf-8") as fh:
        fh.write(f"{vin}:{odo_b}\n")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="scheduled mode (email + marker + cron cleanup)")
    args = ap.parse_args()

    from byd_telemetry_hub.config import load_config
    cfg = load_config(str(ROOT / "config.yaml"))

    results: list[str] = []
    any_drive = False
    for vin, vc in cfg.vehicles.items():
        rows = _load_rows(vin)
        found = _find_drive(rows) if rows else None
        if not found:
            results.append(f"== {vc.name} ({vin[-6:]}) ==\n未检测到里程变化（近72h无行驶）")
            continue
        any_drive = True
        a, b = rows[found[0]], rows[found[1]]
        diffs = _diff(a, b)
        d_odo = (b.get("totalMileage") or 0) - (a.get("totalMileage") or 0)
        moving = sum(1 for r in rows if isinstance(r.get("speed"), (int, float)) and r["speed"] > 0)

        lines = [
            f"车辆：{vc.name}",
            f"开车前最后一帧：{_bj(a['ts'])}（里程 {a.get('totalMileage')} km）",
            f"停车后第一帧：{_bj(b['ts'])}（里程 {b.get('totalMileage')} km，Δ={d_odo:.1f} km）",
            f"窗口内行驶帧数：{moving}",
            "",
            f"变化字段共 {len(diffs)} 个：",
        ]
        fuel_hits = [(k, va, vb) for k, va, vb in diffs if k in FUEL_CANDIDATES]
        if fuel_hits:
            lines.append("\n★ 能耗/燃油候选（重点看这里）：")
            lines += [f"  {k}: {va} → {vb}" for k, va, vb in fuel_hits]
            lines.append("")
        others = [(k, va, vb) for k, va, vb in diffs if k not in FUEL_CANDIDATES]
        if others:
            lines.append("其余变化字段：")
            lines += [f"  {k}: {va} → {vb}" for k, va, vb in others[:60]]

        block = "\n".join(lines)
        results.append(f"== {vc.name} ({vin[-6:]}) ==\n{block}")

        if args.once:
            if _already_done(vin, b.get("totalMileage")):
                print(f"[skip] {vc.name}: already reported for odo={b.get('totalMileage')}")
                continue
            subject = f"[BYD字段Diff] {vc.name} 行驶后变化 {len(diffs)} 个字段（Δ{d_odo:.0f}km）"
            ok = asyncio.run(_email(vin[-6:], subject, block))
            if ok:
                _mark_done(vin, b.get("totalMileage"))

    print("\n\n".join(results))

    if args.once and not any_drive:
        # noon run with no drive yet -> tell the user so they know it didn't fire silently
        asyncio.run(_email("-", "[BYD字段Diff] 周一中午未检测到行驶", "截至12:00，两台车近72h均无里程变化。如已开车请告诉我，我手动跑一次对比。"))

    if args.once:
        # remove our own one-shot cron line (idempotent)
        try:
            cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout
            kept = [ln for ln in cur.splitlines() if "drive_field_diff.py" not in ln]
            subprocess.run(
                ["crontab", "-"], input="\n".join(kept) + "\n", text=True, check=False,
            )
            print("[cron] one-shot line removed")
        except Exception as exc:  # noqa: BLE001 - cleanup is best-effort
            print(f"[cron] cleanup failed: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
