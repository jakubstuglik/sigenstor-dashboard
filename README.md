# SigenStor Dashboard

A modern, read-only web dashboard for monitoring **Sigenergy SigenStor** solar & battery energy storage systems over **Modbus TCP**, built with NiceGUI, Plotly, pymodbus, and SQLite.

## Key Features

### Real-time Dashboard
- **Animated Live Power Flow Diagram**: directional SVG energy flows between Solar PV, Grid, SigenStor hub, Home Load (with a soft feathered outer 3-color PV/Battery/Grid supply-mix halo & dominant source label), and Battery (circular SOC progress ring + directional power badges on active links), plus a sleek integrated **Load Mix & Battery Limits** footer strip (`Pack kWh`, `Max Ch`, `Max Disch`). Appears first on mobile screens for instant at-a-glance status.
- **Auto SigenStor Battery Limits & Clickable ETA Reserve**: automatically reads live SigenStor **Backup SOC (`40046`)**, **Charge Cut-Off SOC (`40047`)**, and **Discharge Cut-Off SOC (`40048`)** via read-only Modbus holding registers to compute accurate time-to-reserve / time-to-full ETAs — plus a clickable horizontal reserve menu (`Auto`, `5%`–`50%`) right below the battery node.
- **Today at a Glance & Today's Live Power/SOC Curve**: live daily self-sufficiency progress bar, PV yield, house load, peak powers, CO₂ avoided, estimated bill/savings, active tariff zone countdown, and a compact real-time today power + SOC curve with Tauron peak shading and one-click jump to Historical Charts.
- **Hardware Diagnostics & 3-Phase Grid Quality**: live read-only telemetry from both Plant (`slave 247`) and Inverter (`slave 1`) registers:
  - Battery **SOH (%)**, average/min/max **cell temperatures** with thermal range bar, **average cell voltage (V)**, **PCS inverter temperature (°C)**, **inverter uptime**, **EMS work mode**, **equivalent full cycles**, and **DC round-trip efficiency (%)**.
  - **3-Phase Grid Quality (`L1 / L2 / L3`)**: live phase voltages plotted against EN 50160 limits (`207–253 V`), phase currents, kVA, grid frequency (`Hz`), and power factor.
  - **Per-String PV MPPT (`PV1–PV4`)**: live voltage, current, and power bars per string.
  - **Lifetime Hardware Energy Meters**: 64-bit cumulative PV, load, grid import/export, and battery charge/discharge counters straight from inverter flash memory.
- **Compact Energy Pulse Strip**: scannable 5-card rolling & YTD snapshot (`Today`, `Yesterday`, `7 Days`, `This Month`, `This Year`) with self-sufficiency progress bars and one-click jump to **Energy Summaries**.
- **Responsive Mobile Navigation**: drawer starts collapsed on mobile viewports, toggles via hamburger, and auto-closes after navigation.

### Energy Summaries & Past-Period Explorer
- **Polish Tauron Tariffs & Prosumer Billing**:
  - Automatic 2026 URE gross zone rates for **Tauron G11**, **G12**, **G12w**, and **G13** (including summer/winter seasonal evening peaks and Polish statutory holidays via Computus + Wigilia in `Europe/Warsaw` timezone), plus **Custom flat rate**.
  - Switchable **Net-Metering (Opusty 80% / 70%)** with per-zone balancing, **cross-month rolling Opusty credit bank carry-over**, and optional starting Tauron bank calibration (`kWh`), or **Net-Billing (PSE RCEm ×1.23 / custom fixed sell rate)**.
- **Tauron Tariff Advisor**: compares G11, G12, G12w, and G13 side-by-side on your actual hourly import/export profile (both rolling 30-day and per selected past month).
- **12-Month Overview & Running Opusty Credit Bank Chart**: grouped monthly PV / Grid In / Grid Out / Load with a running Net-Metering credit bank curve (or Self-Sufficiency % in Net-Billing) and one-click month jump pills.
- **Past-Month & Custom Date Explorer**: browse any historical month (`◀ / ▶`, month dropdown, or custom `From` / `To` dates) with exact daily-aligned ToU financials, zone import split, daily breakdown chart, period Tariff Advisor, and **Open in Charts** jump button.

### Historical Charts
- **Interactive Plotly Power, Battery SOC & Cumulative Grid Bill Charts**: translucent series fills, Tauron ToU peak shading bands on `≤48h` windows, crosshair spikes, per-series visibility toggles, non-cascading moving-average smoothing (`No smoothing`, `3 last`, `5 last`), and **Export Window CSV**.
- **Past Month & Custom Date Picker**: load any historical month or date range (auto-pauses live auto-refresh while inspecting history; resumes on live presets), with an optional **High-res 2s (`≤48h`)** toggle for full inverter resolution on past days and automatic SQL hourly downsampling on spans `>45` days.
- **Smart Zero-Bill KPI**: displays **`Est. Savings (0 PLN bill)`** in emerald when solar/Opusty covers the window's grid bill completely.

### Storage, Maintenance & Multi-Client Stability
- **SQLite WAL Mode + Incremental Pre-Aggregation**: raw telemetry is preserved while background hourly maintenance incrementally updates `energy_daily`, `energy_hourly`, and multi-resolution `power_agg` (`120s` / `600s`) with per-day commits to prevent write-lock contention.
- **Daily Rotating Gzip Logs**: automatic midnight rotation with `.gz` compression and 30-day retention.
- **Per-Client `DashboardSession`**: isolates state per browser tab/reload so multi-tab usage and auto-refresh never break navigation.
- **Raw Data & Maintenance Views**: inspect recent raw rows with CSV export, review maintenance run history/health, or trigger `Force Run Now`.

## Architecture

```text
main.py                    # Thin entry point & compatibility exports
sigenstor/
  models.py                # Reading dataclass
  config.py                # Config cache, Docker-safe atomic save, logging, register map
  modbus_client.py         # Read-only batched Modbus TCP client (Plant 247 + Inverter 1)
  poller.py                # Background poller, diagnostics refresh & hourly maintenance
  db.py                    # Async SQLite (WAL), energy_daily, energy_hourly, power_agg
  analytics.py             # Timezone helpers, gap-capped integration, ETA & window KPIs
  tariffs.py               # Tauron G11/G12/G12w/G13, Polish holidays, Opusty & PSE RCEm
  charts.py                # Plotly builders, animated SVG flow & hardware diagnostics HTML
  ui_app.py                # Per-client NiceGUI DashboardSession & all views
tests/
  test_core_fixes.py       # Unit tests for math, tariffs, Opusty, DB, Modbus & renderers
  test_maintenance_and_logs.py
  test_step6_split_real.py
  test_mobile_autoclose.py
  playwright_maintenance_opt.py
  playwright_nav_refresh.py
```

## Requirements

- Python 3.10+ (or Docker + Docker Compose)
- SigenStor with Modbus TCP enabled (`mySigen` app → Device → Settings → Modbus TCP Server Enable)
- Network access to the inverter on port `502` (Plant Slave ID `247`, Inverter Slave ID `1`)

## Quick Start

### Standalone (Python)

```bash
python -m venv .venv
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
# Linux / macOS:      source .venv/bin/activate

pip install -r requirements.txt
python main.py
```

Open `http://localhost:8080`, go to **Settings**, enter your SigenStor LAN IP, Plant Slave ID (`247`), Inverter Slave ID (`1`), and active Tauron tariff / billing model, then click **Test Connection** and **Save Config**.

### Docker Compose

```bash
docker compose up -d --build
```

The compose file includes `tzdata` and `TZ=Europe/Warsaw` so Time-of-Use tariff zones and chart timestamps match local Polish time. Persist `./data`, `./logs`, and `./config.json` via volume mounts.

## Running Tests

Always test against an isolated dev database and port (`8081`) so a running production instance is never touched:

```bash
# Unit tests
python tests/test_core_fixes.py
python tests/test_maintenance_and_logs.py
python tests/test_step6_split_real.py

# Dev UI isolation + Playwright tests
PORT=8081 SIGENSTOR_DB=data/sigenstor_dev.db python main.py
```

## Modbus Register Map (Read-Only)

Compatible with Sigenergy Modbus Protocol V1.7 / V2.x:

| Scope | Parameter | Address | Type | Scale | Unit |
|---|---|---|---|---|---|
| Plant (`247`) | Grid Power | `30005` | int32 | `0.001` | kW (`+` import / `−` export) |
| Plant (`247`) | Grid Status | `30009` | uint16 | `1` | `0`=On-Grid, `1/2`=Off-Grid |
| Plant (`247`) | Battery SOC | `30014` | uint16 | `0.1` | `%` |
| Plant (`247`) | PV Power | `30035` | int32 | `0.001` | kW |
| Plant (`247`) | Battery Power | `30037` | int32 | `0.001` | kW (`+` charge / `−` discharge) |
| Plant (`247`) | Max Charge / Discharge | `30041` / `30043` | int32 | `0.001` | kW |
| Plant (`247`) | EMS Mode / State / SOH | `30003` / `30051` / `30087` | uint16 | `1` / `0.1` | enum / `%` |
| Plant (`247`) | Lifetime Energy Meters | `30200`–`30239` | uint64 | `0.01` | kWh |
| Plant (`247`, Holding) | Backup / Charge / Discharge Cut-Off SOC | `40046`–`40048` | uint16 | `0.1` | `%` |
| Inverter (`1`) | Model / Firmware / Rated Specs | `30500`–`30549` | ASCII / uint32 | — | info |
| Inverter (`1`) | Battery SOH / Cell Temp / Cell Voltage | `30602`–`30604`, `30620`–`30621` | u16 / s16 | `0.1` / `0.001` | `%` / `°C` / `V` |
| Inverter (`1`) | Grid Freq / PCS Temp / L1–L3 V & A / PF | `31002`–`31023` | u16 / s16 / u32 / s32 | `0.01` / `0.1` / `0.001` | Hz / °C / V / A |
| Inverter (`1`) | PV1–PV4 MPPT Voltage & Current | `31025`, `31027`–`31034` | uint16 / int16 | `0.1` / `0.01` | V / A |
| Inverter (`1`) | Startup Epoch (Inverter Uptime) | `31038`–`31039` | uint32 | `1` | s (diff vs `30000`) |

Derived house load: `Load = PV + Grid − Battery`.

## Security & Privacy

- Strictly **read-only** Modbus TCP (no write function codes are ever sent).
- `config.json`, `data/`, `logs/`, and `screenshots/` are gitignored; never commit personal LAN IPs, serial numbers, databases, or credentials.
- Do not expose the dashboard directly to the public internet without authentication or a VPN/reverse proxy.

## License

MIT
