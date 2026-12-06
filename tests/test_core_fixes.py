#!/usr/bin/env python3
"""Unit tests for core review fixes: energy math, self-sufficiency, gap capping,
battery_charge_kwh daily migration/backfill, bucket alignment, batching, config cache,
and smoothing accuracy.
"""
import asyncio
import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PORT", "8081")
os.environ.setdefault("SIGENSTOR_DB", str(ROOT / "data" / "sigenstor_dev.db"))
sys.path.insert(0, str(ROOT))

from sigenstor import analytics, charts, config, db  # noqa: E402
from sigenstor.modbus_client import SigenModbusClient, _build_register_batches  # noqa: E402


def test_self_sufficiency_physical_formula():
    # 354 kWh grid import out of 800 kWh load -> 55.75% self-sufficient (NOT 100%!)
    pct = analytics.compute_self_sufficiency_pct(800.0, 354.0)
    assert abs(pct - 55.75) < 0.01, f"expected 55.75, got {pct}"
    assert analytics.compute_self_sufficiency_pct(10.0, 0.0) == 100.0
    assert analytics.compute_self_sufficiency_pct(10.0, 15.0) == 0.0
    assert analytics.compute_self_sufficiency_pct(0.0, 0.0) == 0.0


def test_gap_capped_trapezoidal_integration():
    # Two readings 6 hours apart at 4 kW should NOT invent 24 kWh of phantom energy
    t0 = datetime(2026, 8, 1, 8, 0, tzinfo=timezone.utc)
    rows = [
        {"timestamp": t0.isoformat(), "pv_power": 4.0, "battery_power": 1.0, "grid_power": 0.0, "load_power": 3.0},
        {"timestamp": (t0 + timedelta(minutes=30)).isoformat(), "pv_power": 4.0, "battery_power": 1.0, "grid_power": 0.0, "load_power": 3.0},
        # 6-hour outage gap (> 1 hour cap)
        {"timestamp": (t0 + timedelta(hours=6, minutes=30)).isoformat(), "pv_power": 4.0, "battery_power": 1.0, "grid_power": 0.0, "load_power": 3.0},
        {"timestamp": (t0 + timedelta(hours=7)).isoformat(), "pv_power": 4.0, "battery_power": 1.0, "grid_power": 0.0, "load_power": 3.0},
    ]
    # Only two 30-min segments = 1 hour total -> 4.0 kWh PV, 1.0 kWh bat charge, 3.0 kWh load
    pv, bat_d, bat_c, g_i, g_e, load = analytics.integrate_energy_flows(rows)
    assert abs(pv - 4.0) < 0.001, f"phantom energy leaked across gap: pv={pv}"
    assert abs(bat_c - 1.0) < 0.001, f"bat_c={bat_c}"
    assert abs(bat_d - 0.0) < 0.001
    assert abs(load - 3.0) < 0.001
    assert abs(analytics.compute_energy_kwh(rows, "pv_power") - 4.0) < 0.001


def test_smooth_rows_non_cascading():
    rows = [
        {"timestamp": "t0", "pv_power": 0.0},
        {"timestamp": "t1", "pv_power": 0.0},
        {"timestamp": "t2", "pv_power": 9.0},
        {"timestamp": "t3", "pv_power": 0.0},
    ]
    out = analytics.smooth_rows(rows, 3)
    # True 3-sample trailing moving average:
    # i=2: (0 + 0 + 9) / 3 = 3.0
    # i=3: (0 + 9 + 0) / 3 = 3.0  (cascading bug previously gave (0 + 3 + 0) / 3 = 1.0!)
    assert abs(out[2]["pv_power"] - 3.0) < 1e-6
    assert abs(out[3]["pv_power"] - 3.0) < 1e-6, f"cascading bug detected: {out[3]['pv_power']}"
    # Originals must remain untouched
    assert rows[2]["pv_power"] == 9.0


def test_bucket_alignment_prevents_duplicates():
    base = datetime(2026, 8, 1, 12, 0, tzinfo=timezone.utc)
    # Two samples inside the SAME 10-minute bucket (12:00..12:10), starting at different offsets
    b1 = analytics._bucket_power_rows([( (base + timedelta(seconds=15)).isoformat(), 2.0, 0.0, 0.0, 1.0, 80.0, 0 )], 600)
    b2 = analytics._bucket_power_rows([( (base + timedelta(seconds=45)).isoformat(), 4.0, 0.0, 0.0, 1.0, 81.0, 0 )], 600)
    # Both MUST produce the exact same canonical bucket start timestamp (12:00:00+00:00)
    assert b1[0][0] == b2[0][0] == base.isoformat(), (b1[0][0], b2[0][0])


def test_modbus_register_batching_and_decode():
    batches = _build_register_batches(config.REGISTERS)
    # Default 9 registers span 30005..30014 and 30035..30044 -> exactly 2 batches!
    assert len(batches) == 2, f"Expected 2 batches, got {len(batches)}: {batches}"
    client = SigenModbusClient("127.0.0.1", 502, 247)
    assert client._decode([500], "uint16") == 500
    assert client._decode([0xFFFF], "int16") == -1
    assert client._decode([0xFFFF, 0xFC18], "int32") == -1000
    try:
        client._decode([1], "unknown_type")
        assert False, "should raise ValueError on unknown dtype"
    except ValueError:
        pass


def test_config_caching_deep_copy_and_atomic_save():
    with tempfile.TemporaryDirectory() as td:
        prev_cfg_file = config.CONFIG_FILE
        config.CONFIG_FILE = Path(td) / "config.json"
        config.invalidate_config_cache()
        try:
            c1 = config.load_config()
            c1["power_visible"]["PV"] = False  # mutate caller dict
            c2 = config.load_config()
            assert c2["power_visible"]["PV"] is True, "cache leaked mutable nested dict!"

            c2["buy_price_grosze"] = 99
            config.save_config(c2)
            c3 = config.load_config()
            assert c3["buy_price_grosze"] == 99
            assert json.loads(config.CONFIG_FILE.read_text(encoding="utf-8"))["buy_price_grosze"] == 99
        finally:
            config.CONFIG_FILE = prev_cfg_file
            config.invalidate_config_cache()


def test_daily_battery_charge_migration_and_hybrid_summary():
    with tempfile.TemporaryDirectory() as td:
        db_path = Path(td) / "legacy.db"
        # Simulate a legacy DB without battery_charge_kwh / battery_voltage / inverter_temp
        conn = sqlite3.connect(str(db_path))
        conn.executescript("""
            CREATE TABLE measurements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                soc REAL, pv_power REAL, battery_power REAL,
                grid_power REAL, load_power REAL, grid_status INTEGER
            );
            CREATE TABLE energy_daily (
                date TEXT PRIMARY KEY,
                pv_energy_kwh REAL DEFAULT 0,
                battery_discharge_kwh REAL DEFAULT 0,
                grid_import_kwh REAL DEFAULT 0,
                grid_export_kwh REAL DEFAULT 0,
                load_energy_kwh REAL DEFAULT 0
            );
        """)
        now = datetime.now(timezone.utc)
        # Seed 5 days ago (past day with battery charging at +2 kW for 2 hours -> 4 kWh charged)
        d_past = (now - timedelta(days=5)).replace(hour=10, minute=0, second=0, microsecond=0)
        for h in range(3):
            conn.execute(
                "INSERT INTO measurements (timestamp, soc, pv_power, battery_power, grid_power, load_power, grid_status) "
                "VALUES (?,?,?,?,?,?,?)",
                ((d_past + timedelta(hours=h)).isoformat(), 60.0, 3.0, 2.0, 0.0, 1.0, 0),
            )
        # Pre-existing legacy daily row (NULL battery_charge_kwh after migration -> must backfill!)
        conn.execute(
            "INSERT INTO energy_daily (date, pv_energy_kwh, battery_discharge_kwh, grid_import_kwh, grid_export_kwh, load_energy_kwh) "
            "VALUES (?, 6.0, 0.0, 0.0, 0.0, 2.0)",
            (d_past.date().isoformat(),),
        )
        # Also insert live samples for TODAY (not yet aggregated)
        today_start = now.replace(hour=0, minute=10, second=0, microsecond=0)
        if today_start > now:
            today_start = now - timedelta(minutes=30)
        t_live_0 = max(now.replace(hour=0, minute=0, second=0, microsecond=0), now - timedelta(minutes=30))
        t_live_1 = now
        if (t_live_1 - t_live_0).total_seconds() >= 60:
            conn.execute(
                "INSERT INTO measurements (timestamp, soc, pv_power, battery_power, grid_power, load_power, grid_status) "
                "VALUES (?,?,?,?,?,?,?)",
                (t_live_0.isoformat(), 70.0, 2.0, 0.0, 0.0, 2.0, 0),
            )
            conn.execute(
                "INSERT INTO measurements (timestamp, soc, pv_power, battery_power, grid_power, load_power, grid_status) "
                "VALUES (?,?,?,?,?,?,?)",
                (t_live_1.isoformat(), 70.0, 2.0, 0.0, 0.0, 2.0, 0),
            )
        conn.commit()
        conn.close()

        async def _verify():
            await db.init_db(db_path)
            await db.aggregate_old_data(db_path)
            summary = await db.get_summary(now - timedelta(days=7), now, db_file=db_path)
            assert summary["battery_charge"] >= 3.9, f"Expected backfilled battery_charge ~4.0, got {summary}"
            assert summary["used_daily"] is True
            assert summary["pv"] >= 6.0

            # Also verify non-overlapping composite query works cleanly
            comp = await db.get_composite_readings(24 * 30, db_file=db_path)
            assert isinstance(comp, list) and len(comp) > 0

        asyncio.run(_verify())


def test_cost_chart_builder():
    t0 = datetime(2026, 8, 1, 10, 0, tzinfo=timezone.utc)
    rows = [
        {"timestamp": t0.isoformat(), "grid_power": 2.0},
        {"timestamp": (t0 + timedelta(hours=1)).isoformat(), "grid_power": 2.0},
        {"timestamp": (t0 + timedelta(hours=2)).isoformat(), "grid_power": -2.0},
    ]
    fig = charts.create_cost_chart(rows, buy_pln=1.0, sell_pln=0.5)
    assert fig is not None
    # 1h @ +2kW * 1.0 PLN = +2.00 PLN (200 gr); 2nd hour avg grid = 0 -> net 200 gr
    assert fig.data[0].y[-1] == 200


if __name__ == "__main__":
    test_self_sufficiency_physical_formula()
    print("PASS self-sufficiency")
    test_gap_capped_trapezoidal_integration()
    print("PASS gap-capped integration")
    test_smooth_rows_non_cascading()
    print("PASS non-cascading smoothing")
    test_bucket_alignment_prevents_duplicates()
    print("PASS canonical bucket alignment")
    test_modbus_register_batching_and_decode()
    print("PASS modbus batching & decode")
    test_config_caching_deep_copy_and_atomic_save()
    print("PASS config caching & atomic save")
    test_daily_battery_charge_migration_and_hybrid_summary()
    print("PASS legacy migration, backfill & hybrid summary")
    test_cost_chart_builder()
    print("PASS cost chart builder")
    print("ALL CORE FIX TESTS PASSED")
