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
    fig = charts.create_cost_chart(rows, buy_pln=1.0, sell_pln=0.5, tariff_id="custom", billing_mode="net_billing_fixed")
    assert fig is not None
    # 1h @ +2kW * 1.0 PLN = +2.00 PLN; 2nd hour avg grid = 0 -> net 2.00 PLN
    assert abs(fig.data[0].y[-1] - 2.0) < 0.01, fig.data[0].y[-1]


def test_tauron_tariffs_zones_holidays_and_comparator():
    from datetime import date
    from sigenstor import tariffs

    # Polish statutory holidays (2026: Easter Sunday = Apr 5, Corpus Christi = Jun 4, Wigilia = Dec 24)
    assert tariffs.is_polish_holiday(date(2026, 1, 1))
    assert tariffs.is_polish_holiday(date(2026, 4, 6))   # Easter Monday 2026
    assert tariffs.is_polish_holiday(date(2026, 6, 4))   # Corpus Christi 2026
    assert tariffs.is_polish_holiday(date(2026, 12, 24)) # Wigilia
    assert not tariffs.is_polish_holiday(date(2026, 12, 2))  # ordinary Wednesday

    # G13 winter weekday afternoon peak (16:00-21:00) -> 1.50 PLN
    z_g13_peak = tariffs.get_tariff_zone_at(datetime(2026, 12, 2, 18, 0), "tauron_g13")
    assert z_g13_peak.key == "peak" and abs(z_g13_peak.price_pln - 1.50) < 0.001

    # G13 summer weekday at 18:00 -> still off-peak (summer peak starts 19:00!)
    z_g13_sum = tariffs.get_tariff_zone_at(datetime(2026, 7, 1, 18, 0), "tauron_g13")
    assert z_g13_sum.key == "off_peak" and abs(z_g13_sum.price_pln - 0.63) < 0.001

    # G12w on Sunday -> always off-peak (0.72 PLN)
    z_g12w_sun = tariffs.get_tariff_zone_at(datetime(2026, 12, 6, 10, 0), "tauron_g12w")
    assert z_g12w_sun.key == "off_peak" and abs(z_g12w_sun.price_pln - 0.72) < 0.001

    # PSE RCEm Oct 2026 = 439.78 PLN/MWh * 1.23 = 0.5409 PLN/kWh
    rcem_oct = tariffs.get_rcem_sell_price_pln(datetime(2026, 10, 15, 12, 0), use_deposit_factor=True)
    assert abs(rcem_oct - 0.5409) < 0.002, rcem_oct

    # Comparator: night-heavy user should find G13 cheapest!
    night_buckets = [
        {"dt_local": datetime(2026, 12, 2, 2, 0), "grid_import_kwh": 10.0, "grid_export_kwh": 0.0, "load_kwh": 10.0},
        {"dt_local": datetime(2026, 12, 6, 14, 0), "grid_import_kwh": 10.0, "grid_export_kwh": 0.0, "load_kwh": 10.0},
    ]
    cmp_res = tariffs.compare_tauron_tariffs_from_hourly(night_buckets, billing_mode="net_metering_80")
    assert cmp_res[0]["tariff_id"] == "tauron_g13", f"Expected G13 cheapest for night/weekend usage, got {cmp_res}"

    # Net-Metering 80%: export 10 kWh in morning peak (0.91) -> 8 kWh credit;
    # import 10 kWh in afternoon peak (1.50) -> 8 kWh offset, only 2 kWh billed at 1.50 = 3.00 PLN!
    nm_buckets = [
        {"dt_local": datetime(2026, 12, 2, 10, 0), "grid_import_kwh": 0.0, "grid_export_kwh": 10.0, "load_kwh": 0.0},
        {"dt_local": datetime(2026, 12, 2, 18, 0), "grid_import_kwh": 10.0, "grid_export_kwh": 0.0, "load_kwh": 10.0},
    ]
    nm_fin = tariffs.compute_hourly_tou_financials(nm_buckets, tariff_id="tauron_g13", billing_mode="net_metering_80")
    assert nm_fin["is_net_metering"] is True
    assert abs(nm_fin["offset_kwh"] - 8.0) < 0.01, nm_fin
    assert abs(nm_fin["net_bill_pln"] - 3.0) < 0.02, nm_fin
    assert abs(nm_fin["savings_pln"] - 12.0) < 0.02, nm_fin


def test_battery_eta_and_svg_flow():
    eta_dis = analytics.compute_battery_eta(soc=60.0, battery_power=-1.8, capacity_kwh=18.0, reserve_soc=10.0)
    # Usable above 10% = 50% * 18 = 9 kWh / 1.8 kW = 5.0 hours
    assert eta_dis["mode"] == "discharging" and abs(eta_dis["hours"] - 5.0) < 0.05

    eta_ch = analytics.compute_battery_eta(soc=50.0, battery_power=3.0, capacity_kwh=18.0)
    # Remaining = 9 kWh / 3 kW = 3.0 hours
    assert eta_ch["mode"] == "charging" and abs(eta_ch["hours"] - 3.0) < 0.05

    svg = charts.render_energy_flow_svg(73.7, 3.2, 1.5, -0.4, 1.3, 0, 18.0)
    assert "<svg" in svg and "73.7%" in svg and "3.20 kW" in svg and "1.50 kW →" in svg


def test_past_period_queries_hourly_and_monthly_chart() -> None:
    """Past-period explorer: energy_hourly, get_available_months, get_daily_range,
    get_monthly_overview, get_hourly_energy_range, high_res=True raw read, >45d hourly downsample,
    and create_monthly_overview_chart (Opusty credit bank & Net-Billing).
    """
    async def _run() -> None:
        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / "past.db"
            await db.init_db(db_file=dbp)

            # Seed synthetic raw readings in July 2026 (2 days, 20-min intervals) & Aug 2026
            rows = []
            for day in (15, 16):
                for h in range(24):
                    for m in (0, 20, 40):
                        ts = datetime(2026, 7, day, h, m, tzinfo=timezone.utc).isoformat()
                        pv = 5.0 if 8 <= h <= 16 else 0.0
                        load = 1.0
                        grid = load - pv  # negative = export during day, positive = import at night
                        rows.append((ts, 80.0, pv, 0.0, grid, load, 500.0, 35.0, 0, 10.0, 10.0))
            for h in range(24):
                ts = datetime(2026, 8, 10, h, 0, tzinfo=timezone.utc).isoformat()
                rows.append((ts, 50.0, 1.0, 0.0, 1.5, 2.5, 500.0, 32.0, 0, 10.0, 10.0))
            conn = sqlite3.connect(dbp)
            try:
                conn.executemany(
                    """INSERT INTO measurements (
                           timestamp, soc, pv_power, battery_power, grid_power, load_power,
                           battery_voltage, inverter_temp, grid_status,
                           battery_max_charge_power, battery_max_discharge_power
                       ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    rows,
                )
                conn.commit()
            finally:
                conn.close()

            # Run maintenance -> populates energy_daily, power_agg, energy_hourly
            await db.aggregate_old_data(db_file=dbp)

            months = await db.get_available_months(db_file=dbp)
            assert "2026-07" in months and "2026-08" in months, f"missing months: {months}"

            july_days = await db.get_daily_range("2026-07-01", "2026-07-31", db_file=dbp)
            assert len(july_days) == 2
            assert july_days[0]["date"] == "2026-07-15" and july_days[0]["pv"] > 30.0
            assert july_days[0]["grid_export"] > 25.0

            monthly = await db.get_monthly_overview(12, db_file=dbp)
            ym_map = {r["month"]: r for r in monthly}
            assert "2026-07" in ym_map and "2026-08" in ym_map
            assert ym_map["2026-07"]["pv"] > 60.0

            # Hourly lookup reads energy_hourly fast
            s_jul = datetime(2026, 7, 15, 0, 0, tzinfo=timezone.utc)
            e_jul = datetime(2026, 7, 16, 23, 59, tzinfo=timezone.utc)
            hourly = await db.get_hourly_energy_range(s_jul, e_jul, db_file=dbp)
            assert len(hourly) == 48, f"expected 48 hourly rows, got {len(hourly)}"
            assert sum(b["grid_export_kwh"] for b in hourly) > 50.0

            # High-res raw toggle on a single past day (<=48h) returns all 3*24=72 raw rows
            s_day = datetime(2026, 7, 15, 0, 0, tzinfo=timezone.utc)
            e_day = datetime(2026, 7, 15, 23, 59, tzinfo=timezone.utc)
            raw_hi = await db.get_composite_readings_range(s_day, e_day, db_file=dbp, high_res=True)
            assert len(raw_hi) == 72, f"expected 72 raw rows, got {len(raw_hi)}"

            # >45 day span returns hourly downsampled rows (48 July hrs + 24 Aug hrs = 72)
            long_pts = await db.get_composite_readings_range(
                datetime(2026, 7, 1, 0, 0, tzinfo=timezone.utc),
                datetime(2026, 9, 1, 0, 0, tzinfo=timezone.utc),
                db_file=dbp,
            )
            assert len(long_pts) == 72, f"expected 72 hourly pts over >45d, got {len(long_pts)}"

            # Monthly overview chart: Net-Metering Opusty credit bank vs Net-Billing Self-Sufficiency
            fig_nm = charts.create_monthly_overview_chart(monthly, nm_ratio=0.80)
            trace_names_nm = [t.name for t in fig_nm.data]
            assert any("Opusty Credit Bank" in n for n in trace_names_nm), trace_names_nm
            fig_nb = charts.create_monthly_overview_chart(monthly, nm_ratio=None)
            trace_names_nb = [t.name for t in fig_nb.data]
            assert any("Self-sufficiency" in n for n in trace_names_nb), trace_names_nb

    asyncio.run(_run())


def test_eta_sigenstor_limits_and_opusty_carryover_alignment() -> None:
    """Verify SigenStor ESS limit resolution (40046 Backup / 40048 Discharge Cutoff),
    daily-aligned hourly Opusty math (July +4.7 kWh banked, not +0.1 kWh), and cross-month Opusty bank carry-over.
    """
    from sigenstor import tariffs

    lims = {"backup_soc": 40.0, "charge_cutoff_soc": 95.0, "discharge_cutoff_soc": 10.0}
    # Auto on-grid -> uses Backup SOC (40%)
    t_on = analytics.resolve_eta_targets(grid_status=0, ess_limits=lims, eta_reserve_setting="auto")
    assert t_on["reserve_soc"] == 40.0 and t_on["charge_target_soc"] == 95.0
    # Auto off-grid -> uses Discharge Cut-Off SOC (10%)
    t_off = analytics.resolve_eta_targets(grid_status=1, ess_limits=lims, eta_reserve_setting="auto")
    assert t_off["reserve_soc"] == 10.0
    # Manual override -> respects user choice (20%)
    t_man = analytics.resolve_eta_targets(grid_status=0, ess_limits=lims, eta_reserve_setting=20)
    assert t_man["reserve_soc"] == 20.0 and t_man["mode"] == "manual"

    eta_40 = analytics.compute_battery_eta(soc=60.0, battery_power=-1.8, capacity_kwh=18.0, reserve_soc=40.0)
    # Usable 20% of 18 kWh = 3.6 kWh / 1.8 kW = 2.0h
    assert abs(eta_40["hours"] - 2.0) < 0.05 and eta_40["target_pct"] == 40.0

    # Daily-aligned hourly Opusty math: hourly overcounts import 197.8 vs exact daily 194.02, export 247.3 vs 248.40
    tz = analytics.get_local_tz()
    hourly_jul = [
        {"dt_local": datetime(2026, 7, 15, 2, 0, tzinfo=tz), "grid_import_kwh": 197.8, "grid_export_kwh": 0.0, "load_kwh": 200.0},
        {"dt_local": datetime(2026, 7, 15, 12, 0, tzinfo=tz), "grid_import_kwh": 0.0, "grid_export_kwh": 247.3, "load_kwh": 277.0},
    ]
    exact_jul = {"grid_import": 194.02, "grid_export": 248.40, "load": 477.76}
    fin_jul = tariffs.compute_hourly_tou_financials(
        hourly_jul, tariff_id="tauron_g13", billing_mode="net_metering_80", exact_totals=exact_jul
    )
    assert fin_jul["net_bill_pln"] == 0.0
    # 248.40 * 0.80 - 194.02 = 198.72 - 194.02 = 4.70 kWh banked!
    assert abs(fin_jul["banked_credit_kwh"] - 4.70) < 0.05, f"expected 4.70 banked, got {fin_jul['banked_credit_kwh']}"

    # Cross-month Opusty credit bank carry-over into October
    monthly_rows = [
        {"month": "2026-07", "grid_import": 194.02, "grid_export": 248.40},
        {"month": "2026-08", "grid_import": 159.69, "grid_export": 186.53},
        {"month": "2026-09", "grid_import": 171.09, "grid_export": 84.65},
        {"month": "2026-10", "grid_import": 467.56, "grid_export": 28.76},
    ]
    # Suppose user had 1000 kWh banked from spring before July
    carry_oct = tariffs.compute_opusty_bank_before_month("2026-10", monthly_rows, nm_ratio=0.80, initial_bank_kwh=1000.0)
    assert carry_oct > 800.0, f"expected >800 kWh carry into Oct, got {carry_oct}"
    hourly_oct = [
        {"dt_local": datetime(2026, 10, 15, 18, 0, tzinfo=tz), "grid_import_kwh": 467.56, "grid_export_kwh": 28.76, "load_kwh": 722.23},
    ]
    fin_oct = tariffs.compute_hourly_tou_financials(
        hourly_oct, tariff_id="tauron_g13", billing_mode="net_metering_80", carry_in_credit_kwh=carry_oct
    )
    assert fin_oct["net_bill_pln"] == 0.0, f"carry-over bank should cover Oct bill, got {fin_oct['net_bill_pln']}"
    assert fin_oct["carry_used_kwh"] > 400.0 and fin_oct["banked_credit_kwh"] > 350.0


def test_hardware_diagnostics_decoder_and_renderer() -> None:
    """Verify U64 lifetime meter decoding, ASCII model decode, and 3-column hardware diagnostics HTML."""
    # [0, 0, 3, 53800] -> (3*65536 + 53800) * 0.01 = 2504.08 kWh
    raw_u64 = SigenModbusClient._decode_u64([0, 0, 3, 53800])
    assert raw_u64 == 250408
    # ASCII model decode ("SigenStor")
    txt = SigenModbusClient._decode_ascii([0x5369, 0x6765, 0x6E53, 0x746F, 0x7200])
    assert txt == "SigenStor", f"unexpected decoded string: {txt!r}"

    html_out = charts.render_hardware_diagnostics_html(
        {
            "model": "SigenStor EC 10.0 TP",
            "firmware": "V100R001",
            "rated_power_kw": 10.0,
            "rated_battery_kwh": 18.08,
            "battery_soh": 100.0,
            "cell_temp_avg_c": 29.2,
            "cell_temp_min_c": 26.6,
            "cell_temp_max_c": 32.6,
            "cell_voltage_avg_v": 3.279,
            "pcs_temp_c": 49.4,
            "inverter_uptime_sec": 33 * 86400 + 16 * 3600 + 30 * 60,
            "ems_work_mode": 0,
            "plant_state": 1,
            "grid_freq_hz": 50.02,
            "power_factor": 0.996,
            "phase_voltages_v": [232.4, 226.5, 228.0],
            "phase_currents_a": [1.16, 0.84, 0.70],
            "pv_strings": [
                {"name": "PV1", "voltage_v": 420.5, "current_a": 6.2, "power_kw": 2.607},
                {"name": "PV2", "voltage_v": 418.0, "current_a": 5.8, "power_kw": 2.424},
            ],
            "lifetime_bat_charge_kwh": 1185.19,
            "lifetime_bat_discharge_kwh": 1153.63,
            "lifetime_grid_import_kwh": 2246.18,
            "lifetime_grid_export_kwh": 1054.01,
            "lifetime_load_kwh": 3664.25,
            "lifetime_pv_kwh": 2504.08,
        },
        capacity_kwh=18.0,
    )
    assert "SOH 100.0%" in html_out
    assert "3.279 V" in html_out
    assert "49.4 °C" in html_out
    assert "232.4 V" in html_out and "50.02 Hz" in html_out
    assert "PV1" in html_out and "2.61 kW" in html_out
    assert "2,504 kWh" in html_out and "97.3%" in html_out
    assert "33d 16h" in html_out

    # Verify upgraded Live Power Flow SVG (Grid pill + Load supply mix subtitle) & new compact Dashboard components
    svg_mix = charts.render_energy_flow_svg(60.0, 0.0, -0.8, 0.01, 0.81, 0, 18.0)
    assert "99% Battery" in svg_mix and "← 0.80 kW" in svg_mix

    mix_footer = charts.render_live_mix_footer_html(
        pv=1.0, battery=-1.0, grid=0.0, load=2.0, soc=60.0, capacity_kwh=18.0,
        max_charge_kw=11.0, max_discharge_kw=6.6,
    )
    assert "PV" in mix_footer and "50%" in mix_footer and "11.0 kW" in mix_footer and "6.6 kW" in mix_footer

    pulse = charts.render_period_pulse_html([
        ("Today", {"pv": 1.2, "load": 14.5, "grid_import": 8.0, "grid_export": 0.1, "self_sufficiency_pct": 44.8}),
        ("Year", {"pv": 1513.0, "load": 2786.0, "grid_import": 1818.0, "grid_export": 551.0, "self_sufficiency_pct": 34.7}),
    ])
    assert "Today" in pulse and "This Year" in pulse and "1,513" in pulse

    t0 = datetime(2026, 12, 6, 8, 0, tzinfo=timezone.utc)
    today_fig = charts.create_today_timeline_chart([
        {"timestamp": t0.isoformat(), "pv_power": 1.2, "battery_power": 0.5, "grid_power": -0.1, "load_power": 0.6, "soc": 65.0},
        {"timestamp": (t0 + timedelta(minutes=15)).isoformat(), "pv_power": 2.4, "battery_power": 1.5, "grid_power": -0.2, "load_power": 0.7, "soc": 68.0},
    ])
    assert len(today_fig.data) == 5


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
    test_tauron_tariffs_zones_holidays_and_comparator()
    print("PASS tauron tariffs, holidays, RCEm & comparator")
    test_battery_eta_and_svg_flow()
    print("PASS battery ETA & animated SVG flow")
    test_past_period_queries_hourly_and_monthly_chart()
    print("PASS past-period queries, energy_hourly & monthly overview chart")
    test_eta_sigenstor_limits_and_opusty_carryover_alignment()
    print("PASS SigenStor ETA limits, Opusty carry-over & daily-hourly alignment")
    test_hardware_diagnostics_decoder_and_renderer()
    print("PASS hardware diagnostics decoder & 3-column HTML renderer")
    print("ALL CORE FIX TESTS PASSED")
