"""Configuration, constants, and idempotent rotating gzip logging."""
import copy
import gzip
import json
import logging
import logging.handlers
import os
import shutil
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

APP_TITLE = "SigenStor Dashboard"
DATA_DIR = Path("data")
LOGS_DIR = Path("logs")
CONFIG_FILE = Path("config.json")
LOG_RETENTION_DAYS = 30

PROD_DB_FILE = DATA_DIR / "sigenstor.db"
DB_FILE = Path(os.environ.get("SIGENSTOR_DB", str(PROD_DB_FILE)))
PORT = int(os.environ.get("PORT", "8080"))

DEFAULT_CONFIG: Dict[str, Any] = {
    "ip": "192.168.33.13",
    "port": 502,
    "slave_id": 247,
    "poll_interval": 2,
    "enabled": True,
    "buy_price_grosze": 75,
    "sell_price_grosze": 35,
    "battery_capacity_kwh": 18.0,
    "power_visible": {"PV": True, "Battery": True, "Grid": True, "Load": True},
    "smoothing": 0,
    "auto_refresh_enabled": True,
    "auto_refresh_interval": 10,
}

# Easy-to-extend Modbus register map (plant level, slave 247)
# Addresses based on Sigenergy Modbus Protocol V1.7 / V2.x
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
}

GRID_STATUS_MAP = {
    0: "On Grid",
    1: "Off Grid (auto)",
    2: "Off Grid (manual)",
}

RUNNING_STATE_MAP = {
    0: "Standby",
    1: "Running",
}


def _gzip_namer(name: str) -> str:
    """stdlib TimedRotatingFileHandler hook: sigenstor.log.YYYY-MM-DD -> .gz"""
    return name + ".gz"


def _gzip_rotator(source: str, dest: str) -> None:
    tmp_dest = dest + ".tmp"
    with open(source, "rb") as f_in:
        with gzip.open(tmp_dest, "wb") as f_out:
            shutil.copyfileobj(f_in, f_out)
    os.replace(tmp_dest, dest)
    Path(source).unlink(missing_ok=True)


def setup_logging() -> logging.Logger:
    """Idempotent rotating logger safe for NiceGUI script-mode reloads."""
    log = logging.getLogger("sigenstor")
    if getattr(log, "_sigen_configured", False):
        return log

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
    log.setLevel(logging.INFO)
    log.addHandler(handler)
    log.addHandler(stream)
    log.propagate = False
    log._sigen_configured = True  # type: ignore[attr-defined]
    log.info(f"Logging initialized ({log_file.name}, daily gzip, {LOG_RETENTION_DAYS}-day retention)")
    return log


logger = setup_logging()

# In-memory config cache keyed by mtime_ns so frequent callers (2s poller / UI) avoid disk reads
_config_cache: Optional[Dict[str, Any]] = None
_config_cache_mtime_ns: Optional[int] = None


def invalidate_config_cache() -> None:
    global _config_cache, _config_cache_mtime_ns
    _config_cache = None
    _config_cache_mtime_ns = None


def load_config() -> Dict[str, Any]:
    """Load config.json with mtime caching and deep-copied defaults."""
    global _config_cache, _config_cache_mtime_ns

    if CONFIG_FILE.exists():
        try:
            st = CONFIG_FILE.stat()
            if _config_cache is not None and _config_cache_mtime_ns == st.st_mtime_ns:
                return copy.deepcopy(_config_cache)

            content = CONFIG_FILE.read_text(encoding="utf-8").strip()
            if not content:
                raise ValueError("empty config file")
            cfg = json.loads(content)
            for k, v in DEFAULT_CONFIG.items():
                if k not in cfg or cfg[k] is None:
                    cfg[k] = copy.deepcopy(v)
                elif isinstance(v, dict) and isinstance(cfg[k], dict):
                    merged = copy.deepcopy(v)
                    merged.update(cfg[k])
                    cfg[k] = merged
            _config_cache = copy.deepcopy(cfg)
            _config_cache_mtime_ns = st.st_mtime_ns
            return cfg
        except Exception as e:
            logger.warning(f"Failed to load config, using defaults: {e}")

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    save_config(cfg)
    logger.info("Config file created with default settings")
    return cfg


def save_config(cfg: Dict[str, Any]) -> None:
    """Atomically write config.json via temp file + os.replace and update cache."""
    global _config_cache, _config_cache_mtime_ns
    try:
        payload = json.dumps(cfg, indent=2, ensure_ascii=False)
        tmp_file = CONFIG_FILE.with_suffix(".json.tmp")
        tmp_file.write_text(payload, encoding="utf-8")
        os.replace(tmp_file, CONFIG_FILE)
        _config_cache = copy.deepcopy(cfg)
        try:
            _config_cache_mtime_ns = CONFIG_FILE.stat().st_mtime_ns
        except OSError:
            _config_cache_mtime_ns = None
        logger.info("Config saved")
    except Exception as e:
        logger.error(f"Failed to save config: {e}")


def get_current_prices_pln() -> Tuple[float, float]:
    cfg = load_config()
    buy = cfg.get("buy_price_grosze", DEFAULT_CONFIG["buy_price_grosze"])
    sell = cfg.get("sell_price_grosze", DEFAULT_CONFIG["sell_price_grosze"])
    return float(buy) / 100.0, float(sell) / 100.0


def get_battery_capacity_kwh() -> float:
    cfg = load_config()
    return float(cfg.get("battery_capacity_kwh", DEFAULT_CONFIG["battery_capacity_kwh"]))
