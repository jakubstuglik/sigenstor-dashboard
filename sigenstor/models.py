"""Data models for SigenStor telemetry."""
from dataclasses import asdict, dataclass
from typing import Any, Dict, Optional


@dataclass
class Reading:
    timestamp: str  # UTC ISO-8601 format
    soc: Optional[float] = None
    pv_power: Optional[float] = None
    battery_power: Optional[float] = None
    grid_power: Optional[float] = None
    load_power: Optional[float] = None
    grid_status: Optional[int] = None
    battery_max_charge_power: Optional[float] = None
    battery_max_discharge_power: Optional[float] = None
    battery_voltage: Optional[float] = None
    inverter_temp: Optional[float] = None
    raw: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        if d.get("raw") is None:
            d.pop("raw", None)
        return d
