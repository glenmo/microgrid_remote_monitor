#!/usr/bin/env python3
"""
Microgrid Remote Monitor — Solis Inverter + Eastron Energy Meter
================================================================
Reads registers from:
  1. Solis 50kW Hybrid Inverter — direct Modbus TCP (function code 0x04)
  2. Eastron SDM630MCT V2 Energy Meter — via Modbus TCP gateway

Each device can have its own IP address or they can share a gateway.

Usage:
    python app.py --host 0.0.0.0 --port 5000 \\
                  --solis-ip 192.168.11.214 --solis-port 502 --solis-id 1 \\
                  --eastron-ip 192.168.1.100 --eastron-port 502 --eastron-id 2
"""

import argparse
import json
import logging
import os
import struct
import threading
import time
from collections import deque
from datetime import datetime

from flask import Flask, jsonify, render_template, request, send_from_directory
from pymodbus.client import ModbusTcpClient
from pymodbus.exceptions import ModbusIOException

from eastron_reader import EastronModbusReader
from sppro_reader import SPProModbusReader
from sppro_sx_reader import SPProSxReader
from switchdin_reader import SwitchDinReader
from solis_cloud_reader import SolisCloudReader

# NOTE: pymodbus v3.6+ uses 'device_id' parameter.
# If using an older version (v3.0-3.5), change 'device_id' to 'slave' in
# the read_input_registers() calls in both this file and eastron_reader.py.

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("solis_monitor")

# ---------------------------------------------------------------------------
# Flask app
# ---------------------------------------------------------------------------
app = Flask(__name__, template_folder="templates", static_folder="static")
ICON_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "icons")


# Make sure neither the browser nor any proxy ever caches a JSON API response.
# Without this, kiosk Chromium on the Pi has been observed serving stale
# /api/*/data responses to the dashboard's setInterval polls, making the
# dashboard appear frozen even though the back-end was polling fine.
@app.after_request
def _no_cache_api(resp):
    if request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    return resp

# ---------------------------------------------------------------------------
# Register map — Solis Hybrid Inverter (function code 0x04, input registers)
# Format: (start_register, count, name, data_type, unit, scale_divisor, description)
# For U32/S32 types, count=2 (two consecutive registers, high word first)
# ---------------------------------------------------------------------------
REGISTER_MAP = [
    # Inverter info
    (33000, 1, "model_no",              "U16", "",      1,     "Inverter model number"),
    (33022, 1, "year",                  "U16", "",      1,     "Inverter clock year"),
    (33023, 1, "month",                 "U16", "",      1,     "Inverter clock month"),
    (33024, 1, "day",                   "U16", "",      1,     "Inverter clock day"),
    (33025, 1, "hour",                  "U16", "",      1,     "Inverter clock hour"),
    (33026, 1, "minute",                "U16", "",      1,     "Inverter clock minute"),

    # PV (DC) inputs
    (33049, 1, "pv1_voltage",           "U16", "V",     10,    "PV String 1 Voltage"),
    (33050, 1, "pv1_current",           "U16", "A",     10,    "PV String 1 Current"),
    (33051, 1, "pv2_voltage",           "U16", "V",     10,    "PV String 2 Voltage"),
    (33052, 1, "pv2_current",           "U16", "A",     10,    "PV String 2 Current"),
    (33053, 1, "pv3_voltage",           "U16", "V",     10,    "PV String 3 Voltage"),
    (33054, 1, "pv3_current",           "U16", "A",     10,    "PV String 3 Current"),
    (33055, 1, "pv4_voltage",           "U16", "V",     10,    "PV String 4 Voltage"),
    (33056, 1, "pv4_current",           "U16", "A",     10,    "PV String 4 Current"),
    (33057, 2, "pv_total_power",        "U32", "W",     1,     "Total DC (PV) Power"),

    # PV energy
    (33035, 1, "pv_today_energy",       "U16", "kWh",   10,    "PV Generation Today"),
    (33029, 2, "pv_total_energy",       "U32", "kWh",   1,     "PV Total Energy Generation"),

    # AC grid side
    (33073, 1, "grid_voltage_ab",       "U16", "V",     10,    "Grid Voltage A-B (Phase A for 1PH)"),
    (33074, 1, "grid_voltage_bc",       "U16", "V",     10,    "Grid Voltage B-C"),
    (33075, 1, "grid_voltage_ca",       "U16", "V",     10,    "Grid Voltage C-A"),
    (33076, 1, "grid_current_a",        "U16", "A",     10,    "Grid Current Phase A"),
    (33077, 1, "grid_current_b",        "U16", "A",     10,    "Grid Current Phase B"),
    (33078, 1, "grid_current_c",        "U16", "A",     10,    "Grid Current Phase C"),
    (33079, 2, "active_power",          "S32", "W",     1,     "Active Power (+ export / - import)"),
    (33081, 2, "reactive_power",        "S32", "Var",   1,     "Reactive Power"),
    (33083, 2, "apparent_power",        "S32", "VA",    1,     "Apparent Power"),
    (33094, 1, "grid_frequency",        "U16", "Hz",    100,   "Grid Frequency"),

    # Meter on the Solis meter port: Eastron SDM630 on the SP Pro load side (per-phase loads).
    # Power is negative when flowing to the loads (sum ~= SP Pro load_w). Read by the
    # inverter; the meter itself isn't reachable through the datalogger (device 2 doesn't answer).
    (33251, 1, "meter_voltage_a",       "U16", "V",     10,    "Meter Voltage Phase A"),
    (33252, 1, "meter_current_a",       "U16", "A",     100,   "Meter Current Phase A"),
    (33253, 1, "meter_voltage_b",       "U16", "V",     10,    "Meter Voltage Phase B"),
    (33254, 1, "meter_current_b",       "U16", "A",     100,   "Meter Current Phase B"),
    (33255, 1, "meter_voltage_c",       "U16", "V",     10,    "Meter Voltage Phase C"),
    (33256, 1, "meter_current_c",       "U16", "A",     100,   "Meter Current Phase C"),
    (33257, 2, "meter_power_a",         "S32", "W",     1,     "Meter Active Power Phase A (- = to loads)"),
    (33259, 2, "meter_power_b",         "S32", "W",     1,     "Meter Active Power Phase B (- = to loads)"),
    (33261, 2, "meter_power_c",         "S32", "W",     1,     "Meter Active Power Phase C (- = to loads)"),
    (33263, 2, "meter_power_total",     "S32", "W",     1,     "Meter Total Active Power (- = to loads)"),

    # Battery
    (33133, 1, "battery_voltage",       "U16", "V",     10,    "Battery Voltage"),
    (33134, 1, "battery_current",       "S16", "A",     10,    "Battery Current"),
    (33135, 1, "battery_current_dir",   "U16", "",      1,     "Battery Direction (0=charge, 1=discharge)"),
    (33139, 1, "battery_soc",           "U16", "%",     1,     "Battery State of Charge"),
    (33140, 1, "battery_soh",           "U16", "%",     1,     "Battery State of Health"),
    (33141, 1, "bms_battery_voltage",   "U16", "V",     100,   "BMS Battery Voltage"),
    (33142, 1, "bms_battery_current",   "S16", "A",     10,    "BMS Battery Current"),
    (33143, 1, "bms_charge_limit",      "U16", "A",     10,    "BMS Charge Current Limit"),
    (33144, 1, "bms_discharge_limit",   "U16", "A",     10,    "BMS Discharge Current Limit"),

    # Temperatures
    (33093, 1, "inverter_temp",         "S16", "°C",    10,    "Inverter Module Temperature"),
    (33046, 1, "battery_mos_temp",      "S16", "°C",    10,    "Battery MOS Temperature (S6 only)"),

    # Status
    (33091, 1, "working_mode",          "U16", "",      1,     "Standard Working Mode"),
    (33095, 1, "inverter_status",       "U16", "",      1,     "Inverter Current Status (see Appendix 2)"),
    (33121, 1, "operating_status",      "U16", "",      1,     "Operating Status (see Appendix 5)"),
    (33111, 1, "bms_status",            "U16", "",      1,     "Battery BMS Status"),

    # Fault codes
    (33116, 1, "fault_code_01",         "U16", "",      1,     "Fault Code 01"),
    (33117, 1, "fault_code_02",         "U16", "",      1,     "Fault Code 02"),
    (33118, 1, "fault_code_03",         "U16", "",      1,     "Fault Code 03"),
    (33119, 1, "fault_code_04",         "U16", "",      1,     "Fault Code 04"),

    # DC Bus
    (33071, 1, "dc_bus_voltage",        "U16", "V",     10,    "DC Bus Voltage"),

    # Backup output
    (33137, 1, "backup_voltage",        "U16", "V",     10,    "Backup AC Voltage (Phase A)"),
    (33138, 1, "backup_current",        "U16", "A",     10,    "Backup AC Current (Phase A)"),

    # Battery 2 — Inverter-side (dual battery port models only)
    (34289, 1, "battery2_voltage",      "U16", "V",     10,    "Battery 2 Voltage"),
    (34290, 1, "battery2_current",      "S16", "A",     10,    "Battery 2 Current"),
    (34291, 1, "battery2_current_dir",  "U16", "",      1,     "Battery 2 Direction (0=charge, 1=discharge)"),

    # Battery 2 — BMS2 data (dual battery port models only)
    (34275, 1, "bms2_battery_voltage",  "U16", "V",     100,   "BMS2 Battery Voltage"),
    (34276, 1, "bms2_battery_current",  "S16", "A",     10,    "BMS2 Battery Current"),
    (34277, 1, "bms2_battery_temp",     "S16", "°C",    10,    "BMS2 Battery Temperature"),
    (34278, 1, "bms2_battery_soc",      "U16", "%",     1,     "BMS2 Battery SOC"),
    (34279, 1, "bms2_battery_soh",      "U16", "%",     1,     "BMS2 Battery SOH"),
    (34280, 1, "bms2_charge_voltage_limit", "U16", "V", 10,    "BMS2 Charging Voltage Limit"),
    (34281, 1, "bms2_charge_limit",     "U16", "A",     10,    "BMS2 Charge Current Limit"),
    (34282, 1, "bms2_discharge_limit",  "U16", "A",     10,    "BMS2 Discharge Current Limit"),
    (34288, 1, "bms2_status",           "U16", "",      1,     "BMS2 Battery Status"),
]

# Lookup table for working mode codes
WORKING_MODES = {
    0: "No response",
    1: "Volt-watt default",
    2: "Volt-var",
    3: "Fixed power factor",
    4: "Fix reactive power",
    5: "Power-PF",
    6: "Rule21 Volt-watt",
    12: "IEEE1547-2018 P-Q",
}

# Lookup table for BMS status
BMS_STATUS = {
    0: "Normal",
    1: "Comms Abnormal",
    2: "BMS Warning",
}


# ---------------------------------------------------------------------------
# Modbus reader class
# ---------------------------------------------------------------------------
class SolisModbusReader:
    """Periodically reads registers from the Solis inverter via Modbus TCP."""

    def __init__(self, inverter_ip, inverter_port=502, slave_id=1, poll_interval=5,
                 shared_client=None, shared_client_lock=None):
        self.inverter_ip = inverter_ip
        self.inverter_port = inverter_port
        self.slave_id = slave_id
        self.poll_interval = poll_interval

        # Shared client support — when multiple devices are on the same gateway,
        # we share one TCP connection and use a lock to prevent simultaneous access
        self._shared_client = shared_client
        self._shared_client_lock = shared_client_lock
        self.client = shared_client
        self.connected = shared_client is not None
        self.last_read_time = None
        self.read_errors = 0
        self.total_reads = 0

        # Current values
        self.data = {}
        self.raw_data = {}

        # History for charts (keep last 24 hours at ~5s intervals = ~17280 points,
        # but we'll 7 days at 1-minute intervals = 10080 points
        self.history_max = 10080
        self.history = {
            "t": deque(maxlen=self.history_max),  # epoch ms
            "timestamps": deque(maxlen=self.history_max),
            "battery_soc": deque(maxlen=self.history_max),
            "pv_total_power": deque(maxlen=self.history_max),
            "pv1_power": deque(maxlen=self.history_max),
            "pv2_power": deque(maxlen=self.history_max),
            "pv3_power": deque(maxlen=self.history_max),
            "pv4_power": deque(maxlen=self.history_max),
            "active_power": deque(maxlen=self.history_max),
            "battery_power": deque(maxlen=self.history_max),
            "battery_voltage": deque(maxlen=self.history_max),
            "grid_frequency": deque(maxlen=self.history_max),
            # engineer-page charts
            "battery2_power": deque(maxlen=self.history_max),
            "inverter_temp": deque(maxlen=self.history_max),
            "battery_mos_temp": deque(maxlen=self.history_max),
            "bms2_battery_temp": deque(maxlen=self.history_max),
            # signed battery current (+ = charging) and pack 2 voltage
            "battery_current": deque(maxlen=self.history_max),
            "battery2_current": deque(maxlen=self.history_max),
            "battery2_voltage": deque(maxlen=self.history_max),
        }
        self._last_history_minute = -1

        # Lock for thread safety
        self.lock = threading.Lock()

        # Polling thread
        self._stop_event = threading.Event()
        self._thread = None

        # Pre-compute batches so poll_once doesn't recompute every cycle.
        self._batches = self._build_batches(REGISTER_MAP, max_count=50, max_gap=20)
        batch_sizes = [c for _s, c, _r in self._batches]
        log.info(
            f"Solis: register map split into {len(self._batches)} batches "
            f"(sizes={batch_sizes})"
        )

    @staticmethod
    def _build_batches(register_map, max_count=50, max_gap=20):
        """Group adjacent registers into batches readable as a single Modbus frame.

        Returns a list of ``(start_addr, total_count, [register_entries])`` tuples.
        Each batch covers a contiguous (or near-contiguous) range so we can read
        it all in one ``read_input_registers`` call — Solis recommends max 50
        registers per frame, so we cap at that.
        """
        sorted_regs = sorted(register_map, key=lambda r: r[0])
        batches = []
        current = []
        for reg in sorted_regs:
            addr, count = reg[0], reg[1]
            end = addr + count
            if not current:
                current = [reg]
                continue
            first = current[0][0]
            current_end = max(r[0] + r[1] for r in current)
            if end - first <= max_count and addr - current_end <= max_gap:
                current.append(reg)
            else:
                batches.append(current)
                current = [reg]
        if current:
            batches.append(current)
        return [
            (b[0][0], max(r[0] + r[1] for r in b) - b[0][0], b)
            for b in batches
        ]

    def connect(self):
        """Establish Modbus TCP connection (skipped if using shared client)."""
        if self._shared_client is not None:
            self.client = self._shared_client
            self.connected = self.client.is_socket_open() if hasattr(self.client, 'is_socket_open') else True
            if self.connected:
                log.info(f"Solis: Using shared connection to {self.inverter_ip}:{self.inverter_port}")
            return
        # Close any stale client first to avoid leaking sockets across reconnects.
        if self.client is not None:
            try:
                self.client.close()
            except Exception:
                pass
            self.client = None
        try:
            # 2s timeout — Solis Modbus stack on this inverter sometimes drops
            # responses entirely. A short timeout lets the watchdog rescue us
            # before the poll thread is stuck for minutes chaining failed reads.
            self.client = ModbusTcpClient(
                host=self.inverter_ip,
                port=self.inverter_port,
                timeout=2,
            )
            self.connected = self.client.connect()
            if self.connected:
                log.info(f"Connected to Solis inverter at {self.inverter_ip}:{self.inverter_port}")
            else:
                log.warning(f"Failed to connect to {self.inverter_ip}:{self.inverter_port}")
        except Exception as e:
            log.error(f"Connection error: {e}")
            self.connected = False

    def disconnect(self):
        """Close the Modbus connection (skipped if using shared client)."""
        if self._shared_client is not None:
            return  # Don't close shared connection
        if self.client:
            self.client.close()
            self.connected = False
            log.info("Disconnected from inverter")

    def _read_registers_batch(self, start, count):
        """Read a batch of input registers (function code 0x04).

        The Solis protocol recommends max 50 registers per frame with
        >300ms between frames.
        """
        if not self.connected:
            self.connect()
            if not self.connected:
                return None
        try:
            result = self.client.read_input_registers(
                address=start,
                count=count,
                device_id=self.slave_id,
            )
            if isinstance(result, ModbusIOException) or result.isError():
                log.warning(f"Modbus read error at register {start}: {result}")
                # Mark socket as bad so next call forces a reconnect. This
                # covers transaction_id mismatches and similar mid-stream
                # corruption where pymodbus doesn't raise.
                self.connected = False
                return None
            return result.registers
        except Exception as e:
            log.error(f"Exception reading registers at {start}: {e}")
            self.connected = False
            return None

    def _decode_value(self, registers, offset, count, data_type, scale):
        """Decode register value(s) according to data type."""
        if offset >= len(registers):
            return None

        if data_type == "U16":
            raw = registers[offset]
            return raw / scale

        elif data_type == "S16":
            raw = registers[offset]
            # Convert unsigned to signed 16-bit
            if raw >= 0x8000:
                raw -= 0x10000
            return raw / scale

        elif data_type == "U32":
            if offset + 1 >= len(registers):
                return None
            # High word first, low word second
            raw = (registers[offset] << 16) | registers[offset + 1]
            return raw / scale

        elif data_type == "S32":
            if offset + 1 >= len(registers):
                return None
            raw = (registers[offset] << 16) | registers[offset + 1]
            # Convert unsigned to signed 32-bit
            if raw >= 0x80000000:
                raw -= 0x100000000
            return raw / scale

        return None

    def poll_once(self):
        """Read all registers from the inverter, in pre-grouped batches."""
        new_data = {}
        new_raw = {}
        success = True

        # Acquire the shared client lock if we're sharing a connection.
        # This prevents the Eastron reader from using the TCP socket at the
        # same time (RS485 is half-duplex — only one device talks at a time).
        bus_lock = self._shared_client_lock
        if bus_lock:
            bus_lock.acquire()

        try:
            # Batched reads — one Modbus frame per cluster of contiguous registers,
            # instead of 50+ individual single-register frames. This is ~10× faster
            # and respects the Solis-recommended 300ms gap between frames.
            for batch_start, batch_count, regs_in_batch in self._batches:
                block = self._read_registers_batch(batch_start, batch_count)
                if block is None or len(block) != batch_count:
                    success = False
                    break  # next poll cycle will reconnect

                for reg_addr, reg_count, name, dtype, _unit, scale, _desc in regs_in_batch:
                    offset = reg_addr - batch_start
                    value = self._decode_value(block, offset, reg_count, dtype, scale)
                    if value is not None:
                        new_data[name] = value
                        new_raw[name] = block[offset] if reg_count == 1 else list(block[offset:offset + reg_count])

                # Solis spec: minimum 300ms between frames.
                time.sleep(0.3)
        finally:
            if bus_lock:
                bus_lock.release()

        if not new_data:
            self.read_errors += 1
            return

        # Calculate battery power (voltage * current, with direction)
        if "battery_voltage" in new_data and "battery_current" in new_data:
            batt_v = new_data["battery_voltage"]
            batt_i = abs(new_data["battery_current"])
            direction = new_data.get("battery_current_dir", 0)
            batt_power = batt_v * batt_i
            if direction == 1:  # discharging
                batt_power = -batt_power
            new_data["battery_power"] = round(batt_power, 1)

        # Calculate Battery 2 power (voltage * current, with direction)
        if "battery2_voltage" in new_data and "battery2_current" in new_data:
            batt2_v = new_data["battery2_voltage"]
            batt2_i = abs(new_data["battery2_current"])
            direction2 = new_data.get("battery2_current_dir", 0)
            batt2_power = batt2_v * batt2_i
            if direction2 == 1:  # discharging
                batt2_power = -batt2_power
            new_data["battery2_power"] = round(batt2_power, 1)

        # Inverter AC output (reg 33079, + = exporting to the microgrid bus),
        # measured. Exposed under its own name because SolisCloud's
        # active_power is a different quantity (the psum meter).
        if "active_power" in new_data:
            new_data["inverter_ac_power"] = new_data["active_power"]

        new_data.update(self._engineer_fields({**self.data, **new_data}))

        # PV per-tracker power (V × I, watts) — for the per-tracker generation chart
        for n in (1, 2, 3, 4):
            v = new_data.get(f"pv{n}_voltage", 0) or 0
            i = new_data.get(f"pv{n}_current", 0) or 0
            new_data[f"pv{n}_power"] = round(v * i, 1)

        # Add decoded status strings
        wm = new_data.get("working_mode", 0)
        new_data["working_mode_str"] = WORKING_MODES.get(int(wm), f"Unknown ({int(wm)})")

        bms = new_data.get("bms_status", 0)
        new_data["bms_status_str"] = BMS_STATUS.get(int(bms), f"Unknown ({int(bms)})")

        bms2 = new_data.get("bms2_status", 0)
        new_data["bms2_status_str"] = BMS_STATUS.get(int(bms2), f"Unknown ({int(bms2)})")

        # Add metadata
        now = datetime.now()
        new_data["_timestamp"] = now.isoformat()
        new_data["_read_ok"] = success

        self.total_reads += 1
        if not success:
            self.read_errors += 1

        # Update shared state. Merge instead of replace — if one batch failed
        # this cycle, we still keep the previous values for fields in that
        # batch rather than wiping them to blank on the dashboard.
        with self.lock:
            self.data.update(new_data)
            self.raw_data.update(new_raw)
            self.last_read_time = now

            # Append to history (once per minute)
            current_minute = now.minute
            if current_minute != self._last_history_minute:
                self._last_history_minute = current_minute
                self.history["t"].append(int(now.timestamp() * 1000))
                self.history["timestamps"].append(now.strftime("%H:%M"))
                for key in ["battery_soc", "pv_total_power", "active_power",
                            "battery_power", "battery_voltage", "grid_frequency", "pv1_power", "pv2_power", "pv3_power", "pv4_power"]:
                    self.history[key].append(new_data.get(key, 0))
                # None (not 0) when a batch missed, so charts show a gap
                # rather than a false 0 °C / 0 W
                for key in ["battery2_power", "inverter_temp", "battery_mos_temp", "bms2_battery_temp",
                            "battery2_voltage"]:
                    self.history[key].append(new_data.get(key))
                # the current registers are magnitudes; sign them from the
                # direction flag (1 = discharging) so + = charging
                for key, dkey in (("battery_current", "battery_current_dir"),
                                  ("battery2_current", "battery2_current_dir")):
                    i = new_data.get(key)
                    self.history[key].append(
                        None if i is None else (-abs(i) if new_data.get(dkey) == 1 else abs(i)))

    @staticmethod
    def _engineer_fields(d):
        """Engineer-page fields under the same names/shapes SolisCloudReader
        produces (pv_strings, battery_packs, ac_*, temperatures, limits), so
        /engineer works with either Solis source. Additive only."""
        def signed(i, direction):
            # battery current magnitude + direction flag (1 = discharging)
            return -abs(i) if direction == 1 else abs(i)

        pv_strings = []
        for n in (1, 2, 3, 4):
            v = d.get(f"pv{n}_voltage") or 0
            i = d.get(f"pv{n}_current") or 0
            if v or i:
                pv_strings.append({"i": n, "voltage": round(v, 1), "current": round(i, 2),
                                   "power": d.get(f"pv{n}_power", round(v * i, 1))})

        # bms*_battery_voltage is omitted: on these HV packs it reads ~35 V
        # against ~684 V actual (wrong register/scale for this BMS).
        packs = []
        if "battery_voltage" in d:
            packs.append({
                "i": 1, "soc": d.get("battery_soc"), "soh": d.get("battery_soh"),
                "voltage": d.get("battery_voltage"),
                "current": signed(d.get("battery_current", 0), d.get("battery_current_dir")),
                "temperature": None,   # no BMS1 cell-temperature register mapped
                "power": d.get("battery_power"),
                "bms_current": d.get("bms_battery_current"),
                "charge_limit": d.get("bms_charge_limit"), "discharge_limit": d.get("bms_discharge_limit"),
            })
        if "battery2_voltage" in d:
            packs.append({
                "i": 2, "soc": d.get("bms2_battery_soc"), "soh": d.get("bms2_battery_soh"),
                "voltage": d.get("battery2_voltage"),
                "current": signed(d.get("battery2_current", 0), d.get("battery2_current_dir")),
                "temperature": d.get("bms2_battery_temp"),
                "power": d.get("battery2_power"),
                "bms_current": d.get("bms2_battery_current"),
                "charge_limit": d.get("bms2_charge_limit"), "discharge_limit": d.get("bms2_discharge_limit"),
                "charge_voltage_limit": d.get("bms2_charge_voltage_limit"),
            })

        temps = [p["temperature"] for p in packs if p["temperature"] is not None]
        limit = lambda k: round(sum(p[k] or 0 for p in packs), 1) if packs else None
        return {
            "pv_strings": pv_strings,
            "battery_packs": packs,
            "battery_count": len(packs),
            "battery_temperature": round(sum(temps) / len(temps), 1) if temps else None,
            "battery_charge_current_limit": limit("charge_limit"),
            "battery_discharge_current_limit": limit("discharge_limit"),
            "inverter_temperature": d.get("inverter_temp"),
            # Modbus 33073-33075 are line-to-line (A-B, B-C, C-A)
            "ac_voltage_kind": "line-to-line",
            "ac_voltage_a": d.get("grid_voltage_ab"),
            "ac_voltage_b": d.get("grid_voltage_bc"),
            "ac_voltage_c": d.get("grid_voltage_ca"),
            "ac_current_a": d.get("grid_current_a"),
            "ac_current_b": d.get("grid_current_b"),
            "ac_current_c": d.get("grid_current_c"),
        }

    def _poll_loop(self):
        """Background polling loop with a staleness watchdog.

        If ``last_read_time`` hasn't advanced for ``max(30s, 3 * poll_interval)``,
        force a disconnect/reconnect — this catches silent failure modes where
        every read returns an error but no exception escapes (e.g. transaction_id
        mismatch, half-open TCP socket).
        """
        last_forced_reconnect = datetime.now()
        last_heartbeat = datetime.now()
        stale_threshold_s = max(30.0, 3.0 * self.poll_interval)
        reconnect_cooldown_s = max(30.0, 2.0 * self.poll_interval)

        log.info(
            f"Solis poll loop entered "
            f"(stale_threshold={stale_threshold_s:.0f}s, cooldown={reconnect_cooldown_s:.0f}s)"
        )

        while not self._stop_event.is_set():
            try:
                self.poll_once()
            except Exception as e:
                log.error(f"Poll error: {e}")

            now = datetime.now()
            age_s = (now - self.last_read_time).total_seconds() if self.last_read_time else None
            cooldown_s = (now - last_forced_reconnect).total_seconds()

            # Heartbeat every 30s — proves the polling thread is alive and
            # shows the values the watchdog is evaluating against.
            if (now - last_heartbeat).total_seconds() >= 30:
                age_str = f"{age_s:.0f}s" if age_s is not None else "never"
                log.info(
                    f"Solis heartbeat: connected={self.connected}, "
                    f"last_read_age={age_str}, total_reads={self.total_reads}, "
                    f"read_errors={self.read_errors}"
                )
                last_heartbeat = now

            # Watchdog — when stale and cooldown elapsed, force a fresh socket.
            if age_s is not None and age_s > stale_threshold_s and cooldown_s > reconnect_cooldown_s:
                log.warning(
                    f"Solis watchdog: last_read is {age_s:.0f}s stale "
                    f"(> {stale_threshold_s:.0f}s) — forcing reconnect"
                )
                try:
                    self.disconnect()
                except Exception as e:
                    log.warning(f"Solis watchdog: disconnect raised: {e}")
                self.connect()
                last_forced_reconnect = now

            self._stop_event.wait(self.poll_interval)

    def start(self):
        """Start background polling thread."""
        self.connect()
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._poll_loop, daemon=True)
        self._thread.start()
        log.info(f"Polling started (every {self.poll_interval}s)")

    def stop(self):
        """Stop polling and disconnect."""
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=10)
        self.disconnect()

    def _read_age_s(self):
        """Seconds since the last good read, or None if there hasn't been one."""
        if not self.last_read_time:
            return None
        return (datetime.now() - self.last_read_time).total_seconds()

    def _is_stale(self, age_s):
        # Same threshold as the poll-loop watchdog.
        return age_s is None or age_s > max(30.0, 3.0 * self.poll_interval)

    def get_data(self):
        """Return a copy of the current data.

        The last good values are kept when reads fail, so flag them: once they
        are older than the watchdog threshold, ``_stale`` is True and
        ``_read_ok`` is False, and consumers (data_pusher → VPS, noisy's EV
        rules) can tell frozen values from live ones.
        """
        with self.lock:
            d = dict(self.data)
        if not d:
            return d
        age_s = self._read_age_s()
        stale = self._is_stale(age_s)
        d["_age_s"] = round(age_s, 1) if age_s is not None else None
        d["_stale"] = stale
        if stale:
            d["_read_ok"] = False
        return d

    def get_history(self):
        """Return a copy of the history data."""
        with self.lock:
            return {k: list(v) for k, v in self.history.items()}

    def get_status(self):
        """Return connection/polling status."""
        age_s = self._read_age_s()
        stale = self._is_stale(age_s)
        return {
            # An open socket that only returns errors isn't connected either.
            "connected": self.connected and not stale,
            "stale": stale,
            "last_read_age_s": round(age_s, 1) if age_s is not None else None,
            "inverter_ip": self.inverter_ip,
            "inverter_port": self.inverter_port,
            "slave_id": self.slave_id,
            "poll_interval": self.poll_interval,
            "total_reads": self.total_reads,
            "read_errors": self.read_errors,
            "last_read": self.last_read_time.isoformat() if self.last_read_time else None,
        }


# ---------------------------------------------------------------------------
# Global reader instances (created in main)
# ---------------------------------------------------------------------------
reader: SolisModbusReader = None
eastron: EastronModbusReader = None
sppro: SPProModbusReader = None
sppro_ingest_token = None
switchdin: SwitchDinReader = None


# ---------------------------------------------------------------------------
# Flask routes
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    """Serve the dashboard page."""
    return render_template("combined_v2.html")


@app.route("/flow")
def flow_diagram():
    """Serve the simplified microgrid power-flow diagram (non-technical view)."""
    return render_template("flow_diagram.html")


@app.route("/engineer")
def engineer_view():
    """Serve the engineer-focused detail page (battery V/I/temp/SOC/SOH, per-string PV)."""
    return render_template("engineer.html")


# Pages the kiosk display cycles through, with seconds on screen for each:
# the flow diagram, noisy's EV charger status page, noisy's Pi vitals (dark theme)
# and noisy's SP PRO monitor.
# Override with ?url=A&secs=10&url=B&secs=20 (a single secs applies to all).
ROTATE_PAGES = [
    ("/flow", 10),
    ("http://192.168.55.6:8090/?theme=dark", 20),
    ("http://noisy.local/vitals/?kiosk=1&theme=dark", 20),
    ("http://noisy.local:8000/", 20),
]


@app.route("/rotate")
def rotate_view():
    """Serve the kiosk page that cycles full-screen between several pages."""
    urls = request.args.getlist("url")
    secs = request.args.getlist("secs", type=int)
    if urls:
        secs = [secs[min(i, len(secs) - 1)] if secs else 10 for i in range(len(urls))]
        pages = list(zip(urls, secs))
    else:
        pages = ROTATE_PAGES
    pages = [{"url": u, "secs": max(s, 2)} for u, s in pages]
    return render_template("rotate.html", pages=pages)


# Site icons (favicon set, shared by app.py and server/server_app.py), served
# at the site root where browsers look for them.
@app.route("/<any('favicon.ico', 'favicon.svg', 'favicon-96x96.png',"
           " 'apple-touch-icon.png', 'web-app-manifest-192x192.png',"
           " 'web-app-manifest-512x512.png', 'site.webmanifest'):fname>")
def site_icon(fname):
    mimetype = "application/manifest+json" if fname.endswith(".webmanifest") else None
    return send_from_directory(ICON_DIR, fname, mimetype=mimetype, max_age=86400)


@app.route("/api/data")
def api_data():
    """Return current inverter data as JSON."""
    if reader is None:
        return jsonify({"error": "Reader not initialised"}), 503
    return jsonify(reader.get_data())


@app.route("/api/history")
def api_history():
    """Return historical data for charts."""
    if reader is None:
        return jsonify({"error": "Reader not initialised"}), 503
    return jsonify(reader.get_history())


@app.route("/api/status")
def api_status():
    """Return system/connection status."""
    if reader is None:
        return jsonify({"error": "Reader not initialised"}), 503
    return jsonify(reader.get_status())


# ---------------------------------------------------------------------------
# Eastron SDM630MCT API routes
# ---------------------------------------------------------------------------
@app.route("/api/solis/data")
def api_solis_data():
    return api_data()


@app.route("/api/solis/history")
def api_solis_history():
    return api_history()


@app.route("/api/solis/status")
def api_solis_status():
    return api_status()


@app.route("/api/eastron/data")
def api_eastron_data():
    """Return current Eastron meter data as JSON."""
    if eastron is None:
        return jsonify({"error": "Eastron reader not initialised"}), 503
    return jsonify(eastron.get_data())


@app.route("/api/eastron/history")
def api_eastron_history():
    """Return Eastron historical data for charts."""
    if eastron is None:
        return jsonify({"error": "Eastron reader not initialised"}), 503
    return jsonify(eastron.get_history())


@app.route("/api/eastron/status")
def api_eastron_status():
    """Return Eastron connection/polling status."""
    if eastron is None:
        return jsonify({"error": "Eastron reader not initialised"}), 503
    return jsonify(eastron.get_status())


# ---------------------------------------------------------------------------
# SP Pro API routes
# ---------------------------------------------------------------------------
@app.route("/api/sppro/data")
def api_sppro_data():
    """Return current SP Pro inverter data as JSON."""
    if sppro is None:
        return jsonify({"error": "SP Pro reader not initialised"}), 503
    return jsonify(sppro.get_data())


@app.route("/api/sppro/history")
def api_sppro_history():
    """Return SP Pro historical data for charts."""
    if sppro is None:
        return jsonify({"error": "SP Pro reader not initialised"}), 503
    return jsonify(sppro.get_history())


@app.route("/api/sppro/status")
def api_sppro_status():
    """Return SP Pro connection/polling status."""
    if sppro is None:
        return jsonify({"error": "SP Pro reader not initialised"}), 503
    return jsonify(sppro.get_status())


@app.route("/api/sppro/ingest", methods=["POST"])
def api_sppro_ingest():
    """Receive SP Pro telemetry POSTed by a remote reader (e.g. kitty, which
    reads the SP Pro locally over USB and pushes here). Only meaningful when
    started with --sppro-source push. Payload: {"data": {...}, "status": {...}}
    exactly as produced by SPProSxReader.get_data()/get_status()."""
    if sppro is None or not hasattr(sppro, "ingest"):
        return jsonify({"error": "SP Pro not in push mode"}), 409
    if sppro_ingest_token and request.headers.get("X-Ingest-Token") != sppro_ingest_token:
        return jsonify({"error": "unauthorized"}), 401
    payload = request.get_json(force=True, silent=True) or {}
    sppro.ingest(payload)
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# SwitchDin (SP Pro via Stormcloud) API routes
# ---------------------------------------------------------------------------
@app.route("/api/switchdin/data")
def api_switchdin_data():
    """Return current SP Pro data from SwitchDin Stormcloud."""
    if switchdin is None:
        return jsonify({"error": "SwitchDin reader not initialised"}), 503
    return jsonify(switchdin.get_data())


@app.route("/api/switchdin/history")
def api_switchdin_history():
    """Return SwitchDin historical data for charts."""
    if switchdin is None:
        return jsonify({"error": "SwitchDin reader not initialised"}), 503
    return jsonify(switchdin.get_history())


@app.route("/api/switchdin/status")
def api_switchdin_status():
    """Return SwitchDin connection/polling status."""
    if switchdin is None:
        return jsonify({"error": "SwitchDin reader not initialised"}), 503
    return jsonify(switchdin.get_status())


# ---------------------------------------------------------------------------
# Editable message (read from message.txt in the app directory)
# ---------------------------------------------------------------------------
MESSAGE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "message.txt")


@app.route("/api/message")
def api_message():
    """Return the current dashboard message from the text file."""
    try:
        if os.path.exists(MESSAGE_FILE):
            with open(MESSAGE_FILE, "r") as f:
                return jsonify({"message": f.read().strip()})
    except Exception as e:
        log.warning(f"Error reading message file: {e}")
    return jsonify({"message": ""})


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main():
    global reader, eastron, sppro, switchdin, sppro_ingest_token

    parser = argparse.ArgumentParser(
        description="Microgrid Remote Monitor — Solis Inverter + Eastron Energy Meter"
    )

    # Web server
    parser.add_argument("--host", default="0.0.0.0",
                        help="Flask listen address (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=5000,
                        help="Flask listen port (default: 5000)")

    # Solis inverter — direct Modbus TCP connection
    parser.add_argument("--solis-ip", default="192.168.11.214",
                        help="Solis inverter Modbus TCP IP address (default: 192.168.11.214)")
    parser.add_argument("--solis-port", type=int, default=502,
                        help="Solis inverter Modbus TCP port (default: 502)")
    parser.add_argument("--solis-id", type=int, default=1,
                        help="Modbus slave/device ID of the Solis inverter (default: 1)")
    parser.add_argument("--solis-poll", type=int, default=5,
                        help="Solis poll interval in seconds (default: 5)")
    parser.add_argument("--no-solis", action="store_true",
                        help="Disable the Solis inverter reader")

    # Solis inverter — SolisCloud API (used instead of Modbus when set)
    parser.add_argument("--solis-cloud-key-id", default=None,
                        help="SolisCloud API key ID (enables cloud Solis source)")
    parser.add_argument("--solis-cloud-key-secret", default=None,
                        help="SolisCloud API key secret")
    parser.add_argument("--solis-cloud-sn", default=None,
                        help="SolisCloud inverter serial number")
    parser.add_argument("--solis-cloud-id", default=None,
                        help="SolisCloud inverter id (optional, alongside SN)")
    parser.add_argument("--solis-cloud-base-url",
                        default="https://www.soliscloud.com:13333",
                        help="SolisCloud API base URL")
    parser.add_argument("--solis-cloud-poll", type=int, default=60,
                        help="SolisCloud poll interval in seconds (default: 60)")

    # Eastron energy meter — via Modbus TCP gateway
    parser.add_argument("--eastron-ip", default="192.168.11.214",
                        help="Eastron meter Modbus TCP gateway IP (default: 192.168.11.214)")
    parser.add_argument("--eastron-port", type=int, default=502,
                        help="Eastron meter Modbus TCP port (default: 502)")
    parser.add_argument("--eastron-id", type=int, default=2,
                        help="Modbus slave/device ID of the Eastron meter (default: 2)")
    parser.add_argument("--eastron-poll", type=int, default=5,
                        help="Eastron poll interval in seconds (default: 5)")
    parser.add_argument("--no-eastron", action="store_true",
                        help="Disable the Eastron meter reader")

    # SP Pro inverter — Modbus TCP
    parser.add_argument("--sppro-ip", default="192.168.11.240",
                        help="SP Pro Modbus TCP IP address (default: 192.168.11.240)")
    parser.add_argument("--sppro-port", type=int, default=502,
                        help="SP Pro Modbus TCP port (default: 502)")
    parser.add_argument("--sppro-poll", type=int, default=5,
                        help="SP Pro poll interval in seconds (default: 5)")
    parser.add_argument("--sppro-password", default=None,
                        help="SP Pro password (uses selpi protocol when set)")
    parser.add_argument("--sppro-source", choices=["auto", "sx", "modbus", "push"],
                        default="auto",
                        help="SP Pro data source: auto (sx if password else modbus), "
                             "sx (selpi over a serial<->TCP bridge), modbus, or "
                             "push (serve data POSTed to /api/sppro/ingest by a "
                             "remote reader such as kitty over USB). Default: auto")
    parser.add_argument("--sppro-ingest-token", default=None,
                        help="If set, /api/sppro/ingest requires this value in "
                             "the X-Ingest-Token header (push mode)")
    parser.add_argument("--no-sppro", action="store_true",
                        help="Disable the SP Pro inverter reader")

    # SwitchDin Stormcloud — SP Pro data via cloud API
    parser.add_argument("--switchdin-user", default=None,
                        help="SwitchDin login username (email)")
    parser.add_argument("--switchdin-pass", default=None,
                        help="SwitchDin login password")
    parser.add_argument("--switchdin-uuid",
                        default="20cb2a7a-29b5-4f20-b460-0edf9f353e9f",
                        help="SwitchDin unit UUID")
    parser.add_argument("--switchdin-poll", type=int, default=60,
                        help="SwitchDin poll interval in seconds (default: 60)")
    parser.add_argument("--no-switchdin", action="store_true",
                        help="Disable the SwitchDin cloud reader")

    parser.add_argument("--debug", action="store_true",
                        help="Enable Flask debug mode")

    # Legacy compatibility: support old --gateway-ip / --inverter-ip / --slave-id args
    parser.add_argument("--gateway-ip", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--gateway-port", type=int, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--inverter-ip", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--inverter-port", type=int, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--slave-id", type=int, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--poll-interval", type=int, default=None, help=argparse.SUPPRESS)

    args = parser.parse_args()
    sppro_ingest_token = args.sppro_ingest_token

    # Legacy arg mapping — old args override new ones if provided
    solis_ip = args.inverter_ip or args.gateway_ip or args.solis_ip
    solis_port = args.inverter_port or args.gateway_port or args.solis_port
    solis_id = args.slave_id or args.solis_id
    solis_poll = args.poll_interval or args.solis_poll
    eastron_ip = args.gateway_ip or args.eastron_ip
    eastron_port = args.gateway_port or args.eastron_port

    # SolisCloud takes over the Solis source when API creds are supplied — the
    # local Modbus Solis is then skipped (its gateway may be down).
    use_cloud_solis = bool(args.solis_cloud_key_id and args.solis_cloud_key_secret
                           and args.solis_cloud_sn)
    modbus_solis = not args.no_solis and not use_cloud_solis

    # If both Modbus devices share the same IP:port, create a single shared
    # Modbus TCP connection.  RS485 is half-duplex so only one reader can use
    # it at a time; the bus_lock ensures this.
    shared_client = None
    bus_lock = None
    both_enabled = modbus_solis and not args.no_eastron
    same_gateway = (solis_ip == eastron_ip and solis_port == eastron_port)

    if both_enabled and same_gateway:
        log.info(f"Both devices on same gateway {solis_ip}:{solis_port} — sharing connection")
        shared_client = ModbusTcpClient(
            host=solis_ip,
            port=solis_port,
            timeout=10,
        )
        if not shared_client.connect():
            log.error(f"Failed to connect to shared gateway {solis_ip}:{solis_port}")
            shared_client = None
        else:
            log.info(f"Shared Modbus TCP connection established")
        bus_lock = threading.Lock()

    # Start Solis reader — SolisCloud API when creds given, else local Modbus
    if use_cloud_solis:
        log.info(f"Solis source: SolisCloud API (sn={args.solis_cloud_sn}, "
                 f"every {args.solis_cloud_poll}s)")
        reader = SolisCloudReader(
            key_id=args.solis_cloud_key_id,
            key_secret=args.solis_cloud_key_secret,
            inverter_sn=args.solis_cloud_sn,
            inverter_id=args.solis_cloud_id,
            base_url=args.solis_cloud_base_url,
            poll_interval=args.solis_cloud_poll,
        )
        reader.start()
    elif modbus_solis:
        reader = SolisModbusReader(
            inverter_ip=solis_ip,
            inverter_port=solis_port,
            slave_id=solis_id,
            poll_interval=solis_poll,
            shared_client=shared_client,
            shared_client_lock=bus_lock,
        )
        reader.start()

    # Start Eastron reader
    if not args.no_eastron:
        eastron = EastronModbusReader(
            gateway_ip=eastron_ip,
            gateway_port=eastron_port,
            slave_id=args.eastron_id,
            poll_interval=args.eastron_poll,
            shared_client=shared_client,
            shared_client_lock=bus_lock,
        )
        eastron.start()

    # Start SP Pro reader. Sources:
    #   push   — receive telemetry POSTed by a remote USB reader (kitty)
    #   sx     — selpi over a serial<->TCP bridge (legacy Lantronix)
    #   modbus — direct Modbus TCP
    #   auto   — sx when a password is given, else modbus
    if not args.no_sppro:
        if args.sppro_source == "push":
            from sppro_push_receiver import SPProPushReceiver
            sppro = SPProPushReceiver(stale_after=max(20, args.sppro_poll * 3))
        elif args.sppro_source == "sx" or (args.sppro_source == "auto"
                                           and args.sppro_password):
            sppro = SPProSxReader(
                host=args.sppro_ip,
                port=args.sppro_port,
                password=args.sppro_password,
                poll_interval=args.sppro_poll,
            )
        else:
            sppro = SPProModbusReader(
                ip=args.sppro_ip,
                port=args.sppro_port,
                poll_interval=args.sppro_poll,
            )
        sppro.start()

    # Start SwitchDin reader (SP Pro via Stormcloud cloud API)
    if not args.no_switchdin and args.switchdin_user and args.switchdin_pass:
        switchdin = SwitchDinReader(
            username=args.switchdin_user,
            password=args.switchdin_pass,
            unit_uuid=args.switchdin_uuid,
            poll_interval=args.switchdin_poll,
        )
        switchdin.start()
    elif not args.no_switchdin:
        log.warning("SwitchDin: --switchdin-user and --switchdin-pass required (skipping)")

    log.info(f"Starting web server on {args.host}:{args.port}")
    try:
        app.run(host=args.host, port=args.port, debug=args.debug, use_reloader=False)
    except KeyboardInterrupt:
        pass
    finally:
        if reader:
            reader.stop()
        if eastron:
            eastron.stop()
        if sppro:
            sppro.stop()
        if switchdin:
            switchdin.stop()
        if shared_client:
            shared_client.close()
            log.info("Shared Modbus connection closed")


if __name__ == "__main__":
    main()
