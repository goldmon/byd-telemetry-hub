"""Module 1: cloud polling for both vehicles + per-VIN charging state machine.

Runs under APScheduler every ``poll.interval_minutes`` (default 10). Each
cycle fetches one snapshot per configured VIN, stores it in
``cloud_snapshots``, and advances that vehicle's independent charging state
machine (persisted in the internal ``charge_state`` table so restarts do not
lose "charging started" context):

* False -> True : remember start_soc / start_time.
*  True -> True : refresh last_soc.
*  True -> False: close the charge — create a CLOUD_ONLY row with an
                  estimated wall kWh = ((end-start)/100) * battery_kwh / eff.
* unknown (None, asleep car): never triggers a transition.

On close, an email report with the full session summary is sent to the
configured recipients (see :mod:`.email_report`); WeChat push was removed —
the mail channel carries all notification duties now.
"""

from __future__ import annotations

import json
import logging
import math
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from .byd_cloud_client import AbstractCloudClient, CloudSnapshot
from .config import AppConfig
from .db import _KEEP, Database
from .email_report import (
    build_charge_report_email,
    build_refuel_email,
    send_charge_email,
)

_LOGGER = logging.getLogger(__name__)

# 油量单轮跳升超过该百分点即判定为加油（传感器噪声 ±1~2pp，真实加油通常 +30pp 以上）
REFUEL_JUMP_PCT = 15.0

# 行程检测：停驶超过该分钟数视为行程结束（车可能长时间等红灯/临时停靠，20 分钟兜底）
TRIP_IDLE_CLOSE_MIN = 20
# 行程有效性过滤（2026-12-31 审计+用户纠正）：零能耗且"起点前最后 GPS 定位"
# 与"起点后轨迹"位移 < 阈值 → 里程表停驶毛刺（海鸥 12-31 01:40 案例），丢弃。
# 阈值 150m：远高于 GPS 噪声（~30m）、远低于真实挪车（海鸥 12-29 车库挪车
# 直线约 250m/里程 1km）。真实挪车可能整个落在 GPS 盲区（挪车时车机不开），
# 但前后对比仍能识别：前置定位=旧位置（如充电位），与新位置不同。
TRIP_GPS_DISP_MIN_KM = 0.15


def _haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    """两点间大圆距离（km）。"""
    lat1, lon1 = math.radians(a[0]), math.radians(a[1])
    lat2, lon2 = math.radians(b[0]), math.radians(b[1])
    h = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2)
    return 6371.0 * 2 * math.asin(math.sqrt(h))


class Poller:
    def __init__(self, client: AbstractCloudClient, db: Database, config: AppConfig):
        self._client = client
        self._db = db
        self._config = config
        # 车辆列表（账号级、内容静态）缓存：启动时 + 每 N 小时才取一次；
        # 失败不阻塞数据轮询，仅跳过本轮 VIN 校验。
        self._last_vehicle_list_ok: datetime | None = None
        # GPS 事件驱动门控：记录每辆车最近一次真正取到坐标的时刻
        self._last_gps_fetch: dict[str, datetime] = {}
        # 可观测性：单车连续失败计数（用于升级告警/恢复通知）
        self._consec_errors: dict[str, int] = {}
        self._list_consec_errors = 0

    # ------------------------------------------------------------------
    async def poll_once(self) -> dict[str, Any]:
        """One polling cycle for all configured vehicles. Never raises."""
        t0 = time.monotonic()
        summary: dict[str, Any] = {}
        now = datetime.now(timezone.utc)

        # 车辆列表只用于校验“VIN 是否属于该账号”：最多每 N 小时取一次；
        # 失败（如 code=224 限流）时用配置里的 VIN 继续轮询——绝不阻塞数据采集。
        available: set[str] | None = None
        refresh_due = self._last_vehicle_list_ok is None or (
            now - self._last_vehicle_list_ok
        ) >= timedelta(hours=self._config.poll.vehicle_list_refresh_hours)
        if refresh_due:
            try:
                available = {v.vin.upper() for v in await self._client.list_vehicles()}
                self._last_vehicle_list_ok = now
            except Exception as exc:  # noqa: BLE001 - cloud down must not kill the loop
                self._list_consec_errors += 1
                n = self._list_consec_errors
                if n == 3 or n % 15 == 0:
                    _LOGGER.warning(
                        "BYD vehicle list fetch failed %d consecutive refreshes (%s) — continuing with configured VINs",
                        n, str(exc).splitlines()[0][:80],
                    )
                else:
                    _LOGGER.debug("vehicle list fetch failed: %s", exc)
            else:
                if self._list_consec_errors > 0:
                    _LOGGER.info("vehicle list fetch recovered after %d failures", self._list_consec_errors)
                self._list_consec_errors = 0

        for vin, vc in self._config.vehicles.items():
            if available is not None and vin.upper() not in available:
                _LOGGER.warning(
                    "vin=%s configured but NOT returned by the BYD account — skipped this cycle",
                    vin[-6:],
                )
                summary[vin] = {"status": "not_in_account"}
                continue
            want_gps = self._gps_due(vin, now)
            want_charging = self._charging_due(vin)
            try:
                snap = await self._client.fetch_snapshot(
                    vin, fetch_gps=want_gps, fetch_charging=want_charging
                )
            except Exception as exc:  # noqa: BLE001 - one car failing must not block the other
                self._consec_errors[vin] = self._consec_errors.get(vin, 0) + 1
                n = self._consec_errors[vin]
                if n == 3 or n % 15 == 0:
                    _LOGGER.warning(
                        "snapshot fetch failed for vin=%s: %d consecutive cycles (~%d min): %s",
                        vin[-6:], n, n * max(1, self._config.poll.interval_minutes),
                        str(exc).splitlines()[0][:80],
                    )
                else:
                    _LOGGER.debug("snapshot fetch failed (vin=%s): %s", vin[-6:], exc)
                summary[vin] = {"status": "error", "detail": str(exc)}
                continue
            if want_gps and snap.lat is not None:
                self._last_gps_fetch[vin] = now

            self._db.insert_snapshot(
                vin=vin,
                timestamp=snap.timestamp,
                odometer_km=snap.odometer_km,
                soc_pct=snap.soc_pct,
                ev_range_km=snap.ev_range_km,
                fuel_range_km=snap.fuel_range_km,
                is_charging=snap.is_charging,
                lat=snap.lat,
                lon=snap.lon,
                raw_json=snap.raw_json,
            )
            await self._track_fuel(vin, snap)
            await self._track_trip(vin, snap)
            closed = await self._advance_state_machine(vin, snap)
            if self._consec_errors.get(vin):
                _LOGGER.info("vin=%s recovered after %d failed cycles", vin[-6:], self._consec_errors[vin])
            self._consec_errors.pop(vin, None)
            summary[vin] = {
                "status": "ok",
                "soc_pct": snap.soc_pct,
                "is_charging": snap.is_charging,
                "charge_closed": closed is not None,
            }

        # 每轮一行摘要：成功/失败都有迹可查，事后排查不用翻 DEBUG
        parts = []
        for vin in self._config.vehicles:
            s = summary.get(vin, {})
            soc = "?" if s.get("soc_pct") is None else f"{s['soc_pct']:.0f}%"
            chg = {True: "充", False: "停", None: "?"}.get(s.get("is_charging"), "?")
            parts.append(f"{self._config.vehicles[vin].name}={s.get('status', 'skip')}({soc},{chg})")
        _LOGGER.info(
            "poll cycle %s in %.1fs", ", ".join(parts), time.monotonic() - t0
        )
        return summary

    # ------------------------------------------------------------------
    def _prev_speed(self, vin: str) -> float | None:
        """上一轮快照里的车速（realtime.speed）；无数据/无效值返回 None。"""
        row = self._db.latest_snapshot(vin) or {}
        raw_json = row.get("raw_json")
        if isinstance(raw_json, str):
            try:
                rt = json.loads(raw_json).get("realtime") or {}
                s = rt.get("speed")
                if s is not None and str(s) != "-999":
                    return float(s)
            except (ValueError, TypeError):  # pragma: no cover - defensive
                pass
        return None

    def _gps_due(self, vin: str, now: datetime) -> bool:
        """事件驱动 GPS 门控：上一轮在行驶（speed>0）则每轮都取；否则最多每 N 分钟一次。

        代价：起步后的第一个点会晚一个周期出现，可接受。
        """
        last = self._last_gps_fetch.get(vin)
        idle_s = self._config.poll.gps_idle_minutes * 60
        if last is None or (now - last).total_seconds() >= idle_s:
            return True
        speed = self._prev_speed(vin)
        return bool(speed is not None and speed > 0)

    def _charging_due(self, vin: str) -> bool:
        """充电端点门控（仅对 realtime 给不出充电状态的车生效，如海鸥）：

        - 活跃充电会话中 → 每轮都查：拔枪后立刻开走也能在 2 分钟内检测到结束；
        - 非充电且上一轮在行驶 → 跳过本轮：行驶中不可能插/拔枪，跳过后该字段为
          unknown(None)，状态机不会误判。宋L 的充电状态从 realtime 免费获得，不受影响。
        """
        st = self._db.get_charge_state(vin) or {}
        if bool(st.get("is_charging")):
            return True
        speed = self._prev_speed(vin)
        return speed is None or speed <= 0

    # ------------------------------------------------------------------
    async def _advance_state_machine(self, vin: str, snap: CloudSnapshot) -> int | None:
        """Advance the per-vin charging state machine. Returns new charge id or None."""
        db = self._db
        vc = self._config.vehicles[vin]

        st = db.get_charge_state(vin)
        prev_raw = (st or {}).get("is_charging")
        prev: bool | None = None if prev_raw is None else bool(prev_raw)

        cur = snap.is_charging  # True / False / None(unknown)
        if cur is None and prev:
            # 海鸥特例（2026-12-26 实测）：拔枪后 smart-charge 端点持续报
            # chargingState=15 → unknown，会话将永远关不掉。物理兜底：
            # connectState==0 = 充电枪已拔出——车不可能在无枪状态下活跃充电，
            # 因此直接关闭会话（仅在已有活跃会话时生效，无误判风险）。
            raw = snap.raw_json if isinstance(snap.raw_json, dict) else {}
            chg = raw.get("charging")
            if isinstance(chg, dict) and chg.get("connectState") == 0:
                _LOGGER.info(
                    "vin=%s active session but connectState=0 (gun removed) — closing",
                    vin[-6:],
                )
                return await self._close_charge(vin, vc.battery_kwh, vc.charge_efficiency, st or {}, snap)
            # 2026-12-26：满电后云端报 unknown(15) 但枪仍插着——会话保持期间
            # last_soc 必须持续跟随最新快照，否则看板徽章会卡在旧值。
            if snap.soc_pct is not None:
                db.set_charge_state(vin, True, last_soc=snap.soc_pct)
            return None  # 连枪状态都没有——继续等待
        if cur is None:
            return None  # asleep/unknown — never guess transitions

        if cur and not prev:
            def _utc(ts: str) -> datetime:
                return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)

            start_time_official = None  # type: ignore[assignment]
            power_kw: float | None = None
            try:
                info = await self._client.fetch_charge_info(vin) or {}
                ct = str(info.get("chargeTime") or "")
                if len(ct) == 5 and ct[2] == ":" and ct[:2].isdigit() and ct[3:].isdigit():
                    det = _utc(snap.timestamp)
                    local = det + timedelta(hours=8)  # BYD CN reports Beijing time (UTC+8)
                    cand = local.replace(hour=int(ct[:2]), minute=int(ct[3:5]),
                                         second=0, microsecond=0) - timedelta(hours=8)
                    if timedelta(0) <= det - cand <= timedelta(minutes=10):
                        start_time_official = cand.strftime("%Y-%m-%dT%H:%M:%SZ")
                p = info.get("chargingPower")
                try:
                    power_kw = float(p) if str(p) not in ("", "-1", "0", "None") else None
                except (TypeError, ValueError):
                    pass
            except Exception as exc:  # noqa: BLE001 - official time is best-effort enrichment
                _LOGGER.debug("charge info fetch failed (vin=%s): %s",
                              vin[-6:], str(exc).splitlines()[0][:80])

            est_soc = snap.soc_pct
            if start_time_official and power_kw and vc.battery_kwh and snap.soc_pct is not None:
                # 官方开始时刻早于检测时刻 → 按充电功率回推起始 SOC。
                # power/battery×100 是每小时充入的百分点，delay 必须换算成小时（/60）。
                # 2026-12-29 踩坑：曾漏除 60，把 3.1 分钟当 3.1 小时，
                # 海鸥 49% 检测 → 回推出 -17.3%（见 charge_logs id=260）。
                delay_min = (_utc(snap.timestamp) - _utc(start_time_official)).total_seconds() / 60.0
                est = snap.soc_pct - power_kw / vc.battery_kwh * 100.0 * (delay_min / 60.0)
                # 物理范围 clamp：起始 SOC 不低于 0，也不应高于检测时刻读数；
                # 取整到 1%——云端 SOC 读数粒度就是 1%，回推值不搞假精确小数
                est_soc = round(max(0.0, min(est, snap.soc_pct)))

            db.set_charge_state(
                vin, True,
                start_soc=est_soc, last_soc=snap.soc_pct,
                start_time=snap.timestamp, start_odometer=snap.odometer_km,
                start_lat=snap.lat, start_lon=snap.lon,
                start_time_official=start_time_official, power_kw=power_kw,
            )
            _LOGGER.info("vin=%s charging STARTED (soc=%.1f%%)", vin[-6:], snap.soc_pct or -1)
        elif cur and prev:
            db.set_charge_state(vin, True, last_soc=snap.soc_pct if snap.soc_pct is not None else _KEEP)
        elif not cur and prev:
            return await self._close_charge(vin, vc.battery_kwh, vc.charge_efficiency, st or {}, snap)
        # False -> False: nothing to do.
        return None

    async def _close_charge(
        self, vin: str, battery_kwh: float | None, efficiency: float,
        st: dict[str, Any], snap: CloudSnapshot,
    ) -> int | None:
        db = self._db
        start_soc = st.get("start_soc")
        end_soc = snap.soc_pct if snap.soc_pct is not None else st.get("last_soc")

        # 拔枪后立刻开走时，检测时刻的 SOC 已被行驶消耗——回退到充电中最后确认值。
        start_odo = st.get("start_odometer")
        if (snap.odometer_km is not None and start_odo is not None
                and snap.odometer_km > start_odo):
            end_soc = st.get("last_soc") or end_soc

        if start_soc is None or end_soc is None or end_soc <= start_soc:
            _LOGGER.warning(
                "vin=%s charging ended but delta invalid (start=%s, end=%s) — no charge log created",
                vin[-6:], start_soc, end_soc,
            )
        else:
            wall = (
                round(((end_soc - start_soc) / 100.0) * battery_kwh / efficiency, 2)
                if battery_kwh is not None
                else None
            )
            # --- 电费估算已停用（2026-12-27 用户决定）---
            # 充电功率非恒定：冬天先电池加热、后期涓流（宋L峰值6.4kW/海鸥6.5kW），
            # 按分钟平均分摊的估算不准。成本以用户实测值为准（measured_cost_yuan）。
            # tariff.py 保留，供以后校准后恢复。
            cost_yuan: float | None = None
            charge_id = str(uuid.uuid4())
            log_id = db.create_charge_log(
                charge_id=charge_id,
                vin=vin,
                start_time=st.get("start_time_official") or st.get("start_time"),
                end_time=snap.timestamp,
                odometer_km=st.get("start_odometer") or snap.odometer_km,
                start_lat=st.get("start_lat"), start_lon=st.get("start_lon"),
                end_lat=snap.lat, end_lon=snap.lon,
                start_soc=start_soc,
                end_soc=end_soc,
                bms_charged_kwh=None,  # unknown until car-side calibration arrives
                wall_charged_kwh=wall,
                source_type="CLOUD_ONLY",
                cost_yuan=cost_yuan,
            )
            _LOGGER.info(
                "vin=%s charging CLOSED: soc %.0f%% -> %.0f%%, est wall=%.2f kWh (id=%d)",
                vin[-6:], start_soc, end_soc, wall if wall is not None else -1, log_id,
            )

            # --- 邮件报告（尽力而为，失败不影响账本）---
            es = self._config.email
            if es.enabled:
                row = db.get_charge(log_id) or {}
                snaps = db.snapshots_between(
                    vin, st.get("start_time_official") or st.get("start_time"), snap.timestamp,
                )
                name = self._config.vehicles[vin].name if vin in self._config.vehicles else vin
                subject, body = build_charge_report_email(
                    name, row, snaps,
                    fuel_pct=snap.fuel_pct, fuel_range_km=snap.fuel_range_km,
                )
                await send_charge_email(es, subject, body)
        db.set_charge_state(vin, False, last_soc=snap.soc_pct)
        return log_id

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # 行程状态机（纯云端：里程变化 = 行驶；停车 20 分钟收尾入库）
    # ------------------------------------------------------------------
    async def _track_trip(self, vin: str, snap: CloudSnapshot) -> None:
        """云端行程检测：odometer 变化即行驶，停驶 TRIP_IDLE_CLOSE_MIN 后收尾入库。

        与充电状态机正交，但有三重防护（2026-12-31 审计后加）：
        ① 充电中不开行程（里程跳变视为毛刺静默吸收）；
        ② 行驶中一旦开始充电立即收尾（否则收尾落在充电中，end SOC 被充高
        的电污染，能耗永远算 0——每个“开车到家就充电”的日子都会中招）；
        ③ 收尾时只在"零能耗且 GPS 前后对比证明车没动"时丢弃（里程表
          停驶毛刺）；真实位移保留，哪怕能耗量不出、挪车全程在 GPS 盲区。
        GPS 点跟随快照携带的坐标（行驶中每轮都取，停车后 15 分钟一次）；
        收尾时写入 car_trips，source_type=CLOUD_ONLY。trip_id=uuid 幂等，
        跨重启由 trip_state 恢复。
        """
        db = self._db
        odo = snap.odometer_km
        if odo is None:
            return  # 云端偶尔不回里程，跳过（状态保持不变）
        st = db.get_trip_state(vin)
        driving = bool((st or {}).get("is_driving"))
        now = datetime.now(timezone.utc)

        if driving:
            # 防护②：充电开始 = 行驶结束，立即收尾，end SOC 取充电前读数
            charging_now = snap.is_charging == 1
            # 停车收尾判定：距上次里程变化超过 20 分钟
            idle = None
            upd = (st or {}).get("updated_at")
            if upd:
                try:
                    idle = now - datetime.strptime(upd, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                except ValueError:
                    pass
            if (idle is not None and idle < timedelta(minutes=TRIP_IDLE_CLOSE_MIN)
                    and not charging_now):
                # 仍在行驶窗口内：更新状态（里程/SOC/GPS 追加）。
                # 坑：updated_at 只能在里程真正变化时刷新——之前每轮轮询都刷，
                # 车停着 updated_at 也被推新，idle 永远到不了 20 分钟，行程
                # 永远收不了尾（2026-12-31 发现两车行程积压 100+ km 未关闭）。
                prev_odo = (st or {}).get("last_odo")
                odo_changed = prev_odo is None or abs(odo - prev_odo) >= 0.5
                gps_pts = self._append_gps_point(st, snap, now)
                db.set_trip_state(
                    vin, True,
                    start_soc=(st or {}).get("start_soc"),
                    last_odo=odo, last_soc=snap.soc_pct,
                    gps_points=gps_pts,
                    updated_at=now.strftime("%Y-%m-%dT%H:%M:%SZ") if odo_changed else None,
                )
                return
            # 收尾：距离/SOC 差/能耗/轨迹
            start_odo = st.get("start_odo")
            start_soc = st.get("start_soc")
            dist = (odo - start_odo) if start_odo is not None else None
            bms_kwh = None
            if start_soc is not None and snap.soc_pct is not None and dist and dist > 0:
                battery_kwh = self._config.vehicles[vin].battery_kwh
                if battery_kwh is not None:
                    d_soc = max(0.0, start_soc - snap.soc_pct)  # 行驶只会降（充电车不触发）
                    bms_kwh = round(d_soc / 100.0 * battery_kwh, 2)
            start_time = st.get("start_time")
            end_time = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            trip_id = st.get("trip_id") or str(uuid.uuid4())
            # 轨迹补全：合并行程时段内所有快照的 GPS 点（云端只在车机活跃时上报，
            # 收尾时一次性收齐，比只带最后几个点完整）
            gps_pts = self._merge_trip_gps(vin, start_time, end_time, st, snap, now)
            _LOGGER.debug("trip %s merged gps points", trip_id)
            # 防护③：只丢"零能耗且 GPS 证明车根本没动"（里程表停驶毛刺）。
            # 位移=起点前最后定位 vs 起点后轨迹任一点（前后对比，不是只看
            # 窗口内）：真实挪车可能整个落在 GPS 盲区，起点后轨迹只有新位置，
            # 但起点前定位（旧位置/充电位）与新位置不同，前后对比仍判真。
            # 任一侧无 GPS → 无反证，保留（宁可多记不可误删）。
            disp = self._pre_post_disp(vin, start_time, gps_pts)
            if bms_kwh == 0 and disp is not None and disp < TRIP_GPS_DISP_MIN_KM:
                _LOGGER.warning(
                    "trip discarded vin=%s: %s km, bms=%s, pre/post disp=%s km",
                    vin[-6:], f"{dist:.0f}" if dist is not None else "?",
                    bms_kwh, f"{disp:.2f}" if disp is not None else "?")
                db.set_trip_state(vin, False, trip_id=trip_id,
                                  start_odo=odo, last_odo=odo, last_soc=snap.soc_pct,
                                  gps_points=None,
                                  updated_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"))
                return
            db.upsert_trip(
                trip_id=trip_id, vin=vin,
                start_time=start_time, end_time=end_time,
                start_odo=start_odo, end_odo=odo, distance_km=dist,
                bms_energy_kwh=bms_kwh, fuel_used_l=None, avg_speed=None,
                gps_track_json=gps_pts, source_type="CLOUD_ONLY",
            )
            _LOGGER.info(
                "trip closed vin=%s: %s km, soc %.0f%%->%.0f%%, bms %s kWh (%s)",
                vin[-6:], f"{dist:.0f}" if dist is not None else "?",
                start_soc or -1, snap.soc_pct if snap.soc_pct is not None else -1,
                f"{bms_kwh:.1f}" if bms_kwh is not None else "?",
                "charging-start" if charging_now else "idle",
            )
            db.set_trip_state(vin, False, trip_id=trip_id,
                              start_odo=odo, last_odo=odo, last_soc=snap.soc_pct,
                              gps_points=gps_pts,
                              updated_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"))
            return

        # 非行驶中：里程变化 → 开新行程（忽略 0.5km 内的里程表抖动）
        base_odo = (st or {}).get("last_odo")
        # 防护①：充电车不开行程——里程跳变视为云端毛刺，静默吸收进基线
        if snap.is_charging == 1:
            if base_odo is None or abs(odo - base_odo) >= 0.5:
                db.set_trip_state(vin, False, last_odo=odo, last_soc=snap.soc_pct,
                                  updated_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"))
            return
        if base_odo is None:
            db.set_trip_state(vin, False, last_odo=odo, last_soc=snap.soc_pct,
                              updated_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"))
            return
        if abs(odo - base_odo) >= 1.0:
            trip_id = str(uuid.uuid4())
            now_s = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            db.set_trip_state(
                vin, True, trip_id=trip_id,
                start_time=now_s,
                start_odo=base_odo, start_soc=snap.soc_pct,
                last_odo=odo, last_soc=snap.soc_pct,
                gps_points=self._append_gps_point(None, snap, now),
                updated_at=now_s,
            )
            _LOGGER.info("trip started vin=%s at odo=%s", vin[-6:], odo)

    def _pre_post_disp(self, vin: str, start_time: str | None,
                       gps_pts_json: str | None) -> float | None:
        """起点前最后一次 GPS 定位 vs 起点后轨迹任一点的最大位移（km）。

        任一侧无 GPS 返回 None（无法判定）。防护③：位移 < 阈值且零能耗 →
        车停着没动、里程表毛刺，丢弃；前后位移 ≥ 阈值 → 真实挪车（哪怕
        整个在 GPS 盲区，前置定位=旧位置与新位置不同）；任一侧无 GPS → 保留。
        """
        if not gps_pts_json or not start_time:
            return None
        try:
            post = json.loads(gps_pts_json)
        except (ValueError, TypeError):
            return None
        coords = [tuple(p[1:3]) for p in post
                  if isinstance(p, (list, tuple)) and len(p) >= 3]
        if not coords:
            return None
        pre = None
        for row in self._db.snapshots_between(vin, None, start_time):
            # 升序；取最后一个有坐标的 = 起点前位置（如充电位）
            if row.get("lat") is not None and row.get("lon") is not None:
                pre = (row["lat"], row["lon"])
        if pre is None:
            return None
        return max(_haversine_km(pre, c) for c in coords)

    def _merge_trip_gps(
        self, vin: str, start_time: str | None, end_time: str,
        st: dict | None, snap: CloudSnapshot, now: datetime,
    ) -> str | None:
        """行程收尾：合并 trip_state 累积点 + 时段内全部快照 GPS 点（去重按时间）。

        快照时间戳以**快照自身 timestamp**为准（测试脚本可传任意时间，
        真实车为云端 UTC）——用快照自身时间做范围过滤，而非轮询时刻。
        """
        pts: list = []
        # 1) trip_state 里累积的点
        if st:
            raw = st.get("gps_points")
            if raw:
                try:
                    cached = json.loads(raw)
                    if isinstance(cached, list):
                        pts.extend(cached)
                except (ValueError, TypeError):
                    pass
        # 2) 时段内快照（以快照 timestamp 为范围，含最后一轮）
        if start_time:
            for row in self._db.snapshots_between(vin, None, None):
                if row["timestamp"] < start_time:
                    continue
                if row["timestamp"] > end_time:
                    break
                if row.get("lat") is not None and row.get("lon") is not None:
                    pts.append([row["timestamp"], round(row["lat"], 5), round(row["lon"], 5)])
        # 去重（同时间戳只留一个）并按时间排序
        seen: set = set()
        uniq = []
        for p in sorted(pts, key=lambda x: x[0]):
            if p[0] not in seen:
                seen.add(p[0])
                uniq.append(p)
        return json.dumps(uniq, ensure_ascii=False) if uniq else None

    @staticmethod
    def _append_gps_point(st: dict | None, snap: CloudSnapshot, now: datetime) -> str | None:
        """把本轮 GPS 点（如有）追加进 gps_points JSON；无点时保留原值。"""
        pts: list = []
        if st:
            raw = st.get("gps_points")
            if raw:
                try:
                    pts = json.loads(raw)
                    if not isinstance(pts, list):
                        pts = []
                except (ValueError, TypeError):
                    pts = []
        if snap.lat is not None and snap.lon is not None:
            # 时间戳以快照自身 timestamp 为准（非轮询时刻，与 snapshots_between 一致）
            pts.append([snap.timestamp, round(snap.lat, 5), round(snap.lon, 5)])
            # 轨迹只保留最近 500 点（2 分钟一轮 ≈ 16 小时）
            if len(pts) > 500:
                pts = pts[-500:]
        return json.dumps(pts, ensure_ascii=False) if pts else None

    async def _track_fuel(self, vin: str, snap: CloudSnapshot) -> None:
        """Persist the latest fuel level; on a large upward jump send a refuel email.

        BEVs report no tank level (fuel_pct is None) and are skipped. The baseline
        survives restarts via charge_state.last_fuel_pct.
        """
        if snap.fuel_pct is None:
            return
        prev = self._db.update_fuel_tracking(vin, snap.fuel_pct, snap.odometer_km)
        if prev is None or (snap.fuel_pct - prev) < REFUEL_JUMP_PCT:
            return
        vc = self._config.vehicles.get(vin)
        name = vc.name if vc else vin
        _LOGGER.info(
            "vin=%s refuel detected: fuel %.0f%% -> %.0f%% (odo=%s km, soc=%s)",
            vin[-6:], prev, snap.fuel_pct,
            f"{snap.odometer_km:.0f}" if snap.odometer_km is not None else "?",
            f"{snap.soc_pct:.0f}%" if snap.soc_pct is not None else "?",
        )
        es = self._config.email
        if not es.enabled:
            return
        subject, body = build_refuel_email(
            vehicle_name=name,
            prev_pct=prev,
            new_pct=snap.fuel_pct,
            odo_km=snap.odometer_km,
            soc_pct=snap.soc_pct,
            ev_range_km=snap.ev_range_km,
            lat=snap.lat,
            lon=snap.lon,
            iso_ts=snap.timestamp,
            tank_l=getattr(vc, "fuel_tank_l", None) if vc else None,
        )
        await send_charge_email(es, subject, body)

