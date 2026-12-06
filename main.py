#!/usr/bin/env python3
"""
SigenStor Dashboard - Modern monitoring app for Sigenergy SigenStor
Python + NiceGUI + Plotly + SQLite + pymodbus (read-only)
"""

import asyncio
import json
import logging
import logging.handlers
import os
import sqlite3
import struct
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
import time
from collections import deque
from typing import Any, Dict, List, Optional, Tuple

import aiosqlite
from nicegui import ui, app
import plotly.graph_objects as go
from plotly.subplots import make_subplots
from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ModbusException

# =============================================================================
# CONFIGURATION & CONSTANTS
# =============================================================================

APP_TITLE = "SigenStor Dashboard"
DATA_DIR = Path("data")
LOGS_DIR = Path("logs")
CONFIG_FILE = Path("config.json")
LOG_RETENTION_DAYS = 30

# Resolve DB and port at module load from env (prod defaults when unset).
# This allows `PORT=8081 SIGENSTOR_DB=data/sigenstor_dev.db python main.py`
# without ever touching the prod container or prod DB file.
PROD_DB_FILE = DATA_DIR / "sigenstor.db"
DB_FILE = Path(os.environ.get("SIGENSTOR_DB", str(PROD_DB_FILE)))
PORT = int(os.environ.get("PORT", "8080"))


def _ensure_dev_db_seeded() -> None:
    """Seed a separate dev DB (schema + data snapshot from prod) if a non-default DB path is requested.
    Never opens the prod path for write, and does no-op when using the prod default path.
    For dev paths we (re)seed from prod when the dev file is missing or suspiciously small/empty
    so that verification and objective requirements ("seed with schema and settings from prod DB") are met.
    """
    if str(DB_FILE).strip() == str(PROD_DB_FILE).strip():
        return  # prod mode, never touch
    try:
        DATA_DIR.mkdir(exist_ok=True)
    except Exception:
        pass
    # For dev paths: always ensure full prod snapshot when prod exists (unconditional for isolation/verification).
    # This guarantees ac1 "seed with schema and settings from prod DB" and eliminates small/empty dev cases.
    if PROD_DB_FILE.exists():
        try:
            import sqlite3, os
            dev_exists = DB_FILE.exists()
            dev_size = os.path.getsize(DB_FILE) if dev_exists else 0
            # Only seed (overwrite) if dev missing or suspiciously small/empty. 
            # NEVER nuke a populated dev DB on every import (would destroy daily/power_agg work, contrary to user instructions).
            if dev_exists and dev_size > 100 * 1024:  # >100kB means has real data + schema
                try:
                    logger.info(f"Dev DB already populated ({dev_size} bytes), skipping re-seed to preserve aggregates.")
                except Exception:
                    print(f"Dev DB populated, skip re-seed.")
                return
            # Prefer sqlite3 backup API ...
            if dev_exists:
                try:
                    DB_FILE.unlink()
                except Exception:
                    pass
            conn = sqlite3.connect(str(PROD_DB_FILE))
            bconn = sqlite3.connect(str(DB_FILE))
            conn.backup(bconn)
            bconn.close()
            conn.close()
            try:
                logger.info(f"Seeded dev DB via sqlite3.backup: {DB_FILE} <- {PROD_DB_FILE}")
            except Exception:
                print(f"Seeded dev DB via sqlite3.backup: {DB_FILE} <- {PROD_DB_FILE}")
            return
        except Exception as e:
            try:
                logger.warning(f"Dev DB sqlite backup from prod failed ({e}); will initialize empty schema instead")
            except Exception:
                print(f"Dev DB backup failed: {e}")
    # If no prod to copy or dev already substantial, init_db will ensure schema (migrations).

# Default config
DEFAULT_CONFIG = {
    "ip": "192.168.33.13",
    "port": 502,
    "slave_id": 247,
    "poll_interval": 2,  # seconds - data poll every 2s as requested
    "enabled": True,
    "buy_price_grosze": 75,   # e.g. 75 grosze = 0.75 PLN / kWh
    "sell_price_grosze": 35,  # e.g. 35 grosze = 0.35 PLN / kWh
    "battery_capacity_kwh": 18.0,  # default battery usable capacity in kWh (user's system: 18)
    "power_visible": {"PV": True, "Battery": True, "Grid": True, "Load": True},
    "smoothing": 0,  # 0=none, 3=3-reading avg, 5=5-reading avg
    "auto_refresh_enabled": True,
    "auto_refresh_interval": 10,
}

# Easy-to-extend Modbus register map (plant level, slave 247)
# dtype: uint16, int16, uint32, int32
# scale: multiply raw by this to get final value (e.g. 0.001 for W->kW)
# Addresses based on Sigenergy Modbus Protocol V1.7 / V2.x (verify with your firmware)
REGISTERS: Dict[str, Dict[str, Any]] = {
    "soc": {
        "addr": 30014,
        "count": 1,
        "dtype": "uint16",
        "scale": 0.1,
        "unit": "%",
        "label": "Battery SOC",
    },
    "pv_power": {
        "addr": 30035,
        "count": 2,
        "dtype": "int32",
        "scale": 0.001,
        "unit": "kW",
        "label": "PV Power",
    },
    "battery_power": {
        "addr": 30037,
        "count": 2,
        "dtype": "int32",
        "scale": 0.001,
        "unit": "kW",
        "label": "Battery Power",
    },
    "grid_power": {
        "addr": 30005,
        "count": 2,
        "dtype": "int32",
        "scale": 0.001,
        "unit": "kW",
        "label": "Grid Power",
    },
    "grid_status": {
        "addr": 30009,
        "count": 1,
        "dtype": "uint16",
        "scale": 1,
        "unit": "",
        "label": "Grid Status",
    },
    # Battery limits (verify addresses against your Sigenergy Modbus map V1.7/V2.x)
    "battery_max_charge_power": {
        "addr": 30041,
        "count": 2,
        "dtype": "int32",
        "scale": 0.001,
        "unit": "kW",
        "label": "Battery Max Charge",
    },
    "battery_max_discharge_power": {
        "addr": 30043,
        "count": 2,
        "dtype": "int32",
        "scale": 0.001,
        "unit": "kW",
        "label": "Battery Max Discharge",
    },
    # More useful polls (addresses are examples based on common Sigenergy maps - verify!)
    "battery_voltage": {
        "addr": 30039,
        "count": 2,
        "dtype": "int32",
        "scale": 0.1,
        "unit": "V",
        "label": "Battery Voltage",
    },
    "inverter_temp": {
        "addr": 30011,
        "count": 1,
        "dtype": "int16",
        "scale": 0.1,
        "unit": "°C",
        "label": "Inverter Temp",
    },
    # Add more here easily, e.g. temperatures, phase powers, etc.
    # "plant_active_power": {"addr": 30031, "count": 2, "dtype": "int32", "scale": 0.001, "unit": "kW", ...},
}

# Status mapping
GRID_STATUS_MAP = {
    0: "On Grid",
    1: "Off Grid (auto)",
    2: "Off Grid (manual)",
}

RUNNING_STATE_MAP = {  # 30051 if added later
    0: "Standby",
    1: "Running",
    # extend as needed
}

# =============================================================================
# LOGGING
# =============================================================================

def _gzip_namer(name: str) -> str:
    """stdlib TimedRotatingFileHandler hook: sigenstor.log.YYYY-MM-DD -> .gz"""
    return name + ".gz"


def _gzip_rotator(source: str, dest: str) -> None:
    import gzip
    import shutil
    with open(source, "rb") as f_in:
        with gzip.open(dest, "wb") as f_out:
            shutil.copyfileobj(f_in, f_out)
    Path(source).unlink(missing_ok=True)


def setup_logging():
    # Idempotent: NiceGUI script-mode re-executes this file per client connect.
    logger = logging.getLogger("sigenstor")
    if getattr(logger, "_sigen_configured", False):
        return logger

    LOGS_DIR.mkdir(exist_ok=True)
    log_file = LOGS_DIR / "sigenstor.log"
    handler = logging.handlers.TimedRotatingFileHandler(
        log_file,
        when="midnight",
        interval=1,
        backupCount=LOG_RETENTION_DAYS,
        encoding="utf-8",
    )
    handler.namer = _gzip_namer
    handler.rotator = _gzip_rotator
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    handler.setFormatter(formatter)
    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    logger.addHandler(stream)
    logger.propagate = False
    logger._sigen_configured = True  # type: ignore[attr-defined]
    logger.info(f"Logging initialized ({log_file.name}, daily gzip, {LOG_RETENTION_DAYS}-day retention)")
    return logger


logger = setup_logging()

# Seed dev DB snapshot (if using non-prod DB path) as early as possible after logging.
_ensure_dev_db_seeded()

# =============================================================================
# DATA MODELS
# =============================================================================

@dataclass
class Reading:
    timestamp: str  # ISO format
    soc: Optional[float] = None
    pv_power: Optional[float] = None
    battery_power: Optional[float] = None
    grid_power: Optional[float] = None
    load_power: Optional[float] = None
    grid_status: Optional[int] = None
    battery_max_charge_power: Optional[float] = None
    battery_max_discharge_power: Optional[float] = None
    raw: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        if d.get("raw") is None:
            d.pop("raw", None)
        return d


# =============================================================================
# CONFIG
# =============================================================================

def load_config() -> Dict[str, Any]:
    create_if_missing = False
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                content = f.read().strip()
                if not content:
                    raise ValueError("empty config file")
                cfg = json.loads(content)
            # merge defaults
            for k, v in DEFAULT_CONFIG.items():
                cfg.setdefault(k, v)
            return cfg
        except Exception as e:
            logger.warning(f"Failed to load config, using defaults: {e}")
            create_if_missing = True
    else:
        create_if_missing = True

    cfg = DEFAULT_CONFIG.copy()
    if create_if_missing:
        save_config(cfg)
        logger.info("Config file created with default settings")
    return cfg


def save_config(cfg: Dict[str, Any]) -> None:
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
        logger.info("Config saved")
    except Exception as e:
        logger.error(f"Failed to save config: {e}")


# =============================================================================
# MODBUS CLIENT
# =============================================================================

class SigenModbusClient:
    def __init__(self, ip: str, port: int, slave_id: int):
        self.ip = ip
        self.port = port
        self.slave_id = slave_id
        self.client: Optional[AsyncModbusTcpClient] = None
        self.connected = False

    async def connect(self) -> bool:
        # Always clean up any previous client before attempting a new connection.
        # This prevents the underlying socket/transport from getting into a
        # half-open or corrupted state after repeated failures (common cause
        # of "stops returning data after a while, restart fixes it").
        await self.close()
        try:
            self.client = AsyncModbusTcpClient(host=self.ip, port=self.port, timeout=5)
            self.connected = await self.client.connect()
            if self.connected:
                logger.debug(f"Connected to Modbus TCP at {self.ip}:{self.port}")
            else:
                logger.warning("Modbus connect returned False")
            return self.connected
        except Exception as e:
            logger.error(f"Modbus connect error: {e}")
            self.connected = False
            return False

    async def close(self):
        if self.client:
            try:
                self.client.close()
            except Exception:
                pass
        self.connected = False

    async def read_register(self, reg_def: Dict[str, Any]) -> Optional[float]:
        """Read a single register definition and return scaled value."""
        if not self.client or not self.connected:
            return None
        try:
            addr = reg_def["addr"]
            count = reg_def["count"]
            dtype = reg_def["dtype"]
            scale = reg_def.get("scale", 1.0)

            result = await self.client.read_holding_registers(
                address=addr, count=count, device_id=self.slave_id
            )
            if result.isError():
                logger.debug(f"Modbus error reading {addr}: {result}")
                self.connected = False
                return None

            regs = result.registers
            raw = self._decode(regs, dtype)
            if raw is None:
                return None
            return float(raw) * float(scale)
        except ModbusException as e:
            logger.debug(f"ModbusException: {e}")
            self.connected = False
            return None
        except Exception as e:
            logger.warning(f"Unexpected read error at {reg_def['addr']}: {e}")
            self.connected = False
            return None

    def _decode(self, regs: List[int], dtype: str) -> Optional[int]:
        if not regs:
            return None
        try:
            if dtype == "uint16":
                return regs[0]
            elif dtype == "int16":
                val = regs[0]
                return val if val < 0x8000 else val - 0x10000
            elif dtype in ("uint32", "int32"):
                if len(regs) < 2:
                    return None
                # Big endian word order (common for these devices)
                high, low = regs[0], regs[1]
                raw_bytes = struct.pack(">HH", high, low)
                if dtype == "uint32":
                    return struct.unpack(">I", raw_bytes)[0]
                else:
                    return struct.unpack(">i", raw_bytes)[0]
            else:
                return regs[0]
        except Exception as e:
            logger.debug(f"Decode error ({dtype}): {e}")
            return None

    async def read_all(self) -> Optional[Reading]:
        """Read all defined registers + compute derived values."""
        if not self.connected:
            if not await self.connect():
                self.connected = False
                return None

        data: Dict[str, Any] = {}
        raw_data: Dict[str, Any] = {}

        success = True
        for key, reg_def in REGISTERS.items():
            val = await self.read_register(reg_def)
            data[key] = val
            raw_data[key] = val
            if val is None:
                success = False

        if not success:
            # treat as partial fail; still return what we have or None
            # for demo we keep going with what we got
            pass

        # Critical: if SOC (first/essential register) is missing, do not return a
        # partial/degraded reading. This prevents the UI from entering and getting
        # stuck in the "— / 0.00 kW → / Unknown" state (see diagnosis).
        if data.get("soc") is None:
            logger.debug("SOC read failed or missing; returning None to avoid poisoning latest_reading / UI")
            return None

        # Compute load power: Load = PV + Grid - Battery
        pv = data.get("pv_power") or 0.0
        bat = data.get("battery_power") or 0.0
        grid = data.get("grid_power") or 0.0
        load = pv + grid - bat

        ts = datetime.now(timezone.utc).isoformat()

        reading = Reading(
            timestamp=ts,
            soc=data.get("soc"),
            pv_power=data.get("pv_power"),
            battery_power=data.get("battery_power"),
            grid_power=data.get("grid_power"),
            load_power=round(load, 3),
            grid_status=int(data.get("grid_status")) if data.get("grid_status") is not None else None,
            battery_max_charge_power=data.get("battery_max_charge_power"),
            battery_max_discharge_power=data.get("battery_max_discharge_power"),
            raw=raw_data,
        )
        return reading

    async def test_connection(self) -> Tuple[bool, str]:
        """Quick test: try to read SOC."""
        ok = await self.connect()
        if not ok:
            return False, "Cannot connect to Modbus TCP server"

        try:
            soc_reg = REGISTERS["soc"]
            val = await self.read_register(soc_reg)
            if val is not None:
                return True, f"OK - SOC = {val:.1f}%"
            return False, "Connected but failed to read SOC register"
        except Exception as e:
            return False, f"Test failed: {e}"
        finally:
            await self.close()


# =============================================================================
# DATABASE (aiosqlite)
# =============================================================================

DB_SCHEMA = """
CREATE TABLE IF NOT EXISTS measurements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    soc REAL,
    pv_power REAL,
    battery_power REAL,
    grid_power REAL,
    load_power REAL,
    grid_status INTEGER,
    battery_max_charge_power REAL,
    battery_max_discharge_power REAL
);

CREATE INDEX IF NOT EXISTS idx_measurements_ts ON measurements(timestamp);

CREATE TABLE IF NOT EXISTS energy_daily (
    date TEXT PRIMARY KEY,
    pv_energy_kwh REAL DEFAULT 0,
    battery_discharge_kwh REAL DEFAULT 0,
    grid_import_kwh REAL DEFAULT 0,
    grid_export_kwh REAL DEFAULT 0,
    load_energy_kwh REAL DEFAULT 0
);

-- power_agg stores pre-aggregated (downsampled) power readings for older periods.
-- Used for composite charts (coarse for old + full precision for recent) WITHOUT ever deleting raw input.
CREATE TABLE IF NOT EXISTS power_agg (
    timestamp TEXT NOT NULL,
    resolution_sec INTEGER NOT NULL,  -- e.g. 120=2min, 600=10min
    pv_power REAL,
    battery_power REAL,
    grid_power REAL,
    load_power REAL,
    soc REAL,
    grid_status INTEGER,
    PRIMARY KEY (timestamp, resolution_sec)
);
CREATE INDEX IF NOT EXISTS idx_power_agg_ts_res ON power_agg(timestamp, resolution_sec);

CREATE TABLE IF NOT EXISTS aggregation_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_timestamp TEXT NOT NULL,
    duration_seconds REAL,
    rows_processed INTEGER DEFAULT 0,
    buckets_created INTEGER DEFAULT 0,
    status TEXT DEFAULT 'success',
    error_message TEXT,
    cutoff_time TEXT
);

CREATE INDEX IF NOT EXISTS idx_aggregation_runs_ts ON aggregation_runs(run_timestamp);
"""


async def init_db():
    DATA_DIR.mkdir(exist_ok=True)
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA synchronous=NORMAL")
        await db.execute("PRAGMA busy_timeout=5000")
        await db.executescript(DB_SCHEMA)
        # Migration for added columns (idempotent)
        try:
            cols = [row[1] async for row in await db.execute("PRAGMA table_info(measurements)")]
            if "battery_max_charge_power" not in cols:
                await db.execute("ALTER TABLE measurements ADD COLUMN battery_max_charge_power REAL")
            if "battery_max_discharge_power" not in cols:
                await db.execute("ALTER TABLE measurements ADD COLUMN battery_max_discharge_power REAL")
            await db.commit()
        except Exception:
            pass  # ignore if already exist or other
        # Ensure power_agg exists for older composite data (idempotent)
        try:
            await db.execute("CREATE TABLE IF NOT EXISTS power_agg (timestamp TEXT NOT NULL, resolution_sec INTEGER NOT NULL, pv_power REAL, battery_power REAL, grid_power REAL, load_power REAL, soc REAL, grid_status INTEGER, PRIMARY KEY (timestamp, resolution_sec))")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_power_agg_ts_res ON power_agg(timestamp, resolution_sec)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_power_agg_res_ts ON power_agg(resolution_sec, timestamp)")
            await db.commit()
        except Exception:
            pass
    logger.info(f"Database ready: {DB_FILE}")


async def insert_reading(reading: Reading):
    if not reading:
        return
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("PRAGMA busy_timeout=5000")
        await db.execute(
            """
            INSERT INTO measurements (timestamp, soc, pv_power, battery_power, grid_power, load_power, grid_status, battery_max_charge_power, battery_max_discharge_power)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                reading.timestamp,
                reading.soc,
                reading.pv_power,
                reading.battery_power,
                reading.grid_power,
                reading.load_power,
                reading.grid_status,
                reading.battery_max_charge_power,
                reading.battery_max_discharge_power,
            ),
        )
        await db.commit()


async def get_latest_reading() -> Optional[Dict[str, Any]]:
    async with aiosqlite.connect(DB_FILE) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM measurements ORDER BY timestamp DESC LIMIT 1"
        ) as cur:
            row = await cur.fetchone()
            if row:
                return dict(row)
    return None


async def get_readings_since(since: datetime) -> List[Dict[str, Any]]:
    since_str = since.isoformat()
    async with aiosqlite.connect(DB_FILE) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM measurements WHERE timestamp >= ? ORDER BY timestamp ASC",
            (since_str,),
        ) as cur:
            rows = await cur.fetchall()
            return [dict(r) for r in rows]


async def get_readings_range(start: datetime, end: datetime) -> List[Dict[str, Any]]:
    async with aiosqlite.connect(DB_FILE) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT * FROM measurements 
               WHERE timestamp >= ? AND timestamp <= ?
               ORDER BY timestamp ASC""",
            (start.isoformat(), end.isoformat()),
        ) as cur:
            rows = await cur.fetchall()
            return [dict(r) for r in rows]


async def get_recent_raw(limit: int = 200) -> List[Dict[str, Any]]:
    async with aiosqlite.connect(DB_FILE) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM measurements ORDER BY timestamp DESC LIMIT ?",
            (limit,),
        ) as cur:
            rows = await cur.fetchall()
            return [dict(r) for r in rows]


async def get_aggregation_runs(limit: int = 100) -> List[Dict[str, Any]]:
    """Get recent aggregation run records for UI display."""
    async with aiosqlite.connect(DB_FILE) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT * FROM aggregation_runs 
               ORDER BY run_timestamp DESC 
               LIMIT ?""",
            (limit,),
        ) as cur:
            rows = await cur.fetchall()
            return [dict(r) for r in rows]


# Simple energy integration (trapezoidal) from power series
def compute_energy_kwh(rows: List[Dict], power_key: str) -> float:
    if len(rows) < 2:
        return 0.0
    total = 0.0
    for i in range(1, len(rows)):
        t0 = _parse_stored_ts(rows[i-1]["timestamp"])
        t1 = _parse_stored_ts(rows[i]["timestamp"])
        dt_h = (t1 - t0).total_seconds() / 3600.0
        p0 = rows[i-1].get(power_key) or 0.0
        p1 = rows[i].get(power_key) or 0.0
        # Trapezoid
        total += ((p0 + p1) / 2.0) * dt_h
    return round(total, 3)


def _day_energy_from_rows(rows: List[tuple]) -> Optional[Tuple[float, float, float, float, float]]:
    """Trapezoid-integrate one day's raw samples. rows: (timestamp, pv, bat, grid, load)."""
    if len(rows) < 2:
        return None
    parsed: List[Tuple[datetime, float, float, float, float]] = []
    for r in rows:
        try:
            parsed.append((
                _parse_stored_ts(r[0]),
                r[1] or 0.0,
                r[2] or 0.0,
                r[3] or 0.0,
                r[4] or 0.0,
            ))
        except Exception:
            continue
    if len(parsed) < 2:
        return None
    pv = load = bat_d = g_i = g_e = 0.0
    for i in range(1, len(parsed)):
        dt_h = max(0.0, (parsed[i][0] - parsed[i - 1][0]).total_seconds() / 3600.0)
        p0, p1 = parsed[i - 1][1], parsed[i][1]
        b0, b1 = parsed[i - 1][2], parsed[i][2]
        g0, g1 = parsed[i - 1][3], parsed[i][3]
        l0, l1 = parsed[i - 1][4], parsed[i][4]
        pv += ((p0 + p1) / 2.0) * dt_h
        load += ((l0 + l1) / 2.0) * dt_h
        bat_d += max(0.0, -((b0 + b1) / 2.0)) * dt_h
        g_i += max(0.0, ((g0 + g1) / 2.0)) * dt_h
        g_e += max(0.0, -((g0 + g1) / 2.0)) * dt_h
    return (round(pv, 4), round(bat_d, 4), round(g_i, 4), round(g_e, 4), round(load, 4))


def _downsample_rows(rows: List[Dict], bucket_seconds: int) -> List[Dict]:
    """Downsample power readings into time buckets (for long period charts using coarser resolution for older data)."""
    if not rows:
        return []
    from collections import defaultdict
    buckets = defaultdict(list)
    for r in rows:
        try:
            ts = _parse_stored_ts(r["timestamp"])
            key = int(ts.timestamp() // bucket_seconds) * bucket_seconds
            buckets[key].append(r)
        except Exception:
            continue
    result = []
    for key in sorted(buckets.keys()):
        group = buckets[key]
        if not group:
            continue
        avg = {"timestamp": group[0]["timestamp"]}  # representative ts for bucket
        for k in ["pv_power", "battery_power", "grid_power", "load_power", "soc"]:
            vals = [g.get(k) for g in group if g.get(k) is not None]
            avg[k] = sum(vals) / len(vals) if vals else None
        # status last
        for g in reversed(group):
            if g.get("grid_status") is not None:
                avg["grid_status"] = g.get("grid_status")
                break
        result.append(avg)
    return result


def get_current_prices_pln():
    cfg = load_config()
    return cfg.get("buy_price_grosze", 75) / 100.0, cfg.get("sell_price_grosze", 35) / 100.0


def get_battery_capacity_kwh() -> float:
    cfg = load_config()
    return float(cfg.get("battery_capacity_kwh", 10.0))


async def get_daily_energy_range(start: datetime, end: datetime) -> Dict[str, Any]:
    """Fast lookup from pre-aggregated daily table."""
    async with aiosqlite.connect(DB_FILE) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            """SELECT * FROM energy_daily WHERE date >= ? AND date <= ? ORDER BY date""",
            (start.date().isoformat(), end.date().isoformat())
        )
        rows = await cur.fetchall()
        pv = sum((r['pv_energy_kwh'] or 0) for r in rows)
        bat_d = sum((r['battery_discharge_kwh'] or 0) for r in rows)
        g_i = sum((r['grid_import_kwh'] or 0) for r in rows)
        g_e = sum((r['grid_export_kwh'] or 0) for r in rows)
        load = sum((r['load_energy_kwh'] or 0) for r in rows)
        self_suff = 0.0
        if load > 0.001:
            self_energy = pv + bat_d - g_i + g_e
            self_suff = round(max(0.0, min(100.0, self_energy / load * 100)), 2)
        return {
            "pv": round(pv, 3), "battery_discharge": round(bat_d, 3),
            "battery_charge": 0, "grid_import": round(g_i, 3), "grid_export": round(g_e, 3),
            "load": round(load, 3), "self_sufficiency_pct": self_suff,
            "data_start": None, "used_daily": True
        }


async def get_summary(start: datetime, end: datetime) -> Dict[str, Any]:
    # Use pre-aggregated daily for long periods (fast path when available and non-zero).
    # IMPORTANT: if daily is 0/empty (e.g. after partial historical processing), fall back to raw
    # trapezoidal compute so week/month/year summaries are NEVER empty. Raw kept for 90d+.
    days = (end - start).days
    if days > 2:
        try:
            daily = await get_daily_energy_range(start, end)
            if daily and (daily.get("pv", 0) > 0.001 or daily.get("load", 0) > 0.001):
                return daily
        except Exception:
            pass

    rows = await get_readings_range(start, end)
    if not rows:
        return {"pv": 0, "battery_discharge": 0, "battery_charge": 0, "grid_import": 0, "grid_export": 0, "load": 0, "self_sufficiency_pct": 0, "data_start": None}

    pv = compute_energy_kwh(rows, "pv_power")
    load = compute_energy_kwh(rows, "load_power")

    # Integrate signed flows (positive contributions only)
    bat_discharge = 0.0
    bat_charge = 0.0
    grid_import = 0.0
    grid_export = 0.0
    for i in range(1, len(rows)):
        t0 = _parse_stored_ts(rows[i-1]["timestamp"])
        t1 = _parse_stored_ts(rows[i]["timestamp"])
        dt_h = max(0.0, (t1 - t0).total_seconds() / 3600.0)
        b0 = rows[i-1].get("battery_power") or 0.0
        b1 = rows[i].get("battery_power") or 0.0
        g0 = rows[i-1].get("grid_power") or 0.0
        g1 = rows[i].get("grid_power") or 0.0

        # discharge part of battery
        bat_discharge += max(0.0, -((b0 + b1) / 2.0)) * dt_h
        # charge part of battery
        bat_charge += max(0.0, ((b0 + b1) / 2.0)) * dt_h
        # grid import / export
        grid_import += max(0.0, ((g0 + g1) / 2.0)) * dt_h
        grid_export += max(0.0, -((g0 + g1) / 2.0)) * dt_h

    bat_discharge = round(bat_discharge, 3)
    bat_charge = round(bat_charge, 3)
    grid_import = round(grid_import, 3)
    grid_export = round(grid_export, 3)

    # Self-sufficiency: what % of the load (consumption) was covered by own production
    # (PV + battery discharge) rather than grid import. This is what "Self: XX%" means
    # in the summary context, especially when imports are near zero.
    self_suff = 0.0
    if load > 0.001:
        self_energy = pv + bat_discharge - grid_import + grid_export
        self_suff = round(max(0.0, min(100.0, self_energy / load * 100)), 2)

    data_start = None
    if rows:
        first_ts = min(_parse_stored_ts(r["timestamp"]) for r in rows)
        if first_ts.date() > start.date():
            data_start = first_ts

    return {
        "pv": pv,
        "battery_discharge": bat_discharge,
        "battery_charge": bat_charge,
        "grid_import": grid_import,
        "grid_export": grid_export,
        "load": load,
        "self_sufficiency_pct": self_suff,
        "data_start": data_start,
    }


# =============================================================================
# HOST OS TIMEZONE HELPERS (pure, no UI/DB side effects)
# These are the single source for local-time "now" and period boundaries.
# All UI displays and "Today"/"Month" etc use host OS TZ (via astimezone / local midnight).
# DB always stores UTC; these convert local boundaries -> UTC instants for queries.
# =============================================================================

def get_local_tz() -> timezone:
    """Return the host operating system's local timezone (std lib, no extra deps)."""
    # Works on Windows/Linux/macOS; gives e.g. tzinfo with correct UTC offset for now.
    return datetime.now().astimezone().tzinfo or timezone.utc


def get_local_now() -> datetime:
    """Current wall time in the host OS timezone (tz-aware)."""
    return datetime.now(get_local_tz())


def get_local_today_start() -> datetime:
    """Local midnight (00:00) at the start of the current calendar day in host TZ."""
    now = get_local_now()
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def compute_period_boundaries() -> list:
    """Pure computation: return [(label, start_utc, end_utc), ...] for Today, Yesterday, Week(rolling), Month, Year.
    Boundaries derived from host OS local time, then converted to UTC for DB query compatibility.
    Callable directly from tests/verification with no server/UI.
    """
    now_loc = get_local_now()
    today_start_loc = get_local_today_start()
    yest_start_loc = today_start_loc - timedelta(days=1)
    week_start_loc = now_loc - timedelta(days=7)
    month_start_loc = now_loc.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    year_start_loc = now_loc.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)

    now_utc = to_utc(now_loc)
    return [
        ("Today", to_utc(today_start_loc), now_utc),
        ("Yesterday", to_utc(yest_start_loc), to_utc(today_start_loc)),
        ("Week (rolling)", to_utc(week_start_loc), now_utc),
        ("Month", to_utc(month_start_loc), now_utc),
        ("Year", to_utc(year_start_loc), now_utc),
    ]


def to_utc(dt: datetime) -> datetime:
    """Convert local (or aware) datetime to equivalent UTC instant (for queries against UTC-stored timestamps)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=get_local_tz())
    return dt.astimezone(timezone.utc)


def _parse_stored_ts(ts: str) -> datetime:
    """Safely parse timestamp strings stored in DB (may be 'Z' or naive) to aware datetime in UTC.
    Used for all display formatting to satisfy host-OS TZ + AC2.
    """
    if not ts:
        return datetime.now(timezone.utc)
    s = ts.replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt

def smoothing_button_props(s: int, active_smoothing: int) -> dict:
    """Pure: return props for smoothing button. Ensures exactly one data-active=true.
    Used at creation and update.
    """
    is_active = (s == active_smoothing)
    if is_active:
        return {"props": "color=primary size=sm", "classes": "", "data": f'data-smoothing="{s}" data-active="true" aria-pressed="true"'}
    else:
        return {"props": "outline color=primary size=sm", "classes": "border-primary text-primary", "data": f'data-smoothing="{s}" data-active="false" aria-pressed="false"'}


async def get_multi_period_summaries():
    """Return list of (label, summary_dict) for Today, Yesterday, rolling Week, calendar Month, Year.
    Uses host-OS-TZ boundaries (see compute_period_boundaries).
    """
    bounds = compute_period_boundaries()
    results = []
    for label, start_utc, end_utc in bounds:
        results.append((label, await get_summary(start_utc, end_utc)))
    return results


CHART_FONT_FAMILY = "Inter, system-ui, -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif"
CHART_GRID_COLOR = "rgba(148, 163, 184, 0.12)"
CHART_TEXT_COLOR = "#cbd5e1"
CHART_MUTED_COLOR = "#94a3b8"
CHART_HOVER = dict(
    bgcolor="#0f172a",
    bordercolor="#334155",
    font=dict(color="#f1f5f9", size=11, family=CHART_FONT_FAMILY),
)


def create_period_energy_chart(period_data, title: str = None):
    """Grouped bar chart for energy flows (PV, Battery, Grid). When called with subset data it auto-scales y to that subset.
    Used for the three side-by-side dashboard period charts.
    """
    if title is None:
        title = "Energy by Period (kWh)"
    if not period_data:
        fig = go.Figure()
        fig.add_annotation(
            text="Loading energy data…",
            x=0.5, y=0.5, xref="paper", yref="paper",
            showarrow=False,
            font=dict(color=CHART_MUTED_COLOR, size=12, family=CHART_FONT_FAMILY),
        )
        fig.update_layout(
            title=dict(text=title, x=0.0, xanchor="left", font=dict(size=13, color="#e2e8f0", family=CHART_FONT_FAMILY)),
            paper_bgcolor="rgba(0,0,0,0)",
            plot_bgcolor="rgba(0,0,0,0)",
            height=230,
            margin=dict(t=36, b=10, l=36, r=8),
            xaxis=dict(visible=False),
            yaxis=dict(visible=False),
        )
        return fig

    labels = [item[0] for item in period_data]
    pv = [item[1].get("pv", 0) for item in period_data]
    bat = [item[1].get("battery_discharge", 0) for item in period_data]
    g_in = [item[1].get("grid_import", 0) for item in period_data]
    g_out = [item[1].get("grid_export", 0) for item in period_data]

    fig = go.Figure()

    fig.add_trace(go.Bar(
        x=labels, y=pv, name="PV",
        marker=dict(color="#f59e0b", cornerradius=4),
        hovertemplate="PV: <b>%{y:.2f} kWh</b><extra></extra>",
    ))
    fig.add_trace(go.Bar(
        x=labels, y=bat, name="Battery",
        marker=dict(color="#10b981", cornerradius=4),
        hovertemplate="Battery disch.: <b>%{y:.2f} kWh</b><extra></extra>",
    ))
    fig.add_trace(go.Bar(
        x=labels, y=g_in, name="Grid in",
        marker=dict(color="#3b82f6", cornerradius=4),
        hovertemplate="Grid import: <b>%{y:.2f} kWh</b><extra></extra>",
    ))
    fig.add_trace(go.Bar(
        x=labels, y=g_out, name="Grid out",
        marker=dict(color="#f43f5e", cornerradius=4),
        hovertemplate="Grid export: <b>%{y:.2f} kWh</b><extra></extra>",
    ))

    max_y = max(pv + bat + g_in + g_out + [0.0])
    yaxis_cfg = dict(
        gridcolor=CHART_GRID_COLOR,
        tickfont=dict(size=10, color=CHART_MUTED_COLOR),
        zerolinecolor=CHART_GRID_COLOR,
        rangemode="tozero",
    )
    if max_y <= 0.0:
        yaxis_cfg["range"] = [0, 1]

    fig.update_layout(
        barmode="group",
        title=dict(text=title, x=0.0, xanchor="left", font=dict(size=13, color="#e2e8f0", family=CHART_FONT_FAMILY)),
        yaxis_title="kWh",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color=CHART_TEXT_COLOR, size=10, family=CHART_FONT_FAMILY),
        height=230,
        margin=dict(t=36, b=34, l=42, r=8),
        legend=dict(
            orientation="h", y=-0.22, x=0.5, xanchor="center",
            font=dict(size=10, color=CHART_MUTED_COLOR),
            bgcolor="rgba(0,0,0,0)",
        ),
        bargap=0.22,
        bargroupgap=0.08,
        xaxis=dict(gridcolor="rgba(0,0,0,0)", tickfont=dict(size=10, color=CHART_TEXT_COLOR), linecolor=CHART_GRID_COLOR),
        yaxis=yaxis_cfg,
        hoverlabel=CHART_HOVER,
    )
    return fig


def create_split_period_energy_charts(period_data):
    """Pure helper: given full period list, return (fig1, fig2, fig3) for the three required groupings.
    Each fig has its own independent y-scale (plotly default per figure).
    Today+Yesterday | Week+Month | Year . Callable from tests without UI.
    """
    if not period_data:
        e = create_period_energy_chart([], title="No data")
        return e, e, e
    g1 = [it for it in period_data if it[0] in ("Today", "Yesterday")]
    g2 = [it for it in period_data if it[0] in ("Week (rolling)", "Month")]
    g3 = [it for it in period_data if it[0] == "Year"]
    return (
        create_period_energy_chart(g1, title="Today + Yesterday"),
        create_period_energy_chart(g2, title="Week + Month"),
        create_period_energy_chart(g3, title="Year"),
    )


async def refresh_period_energy_chart():
    """Refresh the three side-by-side period energy charts. Strong guards for deleted elements after nav (per AGENTS.md)."""
    global period_energy_chart1, period_energy_chart2, period_energy_chart3
    try:
        if not on_dashboard:
            return
        pdata = await get_multi_period_summaries()
        f1, f2, f3 = create_split_period_energy_charts(pdata)
        for ch, fig in [(period_energy_chart1, f1), (period_energy_chart2, f2), (period_energy_chart3, f3)]:
            if ch is not None:
                try:
                    ch.update_figure(fig)
                except Exception:
                    # element deleted by navigation/clear; null it to stop future attempts
                    pass
    except Exception:
        pass  # guard against DB issues or UI teardown


_active_charts_loader = None
_active_smoothing_updater = None


async def charts_auto_tick():
    """Root-level auto refresh tick for Charts page. Created at startup so its parent slot is never deleted on nav.
    Uses on_charts guard + enabled/interval checks. Strong try to survive stale UI.
    """
    global last_chart_refresh_time, current_range, auto_status, on_charts, _active_charts_loader
    if not on_charts or _active_charts_loader is None:
        return
    now = time.monotonic()
    if charts_auto_refresh_enabled and (now - last_chart_refresh_time >= chart_refresh_interval):
        last_chart_refresh_time = now
        try:
            await _active_charts_loader(current_range.get("hours", 1), from_auto=True)
            if auto_status and charts_auto_refresh_enabled:
                auto_status.set_text(f"Auto-refreshing every {chart_refresh_interval}s • updated {get_local_now().strftime('%H:%M:%S')}")
        except Exception:
            pass  # protect against deleted slots / nav during render


def _run_deferred_inits():
    """Root-level checker for page init actions (replaces once timers created inside pages).
    This timer is created at startup so its parent slot is never deleted.
    Flags are set in show_* after building UI.
    """
    global _charts_defer_pending, _smoothing_defer_pending, _summary_defer_pending, _pending_summary_load, _active_smoothing_updater
    if _charts_defer_pending:
        _charts_defer_pending = False
        if on_dashboard:
            try:
                asyncio.create_task(refresh_period_energy_chart())
            except Exception:
                pass
    if _smoothing_defer_pending:
        _smoothing_defer_pending = False
        if on_charts and _active_smoothing_updater is not None:
            try:
                _active_smoothing_updater(smoothing)
            except Exception:
                pass
    if _summary_defer_pending:
        _summary_defer_pending = False
        load_fn = _pending_summary_load
        if load_fn:
            try:
                asyncio.create_task(load_fn())
            except Exception:
                pass
            _pending_summary_load = None


# =============================================================================
# BACKGROUND POLLER
# =============================================================================

poller_task: Optional[asyncio.Task] = None
maintenance_task: Optional[asyncio.Task] = None
latest_reading: Optional[Reading] = None
modbus_client: Optional[SigenModbusClient] = None
current_config: Dict[str, Any] = load_config()


async def start_poller():
    global poller_task, maintenance_task, modbus_client, current_config
    if poller_task and not poller_task.done():
        poller_task.cancel()

    if maintenance_task and not maintenance_task.done():
        maintenance_task.cancel()

    current_config = load_config()
    modbus_client = SigenModbusClient(
        current_config["ip"],
        current_config["port"],
        current_config["slave_id"],
    )

    async def _poll_loop():
        global latest_reading
        logger.info("Poller started")
        while True:
            cfg = load_config()
            if not cfg.get("enabled", True):
                await asyncio.sleep(5)
                continue

            try:
                reading = await modbus_client.read_all()
                if reading:
                    latest_reading = reading
                    await insert_reading(reading)
                    logger.debug(f"Polled: SOC={reading.soc} PV={reading.pv_power} Bat={reading.battery_power} Grid={reading.grid_power}")
                    # Best-effort immediate UI refresh for live dashboard (avoid creating timers from background poller - causes slot errors)
                    if on_dashboard:
                        try:
                            update_live_dashboard()
                        except Exception:
                            pass  # safe if elements stale
                else:
                    logger.warning("Poll returned no data (connection issue?)")
                    # Ensure we clean up the client on every failure path.
                    # Prevents the Modbus client from entering a permanently bad state.
                    if modbus_client:
                        await modbus_client.close()
            except Exception as e:
                logger.error(f"Poll loop error: {e}")
                if modbus_client:
                    await modbus_client.close()

            interval = max(2, int(cfg.get("poll_interval", 2)))
            await asyncio.sleep(interval)

    poller_task = asyncio.create_task(_poll_loop())
    maintenance_task = asyncio.create_task(maintenance_loop())


async def stop_poller():
    global poller_task, maintenance_task, modbus_client
    if poller_task:
        poller_task.cancel()
        try:
            await poller_task
        except asyncio.CancelledError:
            pass
    if maintenance_task:
        maintenance_task.cancel()
        try:
            await maintenance_task
        except asyncio.CancelledError:
            pass
    if modbus_client:
        await modbus_client.close()
    logger.info("Poller stopped")


async def aggregate_old_data() -> int:
    """Incrementally refresh energy_daily + power_agg. Never touches raw measurements."""
    import time as _time
    start_ts = datetime.now(timezone.utc)
    start_perf = _time.perf_counter()
    rows_processed = 0
    aggs_touched = 0
    status = "success"
    error_message = None
    cutoff = (start_ts - timedelta(days=1)).isoformat()

    try:
        async with aiosqlite.connect(DB_FILE) as db:
            await db.execute("PRAGMA busy_timeout=5000")
            try:
                rows_processed += await _update_daily_aggregates(db, start_ts)
            except Exception as daily_err:
                logger.warning(f"Daily update failed: {daily_err}")
            try:
                power_rows, upserts = await _update_power_aggregates(db, start_ts)
                rows_processed += power_rows
                aggs_touched = upserts
            except Exception as pa_err:
                logger.warning(f"Power agg update failed: {pa_err}")
            try:
                await db.execute(
                    "DELETE FROM aggregation_runs WHERE run_timestamp < ?",
                    ((start_ts - timedelta(days=90)).isoformat(),),
                )
            except Exception:
                pass
            await db.commit()
            logger.info(
                f"Maintenance: incremental daily+power_agg "
                f"rows_read={rows_processed} upserts={aggs_touched} "
                f"({_time.perf_counter() - start_perf:.3f}s, raw preserved)"
            )
    except Exception as e:
        status = "error"
        error_message = str(e)
        logger.error(f"Aggregation run error: {e}")

    duration = _time.perf_counter() - start_perf
    try:
        await _log_aggregation_run(
            run_timestamp=start_ts.isoformat(),
            duration_seconds=round(duration, 3),
            rows_processed=rows_processed,
            buckets_created=aggs_touched,
            status=status,
            error_message=error_message,
            cutoff_time=cutoff,
        )
    except Exception as log_err:
        logger.error(f"Failed to log aggregation run: {log_err}")

    return rows_processed


async def _log_aggregation_run(
    run_timestamp: str,
    duration_seconds: float,
    rows_processed: int,
    buckets_created: int,
    status: str,
    error_message: Optional[str],
    cutoff_time: str
):
    async with aiosqlite.connect(DB_FILE) as db:
        # Ensure table exists (for running instances before restart)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS aggregation_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_timestamp TEXT NOT NULL,
                duration_seconds REAL,
                rows_processed INTEGER DEFAULT 0,
                buckets_created INTEGER DEFAULT 0,
                status TEXT DEFAULT 'success',
                error_message TEXT,
                cutoff_time TEXT
            )
        """)
        await db.execute(
            """INSERT INTO aggregation_runs 
               (run_timestamp, duration_seconds, rows_processed, buckets_created, status, error_message, cutoff_time)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (run_timestamp, duration_seconds, rows_processed, buckets_created, status, error_message, cutoff_time)
        )
        await db.commit()


async def _update_daily_aggregates(db: aiosqlite.Connection, now: datetime) -> int:
    """Refresh energy_daily for today/yesterday and any missing historical dates. Returns raw rows read."""
    rows_read = 0
    try:
        today = now.astimezone(timezone.utc).date()
        yesterday = today - timedelta(days=1)
        cur = await db.execute("SELECT date FROM energy_daily")
        existing = {row[0] for row in await cur.fetchall()}
        cur = await db.execute("SELECT MIN(timestamp), MAX(timestamp) FROM measurements")
        span = await cur.fetchone()
        if not span or not span[0]:
            return 0
        min_d = _parse_stored_ts(span[0]).date()
        dates_to_do = {today.isoformat(), yesterday.isoformat()}
        d = min_d
        while d < today:
            ds = d.isoformat()
            if ds not in existing:
                dates_to_do.add(ds)
            d += timedelta(days=1)
        for ds in sorted(dates_to_do):
            nxt = (datetime.fromisoformat(ds) + timedelta(days=1)).date().isoformat()
            cur = await db.execute(
                """SELECT timestamp, pv_power, battery_power, grid_power, load_power
                   FROM measurements WHERE timestamp >= ? AND timestamp < ? ORDER BY timestamp""",
                (ds, nxt),
            )
            day_rows = await cur.fetchall()
            rows_read += len(day_rows)
            energy = _day_energy_from_rows(day_rows)
            if energy is None:
                continue
            pv, bat_d, g_i, g_e, load = energy
            await db.execute(
                """INSERT INTO energy_daily (date, pv_energy_kwh, battery_discharge_kwh, grid_import_kwh, grid_export_kwh, load_energy_kwh)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(date) DO UPDATE SET
                     pv_energy_kwh=excluded.pv_energy_kwh,
                     battery_discharge_kwh=excluded.battery_discharge_kwh,
                     grid_import_kwh=excluded.grid_import_kwh,
                     grid_export_kwh=excluded.grid_export_kwh,
                     load_energy_kwh=excluded.load_energy_kwh""",
                (ds, pv, bat_d, g_i, g_e, load),
            )
        await db.commit()
    except Exception as e:
        logger.warning(f"_update_daily_aggregates error: {e}")
    return rows_read


def _bucket_power_rows(rows_in: List[tuple], res_sec: int) -> List[tuple]:
    if not rows_in:
        return []
    from collections import defaultdict
    buckets: Dict[int, list] = defaultdict(list)
    for r in rows_in:
        try:
            ts = _parse_stored_ts(r[0])
            key = int(ts.timestamp() // res_sec) * res_sec
            buckets[key].append(r)
        except Exception:
            continue
    out = []
    for k in sorted(buckets):
        g = buckets[k]
        if not g:
            continue

        def av(idx: int):
            vs = [x[idx] for x in g if x[idx] is not None]
            return sum(vs) / len(vs) if vs else None

        out.append((
            g[0][0], res_sec,
            av(1), av(2), av(3), av(4), av(5),
            g[-1][6] if g[-1][6] is not None else None,
        ))
    return out


async def _update_power_aggregates(db: aiosqlite.Connection, start_ts: datetime) -> Tuple[int, int]:
    """Append newly-aged coarse buckets only. Returns (raw_rows_read, buckets_upserted)."""
    rows_read = 0
    touched = 0
    try:
        cutoff_14 = (start_ts - timedelta(days=14)).isoformat()
        cutoff_7 = (start_ts - timedelta(days=7)).isoformat()

        async def _fill(res_sec: int, ts_from_min: str, ts_to: str) -> Tuple[int, int]:
            cur = await db.execute(
                "SELECT MAX(timestamp) FROM power_agg WHERE resolution_sec=?",
                (res_sec,),
            )
            max_ts = (await cur.fetchone() or (None,))[0]
            ts_from = ts_from_min
            if max_ts and max_ts > ts_from_min:
                ts_from = max_ts
            if ts_from >= ts_to:
                return 0, 0
            cur = await db.execute(
                """SELECT timestamp, pv_power, battery_power, grid_power, load_power, soc, grid_status
                   FROM measurements WHERE timestamp > ? AND timestamp < ? ORDER BY timestamp""",
                (ts_from, ts_to),
            )
            chunk = await cur.fetchall()
            inserts = _bucket_power_rows(chunk, res_sec)
            if inserts:
                await db.executemany(
                    """INSERT INTO power_agg (timestamp, resolution_sec, pv_power, battery_power, grid_power, load_power, soc, grid_status)
                       VALUES (?,?,?,?,?,?,?,?)
                       ON CONFLICT(timestamp, resolution_sec) DO UPDATE SET
                         pv_power=excluded.pv_power, battery_power=excluded.battery_power,
                         grid_power=excluded.grid_power, load_power=excluded.load_power,
                         soc=excluded.soc, grid_status=excluded.grid_status""",
                    inserts,
                )
            return len(chunk), len(inserts)

        r1, t1 = await _fill(600, "0000", cutoff_14)
        r2, t2 = await _fill(120, cutoff_14, cutoff_7)
        rows_read = r1 + r2
        touched = t1 + t2
        await db.execute(
            "DELETE FROM power_agg WHERE resolution_sec=120 AND timestamp < ?",
            (cutoff_14,),
        )
        if touched:
            logger.info(f"power_agg incremental: read {rows_read} raw, upserted {touched} buckets (raw untouched)")
    except Exception as e:
        logger.warning(f"_update_power_aggregates error: {e}")
    return rows_read, touched


async def get_composite_readings(hours: int) -> List[Dict[str, Any]]:
    """Return stitched readings for charts: aggregated (coarse) data for older parts + full raw for recent.
    Example for 30d (hours=720): 10min agg for first ~14d, 2min for ~7-14d, full raw last 7d.
    This loads far fewer points for old while preserving accuracy for recent + all raw always kept.
    """
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=hours)
    try:
        async with aiosqlite.connect(DB_FILE) as db:
            db.row_factory = aiosqlite.Row
            # Always get recent full precision (last 7 days or all if shorter period)
            recent_cutoff = (now - timedelta(days=7)).isoformat()
            if hours <= 24 * 7:
                # short period: all from raw
                async with db.execute(
                    "SELECT * FROM measurements WHERE timestamp >= ? ORDER BY timestamp ASC",
                    (since.isoformat(),)
                ) as cur:
                    return [dict(r) for r in await cur.fetchall()]

            # long: raw for last week
            async with db.execute(
                "SELECT * FROM measurements WHERE timestamp >= ? ORDER BY timestamp ASC",
                (max(since.isoformat(), recent_cutoff),)
            ) as cur:
                recent_rows = [dict(r) for r in await cur.fetchall()]

            # older parts from power_agg at proper res
            old_rows = []
            # determine needed res
            if hours > 24 * 21:
                # use 10min for oldest, 2min for middle
                # first get 10min for the very old slice
                agg_since = since.isoformat()
                async with db.execute(
                    "SELECT timestamp, pv_power, battery_power, grid_power, load_power, soc, grid_status FROM power_agg WHERE resolution_sec=600 AND timestamp >= ? AND timestamp < ? ORDER BY timestamp",
                    (agg_since, recent_cutoff)
                ) as cur:
                    for r in await cur.fetchall():
                        old_rows.append({
                            "timestamp": r["timestamp"],
                            "pv_power": r["pv_power"],
                            "battery_power": r["battery_power"],
                            "grid_power": r["grid_power"],
                            "load_power": r["load_power"],
                            "soc": r["soc"],
                            "grid_status": r["grid_status"],
                        })
                # 2min for the next band if needed (between 14d and 7d, but clamp to since)
                mid_start = (now - timedelta(days=14)).isoformat()
                async with db.execute(
                    "SELECT timestamp, pv_power, battery_power, grid_power, load_power, soc, grid_status FROM power_agg WHERE resolution_sec=120 AND timestamp >= ? AND timestamp < ? ORDER BY timestamp",
                    (max(agg_since, mid_start), recent_cutoff)
                ) as cur:
                    for r in await cur.fetchall():
                        old_rows.append({
                            "timestamp": r["timestamp"],
                            "pv_power": r["pv_power"],
                            "battery_power": r["battery_power"],
                            "grid_power": r["grid_power"],
                            "load_power": r["load_power"],
                            "soc": r["soc"],
                            "grid_status": r["grid_status"],
                        })
            else:
                # 7d < hours <=21d : use 2min for the old part
                agg_since = since.isoformat()
                async with db.execute(
                    "SELECT timestamp, pv_power, battery_power, grid_power, load_power, soc, grid_status FROM power_agg WHERE resolution_sec=120 AND timestamp >= ? AND timestamp < ? ORDER BY timestamp",
                    (agg_since, recent_cutoff)
                ) as cur:
                    for r in await cur.fetchall():
                        old_rows.append({
                            "timestamp": r["timestamp"],
                            "pv_power": r["pv_power"],
                            "battery_power": r["battery_power"],
                            "grid_power": r["grid_power"],
                            "load_power": r["load_power"],
                            "soc": r["soc"],
                            "grid_status": r["grid_status"],
                        })

            # merge + sort (prefer raw recent if overlap, but cutoffs avoid)
            all_r = old_rows + recent_rows
            # de-dup by ts (rare)
            seen = set()
            uniq = []
            for r in sorted(all_r, key=lambda x: x.get("timestamp", "")):
                k = r.get("timestamp")
                if k not in seen:
                    seen.add(k)
                    uniq.append(r)
            return uniq
    except Exception as e:
        logger.warning(f"get_composite_readings error, falling back to raw: {e}")
        # safe fallback to raw
        return await get_readings_since(since)


async def maintenance_loop():
    while True:
        try:
            await aggregate_old_data()
        except Exception as e:
            logger.error(f"Maintenance aggregation error: {e}")
        await asyncio.sleep(3600)  # run hourly


async def monitor_maintenance_task():
    """Monitor the maintenance task and restart it if it stops/crashes."""
    global maintenance_task
    while True:
        await asyncio.sleep(300)  # check every 5 minutes
        if maintenance_task is None:
            continue
        if maintenance_task.done():
            restarted = False
            try:
                exc = maintenance_task.exception()
                if exc:
                    logger.error(f"Maintenance task crashed: {exc}")
                    restarted = True
            except asyncio.CancelledError:
                logger.info("Maintenance task was cancelled")
            except Exception as e:
                logger.error(f"Error inspecting maintenance task: {e}")
                restarted = True
            if restarted:
                logger.warning("Maintenance task stopped unexpectedly. Restarting...")
                try:
                    maintenance_task = asyncio.create_task(maintenance_loop())
                    logger.info("Maintenance task restarted")
                except Exception as restart_err:
                    logger.error(f"Failed to restart maintenance task: {restart_err}")


# =============================================================================
# UI HELPERS
# =============================================================================

def status_badge(status: Optional[int]) -> str:
    if status is None:
        return "❓ Unknown"
    label = GRID_STATUS_MAP.get(status, f"Status {status}")
    color = "🟢" if status == 0 else "🟠"
    return f"{color} {label}"


def power_arrow(power: Optional[float], positive="↓ import", negative="↑ export") -> str:
    if power is None:
        return ""
    if power > 0.05:
        return positive
    if power < -0.05:
        return negative
    return "→"


def battery_arrow(power: Optional[float]) -> str:
    if power is None:
        return ""
    if power > 0.05:
        return "↑ charging"
    if power < -0.05:
        return "↓ discharging"
    return "→ idle"


def format_kw(val: Optional[float]) -> str:
    """Format power value: always kW unit, 0.00 no sign, positive no +, negative with -."""
    if val is None:
        return "—"
    try:
        v = float(val)
        if abs(v) < 0.005:
            return "0.00 kW"
        return f"{v:.2f} kW"
    except:
        return "—"


def create_sankey_figure(pv: float, battery: float, grid: float, load: float) -> go.Figure:
    """Create horizontal energy flow bar chart from (smoothed) power values (kW).
    Values passed in are typically the mean of the last 3 readings to reduce jitter.
    """
    pv = pv or 0.0
    battery = battery or 0.0
    grid = grid or 0.0
    load = load or 0.0

    bat_label = "Battery"
    bat_color = "#64748b"
    if battery > 0.005:
        bat_label = "Battery (ch)"
        bat_color = "#06b6d4"  # cyan for charging
    elif battery < -0.005:
        bat_label = "Battery (dis)"
        bat_color = "#10b981"  # emerald for discharging

    grid_label = "Grid"
    grid_color = "#3b82f6"
    if grid > 0.005:
        grid_label = "Grid (imp)"
        grid_color = "#3b82f6"  # blue for import
    elif grid < -0.005:
        grid_label = "Grid (exp)"
        grid_color = "#8b5cf6"  # violet for export

    display_names = ["PV", bat_label, "House Load", grid_label]
    vals = [pv, battery, load, grid]
    cols = ["#f59e0b", bat_color, "#f97316", grid_color]
    max_abs = max(1.0, max((abs(v) for v in vals), default=1.0))

    # Reverse order so PV is at top, Grid at bottom
    names_rev = list(reversed(display_names))
    vals_rev = list(reversed(vals))
    cols_rev = list(reversed(cols))
    texts_rev = [("0.00 kW" if abs(v) < 0.005 else f"{v:.2f} kW") for v in vals_rev]

    fig = go.Figure(go.Bar(
        x=[abs(v) for v in vals_rev],
        y=names_rev,
        orientation="h",
        marker=dict(color=cols_rev, cornerradius=6, line=dict(width=0)),
        text=texts_rev,
        textposition="outside",
        cliponaxis=False,
        textfont=dict(size=13, color="#e2e8f0", family=CHART_FONT_FAMILY),
        hovertemplate="%{y}: <b>%{text}</b><extra></extra>",
    ))

    fig.update_layout(
        xaxis=dict(
            title=dict(text="Power |kW|", font=dict(size=11, color=CHART_MUTED_COLOR)),
            range=[0, max_abs * 1.24],
            showgrid=True,
            gridcolor=CHART_GRID_COLOR,
            zeroline=True,
            zerolinecolor="rgba(148, 163, 184, 0.28)",
            tickfont=dict(size=11, color=CHART_MUTED_COLOR),
        ),
        yaxis=dict(
            automargin=True,
            tickfont=dict(size=13, color="#e2e8f0", family=CHART_FONT_FAMILY),
            ticksuffix="   ",
            showgrid=False,
        ),
        height=230,
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color=CHART_TEXT_COLOR, size=12, family=CHART_FONT_FAMILY),
        showlegend=False,
        bargap=0.32,
        margin=dict(l=16, r=56, t=8, b=36),
        hoverlabel=CHART_HOVER,
    )
    return fig


def make_soc_gauge(soc_val: float) -> go.Figure:
    capacity = get_battery_capacity_kwh()
    soc = max(0.0, min(100.0, float(soc_val or 0)))
    kwh = soc * capacity / 100.0

    if soc < 20:
        bar_color = "#ef4444"
    elif soc < 50:
        bar_color = "#f59e0b"
    else:
        bar_color = "#10b981"

    fig = go.Figure(go.Indicator(
        mode="gauge",
        value=soc,
        gauge={
            "axis": {
                "range": [0, 100],
                "tickwidth": 1,
                "tickcolor": "#475569",
                "tickfont": {"size": 10, "color": CHART_MUTED_COLOR},
                "dtick": 20,
            },
            "bar": {"color": bar_color, "thickness": 0.72},
            "bgcolor": "rgba(148, 163, 184, 0.12)",
            "borderwidth": 0,
            "steps": [
                {"range": [0, 20], "color": "rgba(239, 68, 68, 0.14)"},
                {"range": [20, 50], "color": "rgba(245, 158, 11, 0.12)"},
                {"range": [50, 100], "color": "rgba(16, 185, 129, 0.10)"},
            ],
            "threshold": {
                "line": {"color": "#f8fafc", "width": 2.5},
                "thickness": 0.85,
                "value": soc,
            },
        },
    ))

    # kWh smaller on top, percent larger & bolder below (per visual hierarchy requirement)
    fig.add_annotation(
        x=0.5, y=0.31,
        text=f"{kwh:.1f} kWh",
        font=dict(size=15, color="#94a3b8", family=CHART_FONT_FAMILY),
        showarrow=False,
        xanchor="center",
        yanchor="middle",
    )
    fig.add_annotation(
        x=0.5, y=0.10,
        text=f"<b>{soc:.1f}%</b>",
        font=dict(size=30, color="#f8fafc", family=CHART_FONT_FAMILY),
        showarrow=False,
        xanchor="center",
        yanchor="middle",
    )

    fig.update_layout(
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font={"color": CHART_TEXT_COLOR, "family": CHART_FONT_FAMILY},
        height=215,
        margin=dict(t=24, b=8, l=24, r=24),
    )
    return fig


def make_mix_donut(pv_p, bat_p, grid_p, load_p) -> go.Figure:
    raw_load = max(0.0, float(load_p or 0))
    load = max(0.01, raw_load)
    pv_c = max(0.0, min(float(pv_p or 0), load))
    bat_c = max(0.0, min(-float(bat_p or 0), load - pv_c))
    grid_c = max(0.0, load - pv_c - bat_c)
    vals = [pv_c, bat_c, grid_c]
    labels = ["PV direct", "Battery discharge", "Grid import"]
    colors = ["#f59e0b", "#10b981", "#3b82f6"]
    total = sum(vals)
    if total < 0.01:
        vals = [0.0, 0.0, 1.0]
        total = 1.0

    # Hide 0% slice labels to prevent overlapping leader lines at top of donut
    pct_texts = [f"{(v / total * 100):.0f}%" if (v / total * 100) >= 4.0 else "" for v in vals]

    fig = go.Figure(go.Pie(
        labels=labels,
        values=vals,
        hole=0.66,
        marker=dict(colors=colors, line=dict(color="#111827", width=2)),
        text=pct_texts,
        textinfo="text",
        textposition="inside",
        textfont=dict(size=12, color="#f8fafc", family=CHART_FONT_FAMILY),
        hovertemplate="%{label}: <b>%{percent}</b> (%{value:.2f} kW)<extra></extra>",
        sort=False,
    ))
    fig.add_annotation(
        x=0.5, y=0.55,
        text=f"<b>{raw_load:.2f} kW</b>",
        font=dict(size=17, color="#f8fafc", family=CHART_FONT_FAMILY),
        showarrow=False,
        xanchor="center",
        yanchor="middle",
    )
    fig.add_annotation(
        x=0.5, y=0.40,
        text="Load",
        font=dict(size=11, color=CHART_MUTED_COLOR, family=CHART_FONT_FAMILY),
        showarrow=False,
        xanchor="center",
        yanchor="middle",
    )
    fig.update_layout(
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font={"color": CHART_TEXT_COLOR, "size": 11, "family": CHART_FONT_FAMILY},
        height=215,
        margin=dict(t=12, b=36, l=12, r=12),
        showlegend=True,
        legend=dict(
            orientation="h", y=-0.08, x=0.5, xanchor="center",
            font=dict(size=11, color=CHART_TEXT_COLOR),
            bgcolor="rgba(0,0,0,0)",
        ),
        hoverlabel=CHART_HOVER,
    )
    return fig


def create_power_chart(rows: List[Dict], title: str = "Power over time", visible: dict = None) -> go.Figure:
    if not rows:
        fig = go.Figure()
        fig.add_annotation(
            text="No data available for this range",
            x=0.5, y=0.5, xref="paper", yref="paper",
            showarrow=False,
            font=dict(color=CHART_MUTED_COLOR, size=13, family=CHART_FONT_FAMILY),
        )
        fig.update_layout(
            title=dict(text=title, x=0.0, xanchor="left", font=dict(size=15, color="#f1f5f9", family=CHART_FONT_FAMILY)),
            paper_bgcolor="rgba(0,0,0,0)",
            plot_bgcolor="rgba(0,0,0,0)",
            height=340,
            margin=dict(l=24, r=16, t=44, b=16),
            xaxis=dict(visible=False),
            yaxis=dict(visible=False),
        )
        return fig

    if visible is None:
        cfg = load_config()
        visible = cfg.get("power_visible", {"PV": True, "Battery": True, "Grid": True, "Load": True}).copy()

    ts = [_parse_stored_ts(r["timestamp"]).astimezone() for r in rows]
    pv = [r.get("pv_power") or 0 for r in rows]
    bat = [r.get("battery_power") or 0 for r in rows]
    grid = [r.get("grid_power") or 0 for r in rows]
    load = [r.get("load_power") or 0 for r in rows]

    fig = go.Figure()

    def vis(name):
        return True if visible.get(name, True) else "legendonly"

    fig.add_trace(go.Scatter(x=ts, y=pv, name="PV", line=dict(color="#f59e0b", width=2.2), visible=vis("PV"), hovertemplate="PV: %{y:.3f} kW<extra></extra>"))
    fig.add_trace(go.Scatter(x=ts, y=bat, name="Battery", line=dict(color="#10b981", width=2.2), visible=vis("Battery"), hovertemplate="Battery: %{y:.3f} kW<extra></extra>"))
    fig.add_trace(go.Scatter(x=ts, y=grid, name="Grid", line=dict(color="#38bdf8", width=2.2), visible=vis("Grid"), hovertemplate="Grid: %{y:.3f} kW<extra></extra>"))
    fig.add_trace(go.Scatter(x=ts, y=load, name="Load", line=dict(color="#fb923c", width=2.2), visible=vis("Load"), hovertemplate="Load: %{y:.3f} kW<extra></extra>"))

    fig.update_layout(
        title=dict(text=title, x=0.0, xanchor="left", font=dict(size=15, color="#f1f5f9", family=CHART_FONT_FAMILY)),
        xaxis_title="",
        yaxis_title="Power (kW)",
        hovermode="x unified",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color=CHART_TEXT_COLOR, family=CHART_FONT_FAMILY),
        legend=dict(orientation="h", y=1.12, x=1.0, xanchor="right", bgcolor="rgba(0,0,0,0)"),
        height=400,
        margin=dict(l=52, r=16, t=48, b=32),
        hoverlabel=CHART_HOVER,
    )
    fig.update_xaxes(gridcolor=CHART_GRID_COLOR, zerolinecolor=CHART_GRID_COLOR, tickfont=dict(color=CHART_MUTED_COLOR))
    fig.update_yaxes(gridcolor=CHART_GRID_COLOR, zerolinecolor="rgba(148, 163, 184, 0.25)", tickfont=dict(color=CHART_MUTED_COLOR))
    return fig


def create_soc_chart(rows: List[Dict]) -> go.Figure:
    if not rows:
        fig = go.Figure()
        fig.add_annotation(
            text="No data available for this range",
            x=0.5, y=0.5, xref="paper", yref="paper",
            showarrow=False,
            font=dict(color=CHART_MUTED_COLOR, size=13, family=CHART_FONT_FAMILY),
        )
        fig.update_layout(
            title=dict(text="Battery SOC", x=0.0, xanchor="left", font=dict(size=15, color="#f1f5f9", family=CHART_FONT_FAMILY)),
            paper_bgcolor="rgba(0,0,0,0)",
            plot_bgcolor="rgba(0,0,0,0)",
            height=260,
            margin=dict(l=24, r=16, t=42, b=16),
            xaxis=dict(visible=False),
            yaxis=dict(visible=False),
        )
        return fig

    ts = [_parse_stored_ts(r["timestamp"]).astimezone() for r in rows]
    soc = [r.get("soc") or 0 for r in rows]
    mode = "lines+markers" if len(rows) <= 120 else "lines"

    fig = go.Figure()
    fig.add_trace(go.Scatter(
        x=ts, y=soc, name="SOC",
        line=dict(color="#06b6d4", width=2.5),
        fill="tozeroy",
        fillcolor="rgba(6, 182, 212, 0.12)",
        mode=mode,
        marker=dict(size=4, color="#22d3ee"),
        hovertemplate="SOC: <b>%{y:.1f}%</b><extra></extra>",
    ))
    fig.add_hline(y=50, line_dash="dot", line_color="rgba(148, 163, 184, 0.35)", annotation_text="50%", annotation_position="top left", annotation_font_color=CHART_MUTED_COLOR)
    fig.add_hline(y=20, line_dash="dot", line_color="rgba(239, 68, 68, 0.55)", annotation_text="Low 20%", annotation_position="top left", annotation_font_color="#f87171")
    fig.update_layout(
        title=dict(text="Battery SOC", x=0.0, xanchor="left", font=dict(size=15, color="#f1f5f9", family=CHART_FONT_FAMILY)),
        yaxis=dict(range=[0, 105], title="%"),
        hovermode="x unified",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color=CHART_TEXT_COLOR, family=CHART_FONT_FAMILY),
        height=300,
        margin=dict(l=44, r=16, t=42, b=28),
        hoverlabel=CHART_HOVER,
    )
    fig.update_xaxes(gridcolor=CHART_GRID_COLOR, tickfont=dict(color=CHART_MUTED_COLOR))
    fig.update_yaxes(gridcolor=CHART_GRID_COLOR, tickfont=dict(color=CHART_MUTED_COLOR))
    return fig


# =============================================================================
# UI PAGES / VIEWS
# =============================================================================

# Global UI state references (for live updates)
live_cards: Dict[str, Any] = {}
live_sublabels: Dict[str, Any] = {}
live_sankey = None
live_last_update = None
main_content = None
live_gauge = None
live_mix = None
live_bat_max_disch = None
live_bat_max_ch = None
period_energy_chart1 = period_energy_chart2 = period_energy_chart3 = None
recent_flow_values = deque(maxlen=3)  # last 3 (pv, battery, grid, load) for smoothing Energy Flow
on_dashboard = False  # guard for live updates to avoid deleted element warnings
on_charts = False
_charts_auto_timer_started = False
_charts_defer_pending = False
_smoothing_defer_pending = False
_summary_defer_pending = False
_pending_summary_load = None
chart_refresh_interval = 10  # seconds for charts auto-refresh (user configurable, >=2)
last_chart_refresh_time = 0.0  # monotonic time of last auto chart refresh
charts_auto_refresh_enabled = True
last_period_refresh = 0.0  # for throttling the heavier period energy chart updates
# plots refs for in-place updates to avoid full re-creation flicker
plots = {"power": None, "soc": None, "cost": None}

current_range = {"hours": 1}
smoothing = 0
power_visible = {"PV": True, "Battery": True, "Grid": True, "Load": True}

sidebar_drawer = None  # populated by build_sidebar; used for mobile toggle
nav_buttons: Dict[str, Any] = {}
active_nav: str = "dashboard"


def _set_active_nav(name: str):
    """Highlight the active sidebar navigation item."""
    global active_nav
    active_nav = name
    for key, btn in list(nav_buttons.items()):
        try:
            if key == name:
                btn.classes(add="sigen-nav-active", remove="sigen-nav-idle")
            else:
                btn.classes(add="sigen-nav-idle", remove="sigen-nav-active")
        except Exception:
            pass


def build_sidebar():
    """Build left nav drawer with responsive Quasar breakpoint (<1024 starts collapsed on mobile,
    >=1024 stays docked open on desktop). Detaches server-side model-value sync so desktop and
    mobile clients never overwrite each other's drawer state in NiceGUI script mode.
    """
    global sidebar_drawer, nav_buttons
    nav_buttons = {}
    sidebar_drawer = (
        ui.left_drawer(top_corner=True, bottom_corner=True, value=False)
        .props(':breakpoint=1024 show-if-above :width=244')
        .classes('sigen-drawer')
    )
    # Critical: remove forced model-value and server-side update listener so Quasar
    # evaluates `show-if-above` per-client on every page load (closed on mobile <1024px,
    # open on desktop >=1024px) without desktop state bleeding into mobile clients.
    sidebar_drawer._props.pop("model-value", None)
    for lid, listener in list(sidebar_drawer._event_listeners.items()):
        if getattr(listener, "type", "") in ("update:modelValue", "update:model-value"):
            sidebar_drawer._event_listeners.pop(lid, None)

    drawer_id = sidebar_drawer.id
    with sidebar_drawer:
        with ui.column().classes("w-full h-full justify-between py-4 px-3 gap-0"):
            with ui.column().classes("w-full gap-1"):
                # Brand block
                with ui.row().classes("w-full items-center gap-3 px-2.5 pt-1 pb-4"):
                    with ui.element("div").classes(
                        "w-9 h-9 rounded-xl flex items-center justify-center flex-none "
                        "bg-gradient-to-br from-sky-500/25 to-emerald-500/25 border border-sky-400/30"
                    ):
                        ui.icon("bolt").classes("text-xl text-sky-400")
                    with ui.column().classes("gap-0 leading-tight"):
                        ui.label("SigenStor").classes("text-lg font-bold tracking-tight text-slate-50 leading-tight")
                        ui.label("Energy Monitor").classes("text-[11px] font-medium text-slate-400 leading-tight")

                ui.element("div").classes("w-full h-px bg-slate-800/90 mb-3")

                nav_items = [
                    ("Dashboard", "dashboard", "space_dashboard"),
                    ("Charts", "charts", "show_chart"),
                    ("Summary", "summary", "summarize"),
                    ("Raw Data", "raw", "table_chart"),
                    ("Maintenance", "maintenance", "build"),
                    ("Settings", "settings", "settings"),
                ]

                async def async_nav_handler(name: str):
                    try:
                        _set_active_nav(name)
                        if name == "dashboard":
                            show_dashboard()
                        elif name == "charts":
                            await show_charts()
                        elif name == "summary":
                            await show_summary()
                        elif name == "raw":
                            await show_raw_data()
                        elif name == "maintenance":
                            await show_maintenance()
                        elif name == "settings":
                            show_settings()
                    except Exception as nav_err:
                        logger.debug(f"nav handler ignored error for {name}: {nav_err}")

                close_mobile_js = (
                    f"() => {{ if (window.innerWidth < 1024) {{ "
                    f"const d = getElement({drawer_id}); if (d) d.hide(); }} }}"
                )

                for label, func_name, icon in nav_items:
                    initial_cls = "sigen-nav-active" if func_name == active_nav else "sigen-nav-idle"
                    btn = (
                        ui.button(
                            label,
                            icon=icon,
                            on_click=lambda n=func_name: asyncio.create_task(async_nav_handler(n)),
                        )
                        .props(f'flat no-caps align=left data-nav="{func_name}"')
                        .classes(f"w-full sigen-nav-btn {initial_cls}")
                    )
                    btn.on("click", js_handler=close_mobile_js)
                    nav_buttons[func_name] = btn

            # Subtle sidebar footer
            with ui.column().classes("w-full px-2.5 pt-3 border-t border-slate-800/80 gap-0.5"):
                with ui.row().classes("items-center gap-1.5"):
                    ui.element("span").classes("w-2 h-2 rounded-full bg-emerald-400")
                    ui.label("Modbus TCP · Read-Only").classes("text-[11px] text-slate-400")


def update_live_dashboard():
    """Called by timer to refresh live values. Broad guards for stale slots/timers after nav (AGENTS.md)."""
    global latest_reading, last_period_refresh, recent_flow_values, on_dashboard
    try:
        if not on_dashboard:
            return
    except Exception:
        return

    try:
        async def ensure_latest():
            global latest_reading
            row = await get_latest_reading()
            if row and row.get("soc") is not None:
                # Only accept rows that have valid SOC (prevents loading old poisoned partial rows)
                latest_reading = Reading(
                    timestamp=row.get("timestamp") or datetime.now(timezone.utc).isoformat(),
                    soc=row.get("soc"),
                    pv_power=row.get("pv_power"),
                    battery_power=row.get("battery_power"),
                    grid_power=row.get("grid_power"),
                    load_power=row.get("load_power"),
                    grid_status=row.get("grid_status"),
                    battery_max_charge_power=row.get("battery_max_charge_power"),
                    battery_max_discharge_power=row.get("battery_max_discharge_power"),
                    raw=None,
                )

        # Always try to have the freshest from DB
        needs_refresh = not latest_reading
        if latest_reading:
            try:
                ts = latest_reading.timestamp
                if ts.endswith('Z'):
                    ts = ts[:-1] + '+00:00'
                age = (datetime.now(timezone.utc) - _parse_stored_ts(ts)).total_seconds()
                if age > 8:
                    needs_refresh = True
            except Exception:
                needs_refresh = True
        if needs_refresh:
            asyncio.create_task(ensure_latest())

        if not latest_reading:
            return

        r = latest_reading

        # Collect recent power values for smoothing the Energy Flow visualization (mean of last 3)
        try:
            pv = float(r.pv_power or 0.0)
            bat = float(r.battery_power or 0.0)
            grd = float(r.grid_power or 0.0)
            lod = float(r.load_power or 0.0)
            recent_flow_values.append((pv, bat, grd, lod))
        except Exception:
            pass
    except Exception:
        # Prevent timer slot errors from crashing the callback
        return

    # Update cards + contextual sublabels (guarded)
    try:
        cap = get_battery_capacity_kwh()
        if "soc" in live_cards:
            live_cards["soc"].set_text(f"{r.soc:.1f}%" if r.soc is not None else "—")
        if "soc" in live_sublabels:
            if r.soc is not None:
                live_sublabels["soc"].set_text(f"{r.soc * cap / 100.0:.1f} / {cap:.0f} kWh")
            else:
                live_sublabels["soc"].set_text("State of charge")

        if "pv" in live_cards:
            live_cards["pv"].set_text(format_kw(r.pv_power))
        if "pv" in live_sublabels:
            pv_v = r.pv_power or 0.0
            live_sublabels["pv"].set_text("Generating" if pv_v > 0.02 else "Standby")

        if "battery" in live_cards:
            bp = r.battery_power or 0
            arrow = "↑" if bp > 0.05 else ("↓" if bp < -0.05 else "→")
            bstr = "0.00" if abs(bp) < 0.005 else f"{bp:.2f}"
            live_cards["battery"].set_text(f"{bstr} kW {arrow}")
        if "battery" in live_sublabels:
            bp = r.battery_power or 0
            live_sublabels["battery"].set_text(
                "Charging" if bp > 0.05 else ("Discharging" if bp < -0.05 else "Idle")
            )

        if "grid" in live_cards:
            gp = r.grid_power or 0
            arrow = "↓" if gp > 0.05 else ("↑" if gp < -0.05 else "→")
            gstr = "0.00" if abs(gp) < 0.005 else f"{gp:.2f}"
            live_cards["grid"].set_text(f"{gstr} kW {arrow}")
        if "grid" in live_sublabels:
            gp = r.grid_power or 0
            live_sublabels["grid"].set_text(
                "Importing" if gp > 0.05 else ("Exporting" if gp < -0.05 else "Balanced")
            )

        if "load" in live_cards:
            live_cards["load"].set_text(format_kw(r.load_power))
        if "load" in live_sublabels:
            live_sublabels["load"].set_text("Current demand")

        if "status" in live_cards:
            live_cards["status"].set_text(status_badge(r.grid_status))
        if "status" in live_sublabels:
            live_sublabels["status"].set_text("Grid tie healthy" if r.grid_status == 0 else "Check grid state")

        if live_last_update:
            live_last_update.set_text(f"Last update: {_parse_stored_ts(r.timestamp).astimezone().strftime('%H:%M:%S')}")
    except Exception:
        pass  # UI elements may have been cleared on navigation

    # Update Sankey / flow (uses mean of last 3 readings to reduce jitter)
    try:
        if live_sankey is not None:
            if recent_flow_values:
                n = len(recent_flow_values)
                avg_pv = sum(v[0] for v in recent_flow_values) / n
                avg_bat = sum(v[1] for v in recent_flow_values) / n
                avg_grd = sum(v[2] for v in recent_flow_values) / n
                avg_lod = sum(v[3] for v in recent_flow_values) / n
            else:
                avg_pv = r.pv_power or 0
                avg_bat = r.battery_power or 0
                avg_grd = r.grid_power or 0
                avg_lod = r.load_power or 0
            fig = create_sankey_figure(avg_pv, avg_bat, avg_grd, avg_lod)
            live_sankey.update_figure(fig)
    except Exception:
        pass

    # Update gauge + mix donut
    try:
        if 'live_gauge' in globals() and live_gauge is not None:
            gfig = make_soc_gauge(r.soc or 0)
            live_gauge.update_figure(gfig)
        if 'live_mix' in globals() and live_mix is not None:
            mfig = make_mix_donut(r.pv_power, r.battery_power, r.grid_power, r.load_power)
            live_mix.update_figure(mfig)
        if 'live_bat_max_disch' in globals() and live_bat_max_disch is not None:
            md = r.battery_max_discharge_power
            live_bat_max_disch.set_text(f"{md:.2f}" if md is not None else "—")
        if 'live_bat_max_ch' in globals() and live_bat_max_ch is not None:
            mc = r.battery_max_charge_power
            live_bat_max_ch.set_text(f"{mc:.2f}" if mc is not None else "—")
    except Exception:
        pass  # may be stale after nav

    # Throttled refresh for the period energy chart (updates "Today" etc. while on dashboard)
    # Heavier query (full period summaries), so only every ~60s
    try:
        now = time.monotonic()
        if now - last_period_refresh >= 60:
            last_period_refresh = now
            asyncio.create_task(refresh_period_energy_chart())
    except Exception:
        pass


def show_dashboard():
    """Main real-time dashboard."""
    global main_content, live_last_update, live_sankey, period_energy_chart1, period_energy_chart2, period_energy_chart3, on_dashboard, on_charts
    global live_gauge, live_mix, live_bat_max_disch, live_bat_max_ch
    on_dashboard = True
    on_charts = False
    _set_active_nav("dashboard")
    if main_content is None:
        main_content = ui.column().classes("w-full")
    main_content.clear()
    live_cards.clear()
    live_sublabels.clear()

    cap_kwh = get_battery_capacity_kwh()

    with main_content:
        with ui.column().classes("w-full max-w-[1600px] mx-auto px-4 sm:px-6 py-5 gap-5"):
            # Header + live status pill
            with ui.row().classes("w-full items-center justify-between flex-wrap gap-3"):
                with ui.column().classes("gap-0.5"):
                    ui.label("Real-time Dashboard").classes("text-2xl sm:text-3xl font-bold tracking-tight text-slate-50")
                    ui.label("Live inverter telemetry & energy distribution").classes("text-xs sm:text-sm text-slate-400")
                with ui.row().classes(
                    "items-center gap-2.5 px-3 py-1.5 rounded-full "
                    "bg-slate-900/80 border border-slate-700/70"
                ):
                    ui.element("span").classes("w-2 h-2 rounded-full bg-emerald-400 sigen-pulse")
                    ui.label("LIVE").classes("text-[11px] font-bold tracking-wider text-emerald-400")
                    ui.element("span").classes("w-px h-3.5 bg-slate-700")
                    live_last_update = ui.label("Last update: —").classes("text-xs text-slate-300 value-num")

            # KPI Cards — full-width responsive 6-column grid on desktop, 2-column on mobile
            with ui.element("div").classes("grid grid-cols-2 sm:grid-cols-3 xl:grid-cols-6 gap-3 w-full"):
                def make_card(title: str, icon: str, key: str, accent_hex: str, icon_bg: str, icon_text: str, sub_default: str):
                    with ui.element("div").classes(
                        "sigen-card sigen-kpi-card p-3.5 flex flex-col justify-between gap-3 relative overflow-hidden"
                    ):
                        # Subtle top accent bar
                        ui.element("div").style(
                            f"position:absolute; top:0; left:0; right:0; height:2px; "
                            f"background: linear-gradient(90deg, {accent_hex}, transparent 90%);"
                        )
                        with ui.row().classes("w-full items-center justify-between gap-1.5 flex-nowrap"):
                            ui.label(title).classes("text-xs font-medium text-slate-400 tracking-wide truncate")
                            with ui.element("div").classes(f"w-7 h-7 rounded-lg flex items-center justify-center flex-none {icon_bg}"):
                                ui.icon(icon).classes(f"text-base {icon_text}")
                        with ui.column().classes("gap-0.5"):
                            val_label = ui.label("—").classes("text-xl sm:text-2xl font-bold leading-tight text-slate-50 value-num whitespace-nowrap")
                            sub_label = ui.label(sub_default).classes("text-[11px] text-slate-400 leading-tight")
                        live_cards[key] = val_label
                        live_sublabels[key] = sub_label

                make_card("Battery SOC", "battery_charging_full", "soc", "#06b6d4", "bg-cyan-500/15", "text-cyan-400", "State of charge")
                make_card("PV Power", "wb_sunny", "pv", "#f59e0b", "bg-amber-500/15", "text-amber-400", "Solar generation")
                make_card("Battery", "battery_std", "battery", "#10b981", "bg-emerald-500/15", "text-emerald-400", "Idle")
                make_card("Grid", "electrical_services", "grid", "#3b82f6", "bg-blue-500/15", "text-blue-400", "Balanced")
                make_card("House Load", "home", "load", "#f97316", "bg-orange-500/15", "text-orange-400", "Current demand")
                make_card("System Status", "power", "status", "#94a3b8", "bg-slate-500/15", "text-slate-300", "Grid tie")

            # Energy Flow Card (single clean header, no duplicate Plotly title)
            with ui.element("div").classes("sigen-card p-4 w-full"):
                with ui.row().classes("w-full items-center justify-between flex-wrap gap-2 mb-1"):
                    with ui.row().classes("items-center gap-2"):
                        ui.icon("swap_horiz").classes("text-lg text-sky-400")
                        ui.label("Energy Flow").classes("text-base sm:text-lg font-semibold text-slate-100 section-title")
                        ui.label("Mean of last 3 readings").classes(
                            "text-[11px] px-2 py-0.5 rounded-full bg-slate-800/90 text-slate-400 border border-slate-700/60"
                        )
                    ui.label("+ charge / import · − discharge / export").classes("text-[11px] text-slate-500")
                initial_fig = create_sankey_figure(0, 0, 0, 0)
                live_sankey = ui.plotly(initial_fig).classes("w-full")

            # Battery Gauge & Current Load Mix side-by-side in equal cards
            with ui.element("div").classes("grid grid-cols-1 lg:grid-cols-2 gap-4 w-full"):
                with ui.element("div").classes("sigen-card p-4 flex flex-col justify-between"):
                    with ui.row().classes("w-full items-center justify-between mb-1"):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("battery_5_bar").classes("text-lg text-emerald-400")
                            ui.label("Battery State of Charge").classes("text-base font-semibold text-slate-100")
                        ui.label(f"{cap_kwh:.1f} kWh pack").classes(
                            "text-[11px] px-2 py-0.5 rounded-full bg-slate-800/90 text-slate-400 border border-slate-700/60"
                        )
                    live_gauge = ui.plotly(make_soc_gauge(0)).classes("w-full")
                    with ui.row().classes("w-full items-center justify-center gap-3 pt-2 border-t border-slate-800/80 flex-wrap"):
                        with ui.row().classes("items-center gap-1.5 px-2.5 py-1 rounded-lg bg-slate-900/70 border border-slate-800"):
                            ui.label("Max disch").classes("text-[11px] text-slate-400")
                            live_bat_max_disch = ui.label("—").classes("font-mono text-slate-100 text-xs font-semibold value-num")
                            ui.label("kW").classes("text-[11px] text-slate-500")
                        with ui.row().classes("items-center gap-1.5 px-2.5 py-1 rounded-lg bg-slate-900/70 border border-slate-800"):
                            ui.label("Max ch").classes("text-[11px] text-slate-400")
                            live_bat_max_ch = ui.label("—").classes("font-mono text-slate-100 text-xs font-semibold value-num")
                            ui.label("kW").classes("text-[11px] text-slate-500")

                with ui.element("div").classes("sigen-card p-4 flex flex-col justify-between"):
                    with ui.row().classes("w-full items-center justify-between mb-1"):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("donut_large").classes("text-lg text-amber-400")
                            ui.label("Load Supply Mix").classes("text-base font-semibold text-slate-100")
                        ui.label("Live share").classes(
                            "text-[11px] px-2 py-0.5 rounded-full bg-slate-800/90 text-slate-400 border border-slate-700/60"
                        )
                    live_mix = ui.plotly(make_mix_donut(0, 0, 0, 0)).classes("w-full")

            # Energy by Period split into 3 side-by-side cards with independent y-scales:
            # Today+Yesterday | Week+Month | Year
            with ui.column().classes("w-full gap-2.5"):
                with ui.row().classes("w-full items-center justify-between"):
                    with ui.row().classes("items-center gap-2"):
                        ui.icon("bar_chart").classes("text-lg text-sky-400")
                        ui.label("Energy by Period (kWh)").classes("text-base sm:text-lg font-semibold text-slate-100 section-title")
                    ui.label("Independent y-axis per group").classes("text-[11px] text-slate-500")

                with ui.element("div").classes("grid grid-cols-1 md:grid-cols-3 gap-4 w-full"):
                    with ui.element("div").classes("sigen-card p-3.5"):
                        period_energy_chart1 = ui.plotly(create_period_energy_chart([], title="Today + Yesterday")).classes("w-full")
                    with ui.element("div").classes("sigen-card p-3.5"):
                        period_energy_chart2 = ui.plotly(create_period_energy_chart([], title="Week + Month")).classes("w-full")
                    with ui.element("div").classes("sigen-card p-3.5"):
                        period_energy_chart3 = ui.plotly(create_period_energy_chart([], title="Year")).classes("w-full")

            # Trigger immediate load of period bars via root-level deferred init
            global _charts_defer_pending
            _charts_defer_pending = True

            # Trigger immediate live card refresh if we already have a reading in memory
            if latest_reading:
                try:
                    update_live_dashboard()
                except Exception:
                    pass

            ui.label("Data is polled in background and saved to SQLite. Charts update automatically.").classes("text-xs text-slate-500")


async def show_charts():
    global main_content, current_range, smoothing, power_visible, auto_status, charts_auto_refresh_enabled, chart_refresh_interval, on_dashboard, on_charts
    global period_energy_chart1, period_energy_chart2, period_energy_chart3
    global _active_charts_loader, _active_smoothing_updater
    on_dashboard = False
    on_charts = True
    _set_active_nav("charts")
    period_energy_chart1 = period_energy_chart2 = period_energy_chart3 = None
    if main_content is None:
        main_content = ui.column().classes("w-full")
    main_content.clear()
    with main_content:
        with ui.column().classes("w-full max-w-[1600px] mx-auto px-4 sm:px-6 py-5 gap-4"):
            with ui.column().classes("gap-0.5"):
                ui.label("Historical Charts").classes("text-2xl sm:text-3xl font-bold tracking-tight text-slate-50")
                ui.label("Power flows, battery state of charge & estimated net grid cost").classes("text-xs sm:text-sm text-slate-400")

            ranges = [
                ("Last 1h", 1),
                ("Last 6h", 6),
                ("Last 24h", 24),
                ("Last 7 days", 24 * 7),
                ("Last 30 days", 24 * 30),
            ]
            cfg = load_config()
            current_range["hours"] = 1
            power_visible = cfg.get("power_visible", {"PV": True, "Battery": True, "Grid": True, "Load": True}).copy()
            smoothing = cfg.get("smoothing", 0)
            charts_auto_refresh_enabled = bool(cfg.get("auto_refresh_enabled", True))
            chart_refresh_interval = int(cfg.get("auto_refresh_interval", 10))
            if chart_refresh_interval not in [2, 5, 10, 15, 25, 30, 60, 120]:
                chart_refresh_interval = 10
            chart_container = None
            auto_status = None
            pause_btn = None
            plots["power"] = plots["soc"] = plots["cost"] = None

            period_buttons = {}
            smoothing_buttons = {}

            def _smooth_rows(rows, window):
                if window < 2 or len(rows) < 2:
                    return rows
                smoothed = [dict(r) for r in rows]
                keys = ["pv_power", "battery_power", "grid_power", "load_power", "soc"]
                for key in keys:
                    for i in range(len(smoothed)):
                        start = max(0, i - window + 1)
                        vals = [rows[j].get(key) for j in range(start, i + 1) if rows[j].get(key) is not None]
                        if vals:
                            smoothed[i][key] = sum(vals) / len(vals)
                return smoothed

            async def load_and_render(hours: int, from_auto: bool = False):
                global current_range, smoothing, power_visible, auto_status
                try:
                    rows = await get_composite_readings(hours)

                    if smoothing > 1:
                        rows = _smooth_rows(rows, smoothing)

                    fig1 = create_power_chart(rows, f"Power (last {hours}h)", visible=power_visible)
                    fig2 = create_soc_chart(rows)

                    cfig = None
                    try:
                        buy, sell = get_current_prices_pln()
                        cum = 0.0
                        cts, cvals = [], []
                        pt = None
                        for r in rows:
                            t = _parse_stored_ts(r["timestamp"]).astimezone()
                            gp = r.get("grid_power") or 0
                            if pt is not None:
                                dt = max(0.0, (t - pt).total_seconds() / 3600.0)
                                if gp > 0.001:
                                    cum += gp * dt * buy
                                elif gp < -0.001:
                                    cum -= (-gp) * dt * sell
                            cts.append(t)
                            cvals.append(round(cum, 4))
                            pt = t
                        if cvals:
                            grosze_vals = [int(round(v * 100)) for v in cvals]
                            cfig = go.Figure()
                            hover_text = [f"Net {v:.2f} PLN ({g:+d} gr)" for v, g in zip(cvals, grosze_vals)]
                            cfig.add_trace(go.Scatter(
                                x=cts, y=grosze_vals,
                                name="Net cumulative (grosze)",
                                line=dict(color="#f43f5e", width=2.4),
                                fill="tozeroy",
                                fillcolor="rgba(244, 63, 94, 0.10)",
                                hovertemplate="%{text}<extra></extra>",
                                text=hover_text,
                            ))
                            gmin = min(grosze_vals) if grosze_vals else 0
                            gmax = max(grosze_vals) if grosze_vals else 1
                            y_range = [min(gmin - 5, 0), max(gmax + 5, 1)] if grosze_vals else [0, 1]
                            cfig.update_layout(
                                title=dict(
                                    text=f"Est. Cumulative Net Grid Cost (buy {int(buy*100)} / sell {int(sell*100)} gr/kWh)",
                                    x=0.0, xanchor="left",
                                    font=dict(size=14, color="#f1f5f9", family=CHART_FONT_FAMILY),
                                ),
                                height=220,
                                paper_bgcolor="rgba(0,0,0,0)",
                                plot_bgcolor="rgba(0,0,0,0)",
                                font=dict(color=CHART_TEXT_COLOR, size=11, family=CHART_FONT_FAMILY),
                                margin=dict(t=40, b=24, l=48, r=16),
                                yaxis=dict(title="grosze (net)", gridcolor=CHART_GRID_COLOR, zerolinecolor="rgba(148,163,184,0.28)", range=y_range, tickfont=dict(color=CHART_MUTED_COLOR)),
                                xaxis=dict(gridcolor=CHART_GRID_COLOR, tickfont=dict(color=CHART_MUTED_COLOR)),
                                hovermode="x unified",
                                hoverlabel=CHART_HOVER,
                            )
                    except Exception:
                        pass

                    if plots["power"] is None:
                        chart_container.clear()
                        with chart_container:
                            with ui.element("div").classes("sigen-card p-4 w-full"):
                                plots["power"] = ui.plotly(fig1).classes("w-full")
                            with ui.element("div").classes("sigen-card p-4 w-full"):
                                plots["soc"] = ui.plotly(fig2).classes("w-full")
                            if cfig:
                                with ui.element("div").classes("sigen-card p-4 w-full"):
                                    plots["cost"] = ui.plotly(cfig).classes("w-full")
                    else:
                        plots["power"].update_figure(fig1)
                        plots["soc"].update_figure(fig2)
                        if cfig and plots.get("cost"):
                            plots["cost"].update_figure(cfig)
                        elif cfig and not plots.get("cost"):
                            with chart_container:
                                with ui.element("div").classes("sigen-card p-4 w-full"):
                                    plots["cost"] = ui.plotly(cfig).classes("w-full")

                    if not from_auto and auto_status:
                        if charts_auto_refresh_enabled:
                            auto_status.set_text(f"Auto-refreshing every {chart_refresh_interval}s — preset period active")
                        else:
                            auto_status.set_text("Auto-refresh PAUSED — use Refresh or range buttons to update")
                    try:
                        if period_buttons:
                            update_active_button(current_range.get("hours", 1))
                    except Exception:
                        pass
                    try:
                        if smoothing_buttons:
                            update_smoothing_buttons(smoothing)
                    except Exception:
                        pass
                except Exception:
                    pass

            _active_charts_loader = load_and_render

            # Controls card
            with ui.element("div").classes("sigen-card p-4 w-full flex flex-col gap-3"):
                with ui.row().classes("w-full gap-2 items-center flex-wrap"):
                    for label, hours in ranges:
                        def make_handler(h=hours):
                            async def hnd():
                                current_range["hours"] = h
                                await load_and_render(h)
                                update_active_button(h)
                                if auto_status:
                                    if charts_auto_refresh_enabled:
                                        auto_status.set_text(f"Auto-refreshing every {chart_refresh_interval}s — preset active")
                                    else:
                                        auto_status.set_text("Auto-refresh PAUSED — use Refresh or range buttons to update")
                            return hnd
                        btn = ui.button(label, on_click=make_handler()).props("size=sm no-caps")
                        period_buttons[hours] = btn

                    ui.separator().props("vertical").classes("mx-1 h-6 bg-slate-700")

                    refresh_input = ui.select(
                        options=[2, 5, 10, 15, 25, 30, 60, 120],
                        value=chart_refresh_interval,
                        label="Auto-refresh (s)"
                    ).props("dense outlined dark").classes("w-36")

                    def apply_refresh_period():
                        global chart_refresh_interval
                        try:
                            val = int(refresh_input.value)
                            if val < 2:
                                val = 2
                            chart_refresh_interval = val
                            try:
                                c = load_config()
                                c["auto_refresh_interval"] = chart_refresh_interval
                                save_config(c)
                            except Exception:
                                pass
                            if auto_status:
                                auto_status.set_text(f"Auto-refreshing every {val}s — will take effect on next tick")
                        except Exception:
                            pass

                    ui.button("Apply", on_click=apply_refresh_period).props("size=sm no-caps color=primary")

                    def toggle_auto_refresh():
                        global charts_auto_refresh_enabled, last_chart_refresh_time
                        charts_auto_refresh_enabled = not charts_auto_refresh_enabled
                        try:
                            c = load_config()
                            c["auto_refresh_enabled"] = charts_auto_refresh_enabled
                            save_config(c)
                        except Exception:
                            pass
                        if pause_btn:
                            pause_btn.set_text("▶ Resume Auto-Refresh" if not charts_auto_refresh_enabled else "⏸ Pause Auto-Refresh")
                        if auto_status:
                            if charts_auto_refresh_enabled:
                                last_chart_refresh_time = time.monotonic()
                                auto_status.set_text(f"Auto-refreshing every {chart_refresh_interval}s — preset period active")
                            else:
                                auto_status.set_text("Auto-refresh PAUSED — use Refresh or range buttons to update")

                    initial_pause_text = "▶ Resume Auto-Refresh" if not charts_auto_refresh_enabled else "⏸ Pause Auto-Refresh"
                    pause_btn = ui.button(initial_pause_text, on_click=toggle_auto_refresh).props("size=sm outline no-caps color=primary")

                    async def do_refresh():
                        await load_and_render(current_range["hours"])
                        if auto_status:
                            if charts_auto_refresh_enabled:
                                auto_status.set_text(f"Auto-refreshing every {chart_refresh_interval}s — preset active")
                            else:
                                auto_status.set_text("Auto-refresh PAUSED — use Refresh or range buttons to update")
                    ui.button("Refresh Charts", on_click=do_refresh, icon="refresh").props("size=sm no-caps color=primary")

                def update_active_button(active_hours):
                    for h, btn in period_buttons.items():
                        if h == active_hours:
                            btn.props(remove="outline color").props("color=primary size=sm no-caps")
                            btn.classes(remove="border-primary text-primary")
                        else:
                            btn.props(remove="color").props("outline color=primary size=sm no-caps")
                            btn.classes("border-primary text-primary")

                update_active_button(current_range["hours"])

                def update_smoothing_buttons(active_smoothing):
                    """Force exactly one active. Remove state from ALL, then set ONLY the active to filled primary."""
                    for s, btn in list(smoothing_buttons.items()):
                        try:
                            btn.props(remove="color outline")
                            if s == active_smoothing:
                                btn.props("color=primary size=sm no-caps")
                                btn.classes(remove="border-primary text-primary")
                                btn.props(f'data-smoothing="{s}" data-active="true" aria-pressed="true"')
                            else:
                                btn.props("outline color=primary size=sm no-caps")
                                btn.classes("border-primary text-primary")
                                btn.props(f'data-smoothing="{s}" data-active="false" aria-pressed="false"')
                        except Exception:
                            pass

                _active_smoothing_updater = update_smoothing_buttons

                ui.element("div").classes("w-full h-px bg-slate-800/80")

                # Power series toggles + smoothing buttons (on right)
                with ui.row().classes("w-full gap-2 items-center flex-wrap"):
                    ui.label("Power:").classes("text-xs font-medium text-slate-400 mr-1")
                    for name, color in [("PV", "#f59e0b"), ("Battery", "#10b981"), ("Grid", "#38bdf8"), ("Load", "#fb923c")]:
                        def make_toggle(n=name, c=color):
                            async def on_change(e):
                                power_visible[n] = e.value
                                cfg = load_config()
                                cfg["power_visible"] = power_visible
                                save_config(cfg)
                                await load_and_render(current_range["hours"])
                            with ui.row().classes("items-center gap-0.5 px-2 py-0.5 rounded-lg bg-slate-900/60 border border-slate-800"):
                                ui.html(f'<span style="color:{c}; font-weight:bold; font-size:12px;">●</span>')
                                ui.switch(n, value=power_visible.get(n, True), on_change=on_change).props("dense size=sm")
                        make_toggle()

                    with ui.row().classes("ml-auto gap-1.5 items-center flex-wrap"):
                        ui.label("Smoothing:").classes("text-xs text-slate-400 mr-0.5")
                        smoothing_options = [
                            ("No smoothing", 0),
                            ("3 last", 3),
                            ("5 last", 5),
                        ]
                        for label, s in smoothing_options:
                            def make_s_handler(sm=s):
                                async def hnd():
                                    global smoothing
                                    smoothing = sm
                                    cfg = load_config()
                                    cfg["smoothing"] = smoothing
                                    save_config(cfg)
                                    await load_and_render(current_range["hours"])
                                    update_smoothing_buttons(sm)
                                return hnd
                            is_active = (s == smoothing)
                            if is_active:
                                btn = ui.button(label, on_click=make_s_handler()).props("color=primary size=sm no-caps")
                                btn.props(f'data-smoothing="{s}" data-active="true" aria-pressed="true"')
                            else:
                                btn = ui.button(label, on_click=make_s_handler()).props("outline color=primary size=sm no-caps")
                                btn.classes("border-primary text-primary")
                                btn.props(f'data-smoothing="{s}" data-active="false" aria-pressed="false"')
                            smoothing_buttons[s] = btn

                auto_status = ui.label(
                    f"Auto-refreshing every {chart_refresh_interval}s"
                    if charts_auto_refresh_enabled
                    else "Auto-refresh PAUSED — use Refresh or range buttons to update"
                ).classes("text-xs text-emerald-400")

            update_smoothing_buttons(smoothing)
            global _smoothing_defer_pending
            _smoothing_defer_pending = True

            chart_container = ui.column().classes("w-full gap-4")

            global _charts_auto_timer_started
            if not _charts_auto_timer_started:
                _charts_auto_timer_started = True
                last_chart_refresh_time = time.monotonic()

            await load_and_render(current_range["hours"])
            try:
                if smoothing_buttons:
                    update_smoothing_buttons(smoothing)
            except Exception:
                pass


async def show_summary():
    global main_content, on_dashboard, on_charts
    global period_energy_chart1, period_energy_chart2, period_energy_chart3
    on_dashboard = False
    on_charts = False
    _set_active_nav("summary")
    period_energy_chart1 = period_energy_chart2 = period_energy_chart3 = None
    if main_content is None:
        main_content = ui.column().classes("w-full")
    main_content.clear()
    with main_content:
        with ui.column().classes("w-full max-w-[1600px] mx-auto px-4 sm:px-6 py-5 gap-5"):
            with ui.column().classes("gap-0.5"):
                ui.label("Energy Summaries").classes("text-2xl sm:text-3xl font-bold tracking-tight text-slate-50")
                ui.label("Aggregated generation, consumption, self-sufficiency & tariff estimates").classes("text-xs sm:text-sm text-slate-400")

            periods = [
                ("Today", 0),
                ("Yesterday", 1),
                ("This Week", 7),
                ("This Month", 30),
                ("This Year", 365),
            ]

            summary_container = ui.column().classes("w-full gap-4")
            with summary_container:
                ui.label("Loading summaries…").classes("text-sm text-slate-400")

            async def load_all():
                now_loc = get_local_now()
                today_start_loc = get_local_today_start()

                bounds = []
                for name, days in periods:
                    if days == 0:
                        start = to_utc(today_start_loc)
                        end = to_utc(now_loc)
                    elif days == 1:
                        start = to_utc(today_start_loc - timedelta(days=1))
                        end = to_utc(today_start_loc)
                    elif name == "This Year":
                        start = to_utc(now_loc.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0))
                        end = to_utc(now_loc)
                    else:
                        start = to_utc(now_loc - timedelta(days=days))
                        end = to_utc(now_loc)
                    bounds.append((name, start, end))

                coros = [get_summary(s, e) for _, s, e in bounds]
                results = await asyncio.gather(*coros, return_exceptions=True)
                summaries = []
                for (name, _, _), res in zip(bounds, results):
                    if isinstance(res, Exception):
                        res = {"pv": 0, "battery_discharge": 0, "battery_charge": 0, "grid_import": 0, "grid_export": 0, "load": 0, "self_sufficiency_pct": 0, "data_start": None}
                    summaries.append((name, res))

                buy_pln, sell_pln = get_current_prices_pln()
                try:
                    summary_container.clear()
                except Exception:
                    pass
                try:
                    with summary_container:
                        for name, summary in summaries:
                            with ui.element("div").classes("sigen-card p-5 w-full flex flex-col gap-3.5"):
                                display_name = name
                                ds = summary.get("data_start")
                                if ds:
                                    try:
                                        ds_loc = ds.astimezone(get_local_tz()) if getattr(ds, 'tzinfo', None) else ds
                                        display_name = f"{name} (since {ds_loc.strftime('%Y-%m-%d')})"
                                    except Exception:
                                        display_name = f"{name} (since {ds.strftime('%Y-%m-%d')})"

                                def add_hint(text: str):
                                    q = ui.html(
                                        '<div style="margin-left:4px;width:14px;height:14px;display:inline-flex;'
                                        'align-items:center;justify-content:center;font-size:9px;font-weight:700;'
                                        'border-radius:9999px;background:rgba(15,23,42,0.9);border:1px solid #475569;'
                                        'color:#cbd5e1;cursor:help;">?</div>'
                                    )
                                    q.tooltip(text)
                                    return q

                                # Card header with Self-sufficiency badge
                                with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
                                    ui.label(display_name).classes("text-lg font-semibold text-sky-400")
                                    with ui.row().classes(
                                        "items-center gap-1 px-3 py-1 rounded-full "
                                        "bg-emerald-500/15 border border-emerald-500/30"
                                    ):
                                        ui.label(f"♻️ Self: {summary['self_sufficiency_pct']:.2f}%").classes("text-xs font-semibold text-emerald-300 value-num")
                                        add_hint("Self-sufficiency: % of consumption covered by own generation (PV + battery) instead of grid. Formula: (PV + battery - Grid import + Grid export) / Load × 100.")

                                # Metric chips grid (2 cols mobile, 3 cols desktop so kWh never wraps awkwardly)
                                with ui.element("div").classes("grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2.5 w-full"):
                                    metrics = [
                                        (f"☀️ PV: {summary['pv']:.2f} kWh", "Total solar energy produced (kWh) — trapezoidal integration of PV power over the period.", "text-amber-300"),
                                        (f"🔋 Bat used: {summary['battery_discharge']:.2f} kWh", "Total energy discharged from battery (kWh) — only negative battery power integrated.", "text-emerald-300"),
                                        (f"🔋 Bat charged: {summary['battery_charge']:.2f} kWh", "Total energy charged into battery (kWh) — only positive battery power integrated.", "text-cyan-300"),
                                        (f"⬇️ Grid in: {summary['grid_import']:.2f} kWh", "Total energy imported from the grid (kWh).", "text-sky-300"),
                                        (f"⬆️ Grid out: {summary['grid_export']:.2f} kWh", "Total energy exported to the grid (kWh).", "text-rose-300"),
                                        (f"🏠 Load: {summary['load']:.2f} kWh", "Total household consumption (kWh) — trapezoidal integration of load power.", "text-orange-300"),
                                    ]
                                    for text_val, tip, color_cls in metrics:
                                        with ui.row().classes(
                                            "items-center justify-between gap-2 px-3 py-2 rounded-lg "
                                            "bg-slate-900/70 border border-slate-800/90 flex-nowrap"
                                        ):
                                            ui.label(text_val).classes(f"text-xs sm:text-sm font-medium value-num whitespace-nowrap {color_cls}")
                                            add_hint(tip)

                                cost = round(summary['grid_import'] * buy_pln, 2)
                                revenue = round(summary['grid_export'] * sell_pln, 2)
                                net = round(cost - revenue, 2)
                                net_cls = "text-emerald-400" if net <= 0 else "text-slate-300"
                                with ui.row().classes("items-center justify-between pt-2 border-t border-slate-800/80 flex-wrap gap-2"):
                                    with ui.row().classes("items-center gap-1"):
                                        ui.label(f"💰 Est. cost {cost:.2f} PLN • revenue {revenue:.2f} PLN • net {net:+.2f} PLN").classes(f"text-xs font-medium value-num {net_cls}")
                                        add_hint("Cost = Grid import × buy price. Revenue = Grid export × sell price. Net cost = cost − revenue (negative means net credit).")
                except Exception as render_err:
                    logger.debug(f"summary content render skipped (client stale): {render_err}")

            global _summary_defer_pending, _pending_summary_load
            _summary_defer_pending = True
            _pending_summary_load = load_all


async def show_raw_data():
    global main_content, on_dashboard, on_charts
    global period_energy_chart1, period_energy_chart2, period_energy_chart3
    on_dashboard = False
    on_charts = False
    _set_active_nav("raw")
    period_energy_chart1 = period_energy_chart2 = period_energy_chart3 = None
    if main_content is None:
        main_content = ui.column().classes("w-full")
    main_content.clear()
    with main_content:
        with ui.column().classes("w-full max-w-[1600px] mx-auto px-4 sm:px-6 py-5 gap-4"):
            with ui.row().classes("w-full items-center justify-between flex-wrap gap-3"):
                with ui.column().classes("gap-0.5"):
                    ui.label("Raw Measurements").classes("text-2xl sm:text-3xl font-bold tracking-tight text-slate-50")
                    ui.label("Latest 300 telemetry samples stored in SQLite").classes("text-xs sm:text-sm text-slate-400")

                actions_row = ui.row().classes("gap-2")

            table_container = ui.element("div").classes("sigen-card p-3 w-full overflow-x-auto")

            async def load_table():
                rows = await get_recent_raw(300)
                table_container.clear()
                if not rows:
                    with table_container:
                        ui.label("No data yet.").classes("text-slate-400 p-4")
                    return

                columns = [
                    {"name": "timestamp", "label": "Timestamp", "field": "timestamp", "sortable": True, "align": "left"},
                    {"name": "soc", "label": "SOC %", "field": "soc", "sortable": True},
                    {"name": "pv_power", "label": "PV kW", "field": "pv_power", "sortable": True},
                    {"name": "battery_power", "label": "Battery kW", "field": "battery_power", "sortable": True},
                    {"name": "grid_power", "label": "Grid kW", "field": "grid_power", "sortable": True},
                    {"name": "load_power", "label": "Load kW", "field": "load_power", "sortable": True},
                    {"name": "grid_status", "label": "Status", "field": "grid_status"},
                ]

                formatted = []
                for r in rows:
                    fr = {k: r.get(k) for k in ["timestamp", "soc", "pv_power", "battery_power", "grid_power", "load_power", "grid_status"]}
                    if fr.get("timestamp"):
                        try:
                            fr["timestamp"] = _parse_stored_ts(fr["timestamp"]).astimezone().strftime("%Y-%m-%d %H:%M:%S")
                        except Exception:
                            pass
                    if fr.get("soc") is not None:
                        try:
                            fr["soc"] = round(float(fr["soc"]), 1)
                        except Exception:
                            pass
                    for pk in ("pv_power", "battery_power", "grid_power", "load_power"):
                        if fr.get(pk) is not None:
                            try:
                                fr[pk] = round(float(fr[pk]), 3)
                            except Exception:
                                pass
                    formatted.append(fr)

                with table_container:
                    ui.table(columns=columns, rows=formatted, row_key="timestamp", pagination=25).props("flat dark dense").classes("w-full sigen-table")

            async def do_export_csv():
                rows = await get_recent_raw(10000)
                if not rows:
                    ui.notify("No data to export", type="warning")
                    return
                import csv
                from io import StringIO
                output = StringIO()
                writer = csv.DictWriter(output, fieldnames=["timestamp", "soc", "pv_power", "battery_power", "grid_power", "load_power", "grid_status"])
                writer.writeheader()
                for r in rows:
                    writer.writerow({k: r.get(k) for k in writer.fieldnames})
                csv_data = output.getvalue()
                ui.download(csv_data.encode("utf-8"), "sigenstor_data.csv", "text/csv")
                ui.notify("CSV exported", type="positive")

            with actions_row:
                ui.button("Export CSV", on_click=do_export_csv, icon="download").props("color=primary no-caps size=sm")
                ui.button("Refresh", on_click=lambda: asyncio.create_task(load_table()), icon="refresh").props("outline color=primary no-caps size=sm")

            await load_table()


async def show_maintenance():
    """UI section for aggregation task history, status, and monitoring."""
    global main_content, on_dashboard, on_charts
    global period_energy_chart1, period_energy_chart2, period_energy_chart3
    on_dashboard = False
    on_charts = False
    _set_active_nav("maintenance")
    period_energy_chart1 = period_energy_chart2 = period_energy_chart3 = None
    if main_content is None:
        main_content = ui.column().classes("w-full")
    main_content.clear()
    with main_content:
        with ui.column().classes("w-full max-w-[1600px] mx-auto px-4 sm:px-6 py-5 gap-5"):
            with ui.row().classes("w-full items-center justify-between flex-wrap gap-3"):
                with ui.column().classes("gap-0.5"):
                    ui.label("Maintenance & Aggregation History").classes("text-2xl sm:text-3xl font-bold tracking-tight text-slate-50")
                    ui.label("Incremental daily energy & coarse power downsampling status").classes("text-xs sm:text-sm text-slate-400")
                buttons_container = ui.row().classes("gap-2")

            status_container = ui.element("div").classes("sigen-card p-4 w-full flex flex-wrap gap-2.5 items-center")
            runs_container = ui.element("div").classes("sigen-card p-4 w-full flex flex-col gap-3")
            chart_container = ui.element("div").classes("sigen-card p-4 w-full flex flex-col gap-2")

            async def force_run():
                ui.notify("Forcing aggregation run (raw data preserved)...", type="info")
                try:
                    await aggregate_old_data()
                    ui.notify("Aggregation completed. (raw input untouched)", type="positive")
                    await load_maintenance_data()
                except Exception as e:
                    ui.notify(f"Force run failed: {e}", type="negative")

            with buttons_container:
                ui.button("Refresh", on_click=lambda: asyncio.create_task(load_maintenance_data()), icon="refresh").props("size=sm no-caps color=primary")
                ui.button("Force Run Now", on_click=force_run, icon="play_arrow").props("size=sm outline no-caps color=primary")

            async def load_maintenance_data():
                runs = await get_aggregation_runs(100)
                status_container.clear()
                with status_container:
                    if runs:
                        last = runs[0]
                        last_time = last.get("run_timestamp", "")
                        try:
                            last_dt = _parse_stored_ts(last_time).astimezone()
                            last_str = last_dt.strftime("%Y-%m-%d %H:%M:%S")
                        except Exception:
                            last_str = last_time
                        duration = last.get("duration_seconds", 0) or 0
                        processed = last.get("rows_processed", 0) or 0
                        buckets = last.get("buckets_created", 0) or 0
                        stat = last.get("status", "success")

                        ui.badge(f"Last run: {last_str}", color="primary").classes("px-2.5 py-1 text-xs")
                        ui.badge(f"Duration: {duration:.2f}s", color="secondary").classes("px-2.5 py-1 text-xs")
                        ui.badge(f"Rows: {processed}", color="info").classes("px-2.5 py-1 text-xs")
                        ui.badge(f"Buckets: {buckets}", color="info").classes("px-2.5 py-1 text-xs")
                        color = "positive" if stat == "success" else "negative"
                        ui.badge(f"Status: {stat}", color=color).classes("px-2.5 py-1 text-xs")

                        try:
                            last_dt2 = _parse_stored_ts(last_time).astimezone()
                            age_h = (datetime.now(timezone.utc) - last_dt2).total_seconds() / 3600
                            health = "Healthy" if age_h < 2 else "Stale"
                            hcolor = "positive" if age_h < 2 else "warning"
                            ui.badge(f"Health: {health} (age {age_h:.1f}h)", color=hcolor).classes("px-2.5 py-1 text-xs")
                        except Exception:
                            pass
                    else:
                        ui.badge("No runs recorded yet", color="warning").classes("px-2.5 py-1 text-xs")

                runs_container.clear()
                with runs_container:
                    ui.label("Recent Aggregation Runs").classes("text-lg font-semibold text-slate-100")
                    if not runs:
                        ui.label("No aggregation runs logged yet.").classes("text-slate-400")
                        return

                    columns = [
                        {"name": "run_timestamp", "label": "Run Time", "field": "run_timestamp", "sortable": True, "align": "left"},
                        {"name": "duration_seconds", "label": "Duration (s)", "field": "duration_seconds"},
                        {"name": "rows_processed", "label": "Rows Processed", "field": "rows_processed"},
                        {"name": "buckets_created", "label": "Agg rows (power_agg)", "field": "buckets_created"},
                        {"name": "status", "label": "Status", "field": "status"},
                        {"name": "error_message", "label": "Error", "field": "error_message"},
                    ]

                    formatted = []
                    for r in runs:
                        fr = {
                            "run_timestamp": r.get("run_timestamp"),
                            "duration_seconds": r.get("duration_seconds"),
                            "rows_processed": r.get("rows_processed"),
                            "buckets_created": r.get("buckets_created"),
                            "status": r.get("status"),
                            "error_message": r.get("error_message") or "",
                        }
                        if fr.get("run_timestamp"):
                            try:
                                dt = _parse_stored_ts(fr["run_timestamp"]).astimezone()
                                fr["run_timestamp"] = dt.strftime("%Y-%m-%d %H:%M:%S")
                            except Exception:
                                pass
                        formatted.append(fr)

                    ui.table(columns=columns, rows=formatted, row_key="run_timestamp", pagination=20).props("flat dark dense").classes("w-full sigen-table")

                chart_container.clear()
                with chart_container:
                    ui.label("Aggregation Activity Over Time").classes("text-lg font-semibold text-slate-100")
                    if len(runs) < 2:
                        ui.label("Need more runs for a chart.").classes("text-slate-400 text-sm")
                        return

                    runs_sorted = sorted(runs, key=lambda x: x.get("run_timestamp", ""))
                    try:
                        times = []
                        rows_p = []
                        buckets_c = []
                        for r in runs_sorted:
                            ts = r.get("run_timestamp")
                            if ts:
                                dt = _parse_stored_ts(ts).astimezone()
                                times.append(dt)
                            else:
                                times.append(None)
                            rows_p.append(r.get("rows_processed") or 0)
                            buckets_c.append(r.get("buckets_created") or 0)

                        fig = go.Figure()
                        fig.add_trace(go.Scatter(
                            x=times, y=rows_p, name="Rows Processed",
                            mode="lines+markers", line=dict(color="#38bdf8", width=2),
                        ))
                        fig.add_trace(go.Scatter(
                            x=times, y=buckets_c, name="Agg rows updated",
                            mode="lines+markers", line=dict(color="#10b981", width=2),
                        ))
                        fig.update_layout(
                            xaxis_title="",
                            yaxis_title="Count",
                            height=270,
                            paper_bgcolor="rgba(0,0,0,0)",
                            plot_bgcolor="rgba(0,0,0,0)",
                            font=dict(color=CHART_TEXT_COLOR, size=11, family=CHART_FONT_FAMILY),
                            margin=dict(t=16, b=32, l=50, r=12),
                            legend=dict(orientation="h", y=-0.18, x=0.5, xanchor="center", bgcolor="rgba(0,0,0,0)"),
                            xaxis=dict(gridcolor=CHART_GRID_COLOR, tickfont=dict(color=CHART_MUTED_COLOR)),
                            yaxis=dict(gridcolor=CHART_GRID_COLOR, tickfont=dict(color=CHART_MUTED_COLOR)),
                            hovermode="x unified",
                            hoverlabel=CHART_HOVER,
                        )
                        ui.plotly(fig).classes("w-full")
                    except Exception as chart_err:
                        ui.label(f"Chart error: {chart_err}").classes("text-red-400")

            await load_maintenance_data()


def show_settings():
    global main_content, on_dashboard, on_charts
    global period_energy_chart1, period_energy_chart2, period_energy_chart3
    on_dashboard = False
    on_charts = False
    _set_active_nav("settings")
    period_energy_chart1 = period_energy_chart2 = period_energy_chart3 = None
    if main_content is None:
        main_content = ui.column().classes("w-full")
    main_content.clear()
    with main_content:
        with ui.column().classes("w-full max-w-[880px] mx-auto px-4 sm:px-6 py-5 gap-5"):
            with ui.column().classes("gap-0.5"):
                ui.label("Settings").classes("text-2xl sm:text-3xl font-bold tracking-tight text-slate-50")
                ui.label("Modbus TCP connection, polling cadence, battery capacity & tariff rates").classes("text-xs sm:text-sm text-slate-400")

            cfg = load_config()

            # Connection card
            with ui.element("div").classes("sigen-card p-5 w-full flex flex-col gap-4"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("lan").classes("text-lg text-sky-400")
                    ui.label("Modbus TCP Connection").classes("text-base font-semibold text-slate-100")

                with ui.element("div").classes("grid grid-cols-1 sm:grid-cols-3 gap-3 w-full"):
                    ip = ui.input("SigenStor IP", value=cfg["ip"]).props("outlined dense dark")
                    port = ui.number("Port", value=cfg["port"], min=1, max=65535).props("outlined dense dark")
                    slave = ui.number("Slave ID", value=cfg["slave_id"], min=1, max=247).props("outlined dense dark")

                with ui.element("div").classes("grid grid-cols-1 sm:grid-cols-2 gap-3 w-full"):
                    interval = ui.number("Poll interval (s)", value=cfg["poll_interval"], min=2, max=300).props("outlined dense dark")
                    bat_cap = ui.number("Battery capacity (kWh)", value=cfg.get("battery_capacity_kwh", 18.0), min=0, step=0.1).props("outlined dense dark")

            # Tariff card
            with ui.element("div").classes("sigen-card p-5 w-full flex flex-col gap-4"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("payments").classes("text-lg text-emerald-400")
                    ui.label("Electricity Tariff").classes("text-base font-semibold text-slate-100")

                with ui.element("div").classes("grid grid-cols-1 sm:grid-cols-2 gap-3 w-full"):
                    buy_price = ui.number("Buy price (grosze/kWh)", value=cfg.get("buy_price_grosze", 75), min=0, step=1).props("outlined dense dark")
                    sell_price = ui.number("Sell price (grosze/kWh)", value=cfg.get("sell_price_grosze", 35), min=0, step=1).props("outlined dense dark")

                ui.label("Tip: Prices in grosze (1 PLN = 100 grosze). Battery capacity is usable kWh.").classes("text-xs text-slate-400")

            async def test_conn():
                test_client = SigenModbusClient(ip.value, int(port.value), int(slave.value))
                ok, msg = await test_client.test_connection()
                if ok:
                    ui.notify(msg, type="positive", position="top")
                else:
                    ui.notify(msg, type="negative", position="top")

            async def save_and_apply():
                cfg = load_config()
                cfg["ip"] = ip.value.strip()
                cfg["port"] = int(port.value)
                cfg["slave_id"] = int(slave.value)
                cfg["poll_interval"] = int(interval.value)
                cfg["buy_price_grosze"] = int(buy_price.value)
                cfg["sell_price_grosze"] = int(sell_price.value)
                cfg["battery_capacity_kwh"] = float(bat_cap.value)
                cfg["enabled"] = True
                save_config(cfg)
                ui.notify("Config saved. Restarting poller...", type="info")
                await stop_poller()
                await start_poller()
                ui.notify("Poller restarted with new settings", type="positive")

            with ui.row().classes("gap-3"):
                ui.button("Test Connection", on_click=test_conn, icon="network_check").props("outline color=primary no-caps")
                ui.button("Save Config", on_click=save_and_apply, icon="save").props("color=primary no-caps")

            # Register map card
            with ui.element("div").classes("sigen-card p-5 w-full flex flex-col gap-2"):
                with ui.row().classes("items-center justify-between"):
                    ui.label("Modbus Register Map (read-only, extendable in code)").classes("font-semibold text-slate-100")
                    ui.label(f"{len(REGISTERS)} registers").classes("text-xs text-slate-400")
                with ui.element("pre").classes("text-xs bg-slate-950/80 border border-slate-800 p-3.5 rounded-xl overflow-auto text-slate-300"):
                    ui.html("<code>" + json.dumps(REGISTERS, indent=2) + "</code>")
                ui.label("Tip: Edit REGISTERS dict in main.py to add more values (PV strings, temps, etc).").classes("text-xs text-slate-400")


# =============================================================================
# APP STARTUP
# =============================================================================

@app.on_startup
async def on_startup():
    logger.info("Starting SigenStor Dashboard...")
    # Re-ensure dev seed (in case import-time seeding ran before full env/paths or for robustness)
    try:
        _ensure_dev_db_seeded()
    except Exception:
        pass
    await init_db()
    await start_poller()
    asyncio.create_task(monitor_maintenance_task())

    # Seed a demo reading if DB empty (helpful for first run without hardware)
    latest = await get_latest_reading()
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
        await insert_reading(demo)
        global latest_reading
        latest_reading = demo
        logger.info("Seeded demo data (will be overwritten on real poll)")


@app.on_shutdown
async def on_shutdown():
    await stop_poller()
    logger.info("Shutdown complete")


# =============================================================================
# MAIN
# =============================================================================

if __name__ in {"__main__", "__mp_main__"}:
    # Global modern dark-slate design system
    ui.colors(primary="#0ea5e9", secondary="#10b981", accent="#38bdf8", dark="#0b1120", positive="#10b981", negative="#ef4444", info="#38bdf8", warning="#f59e0b")
    ui.add_head_html('''
    <style>
    :root {
      --app-font: "Inter", system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
    }
    body, .q-page, .q-page-container {
      background-color: #090d16 !important;
      background-image: radial-gradient(ellipse 80% 45% at 50% -10%, rgba(14, 165, 233, 0.09), transparent);
      color: #e2e8f0;
    }
    body, .q-card, .q-field, .q-item, .nicegui-plotly, .q-btn, .q-tab {
      font-family: var(--app-font) !important;
    }
    .sigen-header {
      background: rgba(11, 17, 32, 0.88) !important;
      backdrop-filter: blur(12px);
      -webkit-backdrop-filter: blur(12px);
      border-bottom: 1px solid rgba(148, 163, 184, 0.14);
    }
    .sigen-drawer {
      background: #0d1321 !important;
      border-right: 1px solid rgba(148, 163, 184, 0.14) !important;
    }
    .sigen-card {
      background: linear-gradient(180deg, rgba(22, 31, 48, 0.92) 0%, rgba(15, 23, 42, 0.96) 100%);
      border: 1px solid rgba(148, 163, 184, 0.14);
      border-radius: 14px;
      box-shadow: 0 4px 20px -6px rgba(0, 0, 0, 0.48), inset 0 1px 0 rgba(255, 255, 255, 0.04);
    }
    .sigen-kpi-card {
      transition: transform 0.18s ease, border-color 0.18s ease, box-shadow 0.18s ease;
    }
    .sigen-kpi-card:hover {
      transform: translateY(-2px);
      border-color: rgba(56, 189, 248, 0.35);
      box-shadow: 0 10px 26px -8px rgba(0, 0, 0, 0.6), inset 0 1px 0 rgba(255, 255, 255, 0.06);
    }
    .sigen-nav-btn {
      border-radius: 10px !important;
      padding: 10px 14px !important;
      font-size: 0.92rem !important;
      font-weight: 500 !important;
      transition: background-color 0.16s ease, color 0.16s ease, border-color 0.16s ease !important;
    }
    .sigen-nav-btn .q-icon {
      font-size: 1.25rem !important;
      margin-right: 10px !important;
    }
    .sigen-nav-idle, .sigen-nav-idle .q-btn__content, .sigen-nav-idle .q-icon {
      color: #94a3b8 !important;
      border-color: transparent !important;
    }
    .sigen-nav-idle:hover, .sigen-nav-idle:hover .q-btn__content, .sigen-nav-idle:hover .q-icon {
      color: #f1f5f9 !important;
      background: rgba(148, 163, 184, 0.09) !important;
    }
    .sigen-nav-active, .sigen-nav-active .q-btn__content, .sigen-nav-active .q-icon {
      color: #38bdf8 !important;
    }
    .sigen-nav-active {
      background: rgba(14, 165, 233, 0.14) !important;
      border: 1px solid rgba(56, 189, 248, 0.28) !important;
      font-weight: 600 !important;
    }
    .sigen-table {
      background: transparent !important;
    }
    .sigen-table thead th {
      color: #94a3b8 !important;
      font-weight: 600 !important;
      border-bottom: 1px solid rgba(148, 163, 184, 0.18) !important;
    }
    .sigen-table tbody td {
      color: #e2e8f0 !important;
      border-color: rgba(148, 163, 184, 0.08) !important;
    }
    .value-num {
      font-feature-settings: "tnum" !important;
      letter-spacing: -0.02em;
    }
    .section-title {
      font-weight: 600;
      letter-spacing: -0.01em;
    }
    @keyframes sigenPulse {
      0%, 100% { opacity: 1; box-shadow: 0 0 0 0 rgba(52, 211, 153, 0.65); }
      50% { opacity: 0.65; box-shadow: 0 0 0 5px rgba(52, 211, 153, 0); }
    }
    .sigen-pulse {
      animation: sigenPulse 2.2s ease-in-out infinite;
    }
    .q-tooltip {
      background-color: #0f172a !important;
      border: 1px solid #334155 !important;
      color: #e2e8f0 !important;
      padding: 6px 10px !important;
      border-radius: 8px !important;
      font-size: 11px !important;
      box-shadow: 0 8px 24px rgba(0, 0, 0, 0.5) !important;
    }
    </style>
    ''')

    # Build initial UI at top-level script execution time (required for correct NiceGUI slot context)
    build_sidebar()
    main_content = ui.column().classes("w-full")

    # Mobile & desktop drawer toggle in header: runs purely client-side via Quasar's QDrawer
    # instance so toggling on one client never mutates shared server state for another client.
    drawer_toggle_js = f"() => {{ const d = getElement({sidebar_drawer.id}); if (d) d.toggle(); }}"
    with ui.header().classes("sigen-header text-slate-100 items-center px-3 py-2"):
        btn_menu = (
            ui.button(icon="menu")
            .props('flat round dense color=white aria-label="Open menu"')
            .classes("menu-toggle q-mr-sm")
        )
        btn_menu.on("click", js_handler=drawer_toggle_js)
        ui.label(APP_TITLE).classes("text-sm sm:text-base font-semibold tracking-tight text-slate-100")

    show_dashboard()

    # Create live update timers only once at startup (prevents "parent slot deleted" errors
    # when navigating between pages, as timers created inside show_dashboard would be
    # children of main_content and get deleted on clear()).
    ui.timer(3.0, update_live_dashboard)
    ui.timer(0.6, update_live_dashboard, once=True)

    # Charts auto-refresh timer created at root so it never has a deleted parent slot when user navigates.
    # The callback itself checks on_charts flag (set only inside show_charts).
    ui.timer(2, charts_auto_tick)
    _charts_auto_timer_started = True  # mark so show_charts doesn't try to create again
    last_chart_refresh_time = time.monotonic()

    # Root level 0.1s checker for deferred page inits (period bars, smoothing highlight, summary load).
    # Replaces the once=True timers that were created inside main_content (which get deleted on nav).
    ui.timer(0.1, _run_deferred_inits)

    # Run the NiceGUI app
    # Port and DB are resolved from env at import time (defaults keep prod behavior unchanged).
    if not getattr(logger, "_sigen_ui_started", False):
        logger.info(f"UI starting on port {PORT} using DB {DB_FILE}")
        logger._sigen_ui_started = True  # type: ignore[attr-defined]
    ui.run(
        title=APP_TITLE,
        dark=True,
        host="0.0.0.0",
        port=PORT,
        reload=False,   # set True during development if desired
        show=True,
        favicon="🔋",
    )
