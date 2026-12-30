# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

`README.md` is the detailed operator doc (register map, API table, CLI flags, network/host layout, known issues). Read it before touching reader or deployment code. This file covers what you need to navigate the code.

## Commands

No build step, linter, or top-level test suite. Plain Python 3 + Flask, deps in `requirements.txt` (`flask`, `pymodbus`, `requests`).

```bash
# Offline dev: fake Solis (slave 1) + Eastron (slave 2) Modbus server
python simulator.py --port 5020
python app.py --solis-ip 127.0.0.1 --solis-port 5020 --no-sppro --no-switchdin   # http://localhost:5000

# Vendored selpi tests (unittest; needs pyserial installed)
cd vendor/selpi && python -m unittest discover -s tests -t .
cd vendor/selpi && python -m unittest tests.test_crc            # single module

# Check an SP Pro selpi password against real hardware
./venv/bin/python selpi_probe.py --password "..."
```

Deployment happens by `git pull --ff-only` + `sudo systemctl restart <unit>` over SSH (host aliases in `~/.ssh/config`). There's no CI. Verify with `curl` against the `/api/*` endpoints (see README "Useful commands").

| Host | Repo | Unit |
| --- | --- | --- |
| `rubberduck` (site Pi) | `~/microgrid_remote_monitor` | `microgrid-monitor.service` (`app.py`), `microgrid-pusher.service` |
| `sunny` (SP Pro USB Pi, Pi 3; replaced kitty 2026-10-18, code still in `kitty/`) | `~/microgrid_remote_monitor` | `sppro-pusher.service` |
| `burgan` (VPS, `burgan.arachnoid.net.au`) | `~/microgrid_remote_monitor` | `microgrid-monitor.service` (`server/server_app.py`), `comfort-monitor.service` (`comfort_monitor/app.py`, :8125, `/comfort/`), `dacha-monitor.service` (`dacha_monitor/app.py`, :8126, `/dacha/`), `studio-monitor.service` (`studio_monitor/app.py`, :8127, `/studio/`), `octagon-monitor.service` (`octagon_monitor/app.py`, :8128, `/octagon/`), `weather-monitor.service` (`weather_monitor/app.py`, :8130, `/weather/`) |
| `desky` (SMA WebBox FTP target) | `~/microgrid_remote_monitor` | `tracker-analysis.service` (`tracker_analysis/app.py`, :8901), `weather-push.service` (`tracker_analysis/weather_push.py`) |

Template or API-shape changes must go to rubberduck and burgan together. burgan runs fail2ban, so batch remote commands into as few SSH connections as you can, and stop after a failed connection rather than retrying.

## Architecture

Data flows one way: **devices → readers (rubberduck `app.py`) → dashboard + `data_pusher.py` → VPS `server/server_app.py`**.

- **`app.py` (rubberduck, :5000)** is the hub. `main()` builds one reader object per device and starts it, then Flask serves `/api/<device>/{data,history,status}` straight from those objects. Pages: `/` (`combined_v2.html`), `/flow` (`flow_diagram.html`), `/engineer` (`engineer.html`), `/rotate` (kiosk page cycling full-screen between URLs; `?url=…&secs=…` overrides `ROTATE_PAGES`).
- **Reader contract**: every reader (`SolisModbusReader` in `app.py`, `SolisCloudReader`, `SPProSxReader`, `SPProModbusReader`, `SPProPushReceiver`, `SwitchDinReader`, `EastronModbusReader`) exposes the same `start/stop/get_data/get_history/get_status` interface. Each runs its own poll thread and keeps a bounded in-memory history. You can swap sources without touching routes or templates. New sources must follow this interface.
- **Source selection** happens in `app.py main()` from CLI flags:
  - Solis: SolisCloud API if `--solis-cloud-key-id/-secret/-sn` are all given, otherwise local Modbus TCP.
  - SP Pro: `--sppro-source {auto,sx,modbus,push}`. `push` is the current production path. `sx` uses selpi over the Lantronix TCP bridge (legacy fallback). `auto` picks `sx` if a password is set, otherwise `modbus`.
  - Solis and Eastron can share one `ModbusTcpClient` plus lock when they're on the same gateway.
- **SwitchDin is retired.** It no longer monitors the SP Pro. All SP Pro data now comes from the SP Pro USB Pi (sunny; kitty until 2026-10-18) over selpi (below). `switchdin_reader.py`, `SwitchDinReader`, the `--switchdin-*` flags and `/api/switchdin/*` are still in the code but are legacy, so don't build new features on them.
- **kitty path (SP Pro over USB, production)**: `kitty/sppro_pusher.py` runs on a separate Pi cabled by USB to the SP Pro (sunny since 2026-10-18). It reuses `SPProSxReader(transport="serial")` and POSTs `{"data":…, "status":…}` to rubberduck `/api/sppro/ingest`, which feeds `SPProPushReceiver` (optional `X-Ingest-Token`). See `kitty/README.md` for why a TCP serial bridge was abandoned.
- **selpi**: `vendor/selpi/` is a vendored copy of the Selectronic Sx-protocol library. `sppro_sx_reader.py` adds it to `sys.path`. It's edited locally (e.g. `statistics.py` emits extra fields), so treat it as project code, not pristine upstream.
- **`data_pusher.py` (rubberduck)** polls the local Flask API (`/api/data`, `/api/eastron/data`, `/api/sppro/data`) and POSTs the result to the VPS. SwitchDin isn't pushed, so the VPS has no `/api/switchdin/*` and shared templates must not depend on it.
- **VPS (`server/server_app.py`, :8100 behind Apache)**: doesn't poll anything. It accepts `POST /api/push` (`X-API-Key` / `MONITOR_API_KEY`), appends to in-memory deques, and exposes the same `/api/...` shapes so the same templates work unchanged.

## Conventions and gotchas

- **Shared templates are symlinks.** `server/templates/combined_v2.html`, `flow_diagram.html` and `engineer.html` are git-tracked symlinks into `templates/`. Edit the file in `templates/` and never replace a symlink with a copy. Any data-key change to a template has to work with both the rubberduck and VPS backends.
- **Additive payload keys.** Dashboards, the flow diagram, the engineer page, and the VPS all read the same JSON dicts. Add new keys and leave existing ones in place.
- **Sign convention**: battery power/current is positive when charging. Solis `active_power` is positive for export and negative for import.
- Readers use `self.data.update(new)` rather than replacing the dict, so one failed read leaves the last good values in place. Keep it that way.
- Reader resilience rules (reconnect on `isError()`, batched Modbus reads with ~300 ms gaps, staleness watchdog, 30 s heartbeat log) are documented in README "Solis reader reliability". Keep them in place when you edit readers.
- selpi's "Attempted to start multiple logins" error means *the SP Pro returned no data*, not a password or session clash. The Lantronix bridge and selpi port 10001 each accept only one TCP client at a time.
- `message.txt` is the editable banner served by `/api/message` (separate copies for rubberduck and the server).
- `comfort_monitor/` is the public lodge aircon dashboard (`/comfort/`). It's a self-contained Flask app with SQLite, fed by pushes from LodgyBox (Home Assistant, repo `glenmo/lodge_home_assistant`). It must only ever publish the rooms in `PUBLIC_ROOMS`; the Caretaker's Flat is excluded for privacy. See its README.
- `dacha_monitor/` is the Dacha aircon page (`/dacha/`), a slimmed copy of `comfort_monitor/` with no solar-surplus parts, fed by pushes from noisy (Home Assistant, repo `glenmo/dacha_comfort`, `packages/dacha_push.yaml`). Heating/cooling time uses the pushed `running` flag (compressor frequency above zero), because the Daikin integration reports `hvac_action: heating` even while the unit is resting at its setpoint. See its README.
- `studio_monitor/` is the Studio aircon page (`/studio/`), a copy of `dacha_monitor/` with the names and port changed, fed by pushes from noisy (repo `glenmo/studio_comfort`, `packages/studio_push.yaml`). Fixes to one usually apply to the other.
- `octagon_monitor/` is the Octagon aircon page (`/octagon/`, Daikin FTXM71WVMA), a copy of `studio_monitor/` with the names and port changed, fed by pushes from noisy (repo `glenmo/octagon_comfort`, `packages/octagon_push.yaml`). Unlike the other pages, it has a password-protected on/off button: `/api/control` queues a command in memory, and noisy collects it from `/api/command` every 10 s (`packages/octagon_control.yaml`) because the VPS doesn't connect to noisy. The password hash is `OCTAGON_CONTROL_HASH` in `/etc/octagon-monitor.env`, set with `octagon_monitor/set_password.sh`.
- `weather_monitor/` is the Lodge weather page (`/weather/`), shown in the `/kiosk` rotation. desky's `tracker_analysis/weather_push.py` pushes the Meteostation readings (from the WebBox FTP feed) every 60 s, and the app fetches a 7-day Open-Meteo forecast itself. Tests: `weather_monitor/venv/bin/python -m pytest weather_monitor/tests tracker_analysis/tests -q`. See its README.
- Unrelated side projects live in `sigenergy_monitor/` (home Sigenergy system) and `tracker_analysis/` (bifacial tracker study). Each is a self-contained Flask app with its own README, requirements and install script. `combined_app.py`, `templates/dashboard.html`/`combined_dashboard.html` and `server_combined_dashboard.html` (still served at VPS `/combined/`) are legacy. The Eastron meter is retired in the current deployment, but `app.py` still imports `EastronModbusReader` from `eastron_reader.py`, so don't delete it.
