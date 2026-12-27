"""Configuration loading and validation (config.yaml)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

VIN_RE = re.compile(r"^[A-Za-z0-9]{17}$")
_PLACEHOLDER_RE = re.compile(r"^REPLACE_", re.IGNORECASE)


class ConfigError(Exception):
    """Raised when config.yaml is missing, malformed or contains placeholders."""


@dataclass(frozen=True)
class VehicleConfig:
    name: str
    battery_kwh: float | None  # None => cloud-only estimation disabled
    charge_efficiency: float = 0.90
    fuel_tank_l: float | None = None  # PHEV tank capacity in liters (refuel email estimate)


@dataclass(frozen=True)
class BydCloudConfig:
    """BYD cloud account + gateway settings (config.yaml `byd_cloud` section).

    Defaults target the China mainland gateway. Overseas accounts can switch
    back to e.g. base_url=https://dilinkappoversea-eu.byd.auto with a matching
    country_code/language.

    Note: pybyd only consumes ``base_url`` / ``country_code`` / ``language``
    (verified in pybyd 0.0.98 source — no hardcoded overseas endpoints on the
    request path); ``region`` is metadata for logging and future endpoint
    selection.
    """

    username: str
    password: str
    control_pin: str = ""  # optional 6-digit remote-control PIN (not needed for telemetry)
    base_url: str = "https://byd.auto"  # China mainland gateway (default)
    country_code: str = "CN"
    region: str = "CN"
    language: str = "zh_CN"
    time_zone: str = "Asia/Shanghai"
    mqtt_enabled: bool = False


# Backward-compatible alias for older imports.
BydAccount = BydCloudConfig


@dataclass(frozen=True)
class PollSettings:
    interval_minutes: int = 10
    # 车辆列表（账号级、内容静态）刷新周期——失败不阻塞数据轮询，仅跳过 VIN 校验
    vehicle_list_refresh_hours: int = 24
    # GPS 事件驱动：车停着时最多每 N 分钟取一次；上一轮 speed>0 则每轮都取
    gps_idle_minutes: int = 15


@dataclass(frozen=True)
class ApiSettings:
    token: str = ""


@dataclass(frozen=True)
class ServerSettings:
    host: str = "0.0.0.0"
    port: int = 8088


@dataclass(frozen=True)
class EmailSettings:
    """Charging-session email report (config.yaml `email` section)."""

    enabled: bool = False
    smtp_server: str = ""
    smtp_port: int = 465  # SSL port; QQ/163 both use 465
    sender_email: str = ""
    sender_password: str = ""  # SMTP auth code (授权码), not the login password
    receiver_emails: tuple[str, ...] = ()


@dataclass(frozen=True)
class StorageSettings:
    db_path: str = "./byd_telemetry.db"
    gpx_dir: str = "./gpx_exports"


@dataclass(frozen=True)
class DianfeiSettings:
    """家充电费监控（dianfei 项目）实测值同步源。"""
    db_path: str = ""            # dianfei.db 路径；空=禁用同步
    charger_cons_no: str = ""    # 充电桩户号（3750035965535）；空=自动按 label=充电桩 匹配
    sync_time: str = "21:30"     # 每日同步时刻（北京时间，dianfei 20:45 抓取后）


@dataclass(frozen=True)
class AppConfig:
    api: ApiSettings
    server: ServerSettings
    byd_cloud: BydCloudConfig
    poll: PollSettings
    vehicles: dict[str, VehicleConfig] = field(default_factory=dict)  # key = vin (upper)
    email: EmailSettings = EmailSettings()
    storage: StorageSettings = StorageSettings()
    dianfei: DianfeiSettings = DianfeiSettings()


def _require_str(data: dict[str, Any], section: str, key: str, default: str | None = None) -> str:
    value = data.get(section, {}).get(key, default) if isinstance(data.get(section), dict) else default
    if value is None:
        raise ConfigError(f"missing required config: {section}.{key}")
    return str(value)


def _check_placeholder(value: str, where: str) -> str:
    v = (value or "").strip()
    if not v or _PLACEHOLDER_RE.match(v):
        raise ConfigError(
            f"{where} 仍是占位符（{v!r}），请先在 config.yaml 中填入真实值后再启动"
        )
    return v


def load_config(path: str | Path) -> AppConfig:
    """Load and validate config.yaml. Raises ConfigError on any problem."""
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"config file not found: {path}")

    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ConfigError("config.yaml root must be a mapping")

    # --- byd cloud account + gateway (section `byd_cloud`, legacy key `byd` accepted) ---
    byd_raw = raw.get("byd_cloud")
    if not isinstance(byd_raw, dict):
        byd_raw = raw.get("byd", {})
        if not isinstance(byd_raw, dict):
            raise ConfigError("'byd_cloud' section must be a mapping (legacy 'byd' also accepted)")
    base_url = str(byd_raw.get("base_url") or "https://byd.auto").rstrip("/")
    if not base_url.startswith(("http://", "https://")):
        raise ConfigError(f"byd_cloud.base_url must be a full URL, got {base_url!r}")

    def _byd_str(key: str) -> str:
        value = byd_raw.get(key)
        if value is None or not str(value).strip():
            raise ConfigError(f"missing required config: byd_cloud.{key}")
        return str(value)

    byd = BydCloudConfig(
        username=_check_placeholder(_byd_str("username"), "byd_cloud.username"),
        password=_check_placeholder(_byd_str("password"), "byd_cloud.password"),
        control_pin=str(byd_raw.get("control_pin") or "").strip(),
        base_url=base_url,
        country_code=str(byd_raw.get("country_code") or "CN"),
        region=str(byd_raw.get("region") or "CN"),
        language=str(byd_raw.get("language") or "zh_CN"),
        time_zone=str(byd_raw.get("time_zone") or "Asia/Shanghai"),
        mqtt_enabled=bool(byd_raw.get("mqtt_enabled", False)),
    )

    # --- vehicles (keyed by vin) ---
    veh_raw = raw.get("vehicles", {})
    if not isinstance(veh_raw, dict) or not veh_raw:
        raise ConfigError("'vehicles' must be a non-empty mapping keyed by 17-char VIN")
    vehicles: dict[str, VehicleConfig] = {}
    for vin_key, v in veh_raw.items():
        vin = str(vin_key).strip().upper()
        if not VIN_RE.match(vin):
            raise ConfigError(f"vehicles key {vin_key!r} is not a 17-char alphanumeric VIN")
        if not isinstance(v, dict):
            raise ConfigError(f"vehicle config for {vin} must be a mapping")
        name = str(v.get("name") or vin)
        battery_raw = v.get("battery_kwh")
        battery: float | None = None
        if battery_raw is not None and battery_raw != "":
            try:
                battery = float(battery_raw)
            except (TypeError, ValueError):
                raise ConfigError(f"vehicles.{vin}.battery_kwh must be a number") from None
            if battery <= 0:
                raise ConfigError(f"vehicles.{vin}.battery_kwh must be > 0")
        eff_raw = v.get("charge_efficiency", 0.90)
        try:
            efficiency = float(eff_raw)
        except (TypeError, ValueError):
            raise ConfigError(f"vehicles.{vin}.charge_efficiency must be a number") from None
        if not (0 < efficiency <= 1):
            raise ConfigError(
                f"vehicles.{vin}.charge_efficiency must be in (0, 1], got {eff_raw!r}"
            )
        tank_raw = v.get("fuel_tank_l")
        tank: float | None = None
        if tank_raw is not None and tank_raw != "":
            try:
                tank = float(tank_raw)
            except (TypeError, ValueError):
                raise ConfigError(f"vehicles.{vin}.fuel_tank_l must be a number") from None
            if tank <= 0:
                raise ConfigError(f"vehicles.{vin}.fuel_tank_l must be > 0")
        vehicles[vin] = VehicleConfig(
            name=name, battery_kwh=battery, charge_efficiency=efficiency, fuel_tank_l=tank,
        )

    # --- poll / api / server / email / storage ---
    poll_raw = raw.get("poll", {}) or {}
    try:
        interval = int(poll_raw.get("interval_minutes", 10))
    except (TypeError, ValueError):
        raise ConfigError("poll.interval_minutes must be an integer") from None
    if not (1 <= interval <= 1440):
        raise ConfigError("poll.interval_minutes out of range (minutes)")
    try:
        list_hours = int(poll_raw.get("vehicle_list_refresh_hours", 24))
        gps_idle_min = int(poll_raw.get("gps_idle_minutes", 15))
    except (TypeError, ValueError):
        raise ConfigError("poll.vehicle_list_refresh_hours / gps_idle_minutes must be integers") from None
    if not (1 <= list_hours <= 720) or not (1 <= gps_idle_min <= 1440):
        raise ConfigError("poll refresh settings out of range")

    api_raw = raw.get("api", {}) or {}
    token = str(api_raw.get("token") or "").strip()
    if _PLACEHOLDER_RE.match(token) or not token:
        raise ConfigError(
            "api.token 未配置（车机上报接口 X-API-Token），请在 config.yaml 中设置一个随机长字符串"
        )

    srv = raw.get("server", {}) or {}
    try:
        port = int(srv.get("port", 8088))
    except (TypeError, ValueError):
        raise ConfigError("server.port must be an integer") from None

    em_raw = raw.get("email", {}) or {}
    em_enabled = bool(em_raw.get("enabled", False))
    receivers = tuple(
        str(r).strip() for r in (em_raw.get("receiver_emails") or []) if str(r).strip()
    )
    email = EmailSettings(
        enabled=em_enabled,
        smtp_server=str(em_raw.get("smtp_server") or "").strip(),
        smtp_port=int(em_raw.get("smtp_port", 465)),
        sender_email=str(em_raw.get("sender_email") or "").strip(),
        sender_password=str(em_raw.get("sender_password") or ""),
        receiver_emails=receivers,
    )
    if em_enabled:
        missing = [
            k for k, v in (
                ("smtp_server", email.smtp_server),
                ("sender_email", email.sender_email),
                ("sender_password", email.sender_password),
            ) if not v
        ] or (["receiver_emails"] if not receivers else [])
        if missing:
            raise ConfigError(f"email.enabled=true 但缺少配置: {', '.join(missing)}")

    sto = raw.get("storage", {}) or {}
    storage = StorageSettings(
        db_path=str(sto.get("db_path") or "./byd_telemetry.db"),
        gpx_dir=str(sto.get("gpx_dir") or "./gpx_exports"),
    )

    df = raw.get("dianfei", {}) or {}
    dianfei = DianfeiSettings(
        db_path=str(df.get("db_path") or ""),
        charger_cons_no=str(df.get("charger_cons_no") or ""),
        sync_time=str(df.get("sync_time") or "21:30"),
    )

    return AppConfig(
        api=ApiSettings(token=token),
        server=ServerSettings(host=str(srv.get("host") or "0.0.0.0"), port=port),
        byd_cloud=byd,
        poll=PollSettings(
            interval_minutes=interval,
            vehicle_list_refresh_hours=list_hours,
            gps_idle_minutes=gps_idle_min,
        ),
        vehicles=vehicles,
        email=email,
        storage=storage,
        dianfei=dianfei,
    )
