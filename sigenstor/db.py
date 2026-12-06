"""SQLite persistence, schema migrations, hybrid summaries, and incremental aggregation."""
import asyncio
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

import aiosqlite

from .analytics import (
    _bucket_power_rows,
    _day_energy_full_from_rows,
    _parse_stored_ts,
    compute_period_boundaries,
    compute_self_sufficiency_pct,
    get_local_now,
    integrate_energy_flows,
    to_local,
)
from .config import DATA_DIR, DB_FILE as _DEFAULT_DB_FILE, PROD_DB_FILE, load_config, logger
from .models import Reading
from .tariffs import compute_tou_financials, get_active_billing_mode, get_active_tariff_id

DB_FILE: Path = _DEFAULT_DB_FILE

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
    battery_max_discharge_power REAL,
    battery_voltage REAL,
    inverter_temp REAL
);

CREATE INDEX IF NOT EXISTS idx_measurements_ts ON measurements(timestamp);

CREATE TABLE IF NOT EXISTS energy_daily (
    date TEXT PRIMARY KEY,
    pv_energy_kwh REAL DEFAULT 0,
    battery_discharge_kwh REAL DEFAULT 0,
    battery_charge_kwh REAL DEFAULT 0,
    grid_import_kwh REAL DEFAULT 0,
    grid_export_kwh REAL DEFAULT 0,
    load_energy_kwh REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS power_agg (
    timestamp TEXT NOT NULL,
    resolution_sec INTEGER NOT NULL,
    pv_power REAL,
    battery_power REAL,
    grid_power REAL,
    load_power REAL,
    soc REAL,
    grid_status INTEGER,
    PRIMARY KEY (timestamp, resolution_sec)
);
CREATE INDEX IF NOT EXISTS idx_power_agg_ts_res ON power_agg(timestamp, resolution_sec);
CREATE INDEX IF NOT EXISTS idx_power_agg_res_ts ON power_agg(resolution_sec, timestamp);

CREATE TABLE IF NOT EXISTS energy_hourly (
    hour_utc TEXT PRIMARY KEY,
    pv_kwh REAL DEFAULT 0,
    battery_discharge_kwh REAL DEFAULT 0,
    battery_charge_kwh REAL DEFAULT 0,
    grid_import_kwh REAL DEFAULT 0,
    grid_export_kwh REAL DEFAULT 0,
    load_kwh REAL DEFAULT 0
);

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


def _resolve_db(db_file: Optional[Path]) -> Path:
    return db_file if db_file is not None else DB_FILE


@asynccontextmanager
async def _connect(db_file: Optional[Path] = None, row_factory: bool = False) -> AsyncIterator[aiosqlite.Connection]:
    path = _resolve_db(db_file)
    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA busy_timeout=5000")
        if row_factory:
            db.row_factory = aiosqlite.Row
        yield db


def ensure_dev_db_seeded(db_file: Optional[Path] = None) -> None:
    """Seed a separate dev DB from prod snapshot if missing or empty (<100KB).
    Never writes to the prod DB path.
    """
    target = _resolve_db(db_file)
    try:
        if target.resolve() == PROD_DB_FILE.resolve():
            return
    except Exception:
        if str(target).strip() == str(PROD_DB_FILE).strip():
            return

    DATA_DIR.mkdir(exist_ok=True)
    if not PROD_DB_FILE.exists():
        return

    try:
        dev_exists = target.exists()
        dev_size = target.stat().st_size if dev_exists else 0
        if dev_exists and dev_size > 100 * 1024:
            logger.debug(f"Dev DB already populated ({dev_size} bytes), skipping re-seed.")
            return
        if dev_exists:
            target.unlink(missing_ok=True)
        with sqlite3.connect(str(PROD_DB_FILE)) as src, sqlite3.connect(str(target)) as dst:
            src.backup(dst)
        logger.info(f"Seeded dev DB via sqlite3.backup: {target} <- {PROD_DB_FILE}")
    except Exception as e:
        logger.warning(f"Dev DB sqlite backup from prod failed ({e}); will initialize empty schema instead")


async def init_db(db_file: Optional[Path] = None) -> None:
    path = _resolve_db(db_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    async with _connect(path) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA synchronous=NORMAL")
        await db.executescript(DB_SCHEMA)

        # Idempotent schema migrations for existing databases
        m_cols = {row[1] async for row in await db.execute("PRAGMA table_info(measurements)")}
        for col, col_type in (
            ("battery_max_charge_power", "REAL"),
            ("battery_max_discharge_power", "REAL"),
            ("battery_voltage", "REAL"),
            ("inverter_temp", "REAL"),
        ):
            if col not in m_cols:
                await db.execute(f"ALTER TABLE measurements ADD COLUMN {col} {col_type}")

        d_cols = {row[1] async for row in await db.execute("PRAGMA table_info(energy_daily)")}
        if "battery_charge_kwh" not in d_cols:
            # Leave NULL on pre-existing rows so next incremental maintenance backfills them once
            await db.execute("ALTER TABLE energy_daily ADD COLUMN battery_charge_kwh REAL")

        await db.commit()
    logger.info(f"Database ready: {path}")


async def insert_reading(reading: Optional[Reading], db_file: Optional[Path] = None) -> None:
    if not reading:
        return
    async with _connect(db_file) as db:
        await db.execute(
            """
            INSERT INTO measurements (
                timestamp, soc, pv_power, battery_power, grid_power, load_power,
                grid_status, battery_max_charge_power, battery_max_discharge_power,
                battery_voltage, inverter_temp
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                reading.battery_voltage,
                reading.inverter_temp,
            ),
        )
        await db.commit()


async def get_latest_reading(db_file: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    async with _connect(db_file, row_factory=True) as db:
        async with db.execute("SELECT * FROM measurements ORDER BY timestamp DESC LIMIT 1") as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def get_readings_since(since: datetime, db_file: Optional[Path] = None) -> List[Dict[str, Any]]:
    async with _connect(db_file, row_factory=True) as db:
        async with db.execute(
            """SELECT id, timestamp, soc, pv_power, battery_power, grid_power, load_power, grid_status
               FROM measurements WHERE timestamp >= ? ORDER BY timestamp ASC""",
            (since.isoformat(),),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_readings_range(start: datetime, end: datetime, db_file: Optional[Path] = None) -> List[Dict[str, Any]]:
    async with _connect(db_file, row_factory=True) as db:
        async with db.execute(
            """SELECT timestamp, pv_power, battery_power, grid_power, load_power
               FROM measurements WHERE timestamp >= ? AND timestamp <= ? ORDER BY timestamp ASC""",
            (start.isoformat(), end.isoformat()),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_recent_raw(limit: int = 200, db_file: Optional[Path] = None) -> List[Dict[str, Any]]:
    async with _connect(db_file, row_factory=True) as db:
        async with db.execute(
            """SELECT id, timestamp, soc, pv_power, battery_power, grid_power, load_power,
                      grid_status, battery_voltage, inverter_temp
               FROM measurements ORDER BY timestamp DESC LIMIT ?""",
            (limit,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_aggregation_runs(limit: int = 100, db_file: Optional[Path] = None) -> List[Dict[str, Any]]:
    async with _connect(db_file, row_factory=True) as db:
        async with db.execute(
            "SELECT * FROM aggregation_runs ORDER BY run_timestamp DESC LIMIT ?",
            (limit,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_daily_energy_range(
    start: datetime, end: datetime, db_file: Optional[Path] = None
) -> Dict[str, Any]:
    """Fast lookup from pre-aggregated energy_daily table (inclusive of start/end UTC dates)."""
    async with _connect(db_file, row_factory=True) as db:
        cur = await db.execute(
            "SELECT * FROM energy_daily WHERE date >= ? AND date <= ? ORDER BY date",
            (start.astimezone(timezone.utc).date().isoformat(), end.astimezone(timezone.utc).date().isoformat()),
        )
        rows = await cur.fetchall()
        pv = sum((r["pv_energy_kwh"] or 0.0) for r in rows)
        bat_d = sum((r["battery_discharge_kwh"] or 0.0) for r in rows)
        bat_c = sum((r["battery_charge_kwh"] or 0.0) for r in rows if "battery_charge_kwh" in r.keys())
        g_i = sum((r["grid_import_kwh"] or 0.0) for r in rows)
        g_e = sum((r["grid_export_kwh"] or 0.0) for r in rows)
        load = sum((r["load_energy_kwh"] or 0.0) for r in rows)
        return {
            "pv": round(pv, 3),
            "battery_discharge": round(bat_d, 3),
            "battery_charge": round(bat_c, 3),
            "grid_import": round(g_i, 3),
            "grid_export": round(g_e, 3),
            "load": round(load, 3),
            "self_sufficiency_pct": compute_self_sufficiency_pct(load, g_i),
            "data_start": None,
            "used_daily": True,
            "days_found": len(rows),
        }


def _empty_summary() -> Dict[str, Any]:
    return {
        "pv": 0.0,
        "battery_discharge": 0.0,
        "battery_charge": 0.0,
        "grid_import": 0.0,
        "grid_export": 0.0,
        "load": 0.0,
        "self_sufficiency_pct": 0.0,
        "data_start": None,
    }


# Short-lived cache for Today's raw integration so Dashboard + Summary never re-scan
# Today's ~30k raw rows 4-5 times on a single page click!
_TODAY_CACHE_TTL_SEC = 15.0
_today_cache: Dict[str, Tuple[float, str, Dict[str, Any]]] = {}


def invalidate_today_cache() -> None:
    _today_cache.clear()
    _hourly_cache.clear()


async def _get_today_live_stats(db_file: Optional[Path] = None) -> Dict[str, Any]:
    """Compute Today's live energy flows + peaks + exact ToU financials once and cache for 15 seconds."""
    path = _resolve_db(db_file)
    bounds = compute_period_boundaries()
    _, today_start_utc, now_utc = bounds[0]
    day_key = today_start_utc.isoformat()
    cfg = load_config()
    tid = get_active_tariff_id(cfg)
    bm = get_active_billing_mode(cfg)
    cache_key = f"{path}|{tid}|{bm}|{cfg.get('buy_price_grosze')}|{cfg.get('sell_price_grosze')}"
    now_mono = time.monotonic()

    cached = _today_cache.get(cache_key)
    if cached is not None:
        ts_cached, cached_day, payload = cached
        if cached_day == day_key and (now_mono - ts_cached) < _TODAY_CACHE_TTL_SEC:
            return dict(payload)

    rows = await get_readings_range(today_start_utc, now_utc, db_file=path)
    if not rows:
        payload = {
            **_empty_summary(),
            "peak_pv_kw": 0.0,
            "peak_load_kw": 0.0,
            "tou_financials": compute_tou_financials([], _parse_stored_ts, tariff_id=tid, billing_mode=bm, cfg=cfg),
        }
    else:
        flows = integrate_energy_flows(rows) or (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
        pv, bat_d, bat_c, g_i, g_e, load = flows
        peak_pv = max((float(r.get("pv_power") or 0.0) for r in rows), default=0.0)
        peak_load = max((float(r.get("load_power") or 0.0) for r in rows), default=0.0)
        tou = compute_tou_financials(rows, _parse_stored_ts, tariff_id=tid, billing_mode=bm, cfg=cfg)
        payload = {
            "pv": round(pv, 3),
            "battery_discharge": round(bat_d, 3),
            "battery_charge": round(bat_c, 3),
            "grid_import": round(g_i, 3),
            "grid_export": round(g_e, 3),
            "load": round(load, 3),
            "self_sufficiency_pct": compute_self_sufficiency_pct(load, g_i),
            "data_start": None,
            "peak_pv_kw": round(peak_pv, 2),
            "peak_load_kw": round(peak_load, 2),
            "tou_financials": tou,
        }

    _today_cache[cache_key] = (now_mono, day_key, payload)
    return dict(payload)


async def get_today_live_insights(db_file: Optional[Path] = None) -> Dict[str, Any]:
    """Return cached Today summary + peak PV / peak load for Dashboard insights."""
    return await _get_today_live_stats(db_file=db_file)


async def get_summary(start: datetime, end: datetime, db_file: Optional[Path] = None) -> Dict[str, Any]:
    """Compute energy summary for [start, end].
    Uses energy_daily for completed past UTC days + cached live slice for today when applicable.
    """
    days = (end - start).days
    if days > 2:
        try:
            today_utc = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
            past_end = min(end, today_utc - timedelta(seconds=1))
            daily = (
                await get_daily_energy_range(start, past_end, db_file=db_file)
                if start <= past_end
                else None
            )
            if daily and daily.get("days_found", 0) > 0:
                pv = daily["pv"]
                bat_d = daily["battery_discharge"]
                bat_c = daily["battery_charge"]
                g_i = daily["grid_import"]
                g_e = daily["grid_export"]
                load = daily["load"]

                if end > today_utc:
                    today_live = await _get_today_live_stats(db_file=db_file)
                    pv += today_live["pv"]
                    bat_d += today_live["battery_discharge"]
                    bat_c += today_live["battery_charge"]
                    g_i += today_live["grid_import"]
                    g_e += today_live["grid_export"]
                    load += today_live["load"]

                return {
                    "pv": round(pv, 3),
                    "battery_discharge": round(bat_d, 3),
                    "battery_charge": round(bat_c, 3),
                    "grid_import": round(g_i, 3),
                    "grid_export": round(g_e, 3),
                    "load": round(load, 3),
                    "self_sufficiency_pct": compute_self_sufficiency_pct(load, g_i),
                    "data_start": None,
                    "used_daily": True,
                }
        except Exception as e:
            logger.debug(f"get_summary hybrid daily path failed, falling back to raw: {e}")

    rows = await get_readings_range(start, end, db_file=db_file)
    if not rows:
        return _empty_summary()

    flows = integrate_energy_flows(rows)
    if not flows:
        return _empty_summary()
    pv, bat_d, bat_c, g_i, g_e, load = flows

    first_ts = _parse_stored_ts(rows[0]["timestamp"])
    data_start = first_ts if first_ts.date() > start.date() else None

    return {
        "pv": round(pv, 3),
        "battery_discharge": round(bat_d, 3),
        "battery_charge": round(bat_c, 3),
        "grid_import": round(g_i, 3),
        "grid_export": round(g_e, 3),
        "load": round(load, 3),
        "self_sufficiency_pct": compute_self_sufficiency_pct(load, g_i),
        "data_start": data_start,
    }


async def _load_all_daily_map(min_date_iso: str, db_file: Optional[Path] = None) -> Dict[str, Dict[str, float]]:
    """Fetch all energy_daily rows >= min_date_iso in ONE tiny indexed query (<1ms)."""
    out: Dict[str, Dict[str, float]] = {}
    async with _connect(db_file, row_factory=True) as db:
        cur = await db.execute(
            """SELECT date, pv_energy_kwh, battery_discharge_kwh, battery_charge_kwh,
                      grid_import_kwh, grid_export_kwh, load_energy_kwh
               FROM energy_daily WHERE date >= ? ORDER BY date ASC""",
            (min_date_iso,),
        )
        for r in await cur.fetchall():
            out[r["date"]] = {
                "pv": float(r["pv_energy_kwh"] or 0.0),
                "battery_discharge": float(r["battery_discharge_kwh"] or 0.0),
                "battery_charge": float(r["battery_charge_kwh"] or 0.0),
                "grid_import": float(r["grid_import_kwh"] or 0.0),
                "grid_export": float(r["grid_export_kwh"] or 0.0),
                "load": float(r["load_energy_kwh"] or 0.0),
            }
    return out


def _sum_daily_slice(
    daily_map: Dict[str, Dict[str, float]],
    start_date_iso: str,
    end_date_iso: str,
    add_today: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    pv = bat_d = bat_c = g_i = g_e = load = 0.0
    matched = 0
    for d_iso, vals in daily_map.items():
        if start_date_iso <= d_iso <= end_date_iso:
            pv += vals["pv"]
            bat_d += vals["battery_discharge"]
            bat_c += vals["battery_charge"]
            g_i += vals["grid_import"]
            g_e += vals["grid_export"]
            load += vals["load"]
            matched += 1
    if add_today is not None:
        pv += float(add_today.get("pv", 0.0))
        bat_d += float(add_today.get("battery_discharge", 0.0))
        bat_c += float(add_today.get("battery_charge", 0.0))
        g_i += float(add_today.get("grid_import", 0.0))
        g_e += float(add_today.get("grid_export", 0.0))
        load += float(add_today.get("load", 0.0))
    return {
        "pv": round(pv, 3),
        "battery_discharge": round(bat_d, 3),
        "battery_charge": round(bat_c, 3),
        "grid_import": round(g_i, 3),
        "grid_export": round(g_e, 3),
        "load": round(load, 3),
        "self_sufficiency_pct": compute_self_sufficiency_pct(load, g_i),
        "data_start": None,
        "used_daily": matched > 0,
    }


async def get_multi_period_summaries(db_file: Optional[Path] = None) -> List[Tuple[str, Dict[str, Any]]]:
    """Blazing-fast multi-period summary loader (Today, Yesterday, Week, Month, Year).
    Reads energy_daily ONCE + computes/caches Today's live slice ONCE instead of running
    5 concurrent raw full-day table scans.
    """
    bounds = compute_period_boundaries()
    today_local = get_local_now().date()
    today_iso = today_local.isoformat()
    yest_iso = (today_local - timedelta(days=1)).isoformat()
    week_start_iso = (today_local - timedelta(days=6)).isoformat()  # 6 past days + live today = 7 days
    month_start_iso = today_local.replace(day=1).isoformat()
    year_start_iso = today_local.replace(month=1, day=1).isoformat()
    min_date = min(year_start_iso, week_start_iso, yest_iso)

    daily_map, today_live = await asyncio.gather(
        _load_all_daily_map(min_date, db_file=db_file),
        _get_today_live_stats(db_file=db_file),
    )

    today_summary = {k: today_live[k] for k in _empty_summary().keys()}

    # Yesterday: instant from energy_daily if present, else fallback to raw
    if yest_iso in daily_map:
        yest_summary = _sum_daily_slice(daily_map, yest_iso, yest_iso)
    else:
        yest_summary = await get_summary(bounds[1][1], bounds[1][2], db_file=db_file)

    # Week (rolling), Month, Year: sum completed past days (< today) + live Today
    week_summary = _sum_daily_slice(daily_map, week_start_iso, yest_iso, add_today=today_live)
    month_summary = (
        _sum_daily_slice(daily_map, month_start_iso, yest_iso, add_today=today_live)
        if month_start_iso <= yest_iso
        else dict(today_summary)
    )
    year_summary = (
        _sum_daily_slice(daily_map, year_start_iso, yest_iso, add_today=today_live)
        if year_start_iso <= yest_iso
        else dict(today_summary)
    )

    # Fallback for fresh/test DBs that have raw rows but haven't run daily aggregation yet
    if not daily_map:
        raw_res = await asyncio.gather(
            *(get_summary(s, e, db_file=db_file) for _, s, e in bounds[2:]),
            return_exceptions=True,
        )
        week_summary = raw_res[0] if not isinstance(raw_res[0], Exception) else week_summary
        month_summary = raw_res[1] if not isinstance(raw_res[1], Exception) else month_summary
        year_summary = raw_res[2] if not isinstance(raw_res[2], Exception) else year_summary

    return [
        ("Today", today_summary),
        ("Yesterday", yest_summary),
        ("Week (rolling)", week_summary),
        ("Month", month_summary),
        ("Year", year_summary),
    ]


async def get_daily_history(days: int = 30, db_file: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Return last `days` calendar days of energy totals (energy_daily + live Today) for charts."""
    today_local = get_local_now().date()
    start_date = today_local - timedelta(days=max(1, days - 1))
    today_iso = today_local.isoformat()
    daily_map, today_live = await asyncio.gather(
        _load_all_daily_map(start_date.isoformat(), db_file=db_file),
        _get_today_live_stats(db_file=db_file),
    )

    history: List[Dict[str, Any]] = []
    d = start_date
    while d <= today_local:
        ds = d.isoformat()
        if ds == today_iso:
            row = today_live
        elif ds in daily_map:
            row = daily_map[ds]
        else:
            d += timedelta(days=1)
            continue
        load = float(row.get("load", 0.0))
        g_i = float(row.get("grid_import", 0.0))
        history.append({
            "date": ds,
            "pv": round(float(row.get("pv", 0.0)), 2),
            "battery_discharge": round(float(row.get("battery_discharge", 0.0)), 2),
            "battery_charge": round(float(row.get("battery_charge", 0.0)), 2),
            "grid_import": round(g_i, 2),
            "grid_export": round(float(row.get("grid_export", 0.0)), 2),
            "load": round(load, 2),
            "self_sufficiency_pct": compute_self_sufficiency_pct(load, g_i),
        })
        d += timedelta(days=1)
    return history


# Cache for hourly tariff comparison buckets (60s TTL)
_hourly_cache: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}


async def get_available_months(db_file: Optional[Path] = None) -> List[str]:
    """Return sorted descending list of YYYY-MM months that have data in energy_daily (plus current month)."""
    months = set()
    try:
        async with _connect(db_file) as db:
            cur = await db.execute("SELECT DISTINCT substr(date, 1, 7) FROM energy_daily ORDER BY 1 DESC")
            for row in await cur.fetchall():
                if row and row[0]:
                    months.add(str(row[0]))
    except Exception as e:
        logger.debug(f"get_available_months failed: {e}")
    months.add(get_local_now().strftime("%Y-%m"))
    return sorted(months, reverse=True)


async def get_daily_range(
    start_date_iso: str, end_date_iso: str, db_file: Optional[Path] = None
) -> List[Dict[str, Any]]:
    """Return day-by-day energy totals for any arbitrary [start_date_iso, end_date_iso] range."""
    today_iso = get_local_now().date().isoformat()
    need_today = start_date_iso <= today_iso <= end_date_iso

    async with _connect(db_file, row_factory=True) as db:
        cur = await db.execute(
            """SELECT date, pv_energy_kwh, battery_discharge_kwh, battery_charge_kwh,
                      grid_import_kwh, grid_export_kwh, load_energy_kwh
               FROM energy_daily WHERE date >= ? AND date <= ? ORDER BY date ASC""",
            (start_date_iso, end_date_iso),
        )
        rows = await cur.fetchall()

    daily_map: Dict[str, Dict[str, float]] = {}
    for r in rows:
        daily_map[r["date"]] = {
            "pv": float(r["pv_energy_kwh"] or 0.0),
            "battery_discharge": float(r["battery_discharge_kwh"] or 0.0),
            "battery_charge": float(r["battery_charge_kwh"] or 0.0),
            "grid_import": float(r["grid_import_kwh"] or 0.0),
            "grid_export": float(r["grid_export_kwh"] or 0.0),
            "load": float(r["load_energy_kwh"] or 0.0),
        }

    if need_today:
        today_live = await _get_today_live_stats(db_file=db_file)
        if today_live.get("load", 0.0) > 0.0 or today_live.get("pv", 0.0) > 0.0:
            daily_map[today_iso] = {
                "pv": float(today_live.get("pv", 0.0)),
                "battery_discharge": float(today_live.get("battery_discharge", 0.0)),
                "battery_charge": float(today_live.get("battery_charge", 0.0)),
                "grid_import": float(today_live.get("grid_import", 0.0)),
                "grid_export": float(today_live.get("grid_export", 0.0)),
                "load": float(today_live.get("load", 0.0)),
            }

    out: List[Dict[str, Any]] = []
    for ds in sorted(daily_map.keys()):
        row = daily_map[ds]
        load = row["load"]
        g_i = row["grid_import"]
        out.append({
            "date": ds,
            "pv": round(row["pv"], 2),
            "battery_discharge": round(row["battery_discharge"], 2),
            "battery_charge": round(row["battery_charge"], 2),
            "grid_import": round(g_i, 2),
            "grid_export": round(row["grid_export"], 2),
            "load": round(load, 2),
            "self_sufficiency_pct": compute_self_sufficiency_pct(load, g_i),
        })
    return out


async def get_monthly_overview(months: int = 12, db_file: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Return chronological month-by-month energy totals (up to `months` months) from energy_daily + live Today."""
    today_loc = get_local_now().date()
    today_iso = today_loc.isoformat()
    today_month = today_loc.strftime("%Y-%m")
    # Compute earliest YYYY-MM roughly `months` ago
    y, m = today_loc.year, today_loc.month
    m -= (months - 1)
    while m <= 0:
        m += 12
        y -= 1
    min_date_iso = f"{y:04d}-{m:02d}-01"

    daily_map, today_live = await asyncio.gather(
        _load_all_daily_map(min_date_iso, db_file=db_file),
        _get_today_live_stats(db_file=db_file),
    )

    by_month: Dict[str, Dict[str, float]] = {}
    for ds, vals in daily_map.items():
        if ds == today_iso:
            continue  # use fresh live Today instead of potentially stale energy_daily today row
        ym = ds[:7]
        acc = by_month.setdefault(ym, {"pv": 0.0, "battery_discharge": 0.0, "battery_charge": 0.0, "grid_import": 0.0, "grid_export": 0.0, "load": 0.0})
        for k in acc:
            acc[k] += vals[k]

    if today_live.get("load", 0.0) > 0.0 or today_live.get("pv", 0.0) > 0.0:
        acc = by_month.setdefault(today_month, {"pv": 0.0, "battery_discharge": 0.0, "battery_charge": 0.0, "grid_import": 0.0, "grid_export": 0.0, "load": 0.0})
        for k in acc:
            acc[k] += float(today_live.get(k, 0.0))

    result: List[Dict[str, Any]] = []
    for ym in sorted(by_month.keys()):
        v = by_month[ym]
        load = v["load"]
        g_i = v["grid_import"]
        result.append({
            "month": ym,
            "pv": round(v["pv"], 2),
            "battery_discharge": round(v["battery_discharge"], 2),
            "battery_charge": round(v["battery_charge"], 2),
            "grid_import": round(g_i, 2),
            "grid_export": round(v["grid_export"], 2),
            "load": round(load, 2),
            "self_sufficiency_pct": compute_self_sufficiency_pct(load, g_i),
        })
    return result


async def get_hourly_energy_range(
    start_utc: datetime, end_utc: datetime, db_file: Optional[Path] = None
) -> List[Dict[str, Any]]:
    """Fast lookup of hourly (dt_utc, dt_local, grid_import_kwh, grid_export_kwh, load_kwh) for ANY past range.
    Reads pre-aggregated `energy_hourly` first (<5ms), falling back seamlessly to `power_agg` + `measurements`
    when `energy_hourly` has no rows for that span yet.
    """
    path = _resolve_db(db_file)
    start_hr = start_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H")
    end_hr = end_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H")

    try:
        async with _connect(path) as db:
            cur = await db.execute(
                """SELECT hour_utc, grid_import_kwh, grid_export_kwh, load_kwh
                   FROM energy_hourly
                   WHERE hour_utc >= ? AND hour_utc <= ?
                   ORDER BY hour_utc ASC""",
                (start_hr, end_hr),
            )
            rows = await cur.fetchall()
            if rows:
                out: List[Dict[str, Any]] = []
                for hr_str, gi, ge, ld in rows:
                    try:
                        dt_utc = datetime.fromisoformat(hr_str + ":00:00+00:00")
                        out.append({
                            "dt_utc": dt_utc,
                            "dt_local": to_local(dt_utc),
                            "grid_import_kwh": float(gi or 0.0),
                            "grid_export_kwh": float(ge or 0.0),
                            "load_kwh": float(ld or 0.0),
                        })
                    except Exception:
                        continue
                if out:
                    return out
    except Exception as e:
        logger.debug(f"energy_hourly read fallback: {e}")

    # Fallback: query power_agg + measurements for [start_utc, end_utc]
    now = datetime.now(timezone.utc)
    recent_cutoff = (now - timedelta(days=7)).isoformat()
    mid_cutoff = (now - timedelta(days=14)).isoformat()
    s_iso = start_utc.isoformat()
    e_iso = end_utc.isoformat()

    hourly_map: Dict[str, Tuple[float, float, float]] = {}

    def _add(rows_in: List[tuple]) -> None:
        for hr, gi, ge, ld in rows_in:
            if hr:
                hourly_map[hr] = (float(gi or 0.0), float(ge or 0.0), float(ld or 0.0))

    sql_agg = """
        SELECT substr(timestamp, 1, 13) AS hr,
               AVG(CASE WHEN grid_power > 0 THEN grid_power ELSE 0 END),
               AVG(CASE WHEN grid_power < 0 THEN -grid_power ELSE 0 END),
               AVG(CASE WHEN load_power > 0 THEN load_power ELSE 0 END)
        FROM power_agg
        WHERE resolution_sec=? AND timestamp >= ? AND timestamp <= ?
        GROUP BY hr
    """
    sql_raw = """
        SELECT substr(timestamp, 1, 13) AS hr,
               AVG(CASE WHEN grid_power > 0 THEN grid_power ELSE 0 END),
               AVG(CASE WHEN grid_power < 0 THEN -grid_power ELSE 0 END),
               AVG(CASE WHEN load_power > 0 THEN load_power ELSE 0 END)
        FROM measurements
        WHERE timestamp >= ? AND timestamp <= ?
        GROUP BY hr
    """
    try:
        async with _connect(path) as db:
            if s_iso < mid_cutoff:
                cur = await db.execute(sql_agg, (600, s_iso, min(mid_cutoff, e_iso)))
                _add(await cur.fetchall())
            if e_iso > mid_cutoff and s_iso < recent_cutoff:
                cur = await db.execute(sql_agg, (120, max(s_iso, mid_cutoff), min(recent_cutoff, e_iso)))
                _add(await cur.fetchall())
            if e_iso >= recent_cutoff:
                cur = await db.execute(sql_raw, (max(s_iso, recent_cutoff), e_iso))
                _add(await cur.fetchall())
            # If power_agg had no rows yet for an older span, fall back to raw measurements
            if not hourly_map and s_iso < recent_cutoff:
                cur = await db.execute(sql_raw, (s_iso, e_iso))
                _add(await cur.fetchall())
    except Exception as e:
        logger.debug(f"get_hourly_energy_range fallback failed: {e}")

    out_fb: List[Dict[str, Any]] = []
    for hr_str in sorted(hourly_map.keys()):
        try:
            dt_utc = datetime.fromisoformat(hr_str + ":00:00+00:00")
            gi, ge, ld = hourly_map[hr_str]
            out_fb.append({
                "dt_utc": dt_utc,
                "dt_local": to_local(dt_utc),
                "grid_import_kwh": round(gi, 4),
                "grid_export_kwh": round(ge, 4),
                "load_kwh": round(ld, 4),
            })
        except Exception:
            continue
    return out_fb


async def get_hourly_energy_buckets(days: int = 30, db_file: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Fast hourly grid/load buckets for the last `days` days (uses energy_hourly cache when populated)."""
    path = _resolve_db(db_file)
    ckey = f"{path}|{days}"
    now_mono = time.monotonic()
    cached = _hourly_cache.get(ckey)
    if cached is not None and (now_mono - cached[0]) < 60.0:
        return cached[1]

    now = datetime.now(timezone.utc)
    buckets = await get_hourly_energy_range(now - timedelta(days=days), now, db_file=path)
    _hourly_cache[ckey] = (now_mono, buckets)
    return buckets


async def _update_daily_aggregates(db: aiosqlite.Connection, now: datetime) -> int:
    """Refresh energy_daily for today, yesterday, missing historical dates, and NULL battery_charge_kwh rows."""
    rows_read = 0
    today = now.astimezone(timezone.utc).date()
    yesterday = today - timedelta(days=1)

    cur = await db.execute("SELECT date, battery_charge_kwh FROM energy_daily")
    existing_rows = await cur.fetchall()
    existing_complete = {row[0] for row in existing_rows if row[1] is not None}
    dates_needing_backfill = {row[0] for row in existing_rows if row[1] is None}

    cur = await db.execute("SELECT MIN(timestamp), MAX(timestamp) FROM measurements")
    span = await cur.fetchone()
    if not span or not span[0]:
        return 0

    min_d = _parse_stored_ts(span[0]).date()
    dates_to_do = {today.isoformat(), yesterday.isoformat()} | dates_needing_backfill
    d = min_d
    while d < today:
        ds = d.isoformat()
        if ds not in existing_complete:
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
        energy = _day_energy_full_from_rows(day_rows)
        if energy is None:
            continue
        pv, bat_d, bat_c, g_i, g_e, load = energy
        await db.execute(
            """INSERT INTO energy_daily (
                   date, pv_energy_kwh, battery_discharge_kwh, battery_charge_kwh,
                   grid_import_kwh, grid_export_kwh, load_energy_kwh
               )
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(date) DO UPDATE SET
                 pv_energy_kwh=excluded.pv_energy_kwh,
                 battery_discharge_kwh=excluded.battery_discharge_kwh,
                 battery_charge_kwh=excluded.battery_charge_kwh,
                 grid_import_kwh=excluded.grid_import_kwh,
                 grid_export_kwh=excluded.grid_export_kwh,
                 load_energy_kwh=excluded.load_energy_kwh""",
            (ds, pv, bat_d, bat_c, g_i, g_e, load),
        )
        # Commit per day so long backfills never hold SQLite's write lock across the poller's 2s inserts
        await db.commit()
        await asyncio.sleep(0)
    return rows_read


async def _update_power_aggregates(db: aiosqlite.Connection, start_ts: datetime) -> Tuple[int, int]:
    """Append newly-aged coarse buckets cleanly aligned to bucket boundaries.
    Returns (raw_rows_read, buckets_upserted).
    """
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
            # Re-read the last bucket boundary so any partial edge bucket is cleanly completed & upserted
            try:
                max_dt = _parse_stored_ts(max_ts)
                aligned = int(max_dt.timestamp() // res_sec) * res_sec
                ts_from = datetime.fromtimestamp(aligned, tz=timezone.utc).isoformat()
            except Exception:
                ts_from = max_ts
        if ts_from >= ts_to:
            return 0, 0
        cur = await db.execute(
            """SELECT timestamp, pv_power, battery_power, grid_power, load_power, soc, grid_status
               FROM measurements WHERE timestamp >= ? AND timestamp < ? ORDER BY timestamp""",
            (ts_from, ts_to),
        )
        chunk = await cur.fetchall()
        inserts = _bucket_power_rows(chunk, res_sec)
        if inserts:
            await db.executemany(
                """INSERT INTO power_agg (
                       timestamp, resolution_sec, pv_power, battery_power,
                       grid_power, load_power, soc, grid_status
                   )
                   VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT(timestamp, resolution_sec) DO UPDATE SET
                     pv_power=excluded.pv_power,
                     battery_power=excluded.battery_power,
                     grid_power=excluded.grid_power,
                     load_power=excluded.load_power,
                     soc=excluded.soc,
                     grid_status=excluded.grid_status""",
                inserts,
            )
            await db.commit()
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
    return rows_read, touched


async def _update_energy_hourly(db: aiosqlite.Connection, now: datetime) -> int:
    """Incrementally populate energy_hourly (1 row per UTC hour, ~8,760 rows/year).
    Uses power_agg (600s/120s) for older hours (>7d) and raw measurements for recent 7d,
    so initial full-year backfill finishes in <0.3s and hourly updates take <15ms.
    """
    cur = await db.execute("SELECT MAX(hour_utc) FROM energy_hourly")
    max_hr = (await cur.fetchone() or (None,))[0]

    recent_cutoff = (now - timedelta(days=7)).isoformat()
    mid_cutoff = (now - timedelta(days=14)).isoformat()

    if max_hr:
        # Recompute last 26 hours to keep edge/recent hours completely fresh
        since_iso = (now - timedelta(hours=26)).isoformat()
        if max_hr < since_iso[:13]:
            since_iso = max_hr + ":00:00+00:00"
    else:
        since_iso = "0000"

    hourly: Dict[str, Tuple[float, float, float, float, float, float]] = {}

    def _merge(rows: List[tuple]) -> None:
        for hr, pv, bd, bc, gi, ge, ld in rows:
            if not hr:
                continue
            hourly[hr] = (
                round(float(pv or 0.0), 4),
                round(float(bd or 0.0), 4),
                round(float(bc or 0.0), 4),
                round(float(gi or 0.0), 4),
                round(float(ge or 0.0), 4),
                round(float(ld or 0.0), 4),
            )

    sql_agg = """
        SELECT substr(timestamp, 1, 13) AS hr,
               AVG(CASE WHEN pv_power > 0 THEN pv_power ELSE 0 END),
               AVG(CASE WHEN battery_power < 0 THEN -battery_power ELSE 0 END),
               AVG(CASE WHEN battery_power > 0 THEN battery_power ELSE 0 END),
               AVG(CASE WHEN grid_power > 0 THEN grid_power ELSE 0 END),
               AVG(CASE WHEN grid_power < 0 THEN -grid_power ELSE 0 END),
               AVG(CASE WHEN load_power > 0 THEN load_power ELSE 0 END)
        FROM power_agg
        WHERE resolution_sec=? AND timestamp >= ? AND timestamp < ?
        GROUP BY hr
    """
    sql_raw = """
        SELECT substr(timestamp, 1, 13) AS hr,
               AVG(CASE WHEN pv_power > 0 THEN pv_power ELSE 0 END),
               AVG(CASE WHEN battery_power < 0 THEN -battery_power ELSE 0 END),
               AVG(CASE WHEN battery_power > 0 THEN battery_power ELSE 0 END),
               AVG(CASE WHEN grid_power > 0 THEN grid_power ELSE 0 END),
               AVG(CASE WHEN grid_power < 0 THEN -grid_power ELSE 0 END),
               AVG(CASE WHEN load_power > 0 THEN load_power ELSE 0 END)
        FROM measurements
        WHERE timestamp >= ?
        GROUP BY hr
    """

    if since_iso < mid_cutoff:
        cur = await db.execute(sql_agg, (600, since_iso, mid_cutoff))
        _merge(await cur.fetchall())
    if since_iso < recent_cutoff:
        cur = await db.execute(sql_agg, (120, max(since_iso, mid_cutoff), recent_cutoff))
        _merge(await cur.fetchall())
    cur = await db.execute(sql_raw, (max(since_iso, recent_cutoff),))
    _merge(await cur.fetchall())

    if hourly:
        rows_to_upsert = [(hr, *vals) for hr, vals in sorted(hourly.items())]
        await db.executemany(
            """INSERT INTO energy_hourly (
                   hour_utc, pv_kwh, battery_discharge_kwh, battery_charge_kwh,
                   grid_import_kwh, grid_export_kwh, load_kwh
               )
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(hour_utc) DO UPDATE SET
                 pv_kwh=excluded.pv_kwh,
                 battery_discharge_kwh=excluded.battery_discharge_kwh,
                 battery_charge_kwh=excluded.battery_charge_kwh,
                 grid_import_kwh=excluded.grid_import_kwh,
                 grid_export_kwh=excluded.grid_export_kwh,
                 load_kwh=excluded.load_kwh""",
            rows_to_upsert,
        )
        await db.commit()
    return len(hourly)


async def aggregate_old_data(db_file: Optional[Path] = None) -> int:
    """Incrementally refresh energy_daily + power_agg + energy_hourly. Never deletes raw measurements."""
    start_ts = datetime.now(timezone.utc)
    start_perf = time.perf_counter()
    rows_processed = 0
    aggs_touched = 0
    errors: List[str] = []
    status = "success"
    cutoff = (start_ts - timedelta(days=1)).isoformat()
    logged_in_tx = False

    try:
        async with _connect(db_file) as db:
            try:
                rows_processed += await _update_daily_aggregates(db, start_ts)
            except Exception as daily_err:
                logger.warning(f"Daily update failed: {daily_err}")
                errors.append(f"daily: {daily_err}")
            try:
                power_rows, upserts = await _update_power_aggregates(db, start_ts)
                rows_processed += power_rows
                aggs_touched = upserts
            except Exception as pa_err:
                logger.warning(f"Power agg update failed: {pa_err}")
                errors.append(f"power_agg: {pa_err}")
            try:
                await _update_energy_hourly(db, start_ts)
            except Exception as hr_err:
                logger.warning(f"Hourly energy update failed: {hr_err}")
                errors.append(f"energy_hourly: {hr_err}")

            await db.execute(
                "DELETE FROM aggregation_runs WHERE run_timestamp < ?",
                ((start_ts - timedelta(days=90)).isoformat(),),
            )
            if errors:
                status = "partial_error"
            duration = round(time.perf_counter() - start_perf, 3)
            await db.execute(
                """INSERT INTO aggregation_runs (
                       run_timestamp, duration_seconds, rows_processed,
                       buckets_created, status, error_message, cutoff_time
                   )
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    start_ts.isoformat(),
                    duration,
                    rows_processed,
                    aggs_touched,
                    status,
                    "; ".join(errors) if errors else None,
                    cutoff,
                ),
            )
            await db.commit()
            logged_in_tx = True
            logger.info(
                f"Maintenance: incremental daily+power_agg "
                f"rows_read={rows_processed} upserts={aggs_touched} "
                f"status={status} ({duration:.3f}s, raw preserved)"
            )
    except Exception as e:
        status = "error"
        errors.append(str(e))
        logger.error(f"Aggregation run error: {e}")

    if not logged_in_tx:
        duration = round(time.perf_counter() - start_perf, 3)
        try:
            async with _connect(db_file) as db:
                await db.execute(
                    """INSERT INTO aggregation_runs (
                           run_timestamp, duration_seconds, rows_processed,
                           buckets_created, status, error_message, cutoff_time
                       )
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        start_ts.isoformat(),
                        duration,
                        rows_processed,
                        aggs_touched,
                        status,
                        "; ".join(errors) if errors else None,
                        cutoff,
                    ),
                )
                await db.commit()
        except Exception as log_err:
            logger.error(f"Failed to log aggregation run: {log_err}")

    return rows_processed


async def _fetch_power_agg(
    db: aiosqlite.Connection, res_sec: int, ts_start: str, ts_end: str
) -> List[Dict[str, Any]]:
    if ts_start >= ts_end:
        return []
    async with db.execute(
        """SELECT timestamp, pv_power, battery_power, grid_power, load_power, soc, grid_status
           FROM power_agg
           WHERE resolution_sec=? AND timestamp >= ? AND timestamp < ?
           ORDER BY timestamp ASC""",
        (res_sec, ts_start, ts_end),
    ) as cur:
        return [dict(r) for r in await cur.fetchall()]


async def get_composite_readings(hours: int, db_file: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Return stitched chart series for the last `hours` hours."""
    now = datetime.now(timezone.utc)
    return await get_composite_readings_range(now - timedelta(hours=hours), now, db_file=db_file)


async def get_today_timeline_points(
    since: datetime, until: datetime, db_file: Optional[Path] = None
) -> List[Dict[str, Any]]:
    """Fast 1-minute SQL-bucketed power + SOC timeline for Today's Dashboard curve (<60ms, <=1440 pts)."""
    try:
        async with _connect(db_file) as db:
            cur = await db.execute(
                """SELECT substr(timestamp, 1, 16) AS mn,
                          AVG(pv_power), AVG(battery_power), AVG(grid_power), AVG(load_power), AVG(soc)
                   FROM measurements
                   WHERE timestamp >= ? AND timestamp <= ?
                   GROUP BY mn
                   ORDER BY mn ASC""",
                (since.isoformat(), until.isoformat()),
            )
            rows = await cur.fetchall()
            out: List[Dict[str, Any]] = []
            for mn, pv, bat, grd, ld, soc in rows:
                if not mn:
                    continue
                out.append({
                    "timestamp": mn + ":00+00:00",
                    "pv_power": round(float(pv or 0.0), 3),
                    "battery_power": round(float(bat or 0.0), 3),
                    "grid_power": round(float(grd or 0.0), 3),
                    "load_power": round(float(ld or 0.0), 3),
                    "soc": round(float(soc), 1) if soc is not None else None,
                })
            return out
    except Exception as e:
        logger.debug(f"get_today_timeline_points failed: {e}")
        return []


async def get_composite_readings_range(
    since: datetime,
    until: datetime,
    db_file: Optional[Path] = None,
    high_res: bool = False,
) -> List[Dict[str, Any]]:
    """Return smart-resolution stitched chart series for [since, until]:
      - high_res=True & span <= 48h: full raw precision from `measurements` (even for past dates!)
      - span > 45 days: hourly SQL downsampling (~720-8760 pts, <50ms) so multi-month charts never stall
      - last 7d: full raw precision
      - 7d..14d ago: 2-min `power_agg`
      - >14d ago (e.g., past month like July): 10-min `power_agg` (~4,464 pts/month, <30ms)
    """
    now = datetime.now(timezone.utc)
    span_hours = max(0.0, (until - since).total_seconds() / 3600.0)
    since_iso = since.isoformat()
    until_iso = until.isoformat()

    try:
        async with _connect(db_file, row_factory=True) as db:
            # Explicit full-resolution raw read for <=48h past day inspection
            if high_res and span_hours <= 48.5:
                async with db.execute(
                    """SELECT timestamp, soc, pv_power, battery_power, grid_power, load_power, grid_status
                       FROM measurements WHERE timestamp >= ? AND timestamp <= ? ORDER BY timestamp ASC""",
                    (since_iso, until_iso),
                ) as cur:
                    return [dict(r) for r in await cur.fetchall()]

            # Long multi-month ranges (>45 days): hourly averages in SQL so browser stays silky smooth
            if span_hours > 24 * 45:
                recent_cutoff = (now - timedelta(days=7)).isoformat()
                mid_cutoff = (now - timedelta(days=14)).isoformat()
                hourly_pts: Dict[str, Dict[str, Any]] = {}

                def _add_hr(rows_in) -> None:
                    for r in rows_in:
                        hr = r[0]
                        if hr:
                            hourly_pts[hr] = {
                                "timestamp": hr + ":00:00+00:00",
                                "pv_power": round(float(r[1] or 0.0), 3),
                                "battery_power": round(float(r[2] or 0.0), 3),
                                "grid_power": round(float(r[3] or 0.0), 3),
                                "load_power": round(float(r[4] or 0.0), 3),
                                "soc": round(float(r[5]), 1) if r[5] is not None else None,
                                "grid_status": int(r[6]) if r[6] is not None else 0,
                            }

                sql_hr_agg = """
                    SELECT substr(timestamp, 1, 13) AS hr,
                           AVG(pv_power), AVG(battery_power), AVG(grid_power),
                           AVG(load_power), AVG(soc), MAX(grid_status)
                    FROM power_agg
                    WHERE resolution_sec=? AND timestamp >= ? AND timestamp <= ?
                    GROUP BY hr
                """
                sql_hr_raw = """
                    SELECT substr(timestamp, 1, 13) AS hr,
                           AVG(pv_power), AVG(battery_power), AVG(grid_power),
                           AVG(load_power), AVG(soc), MAX(grid_status)
                    FROM measurements
                    WHERE timestamp >= ? AND timestamp <= ?
                    GROUP BY hr
                """
                if since_iso < mid_cutoff:
                    cur = await db.execute(sql_hr_agg, (600, since_iso, min(mid_cutoff, until_iso)))
                    _add_hr(await cur.fetchall())
                if until_iso > mid_cutoff and since_iso < recent_cutoff:
                    cur = await db.execute(sql_hr_agg, (120, max(since_iso, mid_cutoff), min(recent_cutoff, until_iso)))
                    _add_hr(await cur.fetchall())
                if until_iso >= recent_cutoff:
                    cur = await db.execute(sql_hr_raw, (max(since_iso, recent_cutoff), until_iso))
                    _add_hr(await cur.fetchall())
                if not hourly_pts and since_iso < recent_cutoff:
                    cur = await db.execute(sql_hr_raw, (since_iso, until_iso))
                    _add_hr(await cur.fetchall())
                return [hourly_pts[k] for k in sorted(hourly_pts.keys())]

            recent_cutoff = (now - timedelta(days=7)).isoformat()
            mid_cutoff = (now - timedelta(days=14)).isoformat()

            if since_iso >= recent_cutoff:
                async with db.execute(
                    """SELECT timestamp, soc, pv_power, battery_power, grid_power, load_power, grid_status
                       FROM measurements WHERE timestamp >= ? AND timestamp <= ? ORDER BY timestamp ASC""",
                    (since_iso, until_iso),
                ) as cur:
                    return [dict(r) for r in await cur.fetchall()]

            recent_rows: List[Dict[str, Any]] = []
            if until_iso >= recent_cutoff:
                async with db.execute(
                    """SELECT timestamp, soc, pv_power, battery_power, grid_power, load_power, grid_status
                       FROM measurements WHERE timestamp >= ? AND timestamp <= ? ORDER BY timestamp ASC""",
                    (max(since_iso, recent_cutoff), until_iso),
                ) as cur:
                    recent_rows = [dict(r) for r in await cur.fetchall()]

            old_rows: List[Dict[str, Any]] = []
            if since_iso < mid_cutoff:
                old_rows.extend(await _fetch_power_agg(db, 600, since_iso, min(mid_cutoff, until_iso)))
            if until_iso > mid_cutoff and since_iso < recent_cutoff:
                old_rows.extend(await _fetch_power_agg(db, 120, max(since_iso, mid_cutoff), min(recent_cutoff, until_iso)))

            # If power_agg is not yet populated for this older range, gracefully fall back to raw measurements
            if not old_rows and since_iso < recent_cutoff:
                async with db.execute(
                    """SELECT timestamp, soc, pv_power, battery_power, grid_power, load_power, grid_status
                       FROM measurements WHERE timestamp >= ? AND timestamp < ? ORDER BY timestamp ASC""",
                    (since_iso, min(recent_cutoff, until_iso)),
                ) as cur:
                    old_rows = [dict(r) for r in await cur.fetchall()]

            seen = set()
            uniq: List[Dict[str, Any]] = []
            for r in sorted(old_rows + recent_rows, key=lambda x: x.get("timestamp", "")):
                k = r.get("timestamp")
                if k not in seen:
                    seen.add(k)
                    uniq.append(r)
            return uniq
    except Exception as e:
        logger.warning(f"get_composite_readings_range error, falling back to raw: {e}")
        return await get_readings_range(since, until, db_file=db_file)
