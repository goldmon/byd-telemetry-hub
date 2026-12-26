"""BYD cloud connectivity check (Risk A4: China gateway verification).

Reads config.yaml (sub-account credentials + byd_cloud endpoint settings),
logs into the BYD cloud, and prints every vehicle bound to the account with
its current total mileage. Run it right after filling in your credentials:

    ./venv/bin/python check_cloud.py            # uses ./config.yaml
    ./venv/bin/python check_cloud.py --config /path/to/config.yaml

Exit codes: 0 = login OK and vehicles listed; 1 = cloud unreachable/auth
failed (check base_url/country_code/credentials); 2 = config error.

Passwords/PINs are never printed.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


async def _run(config_path: str) -> int:
    from byd_telemetry_hub.byd_cloud_client import PybydCloudClient
    from byd_telemetry_hub.config import ConfigError, load_config

    try:
        config = load_config(config_path)
    except ConfigError as exc:
        print(f"[FAIL] 配置错误: {exc}", file=sys.stderr)
        return 2

    cc = config.byd_cloud
    cn_host = "cn.byd.auto" in cc.base_url
    if cn_host:
        # Pre-flight: the installed pybyd must support the CN protocol (WBSK codec,
        # /app/auth/login). PyPI 0.0.98 is overseas-only; CN support lives in the
        # unmerged PR #28 branch (see requirements-cn.txt).
        try:
            from pybyd.config import BydConfig as _BC
            has_cn = "cn_app_version" in getattr(_BC, "model_fields", {})
        except Exception:  # noqa: BLE001
            has_cn = False
        if not has_cn:
            print("[FAIL] 当前安装的 pybyd 不支持国内协议（仅海外版）。",
                  file=sys.stderr)
            print(
                "      请先安装 CN 分支版本：\n"
                "        ./venv/bin/pip install -r requirements-cn.txt\n"
                "      （pybyd 0.0.98 对国内网关会报签名/加密错误，与账号密码无关）",
                file=sys.stderr,
            )
            return 1
    print("=== BYD 云端连通性验证 ===")
    print(f"端点 base_url   : {cc.base_url}")
    print(f"国家 country_code: {cc.country_code} (region={cc.region}, language={cc.language})")
    print(f"账号 username   : {cc.username}")
    print(f"控制 PIN        : {'已配置' if cc.control_pin else '未配置（仅遥测不需要）'}")
    print("-" * 46)

    client = PybydCloudClient(cc)
    exit_code: int | None = None
    try:
        try:
            await client.start()
            vehicles = await client.list_vehicles()
        except Exception as exc:  # noqa: BLE001 - report any hard failure (auth/network/TLS)
            msg = str(exc)
            if "wbsk_tables.json" in msg:
                print("[FAIL] CN 协议缺少 WBSK 查找表文件（非账号/网络问题）", file=sys.stderr)
                print(
                    "      pybyd CN 分支需要 data/wbsk_tables.json，但该文件未随仓库发布\n"
                    "      （原始来源 Niek/BYD-re 已被比亚迪 DMCA 下架，见 requirements-cn.txt 注释）。\n"
                    "      若你通过自己的途径获得该文件，放入：\n"
                    f"        {Path(__file__).resolve().parent}/venv/lib/python3.13/site-packages/pybyd/data/wbsk_tables.json",
                    file=sys.stderr,
                )
                exit_code = 1
            else:
                print(f"[FAIL] 登录失败: {exc}", file=sys.stderr)
                print(
                    "提示:\n"
                    "      - 国内网关候选: https://dilinkappserver-cn.byd.auto / https://dilinksuperappserver-cn.byd.auto\n"
                    "      - 401/签名错误 = 账号密码错误或 pybyd 版本不支持该区域协议（见 requirements-cn.txt）\n"
                    "      - TLS/DNS/超时 = base_url 不可达，换候选端点再试",
                    file=sys.stderr,
                )
                exit_code = 1
        if exit_code is None:
            if not vehicles:
                print("[FAIL] 登录成功，但该账号名下没有绑定任何车辆（副账号需在 BYD App「家人和朋友」中被共享）")
                exit_code = 1
            else:
                configured = {v.upper() for v in config.vehicles}
                print(f"[OK] 登录成功！账号下共绑定 {len(vehicles)} 台车：\n")
                all_ok = True
                for i, v in enumerate(vehicles, 1):
                    marker = "（已配置）" if v.vin.upper() in configured else "（未写入 vehicles，将被忽略）"
                    print(f"{i}. VIN: {v.vin}   名称: {v.name or '-'}   {marker}")
                    try:
                        snap = await client.fetch_snapshot(v.vin)
                        odo = f"{snap.odometer_km:.1f} km" if snap.odometer_km is not None else "未知（车辆休眠/端点不支持）"
                        soc = f"{snap.soc_pct:.0f}%" if snap.soc_pct is not None else "-"
                        print(f"   当前总里程: {odo}    SOC: {soc}")
                    except Exception as exc:  # noqa: BLE001 - per-vehicle failure must not abort the list
                        all_ok = False
                        print(f"   [WARN] 快照拉取失败（车辆可能休眠或该端点未开放）: {exc}")
                exit_code = 0 if all_ok else 1
    finally:
        await client.close()
    return exit_code


def main() -> None:
    parser = argparse.ArgumentParser(description="BYD cloud connectivity check")
    parser.add_argument("--config", default="./config.yaml", help="path to config.yaml (default ./config.yaml)")
    args = parser.parse_args()
    try:
        sys.exit(asyncio.run(_run(args.config)))
    except KeyboardInterrupt:  # pragma: no cover
        sys.exit(130)


if __name__ == "__main__":
    main()
