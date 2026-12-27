"""Entry point: FastAPI (uvicorn) + APScheduler in one asyncio process."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

# Allow running as `python run_server.py` from the project root.
sys.path.insert(0, str(Path(__file__).resolve().parent))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
_LOGGER = logging.getLogger("byd-telemetry-hub")


async def _main() -> None:
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    import uvicorn

    from byd_telemetry_hub.api import create_app
    from byd_telemetry_hub.byd_cloud_client import PybydCloudClient
    from byd_telemetry_hub.config import ConfigError, load_config
    from byd_telemetry_hub.db import Database
    from byd_telemetry_hub.poller import Poller
    from byd_telemetry_hub.sync_dianfei import sync_measured

    cfg_path = os.environ.get("BYD_TELEMETRY_CONFIG", "./config.yaml")
    try:
        config = load_config(cfg_path)
    except ConfigError as exc:
        _LOGGER.error("配置错误，拒绝启动: %s", exc)
        raise SystemExit(2) from exc

    db = Database(config.storage.db_path)
    client = PybydCloudClient(config.byd_cloud)  # lazy connect; cloud down != API down
    poller = Poller(client, db, config)
    app = create_app(config, db)

    scheduler = AsyncIOScheduler(timezone=config.byd_cloud.time_zone)
    scheduler.add_job(
        poller.poll_once,
        "interval",
        minutes=config.poll.interval_minutes,
        id="poll_vehicles",
        max_instances=1,
        coalesce=True,
    )

    # 每日同步 dianfei 实测值（国网真实日用电量/日电费 → charge_logs.measured_*）
    if config.dianfei.db_path:
        hh, mm = (int(x) for x in config.dianfei.sync_time.split(":", 1))
        scheduler.add_job(
            sync_measured,
            "cron",
            hour=hh,
            minute=mm,
            args=(db, config.dianfei),
            id="sync_dianfei",
            max_instances=1,
            coalesce=True,
        )
        _LOGGER.info("dianfei sync scheduled daily at %s", config.dianfei.sync_time)

    async def _initial_poll() -> None:
        await asyncio.sleep(3)  # let uvicorn come up first
        summary = await poller.poll_once()
        _LOGGER.info("initial poll done: %s", summary)

    scheduler.start()
    initial_task = asyncio.create_task(_initial_poll())

    uvi_config = uvicorn.Config(app, host=config.server.host, port=config.server.port, log_level="info")
    server = uvicorn.Server(uvi_config)
    try:
        await server.serve()
    finally:
        scheduler.shutdown(wait=False)
        initial_task.cancel()
        await client.close()
        db.close()


def main() -> None:
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:  # pragma: no cover
        pass


if __name__ == "__main__":
    main()
