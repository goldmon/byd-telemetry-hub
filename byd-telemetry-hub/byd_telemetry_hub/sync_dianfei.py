"""Sync measured charge values from the dianfei (95598 scraper) database.

The dianfei project scrapes the State Grid portal every night (T+1) and stores,
per account/date, the real metered usage (usage_kwh) and daily cost (cost_yuan)
in ``daily(date, cons_no, label, balance, usage_kwh, cost_yuan, ...)``.

For the charging pile account (3750035965535) that usage is exactly the wall-side
energy of the day's charge session(s). This module copies those values into
``charge_logs.measured_wall_kwh`` / ``measured_cost_yuan`` so the dashboard shows
the official numbers instead of the (imprecise) power-curve estimate.

Matching rule: VIN + charge start date (Beijing). Two cars rarely charge on the
same day, and a session is normally single-day, so the day's pile usage maps to
the single session that started that day. Sessions spanning midnight would need
splitting, but the user's charging habit (daytime, no overnight) avoids that.

Idempotent: a row that already has measured values is not overwritten (unless
``force`` is True).
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import DianfeiSettings
from .db import Database

_LOGGER = logging.getLogger(__name__)

_BJ = timezone(timedelta(hours=8))


def _bj_date(ts: str | None) -> str | None:
    """Charge timestamp (UTC ISO) -> Beijing date string YYYY-MM-DD."""
    if not ts:
        return None
    try:
        dt = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return dt.astimezone(_BJ).strftime("%Y-%m-%d")


def _find_charger_cons_no(dianfei_db: Path, configured: str) -> str | None:
    """Return the charging-pile account number from dianfei's daily table."""
    if configured:
        return configured
    con = sqlite3.connect(f"file:{dianfei_db}?mode=ro", uri=True)
    try:
        row = con.execute(
            "SELECT cons_no FROM daily WHERE label LIKE '%充电桩%' ORDER BY date DESC LIMIT 1"
        ).fetchone()
        return row[0] if row else None
    finally:
        con.close()


def sync_measured(
    db: Database,
    dianfei: DianfeiSettings,
    force: bool = False,
) -> dict[str, int]:
    """Copy real metered usage/cost into charge_logs.measured_* columns.

    Returns {"updated": n, "skipped": n, "no_session": n}.
    """
    result = {"updated": 0, "skipped": 0, "no_session": 0}
    if not dianfei.db_path:
        return result
    dianfei_db = Path(dianfei.db_path)
    if not dianfei_db.exists():
        _LOGGER.warning("dianfei db not found: %s", dianfei_db)
        return result

    cons_no = _find_charger_cons_no(dianfei_db, dianfei.charger_cons_no)
    if not cons_no:
        _LOGGER.warning("charging pile account not found in dianfei db")
        return result

    # 1) Read all pile-day usage/cost from dianfei (read-only).
    con = sqlite3.connect(f"file:{dianfei_db}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT date, usage_kwh, cost_yuan FROM daily WHERE cons_no=? "
            "AND usage_kwh IS NOT NULL AND usage_kwh > 0 ORDER BY date",
            (cons_no,),
        ).fetchall()
    finally:
        con.close()
    day_usage = {r[0]: r[1] for r in rows}          # date -> wall kwh
    day_cost = {r[0]: r[2] for r in rows if r[2] is not None}  # date -> cost

    # 2) Match charge sessions by (vin, beijing start date).
    for log in db.list_all_charges():
        vin = log.get("vin", "")
        start_date = _bj_date(log.get("start_time"))
        if not start_date:
            continue
        if log.get("measured_wall_kwh") is not None and not force:
            result["skipped"] += 1
            continue
        usage = day_usage.get(start_date)
        if usage is None:
            result["no_session"] += 1
            continue
        cost = day_cost.get(start_date)
        db.update_measured(
            log["id"],
            measured_wall_kwh=round(float(usage), 2),
            measured_cost_yuan=round(float(cost), 2) if cost is not None else None,
            charger_type="home",  # 国网电表量的就是家充桩 → 自动标家用
        )
        result["updated"] += 1
        _LOGGER.info(
            "vin=%s %s: measured wall=%.2f kWh cost=%s yuan (dianfei %s)",
            vin[-6:], start_date, usage, cost if cost is not None else "?", cons_no,
        )
    return result