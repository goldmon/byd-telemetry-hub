"""Standalone async BYD cloud client — no Home Assistant dependency.

Stripped down from ``hass-byd-vehicle`` (jkaberg): the integration's real
transport / crypto / token-refresh logic all lives in the pure-Python
``pybyd`` package, so this module is a thin lifecycle wrapper around it:

* one shared account session (a "车辆授权副账号" can see every car),
* lazy start + automatic re-login on auth errors (mirrors
  ``BydApi._ensure_client`` / ``_invalidate_client`` in the integration),
* per-vehicle snapshot normalization into flat fields, with graceful
  degradation for asleep cars (``BydDataUnavailableError`` -> unknown).

The module imports cleanly even when pybyd is not installed; only client
startup requires it. Tests inject a fake client via the
:class:`AbstractCloudClient` interface, so the pipeline never touches the
network.
"""

from __future__ import annotations

import abc
import asyncio
import hashlib
import logging
import random
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .config import BydCloudConfig

_LOGGER = logging.getLogger(__name__)

# Realistic device fingerprints for the CN gateway. The pybyd defaults
# (imei="BANGCLE01234", imei_md5 all zeros) get rejected by BYD risk control
# with a generic code=2 "网络繁忙"; a plausible, STABLE per-account profile
# logs in fine (verified 2026-07 against dilinksuperappserver-cn).
_DEVICE_POOL = [
    ("HUAWEI", "NOH-AN01"),
    ("XIAOMI", "2409BRN2CC"),
    ("OPPO", "PEGM10"),
    ("VIVO", "V2357A"),
]


def _stable_device_profile(username: str):
    """Deterministic, realistic device profile derived from the account name.

    Same username -> same IMEI/MAC/model forever (no file I/O); different
    accounts get distinct devices. Returns a pybyd DeviceProfile when pybyd is
    importable, else None (overseas 0.0.98 path keeps its own defaults).
    """
    try:
        from pybyd.config import DeviceProfile
    except Exception:  # noqa: BLE001 - pybyd not installed / no CN branch
        return None
    rng = random.Random(hashlib.md5(f"byd-device:{username}".encode()).digest())
    brand, model = _DEVICE_POOL[rng.randrange(len(_DEVICE_POOL))]
    imei = "86" + "".join(rng.choice("0123456789") for _ in range(13))
    mac = ":".join(f"{rng.getrandbits(8):02X}" for _ in range(6)).lower()
    return DeviceProfile(
        ostype="and", imei=imei, mac=mac, model=model, sdk="35", mod=model,
        imei_md5=hashlib.md5(imei.encode()).hexdigest().upper(),
        mobile_brand=brand.upper(), mobile_model=model,
        device_type="0", network_type="WiFi", os_type="Android", os_version="15",
    )


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class VehicleInfo:
    vin: str
    name: str = ""  # cloud alias / model name (informational only)


@dataclass
class CloudSnapshot:
    """One normalized telemetry reading for a single VIN."""

    vin: str
    timestamp: str  # UTC ISO-8601
    odometer_km: float | None = None
    soc_pct: float | None = None
    ev_range_km: float | None = None
    fuel_range_km: float | None = None
    fuel_pct: float | None = None  # PHEV tank level % (BEV reports -1 -> None)
    is_charging: bool | None = None  # True / False / None(unknown, e.g. asleep car)
    lat: float | None = None
    lon: float | None = None
    raw_json: dict[str, Any] = field(default_factory=dict)


class AbstractCloudClient(abc.ABC):
    """Interface used by the poller; implemented by pybyd wrapper or fakes."""

    async def start(self) -> None:  # pragma: no cover - trivial default
        return None

    async def close(self) -> None:  # pragma: no cover - trivial default
        return None

    @abc.abstractmethod
    async def list_vehicles(self) -> list[VehicleInfo]: ...

    @abc.abstractmethod
    async def fetch_snapshot(
        self,
        vin: str,
        *,
        fetch_gps: bool = True,
        fetch_charging: bool = True,
    ) -> CloudSnapshot: ...

    async def fetch_charge_info(self, vin: str) -> dict[str, Any]:  # pragma: no cover - trivial default
        return {}


class PybydCloudClient(AbstractCloudClient):
    """Async BYD cloud client backed by the ``pybyd`` package."""

    def __init__(self, account: BydCloudConfig):
        self._account = account
        self._client: Any | None = None
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # pybyd import (lazy so tests run without the dependency installed)
    # ------------------------------------------------------------------
    @staticmethod
    def _import_pybyd():
        try:
            from pybyd import (  # type: ignore[no-redef]
                BydClient,
                BydAuthenticationError,
                BydDataUnavailableError,
                BydEndpointNotSupportedError,
                BydSessionExpiredError,
                BydTransportError,
            )
            from pybyd.config import BydConfig  # type: ignore[no-redef]
        except ImportError as exc:  # pragma: no cover - depends on env
            raise RuntimeError(
                "pybyd is not installed. Run `pip install pybyd==0.0.98` inside the venv."
            ) from exc
        return {
            "BydClient": BydClient,
            "BydConfig": BydConfig,
            "auth_errors": (BydAuthenticationError, BydSessionExpiredError),
            "data_unavailable": BydDataUnavailableError,
            "endpoint_not_supported": BydEndpointNotSupportedError,
            "transport_error": BydTransportError,
        }

    def _build_config(self):
        parts = self._import_pybyd()
        acc = self._account
        # Verified against pybyd source: base_url is only used as a URL prefix
        # (_transport.py) and country_code flows into the login payload / API
        # envelope — no hardcoded overseas endpoints, so plain config values are
        # sufficient (no monkey-patching needed).
        kwargs = dict(
            username=acc.username,
            password=acc.password,
            control_pin=acc.control_pin or None,
            base_url=acc.base_url,
            country_code=acc.country_code,
            language=acc.language,
            time_zone=acc.time_zone,
            mqtt_enabled=acc.mqtt_enabled,
        )
        device = _stable_device_profile(acc.username)
        if device is not None:
            kwargs["device"] = device
        return parts["BydConfig"](**kwargs)

    # ------------------------------------------------------------------
    # lifecycle (mirrors BydApi._ensure_client / _invalidate_client)
    # ------------------------------------------------------------------
    async def start(self) -> None:
        """Create the pybyd client and log in (idempotent)."""
        async with self._lock:
            await self._ensure_client_locked()

    async def close(self) -> None:
        async with self._lock:
            await self._invalidate_locked()

    async def _ensure_client_locked(self) -> Any:
        if self._client is not None:
            return self._client
        parts = self._import_pybyd()
        config = self._build_config()
        client = parts["BydClient"](config)
        try:
            # transport + codec init (login happens lazily). In the CN branch,
            # async_start() also loads WBSK tables and can raise AFTER creating
            # its aiohttp session — close the half-initialized client so we don't
            # leak an open session.
            await client.async_start()
        except Exception:
            try:
                await client.async_close()
            except Exception:  # noqa: BLE001 - best effort teardown
                pass
            raise
        self._client = client
        _LOGGER.info(
            "pybyd client started: region=%s base_url=%s country_code=%s language=%s",
            self._account.region, self._account.base_url,
            self._account.country_code, self._account.language,
        )
        return client

    async def _invalidate_locked(self) -> None:
        if self._client is not None:
            try:
                await self._client.async_close()
            except Exception:  # noqa: BLE001 - best effort teardown
                pass
            self._client = None

    async def _call_with_reauth(self, vin: str, fn):
        """Run *fn(client)*; on auth errors rebuild the client once and retry."""
        parts = self._import_pybyd()
        async with self._lock:
            client = await self._ensure_client_locked()
        try:
            return await fn(client)
        except parts["auth_errors"]:
            _LOGGER.warning(
                "BYD session expired (vin=%s) — re-logging in", vin[-6:]
            )
            async with self._lock:
                await self._invalidate_locked()
                client = await self._ensure_client_locked()
            return await fn(client)  # second failure propagates to caller

    # ------------------------------------------------------------------
    # public API
    # ------------------------------------------------------------------
    async def list_vehicles(self) -> list[VehicleInfo]:
        async def _fetch(client):
            vehicles = await client.get_vehicles()
            # CN guest declaration: a vehicle shared with this account (its
            # list entry carries an ``empowerId``) must be addressed with
            # identifierType=1, otherwise the cloud answers code=240
            # "该功能需要车主认证" on every vehicle endpoint. Owners keep 0,
            # so only register VINs that are actually shared. No-op for the
            # overseas pybyd (no cn_envelope module).
            try:
                from pybyd._api import cn_envelope as _cn_env

                if hasattr(_cn_env, "register_guest_vins"):
                    _cn_env.register_guest_vins(
                        [v.vin for v in vehicles if getattr(v, "empower_id", None)]
                    )
            except Exception:  # noqa: BLE001 - CN-only enhancement
                pass
            return [
                VehicleInfo(
                    vin=v.vin,
                    name=getattr(v, "auto_alias", "") or getattr(v, "model_name", ""),
                )
                for v in vehicles
            ]

        result = await self._call_with_reauth("LIST", _fetch)
        return result

    async def fetch_snapshot(
        self,
        vin: str,
        *,
        fetch_gps: bool = True,
        fetch_charging: bool = True,
    ) -> CloudSnapshot:
        """Fetch one normalized snapshot. Raises on hard failures (network/auth).

        ``fetch_gps=False`` skips the GPS call entirely (event-driven gating in
        the poller — a parked car does not need fresh coordinates every cycle).

        ``fetch_charging=False`` skips the smart-charge fallback endpoint when
        realtime already answered the charging question. It only affects cars
        whose realtime payload lacks a usable charging enum (e.g. 海鸥); in
        degraded mode (no realtime at all) the call is NEVER skipped because it
        is then the sole source of SOC.
        """
        parts = self._import_pybyd()

        async def _do(client):
            car = await client.get_car(vin)
            raw: dict[str, Any] = {}
            rt: Any | None = None
            try:
                rt = await car.update_realtime()
                raw["realtime"] = getattr(rt, "raw", {}) or {}
            except parts["data_unavailable"]:
                # Asleep car answering with an all-zero placeholder.
                _LOGGER.debug("Realtime not ready (asleep?): vin=%s", vin[-6:])
                return CloudSnapshot(
                    vin=vin, timestamp=_utcnow_iso(), is_charging=None, raw_json={"note": "unavailable"}
                )
            except parts["endpoint_not_supported"]:
                _LOGGER.warning("Realtime endpoint unsupported for vin=%s — using charging endpoint", vin[-6:])
            except Exception as exc:  # noqa: BLE001 - e.g. CN sub-account code=240
                # "该功能需要车主认证": realtime (and GPS) are owner-only on the
                # super-app gateway; shared/sub accounts can still read SOC and
                # charging state via the smart-charge endpoint -> degraded mode.
                _LOGGER.warning(
                    "Realtime unavailable for vin=%s (%s) — degraded mode via charging endpoint",
                    vin[-6:], str(exc).splitlines()[0][:80],
                )

            # --- GPS (best effort; BYD may refuse without privacy permission) ---
            lat = lon = None
            if not fetch_gps:
                _LOGGER.debug("GPS skipped this cycle for vin=%s (idle gating)", vin[-6:])
            else:
                try:
                    gps = await client.get_gps_info(vin)
                    lat, lon = getattr(gps, "latitude", None), getattr(gps, "longitude", None)
                    raw["gps"] = {"lat": lat, "lon": lon}
                except Exception as exc:  # noqa: BLE001 - GPS is optional enrichment
                    _LOGGER.debug("GPS fetch failed (vin=%s): %s", vin[-6:], exc)

            if rt is None:
                # Degraded mode: no realtime data (asleep or owner-only endpoint).
                # The smart-charge endpoint still exposes SOC + chargingState for
                # sub-accounts on the CN gateway — use it rather than returning blind.
                soc = None
                is_charging: bool | None = None
                try:
                    cs = await car.update_charging()
                    craw = getattr(cs, "raw", {}) or {}
                    raw["charging"] = craw
                    s = craw.get("soc")
                    if s is not None and str(s) not in ("-999.0", "-1", ""):
                        soc = float(s)
                    st = craw.get("chargingState")
                    if st in (0, 1):
                        # Same enum semantics as realtime effective_charging_state:
                        # only 1 means actively charging (15=plugged-in idle etc. excluded).
                        is_charging = bool(st == 1)
                except Exception as exc:  # noqa: BLE001 - keep unknown rather than guess
                    _LOGGER.debug("Charging endpoint failed in degraded mode (vin=%s): %s", vin[-6:], exc)
                return CloudSnapshot(
                    vin=vin, timestamp=_utcnow_iso(), soc_pct=soc,
                    is_charging=is_charging, lat=lat, lon=lon, raw_json=raw,
                )

            # --- charging state: prefer realtime effective state ---
            is_charging: bool | None = None
            try:
                eff = rt.effective_charging_state
                if eff == 1 or getattr(eff, "name", "") == "CHARGING":
                    is_charging = True
                elif eff in (0,) or getattr(eff, "name", "") in ("NOT_CHARGING",):
                    is_charging = False
            except Exception:  # noqa: BLE001 - fall through to charging endpoint
                pass

            if is_charging is None and not fetch_charging:
                _LOGGER.debug(
                    "Charging endpoint skipped this cycle for vin=%s (driving, idle state)",
                    vin[-6:],
                )
            elif is_charging is None:
                try:
                    cs = await car.update_charging()
                    raw["charging"] = getattr(cs, "raw", {}) or {}
                    state = getattr(cs, "charging_state", None)
                    if state in (0, 1):
                        is_charging = bool(state == 1)
                except Exception as exc:  # noqa: BLE001 - keep unknown rather than guess
                    _LOGGER.debug("Charging endpoint failed (vin=%s): %s", vin[-6:], exc)

            odometer = getattr(rt, "total_mileage_v2", None) or getattr(rt, "total_mileage", None)
            soc = getattr(rt, "elec_percent", None)
            if soc is None:
                soc = getattr(rt, "power_battery", None)
            ev_range = getattr(rt, "endurance_mileage", None)
            if ev_range is None:
                ev_range = getattr(rt, "ev_endurance", None)
            fuel_range = getattr(rt, "oil_endurance", None)
            oil = getattr(rt, "oil_percent", None)  # -1 on BEVs / unknown
            fuel_pct: float | None = None
            if oil is not None:
                try:
                    o = float(oil)
                    if 0 <= o <= 100:
                        fuel_pct = o
                except (TypeError, ValueError):  # pragma: no cover - defensive
                    pass

            return CloudSnapshot(
                vin=vin,
                timestamp=_utcnow_iso(),
                odometer_km=float(odometer) if odometer is not None else None,
                soc_pct=float(soc) if soc is not None else None,
                ev_range_km=float(ev_range) if ev_range is not None else None,
                fuel_range_km=float(fuel_range) if fuel_range is not None else None,
                fuel_pct=fuel_pct,
                is_charging=is_charging,
                lat=lat,
                lon=lon,
                raw_json=raw,
            )

        return await self._call_with_reauth(vin, _do)

    async def fetch_charge_info(self, vin: str) -> dict[str, Any]:
        """Raw smart-charge endpoint payload (soc, chargingState, chargeTime, power).

        ``chargeTime`` is the cloud-reported session start time (local HH:MM);
        used to correct polling-lag error in the recorded starting SOC.
        """
        async def _do(client):
            car = await client.get_car(vin)
            cs = await car.update_charging()
            return getattr(cs, "raw", {}) or {}

        return await self._call_with_reauth(vin, _do)
