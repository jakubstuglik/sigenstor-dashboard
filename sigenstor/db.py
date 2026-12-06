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
    integrate_energy_flows,
)
from .config import DATA_DIR, DB_FILE as _DEFAULT_DB_FILE, PROD_DB_FILE, logger
from .models import Reading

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


async def get_summary(start: datetime, end: datetime, db_file: Optional[Path] = None) -> Dict[str, Any]:
    """Compute energy summary for [start, end].
    For multi-day periods (>2 days), uses a hybrid fast path:
      - Pre-aggregated energy_daily for completed past UTC days (< today UTC)
      - Live raw trapezoidal integration for today UTC (if end falls in today)
    Falls back to full raw integration if energy_daily has no rows for the range.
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

                # Add live today raw slice so multi-day summaries include the latest readings
                if end > today_utc:
                    today_rows = await get_readings_range(max(start, today_utc), end, db_file=db_file)
                    today_flows = integrate_energy_flows(today_rows)
                    if today_flows:
                        tpv, tbd, tbc, tgi, tge, tload = today_flows
                        pv += tpv
                        bat_d += tbd
                        bat_c += tbc
                        g_i += tgi
                        g_e += tge
                        load += tload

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


async def get_multi_period_summaries(db_file: Optional[Path] = None) -> List[Tuple[str, Dict[str, Any]]]:
    """Fetch Today, Yesterday, Week (rolling), Month, Year summaries in parallel."""
    bounds = compute_period_boundaries()
    results = await asyncio.gather(
        *(get_summary(s, e, db_file=db_file) for _, s, e in bounds),
        return_exceptions=True,
    )
    out: List[Tuple[str, Dict[str, Any]]] = []
    for (label, _, _), res in zip(bounds, results):
        if isinstance(res, Exception):
            logger.debug(f"Summary error for {label}: {res}")
            out.append((label, _empty_summary()))
        else:
            out.append((label, res))
    return out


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


async def aggregate_old_data(db_file: Optional[Path] = None) -> int:
    """Incrementally refresh energy_daily + power_agg. Never deletes raw measurements."""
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
    """Return stitched chart series:
      - <=7d: full raw precision
      - 7d..14d: 2-min power_agg + raw last 7d
      - >14d: 10-min power_agg (<14d ago) + 2-min power_agg (14d..7d ago) + raw last 7d
    Strictly non-overlapping bands; falls back safely to raw on error.
    """
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=hours)
    try:
        async with _connect(db_file, row_factory=True) as db:
            if hours <= 24 * 7:
                async with db.execute(
                    """SELECT timestamp, soc, pv_power, battery_power, grid_power, load_power, grid_status
                       FROM measurements WHERE timestamp >= ? ORDER BY timestamp ASC""",
                    (since.isoformat(),),
                ) as cur:
                    return [dict(r) for r in await cur.fetchall()]

            recent_cutoff = (now - timedelta(days=7)).isoformat()
            mid_cutoff = (now - timedelta(days=14)).isoformat()
            since_iso = since.isoformat()

            async with db.execute(
                """SELECT timestamp, soc, pv_power, battery_power, grid_power, load_power, grid_status
                   FROM measurements WHERE timestamp >= ? ORDER BY timestamp ASC""",
                (max(since_iso, recent_cutoff),),
            ) as cur:
                recent_rows = [dict(r) for r in await cur.fetchall()]

            old_rows: List[Dict[str, Any]] = []
            if since_iso < mid_cutoff:
                old_rows.extend(await _fetch_power_agg(db, 600, since_iso, mid_cutoff))
            old_rows.extend(await _fetch_power_agg(db, 120, max(since_iso, mid_cutoff), recent_cutoff))

            seen = set()
            uniq: List[Dict[str, Any]] = []
            for r in sorted(old_rows + recent_rows, key=lambda x: x.get("timestamp", "")):
                k = r.get("timestamp")
                if k not in seen:
                    seen.add(k)
                    uniq.append(r)
            return uniq
    except Exception as e:
        logger.warning(f"get_composite_readings error, falling back to raw: {e}")
        return await get_readings_since(since, db_file=db_file)
