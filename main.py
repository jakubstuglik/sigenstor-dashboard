#!/usr/bin/env python3
"""
SigenStor Dashboard - Modern monitoring app for Sigenergy SigenStor
Python + NiceGUI + Plotly + SQLite + pymodbus (read-only)

Thin entrypoint orchestrating the modular `sigenstor` package while
re-exporting core symbols for backward compatibility with tests.
"""
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from nicegui import app, ui

from sigenstor import db as _db
from sigenstor.analytics import (
    MAX_INTEGRATION_GAP_SEC,
    _bucket_power_rows,
    _day_energy_from_rows,
    _day_energy_full_from_rows,
    _parse_stored_ts,
    compute_energy_kwh,
    compute_period_boundaries,
    compute_self_sufficiency_pct,
    get_local_now,
    get_local_today_start,
    get_local_tz,
    integrate_energy_flows,
    smooth_rows,
    smoothing_button_props,
    to_utc,
)
from sigenstor.charts import (
    create_cost_chart,
    create_maintenance_chart,
    create_period_energy_chart,
    create_power_chart,
    create_sankey_figure,
    create_soc_chart,
    create_split_period_energy_charts,
    format_kw,
    make_mix_donut,
    make_soc_gauge,
    status_badge,
)
from sigenstor.config import (
    APP_TITLE,
    CONFIG_FILE,
    DATA_DIR,
    DEFAULT_CONFIG,
    GRID_STATUS_MAP,
    LOG_RETENTION_DAYS,
    LOGS_DIR,
    PORT,
    PROD_DB_FILE,
    REGISTERS,
    RUNNING_STATE_MAP,
    _gzip_namer,
    _gzip_rotator,
    get_battery_capacity_kwh,
    get_current_prices_pln,
    load_config,
    logger,
    save_config,
    setup_logging,
)
from sigenstor.db import DB_SCHEMA
from sigenstor.modbus_client import SigenModbusClient
from sigenstor.models import Reading
from sigenstor.poller import poller
from sigenstor.ui_app import build_ui

# Module-level DB_FILE (tests may monkeypatch `main.DB_FILE = tmp_path`; wrappers sync `_db.DB_FILE`).
DB_FILE: Path = _db.DB_FILE


def _sync_db_file() -> Path:
    _db.DB_FILE = DB_FILE
    return DB_FILE


async def init_db(db_file: Optional[Path] = None) -> None:
    await _db.init_db(db_file or _sync_db_file())


async def aggregate_old_data(db_file: Optional[Path] = None) -> int:
    return await _db.aggregate_old_data(db_file or _sync_db_file())


async def insert_reading(reading: Optional[Reading], db_file: Optional[Path] = None) -> None:
    await _db.insert_reading(reading, db_file or _sync_db_file())


async def get_latest_reading(db_file: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    return await _db.get_latest_reading(db_file or _sync_db_file())


async def get_summary(start: datetime, end: datetime, db_file: Optional[Path] = None) -> Dict[str, Any]:
    return await _db.get_summary(start, end, db_file or _sync_db_file())


async def get_multi_period_summaries(db_file: Optional[Path] = None) -> List[Tuple[str, Dict[str, Any]]]:
    return await _db.get_multi_period_summaries(db_file or _sync_db_file())


async def get_composite_readings(hours: int, db_file: Optional[Path] = None) -> List[Dict[str, Any]]:
    return await _db.get_composite_readings(hours, db_file or _sync_db_file())


@app.on_startup
async def on_startup() -> None:
    logger.info("Starting SigenStor Dashboard...")
    db_path = _sync_db_file()
    try:
        _db.ensure_dev_db_seeded(db_path)
    except Exception:
        pass
    await _db.init_db(db_path)
    await poller.start()

    # Seed a demo reading if DB is completely empty (helpful on first run without hardware)
    latest = await _db.get_latest_reading(db_path)
    if not latest:
        demo = Reading(
            timestamp=datetime.now(timezone.utc).isoformat(),
            soc=87.3,
            pv_power=4.82,
            battery_power=-1.35,
            grid_power=-0.72,
            load_power=3.19,
            grid_status=0,
        )
        await _db.insert_reading(demo, db_path)
        poller.latest_reading = demo
        logger.info("Seeded demo data (will be overwritten on real poll)")


@app.on_shutdown
async def on_shutdown() -> None:
    await poller.stop()
    logger.info("Shutdown complete")


if __name__ in {"__main__", "__mp_main__"}:
    # Keep script-mode UI construction before ui.run() with no root= argument (per AGENTS.md)
    build_ui()

    if not getattr(logger, "_sigen_ui_started", False):
        logger.info(f"UI starting on port {PORT} using DB {DB_FILE}")
        logger._sigen_ui_started = True  # type: ignore[attr-defined]
    ui.run(
        title=APP_TITLE,
        dark=True,
        host="0.0.0.0",
        port=PORT,
        reload=False,
        show=True,
        favicon="🔋",
    )
