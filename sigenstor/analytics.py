"""Pure timezone, energy integration, smoothing, and bucketing analytics."""
import os
from collections import defaultdict
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore

# Skip trapezoidal integration across outages longer than 1 hour so downtime never
# invents phantom kWh while preserving normal 2s-60m sample intervals.
MAX_INTEGRATION_GAP_SEC = 3600.0


def get_local_tz() -> tzinfo:
    """Return the configured timezone (TZ env var, e.g. Europe/Warsaw) or host OS local timezone."""
    tz_name = os.environ.get("TZ", "").strip()
    if tz_name and ZoneInfo is not None:
        try:
            return ZoneInfo(tz_name)
        except Exception:
            pass
    return datetime.now().astimezone().tzinfo or timezone.utc


def get_local_now() -> datetime:
    """Current wall time in the configured / host OS timezone (tz-aware)."""
    return datetime.now(get_local_tz())


def to_local(dt: datetime) -> datetime:
    """Convert an aware (or UTC-assumed naive) datetime to local timezone."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(get_local_tz())


def get_local_today_start() -> datetime:
    """Local midnight (00:00) at the start of the current calendar day in local TZ."""
    now = get_local_now()
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def to_utc(dt: datetime) -> datetime:
    """Convert local (or aware) datetime to equivalent UTC instant."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=get_local_tz())
    return dt.astimezone(timezone.utc)


def _parse_stored_ts(ts: str) -> datetime:
    """Safely parse timestamp strings stored in DB ('Z', offset, or naive) to UTC-aware datetime."""
    if not ts:
        return datetime.now(timezone.utc)
    s = ts.replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _local_midnight_for_date(d) -> datetime:
    """DST-safe local midnight for a given calendar date."""
    tz = get_local_tz()
    return datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=tz)


def compute_period_boundaries() -> List[Tuple[str, datetime, datetime]]:
    """Return [(label, start_utc, end_utc), ...] for Today, Yesterday, Week (rolling), Month, Year.
    Boundaries are computed in host OS local time (DST-safe) and converted to UTC.
    """
    now_loc = get_local_now()
    today_date = now_loc.date()
    today_start_loc = _local_midnight_for_date(today_date)
    yest_start_loc = _local_midnight_for_date(today_date - timedelta(days=1))
    week_start_loc = now_loc - timedelta(days=7)
    month_start_loc = _local_midnight_for_date(today_date.replace(day=1))
    year_start_loc = _local_midnight_for_date(today_date.replace(month=1, day=1))

    now_utc = to_utc(now_loc)
    return [
        ("Today", to_utc(today_start_loc), now_utc),
        ("Yesterday", to_utc(yest_start_loc), to_utc(today_start_loc)),
        ("Week (rolling)", to_utc(week_start_loc), now_utc),
        ("Month", to_utc(month_start_loc), now_utc),
        ("Year", to_utc(year_start_loc), now_utc),
    ]


def compute_self_sufficiency_pct(load_kwh: float, grid_import_kwh: float) -> float:
    """Physical self-sufficiency: % of household load NOT drawn from the grid.
    Formula: max(0, min(100, (1 - grid_import / load) * 100)).
    """
    if load_kwh <= 0.001:
        return 0.0
    ratio = 1.0 - (max(0.0, grid_import_kwh) / load_kwh)
    return round(max(0.0, min(100.0, ratio * 100.0)), 2)


def compute_energy_kwh(
    rows: List[Dict[str, Any]],
    power_key: str,
    max_gap_sec: float = MAX_INTEGRATION_GAP_SEC,
) -> float:
    """Gap-capped trapezoidal integration of a power series (kW -> kWh)."""
    if len(rows) < 2:
        return 0.0
    total = 0.0
    prev_t = _parse_stored_ts(rows[0]["timestamp"])
    prev_p = float(rows[0].get(power_key) or 0.0)
    for i in range(1, len(rows)):
        cur_t = _parse_stored_ts(rows[i]["timestamp"])
        cur_p = float(rows[i].get(power_key) or 0.0)
        dt_s = (cur_t - prev_t).total_seconds()
        if 0.0 < dt_s <= max_gap_sec:
            total += ((prev_p + cur_p) / 2.0) * (dt_s / 3600.0)
        prev_t = cur_t
        prev_p = cur_p
    return round(total, 3)


def integrate_energy_flows(
    rows: Sequence[Any],
    max_gap_sec: float = MAX_INTEGRATION_GAP_SEC,
) -> Optional[Tuple[float, float, float, float, float, float]]:
    """Single-pass gap-capped trapezoidal integration of all energy flows.
    Accepts either dict rows (keys: timestamp, pv_power, battery_power, grid_power, load_power)
    or 5-tuples (timestamp, pv, bat, grid, load).
    Returns (pv_kwh, bat_discharge_kwh, bat_charge_kwh, grid_import_kwh, grid_export_kwh, load_kwh).
    """
    if len(rows) < 2:
        return None

    parsed: List[Tuple[datetime, float, float, float, float]] = []
    for r in rows:
        try:
            if isinstance(r, dict):
                ts = _parse_stored_ts(r["timestamp"])
                pv = float(r.get("pv_power") or 0.0)
                bat = float(r.get("battery_power") or 0.0)
                grid = float(r.get("grid_power") or 0.0)
                load = float(r.get("load_power") or 0.0)
            else:
                ts = _parse_stored_ts(r[0])
                pv = float(r[1] or 0.0)
                bat = float(r[2] or 0.0)
                grid = float(r[3] or 0.0)
                load = float(r[4] or 0.0)
            parsed.append((ts, pv, bat, grid, load))
        except Exception:
            continue

    if len(parsed) < 2:
        return None

    pv_kwh = load_kwh = bat_d = bat_c = g_i = g_e = 0.0
    for i in range(1, len(parsed)):
        dt_s = (parsed[i][0] - parsed[i - 1][0]).total_seconds()
        if dt_s <= 0.0 or dt_s > max_gap_sec:
            continue
        dt_h = dt_s / 3600.0
        p0, p1 = parsed[i - 1][1], parsed[i][1]
        b0, b1 = parsed[i - 1][2], parsed[i][2]
        g0, g1 = parsed[i - 1][3], parsed[i][3]
        l0, l1 = parsed[i - 1][4], parsed[i][4]
        pv_kwh += ((p0 + p1) / 2.0) * dt_h
        load_kwh += ((l0 + l1) / 2.0) * dt_h
        b_avg = (b0 + b1) / 2.0
        g_avg = (g0 + g1) / 2.0
        bat_d += max(0.0, -b_avg) * dt_h
        bat_c += max(0.0, b_avg) * dt_h
        g_i += max(0.0, g_avg) * dt_h
        g_e += max(0.0, -g_avg) * dt_h

    return (
        round(pv_kwh, 4),
        round(bat_d, 4),
        round(bat_c, 4),
        round(g_i, 4),
        round(g_e, 4),
        round(load_kwh, 4),
    )


def _day_energy_from_rows(
    rows: Sequence[tuple],
    max_gap_sec: float = MAX_INTEGRATION_GAP_SEC,
) -> Optional[Tuple[float, float, float, float, float]]:
    """Backward-compatible 5-tuple helper: (pv, bat_discharge, grid_import, grid_export, load)."""
    res = integrate_energy_flows(rows, max_gap_sec=max_gap_sec)
    if res is None:
        return None
    pv, bat_d, _bat_c, g_i, g_e, load = res
    return (pv, bat_d, g_i, g_e, load)


def _day_energy_full_from_rows(
    rows: Sequence[tuple],
    max_gap_sec: float = MAX_INTEGRATION_GAP_SEC,
) -> Optional[Tuple[float, float, float, float, float, float]]:
    """Full 6-tuple helper including battery_charge_kwh."""
    return integrate_energy_flows(rows, max_gap_sec=max_gap_sec)


def smooth_rows(rows: List[Dict[str, Any]], window: int) -> List[Dict[str, Any]]:
    """Simple trailing moving average over power/SOC columns (reads original rows, never cascades)."""
    if window < 2 or len(rows) < 2:
        return rows
    smoothed = [dict(r) for r in rows]
    keys = ("pv_power", "battery_power", "grid_power", "load_power", "soc")
    n = len(rows)
    for key in keys:
        for i in range(n):
            start = max(0, i - window + 1)
            vals = [rows[j].get(key) for j in range(start, i + 1) if rows[j].get(key) is not None]
            if vals:
                smoothed[i][key] = sum(vals) / len(vals)
    return smoothed


def _bucket_power_rows(rows_in: Sequence[tuple], res_sec: int) -> List[tuple]:
    """Group raw rows into aligned UTC time buckets.
    Uses the canonical bucket-start UTC ISO timestamp as key so incremental re-runs on a
    boundary bucket always upsert in place rather than creating duplicate rows.
    """
    if not rows_in:
        return []
    buckets: Dict[int, list] = defaultdict(list)
    for r in rows_in:
        try:
            ts = _parse_stored_ts(r[0])
            key = int(ts.timestamp() // res_sec) * res_sec
            buckets[key].append(r)
        except Exception:
            continue
    out: List[tuple] = []
    for k in sorted(buckets):
        g = buckets[k]
        if not g:
            continue

        def av(idx: int) -> Optional[float]:
            vs = [x[idx] for x in g if x[idx] is not None]
            return sum(vs) / len(vs) if vs else None

        bucket_ts = datetime.fromtimestamp(k, tz=timezone.utc).isoformat()
        last_status = None
        for row in reversed(g):
            if row[6] is not None:
                last_status = row[6]
                break

        out.append((
            bucket_ts,
            res_sec,
            av(1),
            av(2),
            av(3),
            av(4),
            av(5),
            last_status,
        ))
    return out


def smoothing_button_props(s: int, active_smoothing: int) -> Dict[str, str]:
    """Pure helper returning NiceGUI button props/classes/data attrs for smoothing buttons."""
    is_active = s == active_smoothing
    if is_active:
        return {
            "props": "color=primary size=sm no-caps",
            "classes": "",
            "data": f'data-smoothing="{s}" data-active="true" aria-pressed="true"',
        }
    return {
        "props": "outline color=primary size=sm no-caps",
        "classes": "border-primary text-primary",
        "data": f'data-smoothing="{s}" data-active="false" aria-pressed="false"',
    }


def _format_duration_hm(hours: float) -> str:
    if hours >= 99.0:
        return ">99h"
    total_mins = max(1, int(round(hours * 60.0)))
    h, m = divmod(total_mins, 60)
    if h == 0:
        return f"{m}m"
    return f"{h}h {m:02d}m"


def resolve_eta_targets(
    grid_status: Optional[int],
    ess_limits: Optional[Dict[str, Optional[float]]] = None,
    eta_reserve_setting: Any = "auto",
) -> Dict[str, Any]:
    """Resolve effective battery discharge reserve SOC (%) & charge cutoff SOC (%) for ETA.
    When `eta_reserve_setting == 'auto'`:
      - On-Grid (grid_status == 0 or None): uses max(backup_soc, discharge_cutoff_soc) from SigenStor
      - Off-Grid (grid_status in (1, 2)): uses discharge_cutoff_soc from SigenStor
      - Falls back to 10.0% if inverter limits have not been read yet.
    """
    lims = ess_limits or {}
    backup = lims.get("backup_soc")
    disch = lims.get("discharge_cutoff_soc")
    charge = lims.get("charge_cutoff_soc")

    auto_soc: Optional[float] = None
    auto_source = "Default"
    if grid_status in (1, 2):
        if disch is not None:
            auto_soc = float(disch)
            auto_source = f"SigenStor Cutoff ({auto_soc:.0f}%)"
    else:
        if backup is not None and disch is not None:
            if float(backup) >= float(disch):
                auto_soc = float(backup)
                auto_source = f"SigenStor Backup ({auto_soc:.0f}%)"
            else:
                auto_soc = float(disch)
                auto_source = f"SigenStor Cutoff ({auto_soc:.0f}%)"
        elif backup is not None:
            auto_soc = float(backup)
            auto_source = f"SigenStor Backup ({auto_soc:.0f}%)"
        elif disch is not None:
            auto_soc = float(disch)
            auto_source = f"SigenStor Cutoff ({auto_soc:.0f}%)"

    charge_target = float(charge) if (charge is not None and 20.0 <= float(charge) <= 100.0) else 100.0

    if eta_reserve_setting is None or str(eta_reserve_setting).strip().lower() == "auto":
        eff_reserve = auto_soc if auto_soc is not None else 10.0
        return {
            "mode": "auto",
            "reserve_soc": round(eff_reserve, 1),
            "charge_target_soc": round(charge_target, 1),
            "auto_soc": round(auto_soc, 1) if auto_soc is not None else None,
            "backup_soc": backup,
            "discharge_cutoff_soc": disch,
            "source_label": auto_source,
        }

    try:
        manual_soc = max(0.0, min(95.0, float(eta_reserve_setting)))
    except (TypeError, ValueError):
        manual_soc = auto_soc if auto_soc is not None else 10.0

    return {
        "mode": "manual",
        "reserve_soc": round(manual_soc, 1),
        "charge_target_soc": round(charge_target, 1),
        "auto_soc": round(auto_soc, 1) if auto_soc is not None else None,
        "backup_soc": backup,
        "discharge_cutoff_soc": disch,
        "source_label": f"Manual ({manual_soc:.0f}%)",
    }


def compute_battery_eta(
    soc: Optional[float],
    battery_power: Optional[float],
    capacity_kwh: float,
    reserve_soc: float = 10.0,
    target_charge_soc: float = 100.0,
) -> Dict[str, Any]:
    """Estimate battery time-to-empty (to reserve_soc) or time-to-full (to target_charge_soc)."""
    soc_v = max(0.0, min(100.0, float(soc or 0.0)))
    bp = float(battery_power or 0.0)
    cap = max(0.1, float(capacity_kwh or 18.0))
    res = max(0.0, min(99.0, float(reserve_soc)))
    chg_tgt = max(10.0, min(100.0, float(target_charge_soc)))
    stored_kwh = soc_v * cap / 100.0
    now_loc = get_local_now()

    if bp < -0.05:
        usable_kwh = max(0.0, (soc_v - res) / 100.0 * cap)
        if usable_kwh <= 0.01:
            return {
                "mode": "discharging",
                "hours": 0.0,
                "prefix": "At reserve",
                "target_pct": res,
                "label": f"At {res:.0f}% reserve",
                "clock": f"{stored_kwh:.1f} kWh stored",
                "stored_kwh": round(stored_kwh, 2),
            }
        hrs = usable_kwh / abs(bp)
        eta_dt = now_loc + timedelta(hours=min(hrs, 99.0))
        clock_str = f"until {eta_dt.strftime('%H:%M')}" if hrs < 24.0 else f"until {eta_dt.strftime('%a %H:%M')}"
        dur = _format_duration_hm(hrs)
        return {
            "mode": "discharging",
            "hours": round(hrs, 2),
            "prefix": f"~{dur} to",
            "target_pct": res,
            "label": f"~{dur} to {res:.0f}%",
            "clock": clock_str,
            "stored_kwh": round(stored_kwh, 2),
        }

    if bp > 0.05:
        remaining_kwh = max(0.0, (chg_tgt - soc_v) / 100.0 * cap)
        if remaining_kwh <= 0.02:
            return {
                "mode": "charging",
                "hours": 0.0,
                "prefix": "Charged to",
                "target_pct": chg_tgt,
                "label": f"Charged ({chg_tgt:.0f}%)",
                "clock": f"{stored_kwh:.1f} / {cap:.0f} kWh",
                "stored_kwh": round(stored_kwh, 2),
            }
        hrs = remaining_kwh / bp
        eta_dt = now_loc + timedelta(hours=min(hrs, 99.0))
        clock_str = f"full ~{eta_dt.strftime('%H:%M')}" if hrs < 24.0 else f"full ~{eta_dt.strftime('%a %H:%M')}"
        dur = _format_duration_hm(hrs)
        return {
            "mode": "charging",
            "hours": round(hrs, 2),
            "prefix": f"~{dur} to",
            "target_pct": chg_tgt,
            "label": f"~{dur} to {chg_tgt:.0f}%",
            "clock": clock_str,
            "stored_kwh": round(stored_kwh, 2),
        }

    return {
        "mode": "idle",
        "hours": None,
        "prefix": "Floor",
        "target_pct": res,
        "label": "Standby",
        "clock": f"{stored_kwh:.1f} / {cap:.0f} kWh stored",
        "stored_kwh": round(stored_kwh, 2),
    }


def compute_savings_and_co2(
    summary: Dict[str, Any],
    buy_pln: float,
    sell_pln: float,
    co2_kg_per_kwh: float = 0.65,
) -> Dict[str, float]:
    """Compute financial savings vs grid-only baseline and CO2 avoided (kg).
    Default 0.65 kg CO2/kWh approximates Poland's grid electricity emission factor.
    """
    pv = float(summary.get("pv", 0.0) or 0.0)
    load = float(summary.get("load", 0.0) or 0.0)
    grid_in = float(summary.get("grid_import", 0.0) or 0.0)
    grid_out = float(summary.get("grid_export", 0.0) or 0.0)

    avoided_import = max(0.0, load - grid_in)
    avoided_cost = avoided_import * buy_pln
    export_revenue = grid_out * sell_pln
    grid_cost = grid_in * buy_pln
    net_bill = grid_cost - export_revenue
    baseline_bill = load * buy_pln
    total_savings = avoided_cost + export_revenue
    co2_kg = pv * co2_kg_per_kwh

    return {
        "grid_cost_pln": round(grid_cost, 2),
        "export_revenue_pln": round(export_revenue, 2),
        "net_bill_pln": round(net_bill, 2),
        "baseline_bill_pln": round(baseline_bill, 2),
        "savings_pln": round(total_savings, 2),
        "avoided_import_kwh": round(avoided_import, 2),
        "co2_avoided_kg": round(co2_kg, 2),
    }


def compute_power_flows(pv: float, battery: float, grid: float, load: float) -> Dict[str, float]:
    """Decompose instantaneous kW into physical directional flows between PV, Battery, Grid, and Home.
    Sign convention:
      pv >= 0
      battery > 0 charging, < 0 discharging
      grid > 0 importing, < 0 exporting
      load >= 0
    """
    pv_p = max(0.0, float(pv or 0.0))
    bat_c = max(0.0, float(battery or 0.0))
    bat_d = max(0.0, -float(battery or 0.0))
    grid_i = max(0.0, float(grid or 0.0))
    grid_e = max(0.0, -float(grid or 0.0))
    load_p = max(0.0, float(load or 0.0))

    # 1. PV feeds Home first, then charges Battery, then exports to Grid
    pv_to_home = min(pv_p, load_p)
    pv_rem = max(0.0, pv_p - pv_to_home)
    pv_to_bat = min(pv_rem, bat_c)
    pv_rem = max(0.0, pv_rem - pv_to_bat)
    pv_to_grid = min(pv_rem, grid_e)

    # 2. Battery discharge feeds remaining Home load, then any Grid export
    load_rem = max(0.0, load_p - pv_to_home)
    bat_to_home = min(bat_d, load_rem)
    bat_d_rem = max(0.0, bat_d - bat_to_home)
    grid_e_rem = max(0.0, grid_e - pv_to_grid)
    bat_to_grid = min(bat_d_rem, grid_e_rem)

    # 3. Grid import feeds remaining Home load, and any remaining Battery charging (AC charging)
    load_rem = max(0.0, load_rem - bat_to_home)
    grid_to_home = min(grid_i, load_rem)
    grid_i_rem = max(0.0, grid_i - grid_to_home)
    bat_c_rem = max(0.0, bat_c - pv_to_bat)
    grid_to_bat = min(grid_i_rem, bat_c_rem)

    return {
        "pv_to_home": round(pv_to_home, 3),
        "pv_to_bat": round(pv_to_bat, 3),
        "pv_to_grid": round(pv_to_grid, 3),
        "bat_to_home": round(bat_to_home, 3),
        "bat_to_grid": round(bat_to_grid, 3),
        "grid_to_home": round(grid_to_home, 3),
        "grid_to_bat": round(grid_to_bat, 3),
    }


def compute_window_stats(
    rows: List[Dict[str, Any]], buy_pln: float, sell_pln: float
) -> Dict[str, float]:
    """Compute summary KPIs for an arbitrary chart window."""
    if not rows:
        return {
            "pv_kwh": 0.0,
            "load_kwh": 0.0,
            "grid_import_kwh": 0.0,
            "grid_export_kwh": 0.0,
            "bat_discharge_kwh": 0.0,
            "bat_charge_kwh": 0.0,
            "peak_pv_kw": 0.0,
            "peak_load_kw": 0.0,
            "self_sufficiency_pct": 0.0,
            "net_bill_pln": 0.0,
            "savings_pln": 0.0,
            "min_soc": 0.0,
            "max_soc": 0.0,
        }
    flows = integrate_energy_flows(rows) or (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    pv_kwh, bat_d, bat_c, g_i, g_e, load_kwh = flows
    peak_pv = max((float(r.get("pv_power") or 0.0) for r in rows), default=0.0)
    peak_load = max((float(r.get("load_power") or 0.0) for r in rows), default=0.0)
    socs = [float(r["soc"]) for r in rows if r.get("soc") is not None]
    self_pct = compute_self_sufficiency_pct(load_kwh, g_i)
    fin = compute_savings_and_co2(
        {"pv": pv_kwh, "load": load_kwh, "grid_import": g_i, "grid_export": g_e},
        buy_pln,
        sell_pln,
    )
    return {
        "pv_kwh": round(pv_kwh, 2),
        "load_kwh": round(load_kwh, 2),
        "grid_import_kwh": round(g_i, 2),
        "grid_export_kwh": round(g_e, 2),
        "bat_discharge_kwh": round(bat_d, 2),
        "bat_charge_kwh": round(bat_c, 2),
        "peak_pv_kw": round(peak_pv, 2),
        "peak_load_kw": round(peak_load, 2),
        "self_sufficiency_pct": self_pct,
        "net_bill_pln": fin["net_bill_pln"],
        "savings_pln": fin["savings_pln"],
        "min_soc": round(min(socs), 1) if socs else 0.0,
        "max_soc": round(max(socs), 1) if socs else 0.0,
    }
