# -*- coding: utf-8 -*-
"""一次性回填 charge_logs.charger_type（历史记录补标充电类型）。

两档规则（用户确认 2026-12-27）：机显单价 = measured_cost_yuan / measured_wall_kwh，
> 0.56 元/度 → 'dc'（直流公共桩）；≤ 0.56 → 'home'（家用充电桩）。
无实测金额/度数的行保持 NULL（未分类，可在看板表单手动标注）。

幂等：只填 charger_type IS NULL 的行，可重复运行。
用法：venv/bin/python tools/backfill_charger_type.py [db路径]
"""
import os
import sys

# 包未 pip 安装进 venv；tools/ 脚本的 sys.path[0] 是 tools/ 而非仓库根，
# 手动把仓库根插入路径，保证从任意 cwd 都能 import byd_telemetry_hub。
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from byd_telemetry_hub.db import Database

DB = sys.argv[1] if len(sys.argv) > 1 else "./byd_telemetry.db"

db = Database(DB)
with db._lock:
    n_dc = db._conn.execute(
        "UPDATE charge_logs SET charger_type='dc' WHERE charger_type IS NULL "
        "AND measured_wall_kwh > 0 AND measured_cost_yuan IS NOT NULL "
        "AND measured_cost_yuan / measured_wall_kwh > 0.56").rowcount
    n_home = db._conn.execute(
        "UPDATE charge_logs SET charger_type='home' WHERE charger_type IS NULL "
        "AND measured_wall_kwh > 0 AND measured_cost_yuan IS NOT NULL "
        "AND measured_cost_yuan / measured_wall_kwh <= 0.56").rowcount
    db._conn.commit()
    dist = {r["charger_type"]: r["n"] for r in db._conn.execute(
        "SELECT charger_type, COUNT(*) AS n FROM charge_logs GROUP BY charger_type")}
print(f"backfill charger_type: dc=+{n_dc}, home=+{n_home}")
print("distribution:", dist)
db._conn.close()