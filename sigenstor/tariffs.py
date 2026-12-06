"""Polish Tauron household electricity tariffs (G11, G12, G12w, G13), Net-Metering (Opusty 80%/70%)
and Net-Billing (PSE RCEm ×1.23 / fixed) billing models.

Rates are based on 2026 URE-approved Tauron Sprzedaż + Tauron Dystrybucja variable gross
totals (active energy + variable network distribution + quality/OZE/cogeneration fees + 23% VAT),
and official PSE RCEm monthly market prices (2025-2026).
"""
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from .analytics import get_local_now, to_local
from .config import DEFAULT_CONFIG, load_config


@dataclass(frozen=True)
class TariffZone:
    key: str          # "flat" | "off_peak" | "mid_peak" | "peak"
    label: str        # Human label
    price_pln: float  # Gross PLN/kWh
    color: str        # UI accent hex


BILLING_MODES: Dict[str, Dict[str, Any]] = {
    "net_metering_80": {
        "name": "Net-Metering (Opusty 80% · ≤10 kWp)",
        "short": "Net-Metering 80%",
        "is_net_metering": True,
        "ratio": 0.80,
        "description": "Every 1 kWh exported gives 0.80 kWh free grid recovery (incl. distribution). Balanced per tariff zone first, then across remaining zones.",
    },
    "net_metering_70": {
        "name": "Net-Metering (Opusty 70% · >10 kWp)",
        "short": "Net-Metering 70%",
        "is_net_metering": True,
        "ratio": 0.70,
        "description": "Every 1 kWh exported gives 0.70 kWh free grid recovery (incl. distribution). Balanced per tariff zone first, then across remaining zones.",
    },
    "net_billing_rcem": {
        "name": "Net-Billing (PSE RCEm ×1.23)",
        "short": "Net-Billing RCEm",
        "is_net_metering": False,
        "ratio": None,
        "description": "Exported energy credited at official monthly PSE RCEm price ×1.23 prosumer deposit multiplier.",
    },
    "net_billing_fixed": {
        "name": "Net-Billing (Custom fixed sell rate)",
        "short": "Net-Billing Fixed",
        "is_net_metering": False,
        "ratio": None,
        "description": "Exported energy credited at your custom fixed sell price (grosze/kWh).",
    },
}

# 2026 Tauron gross variable totals (PLN/kWh, incl. energy + distribution + fees + VAT)
TAURON_TARIFFS: Dict[str, Dict[str, Any]] = {
    "tauron_g11": {
        "name": "Tauron G11 (Flat 24/7)",
        "short": "Tauron G11",
        "is_tou": False,
        "description": "Single flat rate 24/7 (~1.00 PLN/kWh gross: active energy + distribution + fees).",
        "zones": {
            "flat": ("Całodobowa (Flat)", 1.00, "#38bdf8"),
        },
        "blended_buy_pln": 1.00,
    },
    "tauron_g12": {
        "name": "Tauron G12 (Day / Night)",
        "short": "Tauron G12",
        "is_tou": True,
        "description": "2 zones daily: off-peak 22:00–06:00 & 13:00–15:00 (0.73 PLN) · peak 06:00–13:00 & 15:00–22:00 (1.08 PLN).",
        "zones": {
            "off_peak": ("Strefa nocna/tańsza", 0.73, "#10b981"),
            "peak": ("Strefa dzienna", 1.08, "#f59e0b"),
        },
        "blended_buy_pln": 0.93,
    },
    "tauron_g12w": {
        "name": "Tauron G12w (Weekend)",
        "short": "Tauron G12w",
        "is_tou": True,
        "description": "2 zones: off-peak 22:00–06:00 & 13:00–15:00 weekdays + 24h weekends & PL holidays (0.72 PLN) · peak (1.14 PLN).",
        "zones": {
            "off_peak": ("Pozaszczytowa / Weekend", 0.72, "#10b981"),
            "peak": ("Szczytowa (robocze)", 1.14, "#f97316"),
        },
        "blended_buy_pln": 0.91,
    },
    "tauron_g13": {
        "name": "Tauron G13 (3-Zone Seasonal)",
        "short": "Tauron G13",
        "is_tou": True,
        "description": (
            "3 zones (Mon–Fri, no flat rate): off-peak + 24h weekends & PL holidays (0.63 PLN) · "
            "morning peak 07:00–13:00 (0.91 PLN) · afternoon peak 16:00–21:00 winter / 19:00–22:00 summer (1.50 PLN)."
        ),
        "zones": {
            "off_peak": ("Pozostałe godziny", 0.63, "#10b981"),
            "mid_peak": ("Szczyt przedpołudniowy", 0.91, "#f59e0b"),
            "peak": ("Szczyt popołudniowy", 1.50, "#f43f5e"),
        },
        "blended_buy_pln": 0.88,
    },
    "custom": {
        "name": "Custom (flat rate)",
        "short": "Custom",
        "is_tou": False,
        "description": "Use your own fixed buy price (grosze/kWh) configured below.",
        "zones": {},
        "blended_buy_pln": 1.00,
    },
}

# Official PSE RCEm monthly market prices (PLN/MWh, net) published by PSE for Polish net-billing
PSE_RCEM_PLN_MWH: Dict[str, float] = {
    "2025-01": 480.01,
    "2025-02": 442.02,
    "2025-03": 182.74,
    "2025-04": 163.19,
    "2025-05": 216.97,
    "2025-06": 136.30,
    "2025-07": 284.83,
    "2025-08": 214.68,
    "2025-09": 279.71,
    "2025-10": 340.84,
    "2025-11": 382.88,
    "2025-12": 466.08,
    "2026-01": 551.96,
    "2026-02": 331.39,
    "2026-03": 191.95,
    "2026-04": 132.92,
    "2026-05": 191.37,
    "2026-06": 273.20,
    "2026-07": 262.88,
    "2026-08": 294.53,
    "2026-09": 345.68,
    "2026-10": 439.78,
}
LATEST_RCEM_PLN_MWH = 439.78
PROSUMER_DEPOSIT_FACTOR = 1.23


def _easter_sunday(year: int) -> date:
    """Anonymous Gregorian algorithm (Computus) for Easter Sunday."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def is_polish_holiday(d: date) -> bool:
    """Return True if date is a Polish statutory public holiday (dni ustawowo wolne od pracy)."""
    fixed = {
        (1, 1),    # Nowy Rok
        (1, 6),    # Trzech Króli
        (5, 1),    # Święto Pracy
        (5, 3),    # Konstytucja 3 Maja
        (8, 15),   # Wniebowzięcie NMP
        (11, 1),   # Wszystkich Świętych
        (11, 11),  # Święto Niepodległości
        (12, 24),  # Wigilia (statutory holiday in Poland from 2025)
        (12, 25),  # Boże Narodzenie 1
        (12, 26),  # Boże Narodzenie 2
    }
    if (d.month, d.day) in fixed:
        return True
    easter = _easter_sunday(d.year)
    movable = {
        easter,
        easter + timedelta(days=1),
        easter + timedelta(days=49),
        easter + timedelta(days=60),
    }
    return d in movable


def is_weekend_or_holiday(d: date) -> bool:
    return d.weekday() >= 5 or is_polish_holiday(d)


def get_active_tariff_id(cfg: Optional[Dict[str, Any]] = None) -> str:
    c = cfg if cfg is not None else load_config()
    tid = str(c.get("tariff_id", DEFAULT_CONFIG.get("tariff_id", "tauron_g11")))
    return tid if tid in TAURON_TARIFFS else "custom"


def get_active_billing_mode(cfg: Optional[Dict[str, Any]] = None) -> str:
    c = cfg if cfg is not None else load_config()
    bm = c.get("billing_mode")
    if bm in BILLING_MODES:
        return str(bm)
    # Backward compat for configs before billing_mode existed
    return "net_metering_80"


def get_net_metering_ratio(billing_mode: Optional[str] = None, cfg: Optional[Dict[str, Any]] = None) -> Optional[float]:
    bm = billing_mode if billing_mode is not None else get_active_billing_mode(cfg)
    return BILLING_MODES.get(bm, BILLING_MODES["net_metering_80"]).get("ratio")


def get_rcem_sell_price_pln(dt_local: Optional[datetime] = None, use_deposit_factor: bool = True) -> float:
    """Return PSE RCEm export rate in PLN/kWh for a given month (falls back to same month prev year or latest)."""
    dt = dt_local or get_local_now()
    key = dt.strftime("%Y-%m")
    mwh = PSE_RCEM_PLN_MWH.get(key)
    if mwh is None:
        prev_key = f"{dt.year - 1}-{dt.month:02d}"
        mwh = PSE_RCEM_PLN_MWH.get(prev_key, LATEST_RCEM_PLN_MWH)
    rate = mwh / 1000.0
    if use_deposit_factor:
        rate *= PROSUMER_DEPOSIT_FACTOR
    return round(rate, 4)


def get_sell_price_at(
    dt_local: Optional[datetime] = None,
    cfg: Optional[Dict[str, Any]] = None,
    billing_mode: Optional[str] = None,
) -> float:
    """Return export value rate (PLN/kWh) for net-billing modes (or 0 for net-metering where export is kWh credit)."""
    c = cfg if cfg is not None else load_config()
    bm = billing_mode if billing_mode is not None else get_active_billing_mode(c)
    if bm in ("net_metering_80", "net_metering_70"):
        return 0.0
    if bm == "net_billing_rcem":
        return get_rcem_sell_price_pln(dt_local, use_deposit_factor=True)
    return float(c.get("sell_price_grosze", DEFAULT_CONFIG["sell_price_grosze"])) / 100.0


def get_tariff_zone_at(
    dt_local: datetime,
    tariff_id: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> TariffZone:
    """Resolve the active TariffZone (key, label, gross PLN/kWh, color) for a local datetime."""
    c = cfg if cfg is not None else load_config()
    tid = tariff_id if tariff_id is not None else get_active_tariff_id(c)
    if dt_local.tzinfo is not None:
        dt_local = to_local(dt_local)

    if tid == "custom" or tid not in TAURON_TARIFFS:
        buy_pln = float(c.get("buy_price_grosze", DEFAULT_CONFIG["buy_price_grosze"])) / 100.0
        return TariffZone("flat", "Custom flat", round(buy_pln, 4), "#38bdf8")

    spec = TAURON_TARIFFS[tid]
    zones = spec["zones"]
    h = dt_local.hour
    d = dt_local.date()

    if tid == "tauron_g11":
        lbl, price, col = zones["flat"]
        return TariffZone("flat", lbl, price, col)

    if tid == "tauron_g12":
        if h >= 22 or h < 6 or (13 <= h < 15):
            lbl, price, col = zones["off_peak"]
            return TariffZone("off_peak", lbl, price, col)
        lbl, price, col = zones["peak"]
        return TariffZone("peak", lbl, price, col)

    if tid == "tauron_g12w":
        if is_weekend_or_holiday(d) or h >= 22 or h < 6 or (13 <= h < 15):
            lbl, price, col = zones["off_peak"]
            return TariffZone("off_peak", lbl, price, col)
        lbl, price, col = zones["peak"]
        return TariffZone("peak", lbl, price, col)

    if tid == "tauron_g13":
        if is_weekend_or_holiday(d):
            lbl, price, col = zones["off_peak"]
            return TariffZone("off_peak", lbl, price, col)
        is_summer = 4 <= d.month <= 9
        if 7 <= h < 13:
            lbl, price, col = zones["mid_peak"]
            return TariffZone("mid_peak", lbl, price, col)
        if (is_summer and 19 <= h < 22) or (not is_summer and 16 <= h < 21):
            lbl, price, col = zones["peak"]
            return TariffZone("peak", lbl, price, col)
        lbl, price, col = zones["off_peak"]
        return TariffZone("off_peak", lbl, price, col)

    lbl, price, col = TAURON_TARIFFS["tauron_g11"]["zones"]["flat"]
    return TariffZone("flat", lbl, price, col)


def get_effective_buy_price_pln(
    dt_local: Optional[datetime] = None,
    tariff_id: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> float:
    """Return effective buy price (PLN/kWh). Uses exact zone when dt_local given."""
    c = cfg if cfg is not None else load_config()
    tid = tariff_id if tariff_id is not None else get_active_tariff_id(c)
    if tid == "custom" or tid not in TAURON_TARIFFS:
        return float(c.get("buy_price_grosze", DEFAULT_CONFIG["buy_price_grosze"])) / 100.0
    if dt_local is not None:
        return get_tariff_zone_at(dt_local, tid, c).price_pln
    return float(TAURON_TARIFFS[tid]["blended_buy_pln"])


def get_current_tariff_status(
    now_local: Optional[datetime] = None,
    tariff_id: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Return live tariff + billing badge info: active zone, buy/export info, and next zone transition."""
    c = cfg if cfg is not None else load_config()
    tid = tariff_id if tariff_id is not None else get_active_tariff_id(c)
    bm = get_active_billing_mode(c)
    bm_spec = BILLING_MODES[bm]
    now = now_local or get_local_now()
    cur_zone = get_tariff_zone_at(now, tid, c)
    sell_pln = get_sell_price_at(now, c, bm)

    next_change_str = "Fixed 24/7"
    next_zone_label = None
    next_zone_price = None
    if tid in ("tauron_g12", "tauron_g12w", "tauron_g13"):
        probe = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        for _ in range(72):
            z = get_tariff_zone_at(probe, tid, c)
            if z.key != cur_zone.key:
                mins = max(1, int((probe - now).total_seconds() // 60))
                hrs, rem_m = divmod(mins, 60)
                in_str = f"{hrs}h {rem_m:02d}m" if hrs else f"{rem_m}m"
                when_str = probe.strftime("%H:%M") if probe.date() == now.date() else probe.strftime("%a %H:%M")
                next_change_str = f"Next: {z.label} ({z.price_pln:.2f} PLN) in {in_str} ({when_str})"
                next_zone_label = z.label
                next_zone_price = z.price_pln
                break
            probe += timedelta(hours=1)

    export_caption = (
        f"{bm_spec['short']} ({int(bm_spec['ratio'] * 100)}% kWh recovery)"
        if bm_spec["is_net_metering"]
        else f"Export {sell_pln:.2f} PLN/kWh ({bm_spec['short']})"
    )

    return {
        "tariff_id": tid,
        "tariff_name": TAURON_TARIFFS[tid]["name"],
        "tariff_short": TAURON_TARIFFS[tid]["short"],
        "is_tou": bool(TAURON_TARIFFS[tid].get("is_tou", False)),
        "billing_mode": bm,
        "billing_short": bm_spec["short"],
        "is_net_metering": bm_spec["is_net_metering"],
        "nm_ratio": bm_spec["ratio"],
        "zone_key": cur_zone.key,
        "zone_label": cur_zone.label,
        "buy_pln": cur_zone.price_pln,
        "sell_pln": sell_pln,
        "export_caption": export_caption,
        "color": cur_zone.color,
        "next_change": next_change_str,
        "next_zone_label": next_zone_label,
        "next_zone_price": next_zone_price,
    }


def scale_hourly_to_exact_totals(
    hourly_buckets: List[Dict[str, Any]],
    exact_totals: Optional[Dict[str, float]] = None,
) -> List[Dict[str, Any]]:
    """Align hourly SQL buckets to exact gap-capped trapezoidal totals from `energy_daily`
    while preserving 100% of the hourly Time-of-Use zone distribution.
    Eliminates partial-hour AVG drift (e.g. July 197.8 vs 194.02 kWh).
    """
    if not hourly_buckets or not exact_totals:
        return hourly_buckets

    sum_gi = sum(float(b.get("grid_import_kwh", 0.0)) for b in hourly_buckets)
    sum_ge = sum(float(b.get("grid_export_kwh", 0.0)) for b in hourly_buckets)
    sum_ld = sum(float(b.get("load_kwh", 0.0)) for b in hourly_buckets)

    ex_gi = exact_totals.get("grid_import")
    ex_ge = exact_totals.get("grid_export")
    ex_ld = exact_totals.get("load")

    f_gi = (float(ex_gi) / sum_gi) if (ex_gi is not None and sum_gi > 0.001) else 1.0
    f_ge = (float(ex_ge) / sum_ge) if (ex_ge is not None and sum_ge > 0.001) else 1.0
    f_ld = (float(ex_ld) / sum_ld) if (ex_ld is not None and sum_ld > 0.001) else 1.0

    # Guard against wildly skewed factors if hourly data is sparse/missing vs daily
    if not (0.5 <= f_gi <= 2.0):
        f_gi = 1.0
    if not (0.5 <= f_ge <= 2.0):
        f_ge = 1.0
    if not (0.5 <= f_ld <= 2.0):
        f_ld = 1.0

    scaled: List[Dict[str, Any]] = []
    for b in hourly_buckets:
        nb = dict(b)
        nb["grid_import_kwh"] = float(b.get("grid_import_kwh", 0.0)) * f_gi
        nb["grid_export_kwh"] = float(b.get("grid_export_kwh", 0.0)) * f_ge
        nb["load_kwh"] = float(b.get("load_kwh", 0.0)) * f_ld
        scaled.append(nb)
    return scaled


def compute_opusty_bank_before_month(
    target_ym: str,
    monthly_rows: List[Dict[str, Any]],
    nm_ratio: Optional[float],
    initial_bank_kwh: float = 0.0,
) -> float:
    """Compute running Net-Metering Opusty credit bank (kWh) carried into `target_ym` (YYYY-MM)
    from `initial_bank_kwh` plus all earlier logged months chronologically.
    """
    if nm_ratio is None:
        return 0.0
    bank = max(0.0, float(initial_bank_kwh or 0.0))
    for r in sorted(monthly_rows, key=lambda x: x.get("month", "")):
        ym = str(r.get("month", ""))
        if not ym or ym >= target_ym:
            break
        exp_kwh = float(r.get("grid_export", 0.0) or 0.0)
        imp_kwh = float(r.get("grid_import", 0.0) or 0.0)
        bank = max(0.0, bank + exp_kwh * nm_ratio - imp_kwh)
    return round(bank, 2)


def _finalize_zone_financials(
    zone_import: Dict[str, float],
    zone_export: Dict[str, float],
    zone_load: Dict[str, float],
    zone_prices: Dict[str, float],
    export_revenue_nb: float,
    billing_mode: str,
    carry_in_credit_kwh: float = 0.0,
) -> Dict[str, Any]:
    """Compute final cash bill, baseline bill, savings, net-metering credits (incl. carry-over bank), and zone shares."""
    ratio = get_net_metering_ratio(billing_mode)
    is_nm = ratio is not None

    baseline_bill = sum(zone_load.get(z, 0.0) * zone_prices[z] for z in zone_prices)
    raw_import_cost = sum(zone_import.get(z, 0.0) * zone_prices[z] for z in zone_prices)
    total_import = sum(zone_import.values())
    total_export = sum(zone_export.values())

    zone_import_share: Dict[str, float] = {}
    if total_import > 0.001:
        for z, kwh in zone_import.items():
            if kwh > 0.0001:
                zone_import_share[z] = round(kwh / total_import * 100.0, 1)

    if is_nm:
        carry_in = max(0.0, float(carry_in_credit_kwh or 0.0))
        earned_credit = total_export * ratio

        # Polish System Opustów (Net-Metering):
        # 1) Same-zone balancing first from this period's exports: credit[z] = export[z] * ratio
        rem_import: Dict[str, float] = {}
        period_surplus_kwh = 0.0
        for z in zone_prices:
            imp = zone_import.get(z, 0.0)
            cred = zone_export.get(z, 0.0) * ratio
            if cred >= imp:
                rem_import[z] = 0.0
                period_surplus_kwh += cred - imp
            else:
                rem_import[z] = imp - cred

        # 2) Apply remaining cross-zone surplus credit from this period, then carry-in bank from earlier months
        total_rem = sum(rem_import.values())
        avail_cross = period_surplus_kwh + carry_in
        carry_used_kwh = 0.0
        final_import: Dict[str, float] = {}

        if avail_cross > 0.0 and total_rem > 0.0:
            if avail_cross >= total_rem:
                for z in rem_import:
                    final_import[z] = 0.0
                # Period surplus consumed first, then carry-in
                rem_after_period = max(0.0, total_rem - period_surplus_kwh)
                carry_used_kwh = min(carry_in, rem_after_period)
                banked_credit_kwh = avail_cross - total_rem
            else:
                scale = (total_rem - avail_cross) / total_rem
                for z, v in rem_import.items():
                    final_import[z] = v * scale
                carry_used_kwh = carry_in
                banked_credit_kwh = 0.0
        else:
            final_import = dict(rem_import)
            banked_credit_kwh = avail_cross

        billed_cost = sum(final_import.get(z, 0.0) * zone_prices[z] for z in zone_prices)
        offset_value = max(0.0, raw_import_cost - billed_cost)
        billed_import_kwh = sum(final_import.values())
        offset_kwh = max(0.0, total_import - billed_import_kwh)
        # Savings = avoided cost vs grid-only baseline
        savings = max(0.0, baseline_bill - billed_cost)
        return {
            "is_net_metering": True,
            "nm_ratio": ratio,
            "grid_cost_pln": round(billed_cost, 2),
            "raw_import_cost_pln": round(raw_import_cost, 2),
            "export_revenue_pln": round(offset_value, 2),
            "net_bill_pln": round(billed_cost, 2),
            "baseline_bill_pln": round(baseline_bill, 2),
            "savings_pln": round(savings, 2),
            "offset_kwh": round(offset_kwh, 2),
            "earned_credit_kwh": round(earned_credit, 2),
            "carry_in_credit_kwh": round(carry_in, 2),
            "carry_used_kwh": round(carry_used_kwh, 2),
            "banked_credit_kwh": round(banked_credit_kwh, 2),
            "billed_import_kwh": round(billed_import_kwh, 2),
            "zone_import_share": zone_import_share,
        }

    # Net-billing
    net_bill = raw_import_cost - export_revenue_nb
    savings = max(0.0, baseline_bill - raw_import_cost) + export_revenue_nb
    return {
        "is_net_metering": False,
        "nm_ratio": None,
        "grid_cost_pln": round(raw_import_cost, 2),
        "raw_import_cost_pln": round(raw_import_cost, 2),
        "export_revenue_pln": round(export_revenue_nb, 2),
        "net_bill_pln": round(net_bill, 2),
        "baseline_bill_pln": round(baseline_bill, 2),
        "savings_pln": round(savings, 2),
        "offset_kwh": 0.0,
        "earned_credit_kwh": 0.0,
        "carry_in_credit_kwh": 0.0,
        "carry_used_kwh": 0.0,
        "banked_credit_kwh": 0.0,
        "billed_import_kwh": round(total_import, 2),
        "zone_import_share": zone_import_share,
    }


def compute_tou_financials(
    rows: List[Dict[str, Any]],
    parse_ts,
    tariff_id: Optional[str] = None,
    billing_mode: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
    max_gap_sec: float = 3600.0,
    carry_in_credit_kwh: float = 0.0,
) -> Dict[str, Any]:
    """Compute exact Time-of-Use financials (supporting Net-Metering 80/70 & Net-Billing) over raw rows."""
    c = cfg if cfg is not None else load_config()
    tid = tariff_id if tariff_id is not None else get_active_tariff_id(c)
    bm = billing_mode if billing_mode is not None else get_active_billing_mode(c)

    if len(rows) < 2:
        return _finalize_zone_financials({}, {}, {}, {}, 0.0, bm, carry_in_credit_kwh=carry_in_credit_kwh)

    zone_import: Dict[str, float] = {}
    zone_export: Dict[str, float] = {}
    zone_load: Dict[str, float] = {}
    zone_prices: Dict[str, float] = {}
    export_rev_nb = 0.0

    prev_t = to_local(parse_ts(rows[0]["timestamp"]))
    prev_gp = float(rows[0].get("grid_power") or 0.0)
    prev_lp = float(rows[0].get("load_power") or 0.0)
    hour_cache: Dict[Tuple[int, int, int, int], Tuple[TariffZone, float]] = {}

    for i in range(1, len(rows)):
        cur_t = to_local(parse_ts(rows[i]["timestamp"]))
        cur_gp = float(rows[i].get("grid_power") or 0.0)
        cur_lp = float(rows[i].get("load_power") or 0.0)
        dt_s = (cur_t - prev_t).total_seconds()
        if 0.0 < dt_s <= max_gap_sec:
            dt_h = dt_s / 3600.0
            hk = (cur_t.year, cur_t.month, cur_t.day, cur_t.hour)
            cached = hour_cache.get(hk)
            if cached is None:
                cached = (get_tariff_zone_at(cur_t, tid, c), get_sell_price_at(cur_t, c, bm))
                hour_cache[hk] = cached
            z, sell_p = cached
            zk = z.key
            zone_prices[zk] = z.price_pln

            avg_gp = (prev_gp + cur_gp) / 2.0
            avg_lp = max(0.0, (prev_lp + cur_lp) / 2.0)
            zone_load[zk] = zone_load.get(zk, 0.0) + avg_lp * dt_h
            if avg_gp > 0.001:
                zone_import[zk] = zone_import.get(zk, 0.0) + avg_gp * dt_h
            elif avg_gp < -0.001:
                exp_kwh = (-avg_gp) * dt_h
                zone_export[zk] = zone_export.get(zk, 0.0) + exp_kwh
                export_rev_nb += exp_kwh * sell_p

        prev_t = cur_t
        prev_gp = cur_gp
        prev_lp = cur_lp

    return _finalize_zone_financials(
        zone_import, zone_export, zone_load, zone_prices, export_rev_nb, bm,
        carry_in_credit_kwh=carry_in_credit_kwh,
    )


def compute_hourly_tou_financials(
    hourly_buckets: List[Dict[str, Any]],
    tariff_id: Optional[str] = None,
    billing_mode: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
    carry_in_credit_kwh: float = 0.0,
    exact_totals: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """Compute exact Time-of-Use financials (Net-Metering or Net-Billing) from hourly SQL buckets."""
    c = cfg if cfg is not None else load_config()
    tid = tariff_id if tariff_id is not None else get_active_tariff_id(c)
    bm = billing_mode if billing_mode is not None else get_active_billing_mode(c)

    if not hourly_buckets:
        return _finalize_zone_financials({}, {}, {}, {}, 0.0, bm, carry_in_credit_kwh=carry_in_credit_kwh)

    buckets = scale_hourly_to_exact_totals(hourly_buckets, exact_totals) if exact_totals else hourly_buckets

    zone_import: Dict[str, float] = {}
    zone_export: Dict[str, float] = {}
    zone_load: Dict[str, float] = {}
    zone_prices: Dict[str, float] = {}
    export_rev_nb = 0.0

    for b in buckets:
        dt_loc = to_local(b["dt_local"])
        z = get_tariff_zone_at(dt_loc, tid, c)
        zk = z.key
        zone_prices[zk] = z.price_pln
        gi = float(b.get("grid_import_kwh", 0.0))
        ge = float(b.get("grid_export_kwh", 0.0))
        ld = float(b.get("load_kwh", 0.0))
        zone_import[zk] = zone_import.get(zk, 0.0) + gi
        zone_export[zk] = zone_export.get(zk, 0.0) + ge
        zone_load[zk] = zone_load.get(zk, 0.0) + ld
        if ge > 0.0:
            export_rev_nb += ge * get_sell_price_at(dt_loc, c, bm)

    return _finalize_zone_financials(
        zone_import, zone_export, zone_load, zone_prices, export_rev_nb, bm,
        carry_in_credit_kwh=carry_in_credit_kwh,
    )


def compare_tauron_tariffs_from_hourly(
    hourly_buckets: List[Dict[str, Any]],
    cfg: Optional[Dict[str, Any]] = None,
    billing_mode: Optional[str] = None,
    carry_in_credit_kwh: float = 0.0,
    exact_totals: Optional[Dict[str, float]] = None,
) -> List[Dict[str, Any]]:
    """Compare Tauron G11, G12, G12w, G13 on the user's real hourly buckets using the active billing mode."""
    c = cfg if cfg is not None else load_config()
    bm = billing_mode if billing_mode is not None else get_active_billing_mode(c)
    results: List[Dict[str, Any]] = []
    for tid in ("tauron_g11", "tauron_g12", "tauron_g12w", "tauron_g13"):
        fin = compute_hourly_tou_financials(
            hourly_buckets,
            tariff_id=tid,
            billing_mode=bm,
            cfg=c,
            carry_in_credit_kwh=carry_in_credit_kwh,
            exact_totals=exact_totals,
        )
        results.append({
            "tariff_id": tid,
            "name": TAURON_TARIFFS[tid]["short"],
            "full_name": TAURON_TARIFFS[tid]["name"],
            **fin,
        })
    results.sort(key=lambda x: x["net_bill_pln"])
    return results
