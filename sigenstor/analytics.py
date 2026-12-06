"""Pure timezone, energy integration, smoothing, and bucketing analytics."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

# Skip trapezoidal integration across outages longer than 1 hour so downtime never
# invents phantom kWh while preserving normal 2s-60m sample intervals.
MAX_INTEGRATION_GAP_SEC = 3600.0


def get_local_tz() -> timezone:
    """Return the host operating system's current local timezone (std lib)."""
    return datetime.now().astimezone().tzinfo or timezone.utc


def get_local_now() -> datetime:
    """Current wall time in the host OS timezone (tz-aware)."""
    return datetime.now().astimezone()


def get_local_today_start() -> datetime:
    """Local midnight (00:00) at the start of the current calendar day in host TZ."""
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
    return datetime(d.year, d.month, d.day, 0, 0, 0).astimezone()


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
