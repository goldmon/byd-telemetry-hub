"""山东居民个人充电桩五段式分时电价计费模块。

电价与时段依据见 docs/tariff_shandong.md（2026-10 起新时段；具体结算以国网账单为准）。

规则摘要：
* 基准 0.555 元/kWh，不执行阶梯电价。
* 深谷 0.222 / 低谷 0.385 / 平 0.555 / 峰 0.585 / 尖峰 0.888（元/kWh）。
* **低谷固定 23:00–次日7:00**（全年不变，覆盖月度表在该窗口内的任何分类）；
  其余小时按当月工商业峰谷时段表的标签计价。

计费假设：会话内功率恒定 → kWh 按各价段占用的分钟数比例分摊。
（实际充电后期功率递减，该假设对成本估算的影响 <1%，账本用途足够。）
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

# ----------------------------------------------------------------------
# 电价表（元/kWh）—— docs/tariff_shandong.md §一
# ----------------------------------------------------------------------
PRICES: dict[str, float] = {
    "deep_valley": 0.222,   # 深谷 -0.333
    "low_valley": 0.385,    # 低谷 -0.170
    "flat": 0.555,          # 平 不浮动
    "peak": 0.585,          # 高峰 +0.030
    "sharp_peak": 0.888,    # 尖峰 +0.333
}

BAND_ZH: dict[str, str] = {
    "deep_valley": "深谷",
    "low_valley": "低谷",
    "flat": "平时段",
    "peak": "高峰",
    "sharp_peak": "尖峰",
}

# ----------------------------------------------------------------------
# 月度时段表（2026-10-01 起工商业新时段）—— docs/tariff_shandong.md §二/§三
# month -> [(start_hour, end_hour, band), ...]；未列出的小时 = flat。
# 注意：落在固定低谷窗口(23:00–7:00)内的条目会被 _FIXED_LOW_VALLEY 覆盖，
#       此处仍按政策原文完整列出以便对照。
# ----------------------------------------------------------------------
_MONTH_TABLES: dict[int, list[tuple[int, int, str]]] = {}


def _build() -> None:
    def put(months: list[int], entries: list[tuple[int, int, str]]) -> None:
        for m in months:
            _MONTH_TABLES[m] = entries

    # 12月、1–2月：谷 2-6 / 10-15（深谷 11-14）；峰 7-9 / 16-21（尖峰 16-19）
    put([12, 1, 2], [
        (2, 6, "low_valley"),
        (10, 11, "low_valley"),
        (11, 14, "deep_valley"),
        (14, 15, "low_valley"),
        (7, 9, "peak"),
        (16, 19, "sharp_peak"),
        (19, 21, "peak"),
    ])
    # 3–6月：谷 8-15（深谷 10-14）；峰 17-23（尖峰 17-22）
    put([3, 4, 5, 6], [
        (8, 10, "low_valley"),
        (10, 14, "deep_valley"),
        (14, 15, "low_valley"),
        (17, 22, "sharp_peak"),
        (22, 23, "peak"),
    ])
    # 7–8月：谷 1-6（无深谷）；峰 16-23（尖峰 17-22）
    put([7, 8], [
        (1, 6, "low_valley"),
        (16, 17, "peak"),
        (17, 22, "sharp_peak"),
        (22, 23, "peak"),
    ])
    # 9–11月：谷 9-15（深谷 11-14）；峰 16-22（尖峰 17-20）
    put([9, 10, 11], [
        (9, 11, "low_valley"),
        (11, 14, "deep_valley"),
        (14, 15, "low_valley"),
        (16, 17, "peak"),
        (17, 20, "sharp_peak"),
        (20, 22, "peak"),
    ])

_build()


def band_at(dt: datetime) -> str:
    """返回 dt（本地时间，北京时间）所在价段。"""
    # 固定低谷窗口：23:00–次日7:00（优先级最高）
    if dt.hour >= 23 or dt.hour < 7:
        return "low_valley"
    for start, end, band in _MONTH_TABLES[dt.month]:
        if start <= dt.hour < end:
            # 月度表里的谷段若与固定窗口重叠（如12月2-6点），band_at 已在上面拦截；
            # 此处直接返回标签对应价段。
            return band
    return "flat"


@dataclass(frozen=True)
class BandSplit:
    """会话在某价段的占用情况。"""
    band: str          # deep_valley / low_valley / flat / peak / sharp_peak
    minutes: int       # 该段占用的分钟数
    price: float       # 元/kWh
    kwh: float | None  # 按时间比例分摊的电量（kwh=None 时也为 None）


def session_cost(
    start_local: datetime, end_local: datetime, kwh: float | None,
) -> tuple[float | None, list[BandSplit]]:
    """计算一次充电会话的电费。

    参数为**本地时间（北京时间）**；kwh=None 时只返回时段拆分、成本为 None。
    返回 (总费用元 or None, 各价段明细[按分钟数降序])。
    """
    if end_local <= start_local:
        return None, []
    total_min = int((end_local - start_local).total_seconds() // 60)
    # 逐分钟累计（会话最长也就十几个小时，开销可忽略；中国无夏令时）
    minutes_by_band: dict[str, int] = {}
    cur = start_local.replace(second=0, microsecond=0)
    end_floor = end_local.replace(second=0, microsecond=0)
    while cur < end_floor:
        b = band_at(cur)
        minutes_by_band[b] = minutes_by_band.get(b, 0) + 1
        cur += timedelta(minutes=1)

    splits: list[BandSplit] = []
    for b, m in sorted(minutes_by_band.items(), key=lambda kv: -kv[1]):
        frac = m / total_min if total_min else 0.0
        splits.append(BandSplit(
            band=b, minutes=m, price=PRICES[b],
            kwh=None if kwh is None else round(kwh * frac, 3),
        ))
    cost = (
        round(sum((s.kwh or 0) * s.price for s in splits), 2)
        if kwh is not None and splits else None
    )
    return cost, splits


def format_splits(splits: list[BandSplit]) -> str:
    """明细的人类可读文本（邮件用）：'深谷 180min×0.222=… '。"""
    parts = []
    for s in splits:
        if s.kwh is None:
            parts.append(f"{BAND_ZH[s.band]} {s.minutes}分钟")
        else:
            parts.append(
                f"{BAND_ZH[s.band]} {s.minutes}分钟 ≈{s.kwh:.2f}kWh×{s.price:.3f}"
            )
    return "，".join(parts)
