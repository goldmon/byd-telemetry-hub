"""WeChat push notifications (PushPlus / 企业微信机器人) + card formatting."""

from __future__ import annotations

import abc
import asyncio
import logging
from datetime import datetime, timedelta, timezone

import httpx

from .config import WechatSettings

_LOGGER = logging.getLogger(__name__)

# Fixed UTC+8 display (BYD owners in China); avoids tzdata dependency issues.
_CN_TZ = timezone(timedelta(hours=8))


def format_ts(iso_utc: str | None) -> str:
    """UTC ISO string -> 'YYYY-MM-DD HH:MM' in Asia/Shanghai."""
    if not iso_utc:
        return "未知"
    try:
        dt = datetime.strptime(iso_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return iso_utc
    return (dt.astimezone(_CN_TZ)).strftime("%Y-%m-%d %H:%M")


def build_charge_message(vehicle_name: str, rec: dict, mode: str) -> tuple[str, str]:
    """Build the 《小熊油耗》 card. *mode*: '云端估算版' | '车机精准版'.

    ``rec`` is a charge_logs row (dict). Returns (title, content).
    """
    title = f"⚡ 【{vehicle_name}】充电完成（小熊油耗填报）"

    odo = rec.get("odometer_km")
    wall = rec.get("wall_charged_kwh")
    bms = rec.get("bms_charged_kwh")
    start_soc, end_soc = rec.get("start_soc"), rec.get("end_soc")

    energy_parts: list[str] = []
    if wall is not None:
        energy_parts.append(f"{wall:.2f} 度（电表折算）")
    if bms is not None:
        energy_parts.append(f"{bms:.2f} 度（BMS净充）")
    energy_line = "、".join(energy_parts) if energy_parts else "待车机校准"

    soc_line = (
        f"{start_soc:.0f}% → {end_soc:.0f}%"
        if start_soc is not None and end_soc is not None
        else "未知"
    )

    status_note = {
        "云端估算版": "云端估算版（20 分钟未收到车机数据，仅供预估）",
        "车机精准版": "车机精准版（BMS 实测校准）",
    }.get(mode, mode)

    content = "\n".join(
        [
            f"当前总里程：{f'{odo:.1f} km' if odo is not None else '未知'}",
            f"本次充电量：{energy_line}",
            f"起止电量：{soc_line}",
            f"时间：{format_ts(rec.get('start_time'))} → {format_ts(rec.get('end_time'))}",
            f"校准状态：{status_note}",
        ]
    )
    return title, content


class Notifier(abc.ABC):
    """Async push interface. ``send`` returns True on success."""

    @abc.abstractmethod
    async def send(self, title: str, content: str) -> bool: ...


class NullNotifier(Notifier):
    """Logs only (provider=none). Records sent messages for inspection/tests."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def send(self, title: str, content: str) -> bool:
        self.sent.append((title, content))
        _LOGGER.info("[wechat/none] %s\n%s", title, content)
        return True


class PushPlusNotifier(Notifier):
    """PushPlus (https://www.pushplus.plus)."""

    URL = "https://www.pushplus.plus/send"

    def __init__(self, token: str):
        self._token = token

    async def send(self, title: str, content: str) -> bool:
        payload = {
            "token": self._token,
            "title": title[:100],
            "content": content,
            "template": "txt",
        }
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(self.URL, json=payload)
                data = resp.json() if resp.status_code == 200 else {}
            ok = data.get("code") == 200
            if not ok:
                _LOGGER.warning("PushPlus send failed: %s", data)
            return ok
        except Exception as exc:  # noqa: BLE001 - network errors are retryable
            _LOGGER.warning("PushPlus error: %s", exc)
            return False


class WecomNotifier(Notifier):
    """企业微信群机器人 webhook."""

    def __init__(self, webhook_url: str):
        self._url = webhook_url

    async def send(self, title: str, content: str) -> bool:
        payload = {"msgtype": "text", "text": {"content": f"{title}\n{content}"}}
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(self._url, json=payload)
                data = resp.json() if resp.status_code == 200 else {}
            ok = data.get("errcode", data.get("code")) in (0, None) and resp.status_code == 200
            if not ok:
                _LOGGER.warning("WeCom send failed: %s", data)
            return ok
        except Exception as exc:  # noqa: BLE001 - network errors are retryable
            _LOGGER.warning("WeCom error: %s", exc)
            return False


def build_notifier(settings: WechatSettings) -> Notifier:
    if settings.provider == "pushplus":
        return PushPlusNotifier(settings.pushplus_token)
    if settings.provider == "wecom":
        return WecomNotifier(settings.wecom_webhook_url)
    return NullNotifier()


async def send_with_retry(
    notifier: Notifier, title: str, content: str, retries: int = 3
) -> bool:
    """Send with exponential backoff (1s/2s/4s). Returns final success flag."""
    for attempt in range(retries):
        if await notifier.send(title, content):
            return True
        if attempt < retries - 1:
            await asyncio.sleep(2**attempt)
    _LOGGER.error("Giving up on push after %d attempts: %s", retries, title)
    return False
