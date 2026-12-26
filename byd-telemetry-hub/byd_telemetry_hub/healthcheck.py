"""Real-cloud smoke test (run on the Raspberry Pi after filling in credentials).

Usage:  python -m byd_telemetry_hub.healthcheck [--config ./config.yaml]

Logs into the BYD cloud with the configured sub-account, lists all vehicles,
and fetches one snapshot per configured VIN. Exits non-zero on failure so it
can be used as a pre-start gate. This is where China-region endpoint issues
(base_url / country_code) would surface first — see PLAN.md risk A4.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys


async def _run(config_path: str) -> int:
    from .byd_cloud_client import PybydCloudClient
    from .config import ConfigError, load_config

    try:
        config = load_config(config_path)
    except ConfigError as exc:
        print(f"[FAIL] 配置错误: {exc}", file=sys.stderr)
        return 2

    client = PybydCloudClient(config.byd_cloud)
    exit_code = 0
    try:
        await client.start()
        vehicles = await client.list_vehicles()
        print(f"[OK] 登录成功，账号下共 {len(vehicles)} 台车:")
        for v in vehicles:
            marker = " (已配置)" if v.vin.upper() in config.vehicles else ""
            print(f"     - {v.vin}  {v.name}{marker}")

        configured_vins = [v for v in config.vehicles]
        missing = [v for v in configured_vins if v not in {x.vin.upper() for x in vehicles}]
        if missing:
            print(f"[WARN] 以下已配置 VIN 不在该账号车辆列表中（将被跳过）: {missing}")

        for vin, vc in config.vehicles.items():
            try:
                snap = await client.fetch_snapshot(vin)
            except Exception as exc:  # noqa: BLE001
                print(f"[FAIL] {vin} ({vc.name}) 快照拉取失败: {exc}", file=sys.stderr)
                exit_code = 1
                continue
            print(
                f"[OK] {vin} ({vc.name}): soc={snap.soc_pct}% odo={snap.odometer_km}km "
                f"charging={snap.is_charging} ev_range={snap.ev_range_km}km fuel_range={snap.fuel_range_km}km"
            )
    except Exception as exc:  # noqa: BLE001 - report any hard failure (auth/network)
        print(f"[FAIL] BYD 云端访问失败（检查 base_url/country_code/账号密码）: {exc}", file=sys.stderr)
        exit_code = 1
    finally:
        await client.close()
    return exit_code


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    parser = argparse.ArgumentParser(description="BYD cloud healthcheck")
    parser.add_argument("--config", default="./config.yaml")
    args = parser.parse_args()
    sys.exit(asyncio.run(_run(args.config)))


if __name__ == "__main__":
    main()
