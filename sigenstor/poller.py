"""Background Modbus poller & hourly incremental maintenance lifecycle manager."""
import asyncio
import time
from typing import Dict, Optional

from .config import load_config, logger
from .db import aggregate_old_data, insert_reading
from .modbus_client import SigenModbusClient
from .models import Reading

MAX_BACKOFF_SEC = 30


class PollerManager:
    def __init__(self) -> None:
        self.poller_task: Optional[asyncio.Task] = None
        self.maintenance_task: Optional[asyncio.Task] = None
        self.monitor_task: Optional[asyncio.Task] = None
        self.modbus_client: Optional[SigenModbusClient] = None
        self.latest_reading: Optional[Reading] = None
        self.ess_limits: Dict[str, Optional[float]] = {
            "backup_soc": None,
            "charge_cutoff_soc": None,
            "discharge_cutoff_soc": None,
        }
        self._last_limits_poll: float = 0.0

    async def _cancel_task(self, task: Optional[asyncio.Task]) -> None:
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

    async def start(self) -> None:
        await self.stop(quiet=True)

        cfg = load_config()
        self.modbus_client = SigenModbusClient(
            cfg["ip"],
            int(cfg["port"]),
            int(cfg["slave_id"]),
        )

        self.poller_task = asyncio.create_task(self._poll_loop(), name="sigenstor-poller")
        self.maintenance_task = asyncio.create_task(self._maintenance_loop(), name="sigenstor-maintenance")
        self.monitor_task = asyncio.create_task(self._monitor_maintenance_loop(), name="sigenstor-monitor")

    async def stop(self, quiet: bool = False) -> None:
        await self._cancel_task(self.monitor_task)
        await self._cancel_task(self.poller_task)
        await self._cancel_task(self.maintenance_task)
        self.monitor_task = None
        self.poller_task = None
        self.maintenance_task = None
        if self.modbus_client:
            await self.modbus_client.close()
            self.modbus_client = None
        if not quiet:
            logger.info("Poller stopped")

    async def _poll_loop(self) -> None:
        logger.info("Poller started")
        consecutive_failures = 0
        while True:
            cfg = load_config()
            if not cfg.get("enabled", True):
                await asyncio.sleep(5)
                continue

            base_interval = max(2, int(cfg.get("poll_interval", 2)))
            try:
                assert self.modbus_client is not None
                reading = await self.modbus_client.read_all()
                if reading:
                    if consecutive_failures > 0:
                        logger.info(f"Modbus connection recovered after {consecutive_failures} failed poll(s)")
                    consecutive_failures = 0
                    self.latest_reading = reading
                    now_mono = time.monotonic()
                    if (now_mono - self._last_limits_poll) >= 60.0 or self.ess_limits.get("backup_soc") is None:
                        try:
                            lims = await self.modbus_client.read_ess_limits()
                            if lims:
                                self.ess_limits = lims
                                self._last_limits_poll = now_mono
                                logger.debug(f"SigenStor ESS limits: {lims}")
                        except Exception:
                            pass
                    try:
                        await insert_reading(reading)
                    except Exception as db_err:
                        logger.warning(f"Failed to persist reading (DB busy?): {db_err}")
                    logger.debug(
                        f"Polled: SOC={reading.soc} PV={reading.pv_power} "
                        f"Bat={reading.battery_power} Grid={reading.grid_power}"
                    )
                    await asyncio.sleep(base_interval)
                    continue

                consecutive_failures += 1
                if consecutive_failures == 1 or consecutive_failures % 10 == 0:
                    logger.warning(
                        f"Poll returned no data (consecutive failures: {consecutive_failures})"
                    )
                if self.modbus_client:
                    await self.modbus_client.close()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                consecutive_failures += 1
                if consecutive_failures == 1 or consecutive_failures % 10 == 0:
                    logger.error(f"Poll loop error (attempt {consecutive_failures}): {e}")
                if self.modbus_client:
                    await self.modbus_client.close()

            # Exponential backoff up to MAX_BACKOFF_SEC when inverter is offline
            backoff = min(MAX_BACKOFF_SEC, base_interval * (2 ** min(consecutive_failures - 1, 4)))
            await asyncio.sleep(backoff)

    async def _maintenance_loop(self) -> None:
        while True:
            try:
                await aggregate_old_data()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Maintenance aggregation error: {e}")
            await asyncio.sleep(3600)

    async def _monitor_maintenance_loop(self) -> None:
        while True:
            await asyncio.sleep(300)
            if self.maintenance_task is None or not self.maintenance_task.done():
                continue
            restarted = False
            try:
                exc = self.maintenance_task.exception()
                if exc:
                    logger.error(f"Maintenance task crashed: {exc}")
                    restarted = True
            except asyncio.CancelledError:
                return
            except Exception as e:
                logger.error(f"Error inspecting maintenance task: {e}")
                restarted = True
            if restarted:
                logger.warning("Maintenance task stopped unexpectedly. Restarting...")
                self.maintenance_task = asyncio.create_task(
                    self._maintenance_loop(), name="sigenstor-maintenance"
                )


poller = PollerManager()
