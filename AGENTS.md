# AGENTS.md - Rules & Engineering Guide for SigenStor Dashboard

## Public Repository & Privacy Rules (Non-Negotiable)
- **Never commit private or environment-specific data** to this public repository:
  - No real LAN IPs, personal hostnames/domains, device serial numbers, credentials, emails, `config.json`, SQLite DB files (`data/`), logs (`logs/`), or local screenshots (`screenshots/`).
  - Always use generic placeholders (`192.168.1.x`, `localhost:8081`) in docs, examples, and tests.
- **Always update `README.md` with every pushed change**: whenever features, architecture, Modbus registers, configuration keys, or test workflows change, update `README.md` in the same commit/push so documentation never drifts.
- **Keep git authorship consistent**: ensure commits use the repository owner's GitHub-linked name/email; never rewrite published history unless explicitly asked.

## Mandatory: Test Every Change with Unit Tests + Playwright + Visual QA
**Every code change MUST be verified at runtime before claiming completion.** Never rely on code inspection alone.

1. **Dev isolation ONLY**: NEVER run local dev/Playwright tests against port `8080` or the production `data/sigenstor.db`. Always isolate with:
   `PORT=8081 SIGENSTOR_DB=data/sigenstor_dev.db python main.py` (using the project `.venv` Python).
2. **Run unit tests**:
   - `python tests/test_core_fixes.py`
   - `python tests/test_maintenance_and_logs.py`
   - `python tests/test_step6_split_real.py`
3. **Run Playwright UI verification** against `http://127.0.0.1:8081`:
   - Test desktop (`1440x900`) and mobile (`390x844`) viewports, plus multi-tab survival after auto-refresh.
   - Navigate every sidebar view (`Dashboard`, `Charts`, `Summary`, `Raw Data`, `Maintenance`, `Settings`).
   - Interact with modified controls (ETA reserve menu, period presets, past-month explorer, Open in Charts, smoothing buttons, series switches, mobile hamburger + auto-close).
   - Assert zero `Internal Server Error`, zero console/page errors, and zero exceptions in server logs.
4. **Mandatory Visual QA**:
   - Capture full-page screenshots (`screenshots/*.png`) of every modified view (desktop & mobile).
   - Inspect every captured `.png` via multimodal image viewing (`read_file`) to verify no text clipping, no overlapping tooltips/menus, clean spacing/alignment, readable hierarchy, and responsive layout.
   - If any visual or runtime issue appears, fix it, restart the dev server, re-run Playwright, and re-inspect screenshots until clean.
5. **Document new gotchas**: whenever a non-obvious runtime, NiceGUI, SQLite, Docker, or Modbus quirk is discovered, add it to the list below.

## Architecture & Module Map
- `main.py`: thin bootstrap & compatibility re-exports (tests import selected helpers from `main`).
- `sigenstor/config.py`: cached `config.json` loader (returns deep copies), atomic save with Docker bind-mount fallback, idempotent daily gzip log rotation (`TimedRotatingFileHandler`), and Modbus register metadata.
- `sigenstor/modbus_client.py`: strictly read-only `AsyncModbusTcpClient` with contiguous block batching (`slave 247`) plus fault-isolated extended diagnostics (`read_ess_limits`, `read_diagnostics` for Plant `247` + Inverter `1`).
- `sigenstor/poller.py`: background polling loop with exponential backoff, periodic diagnostics refresh (`10s`), and hourly incremental maintenance + watchdog.
- `sigenstor/db.py`: async SQLite in WAL mode (`busy_timeout=15000`), `energy_daily`, `energy_hourly`, `power_agg` (`120s`/`600s`), per-day commits during backfills, and smart composite queries (`high_res=True` raw read for `<=48h`, SQL hourly downsampling for `>45d`).
- `sigenstor/analytics.py`: `ZoneInfo(TZ)` timezone helpers, gap-capped trapezoidal energy integration (`MAX_INTEGRATION_GAP_SEC = 3600.0`), physical self-sufficiency `(1 - grid_import / load) * 100`, battery ETA & SigenStor limit resolver, non-cascading moving average smoothing.
- `sigenstor/tariffs.py`: Tauron G11/G12/G12w/G13 2026 URE gross zone rates, Polish statutory holidays (Computus + Wigilia), Net-Metering (Opusty 80%/70%) per-zone balancing + cross-month carry-over bank, daily-aligned hourly scaling, and Net-Billing (PSE RCEm ×1.23 / fixed).
- `sigenstor/charts.py`: Plotly dark-theme figure builders, animated live power flow SVG, and 3-column hardware diagnostics HTML renderer.
- `sigenstor/ui_app.py`: per-client `DashboardSession` class isolating all UI references, timers, and page sequences across concurrent tabs/reloads.

## Common Gotchas & Hard-Won Lessons
- **NiceGUI script-mode (`ui.run()` with no `root=`)**: keep building UI via `build_ui()` before `ui.run()` with no `root=` argument (`ui.run(root=...)` froze NiceGUI 3 containers). Because script-mode re-executes on each page load, `setup_logging()` must be idempotent, and **never** store UI widget references in module-level singletons — always keep them on the per-client `DashboardSession` instance so opening/closing another tab never breaks sidebar navigation (`The client this element belongs to has been deleted`).
- **NiceGUI `on_click` signature trap**: if a callback passed directly to `on_click=self.method` accepts an optional positional argument, NiceGUI injects `ClickEventArguments` into it. Keep nav methods zero-argument (`async def show_charts(self) -> None`) and pass initial navigation payloads via an explicit helper method (`open_charts_range(...)`).
- **NiceGUI `ui.timer` & async container guards**: always capture `seq = self.view_seq`, re-check `self.view_seq == seq and self._is_alive()` after every `await`, and guard chart auto-refresh with an in-flight lock (`_charts_loading`) so NiceGUI 3/4 never touches deleted elements.
- **NiceGUI `ui.menu` + `.tooltip()` collision**: attaching `.tooltip()` to a button that also owns a `ui.menu()` causes the hover tooltip to cover the opened menu. Omit `.tooltip()` on menu trigger buttons and style `ui.menu()` with explicit dark background/border.
- **Mobile `ui.left_drawer` state bleed**: pass `value=False`, strip `model-value` from `_props`, detach `update:modelValue` listeners, use `:breakpoint=1024 show-if-above`, and drive open/close purely client-side via `getElement(drawer.id).toggle()` / `.hide()`.
- **Mobile-first dashboard ordering**: use responsive flex order (`order-1 lg:order-2` on Live Power Flow hero, `order-2 lg:order-1` on the 6 KPI cards) so mobile shows the SVG flow diagram first without changing desktop layout.
- **`ui.select(value=...)` validation**: initial `value` must exist in `options` at construction time or NiceGUI raises `ValueError`.
- **Docker single-file bind mount (`./config.json:/app/config.json`)**: `os.replace()` raises `Errno 16: Device or resource busy`; `save_config()` must fall back to in-place write + `fsync`.
- **Timezone in Docker**: include `tzdata` in `Dockerfile` and set `TZ=Europe/Warsaw` in `docker-compose.yml` so `ZoneInfo` matches local Polish tariff hours.
- **SQLite write-lock contention**: keep WAL mode enabled and commit per day in `_update_daily_aggregates()` so large backfills never starve the 2s poller.
- **Windows `sqlite3` temp file cleanup**: Python's `with sqlite3.connect(...)` commits/rolls back but does not close the file handle — always call `conn.close()` in tests before exiting `tempfile.TemporaryDirectory()`.
- **SigenStor Modbus register quirks**:
  - Plant-wide metrics live on **Slave ID `247`** (`30003..30087`, lifetime U64 meters `30200..30239`, holding ESS limits `40046..40048`).
  - Individual inverter hardware metrics (Model/FW `30500+`, cell SOH/temp/voltage `30602..30621`, grid Hz/PCS temp/L1–L3 voltages & currents/PF `31002..31023`, PV1–PV4 MPPT `31025..31034`) live on **Inverter Slave ID `1`**.
  - On some firmwares, plant registers `30011` and `30039` return rated power (`11000`) rather than temperature/voltage — prefer `31003` (slave `1`) for PCS temperature and always apply plausibility bounds.
  - Never send Modbus write commands; keep all register reads fault-isolated per block.
- **Hourly vs. daily Net-Metering alignment**: `energy_hourly` SQL `AVG` buckets can drift slightly from gap-capped trapezoidal `energy_daily` totals across partial hours; scale hourly buckets to exact daily totals (`scale_hourly_to_exact_totals`) before computing ToU Opusty offsets and banked credit.
- **NiceGUI version drift (local vs Docker)**: verify Docker logs after every rebuild because local `.venv` and container images may run different NiceGUI/Plotly minor/major versions.
