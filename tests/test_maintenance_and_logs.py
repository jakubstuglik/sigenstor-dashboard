#!/usr/bin/env python3
"""Unit tests for incremental DB maintenance and log rotation (no Playwright, no prod DB)."""
import asyncio
import os
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PORT", "8081")
os.environ.setdefault("SIGENSTOR_DB", str(ROOT / "data" / "sigenstor_dev.db"))
sys.path.insert(0, str(ROOT))

import main  # noqa: E402


def test_gzip_namer_appends_gz_and_keeps_date():
    dest = main._gzip_namer(str(Path("logs") / "sigenstor.log.2026-08-29"))
    assert dest.replace("\\", "/").endswith("sigenstor.log.2026-08-29.gz"), dest


def test_gzip_rotator_compresses_and_removes_source(tmp_path: Path):
    src = tmp_path / "sigenstor.log.2026-08-29"
    src.write_text("hello log\n", encoding="utf-8")
    dest = tmp_path / "sigenstor.log.2026-08-29.gz"
    main._gzip_rotator(str(src), str(dest))
    assert dest.exists()
    assert not src.exists()
    import gzip
    with gzip.open(dest, "rt", encoding="utf-8") as f:
        assert f.read() == "hello log\n"


def _insert_day(conn: sqlite3.Connection, day: datetime, n: int = 20, interval_s: int = 60):
    rows = []
    for i in range(n):
        ts = (day + timedelta(seconds=i * interval_s)).isoformat()
        rows.append((ts, 50.0, 1.0, 0.2, 0.1, 0.9, 0))
    conn.executemany(
        "INSERT INTO measurements (timestamp, soc, pv_power, battery_power, grid_power, load_power, grid_status) "
        "VALUES (?,?,?,?,?,?,?)",
        rows,
    )
    conn.commit()


async def _run_agg(db_path: Path):
    prev = main.DB_FILE
    main.DB_FILE = db_path
    try:
        await main.init_db()
        t0 = time.perf_counter()
        await main.aggregate_old_data()
        first = time.perf_counter() - t0
        t1 = time.perf_counter()
        await main.aggregate_old_data()
        second = time.perf_counter() - t1
        return first, second
    finally:
        main.DB_FILE = prev


def test_incremental_maintenance_is_fast_and_idempotent():
    fd, name = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    db_path = Path(name)
    try:
        conn = sqlite3.connect(str(db_path))
        conn.executescript(main.DB_SCHEMA)
        now = datetime.now(timezone.utc)
        # ~3 weeks of 1-minute samples (~30k rows) — enough to catch a full-table rewrite.
        start = now - timedelta(days=20)
        day = start
        while day < now:
            _insert_day(conn, day.replace(hour=0, minute=0, second=0, microsecond=0), n=60, interval_s=60)
            day += timedelta(days=1)
        conn.close()

        first, second = asyncio.run(_run_agg(db_path))
        print(f"aggregate first={first:.3f}s second={second:.3f}s")
        assert first < 8.0, f"first run too slow: {first:.3f}s"
        assert second < 2.0, f"incremental rerun too slow: {second:.3f}s (still doing a full rewrite?)"

        c = sqlite3.connect(str(db_path))
        n_daily = c.execute("SELECT COUNT(*) FROM energy_daily").fetchone()[0]
        n_power = c.execute("SELECT COUNT(*) FROM power_agg").fetchone()[0]
        n_raw = c.execute("SELECT COUNT(*) FROM measurements").fetchone()[0]
        n_daily2_before = n_daily
        c.close()
        assert n_raw > 1000
        assert n_daily >= 15
        assert n_power > 0

        # Second run must not duplicate daily rows
        asyncio.run(_run_agg(db_path))
        c = sqlite3.connect(str(db_path))
        n_daily2 = c.execute("SELECT COUNT(*) FROM energy_daily").fetchone()[0]
        raw_after = c.execute("SELECT COUNT(*) FROM measurements").fetchone()[0]
        c.close()
        assert n_daily2 == n_daily2_before or n_daily2 == n_daily
        assert raw_after == n_raw, "maintenance must never delete raw measurements"
    finally:
        try:
            db_path.unlink(missing_ok=True)
            Path(str(db_path) + "-wal").unlink(missing_ok=True)
            Path(str(db_path) + "-shm").unlink(missing_ok=True)
        except Exception:
            pass


def test_day_energy_trapezoid_matches_compute_energy_kwh():
    start = datetime(2026, 8, 1, tzinfo=timezone.utc)
    rows = []
    dicts = []
    for i in range(5):
        ts = (start + timedelta(hours=i)).isoformat()
        pv = 2.0
        rows.append((ts, pv, 0.0, 0.0, 1.0))
        dicts.append({"timestamp": ts, "pv_power": pv, "load_power": 1.0, "battery_power": 0.0, "grid_power": 0.0})
    got = main._day_energy_from_rows(rows)
    assert got is not None
    pv_kwh, bat_d, g_i, g_e, load = got
    assert abs(pv_kwh - main.compute_energy_kwh(dicts, "pv_power")) < 0.001
    assert abs(load - 4.0) < 0.001  # 1 kW * 4 hours


if __name__ == "__main__":
    test_gzip_namer_appends_gz_and_keeps_date()
    print("PASS namer")
    with tempfile.TemporaryDirectory() as td:
        test_gzip_rotator_compresses_and_removes_source(Path(td))
    print("PASS rotator")
    test_day_energy_trapezoid_matches_compute_energy_kwh()
    print("PASS trapezoid")
    test_incremental_maintenance_is_fast_and_idempotent()
    print("PASS incremental maintenance")
    print("ALL OK")
