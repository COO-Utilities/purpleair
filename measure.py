"""Read live sensor data from a PurpleAir PA-II-ZEN over USB serial.

The PA-II-ZEN streams ASCII telemetry on its USB-CDC serial interface at
115200 baud. Each Plantower channel (A and B) emits one line per second:

    .0h04:59.113 2026/05/27T21:38:35z: DATA A(34),75,50,55,984.32,4.61,...

After the boot-uptime timestamp, UTC timestamp, channel id and sequence
number come 22 or 23 comma-separated numeric fields:

    0..3   temp_f, humidity, dewpoint_f, pressure_mbar
    4      ADC board voltage (V)
    5      free heap (bytes)
    6..7   rssi_dbm, uptime_s
    8..10  PM1.0, PM2.5, PM10 mass, CF=1 (ug/m^3)
    11..13 PM1.0, PM2.5, PM10 mass, ATM (ug/m^3)
    14..15 PM2.5 AQI (field 15 duplicates 14; ignored)
    16..21 cumulative particle counts per 0.1 L at 0.3, 0.5, 1.0, 2.5,
           5.0 and 10.0 um cutoffs
    22     VOC / Bosch static-IAQ index (BME68X only; absent on units
           without a working environmental sensor)

Temperatures are converted to Celsius and particle counts are converted
from per-0.1L to per-m^3 (factor 10,000) for output. The VOC index reads a
default 50.0 until the BME68X BSEC algorithm finishes its run-in.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import socket
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Callable, Final, Iterator

import serial

DEFAULT_PORT: Final = "/dev/ttyUSB0"
DEFAULT_BAUD: Final = 115200

# Anchored to the firmware's "DATA X(seq)," prefix. Anything before it
# (boot-uptime stamp, UTC stamp, log noise) is captured for context, and
# anything after the comma is left to the CSV parser.
_DATA_LINE = re.compile(
    r"""
    ^\s*
    (?P<boot>\S+)\s+              # boot-relative uptime, e.g. .0h04:59.113
    (?P<utc>\S+?):\s+              # UTC time, e.g. 2026/05/27T21:38:35z
    DATA\s+
    (?P<channel>[AB])
    \((?P<seq>\d+)\),
    (?P<fields>.+?)
    \s*$
    """,
    re.VERBOSE,
)

PARTICLE_BIN_UM: Final = (0.3, 0.5, 1.0, 2.5, 5.0, 10.0)


@dataclass(frozen=True, slots=True)
class Reading:
    """One DATA line decoded into named fields plus the raw remainder."""

    utc: str
    boot_uptime: str
    channel: str
    seq: int
    temp_c: float
    humidity_pct: float
    dewpoint_c: float
    pressure_mbar: float
    adc_volts: float
    free_heap_bytes: int
    rssi_dbm: int
    uptime_s: int
    pm1_0_cf1: float
    pm2_5_cf1: float
    pm10_cf1: float
    pm1_0_atm: float
    pm2_5_atm: float
    pm10_atm: float
    pm2_5_aqi: int
    # Cumulative particle counts per m^3 at the six Plantower size cutoffs.
    counts_per_m3: dict[str, float]
    # Bosch static-IAQ index; None when the unit has no working BME68X.
    voc_iaq: float | None
    # Anything past the known fields, kept verbatim so callers can
    # inspect firmware additions without losing data.
    trailing: tuple[float, ...]


def _as_number(value: str) -> float:
    """Parse one CSV field as int when possible, else float."""
    try:
        return int(value)
    except ValueError:
        return float(value)


def _fahrenheit_to_celsius(fahrenheit: float) -> float:
    return (fahrenheit - 32.0) * 5.0 / 9.0


# 1 m^3 == 10_000 dL, so per-0.1L particle counts scale by this factor.
_COUNTS_DL_TO_M3: Final = 10_000


def _parse_ts(utc: str) -> datetime:
    """Convert the firmware's YYYY/MM/DDTHH:MM:SSz stamp into an aware UTC datetime."""
    return datetime.strptime(utc, "%Y/%m/%dT%H:%M:%Sz").replace(tzinfo=timezone.utc)


def _reading_to_point(reading: Reading, host: str):
    """Build an InfluxDB Point from a Reading, skipping NaN fields."""
    # Deferred import: influxdb-client is optional and only loaded when uploads are enabled.
    from influxdb_client import Point

    point = (
        Point("purpleair")
        .tag("channel", reading.channel)
        .tag("host", host)
        .time(_parse_ts(reading.utc))
    )
    scalars: dict[str, float | int] = {
        "temp_c": reading.temp_c,
        "humidity_pct": reading.humidity_pct,
        "dewpoint_c": reading.dewpoint_c,
        "pressure_mbar": reading.pressure_mbar,
        "adc_volts": reading.adc_volts,
        "free_heap_bytes": reading.free_heap_bytes,
        "rssi_dbm": reading.rssi_dbm,
        "uptime_s": reading.uptime_s,
        "pm1_0_cf1": reading.pm1_0_cf1,
        "pm2_5_cf1": reading.pm2_5_cf1,
        "pm10_cf1": reading.pm10_cf1,
        "pm1_0_atm": reading.pm1_0_atm,
        "pm2_5_atm": reading.pm2_5_atm,
        "pm10_atm": reading.pm10_atm,
        "pm2_5_aqi": reading.pm2_5_aqi,
    }
    if reading.voc_iaq is not None:
        scalars["voc_iaq"] = reading.voc_iaq
    for name, value in scalars.items():
        if isinstance(value, float) and math.isnan(value):
            continue
        point.field(name, value)
    for label, value in reading.counts_per_m3.items():
        # "0.3um" -> "count_0_3um" keeps field names dot-free for Flux.
        point.field("count_" + label.replace(".", "_"), value)
    return point


def _load_env_file(path: str) -> None:
    # Populate os.environ from KEY=VALUE lines; existing vars win, missing file is a no-op.
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.readlines()
    except FileNotFoundError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


@contextlib.contextmanager
def _influx_writer(bucket_override: str | None) -> Iterator[Callable[[Reading], None]]:
    # Deferred import: influxdb-client is optional.
    from influxdb_client import InfluxDBClient
    from influxdb_client.client.write_api import SYNCHRONOUS

    url = os.environ.get("INFLUXDB_V2_URL", "http://localhost:8086")
    token = os.environ.get("INFLUXDB_V2_TOKEN")
    org = os.environ.get("INFLUXDB_V2_ORG")
    bucket = bucket_override or os.environ.get("INFLUXDB_V2_BUCKET", "purpleair")
    if not token or not org:
        raise SystemExit(
            "InfluxDB upload requires INFLUXDB_V2_TOKEN and INFLUXDB_V2_ORG "
            "(set them in the shell or a .env file)"
        )
    client = InfluxDBClient(url=url, token=token, org=org)
    try:
        # Synchronous writes keep shutdown clean: no background batch thread to
        # flush after interpreter teardown, so the process exits without holding
        # the serial port open for a successor.
        write_api = client.write_api(write_options=SYNCHRONOUS)
        host = socket.gethostname()

        def write(reading: Reading) -> None:
            write_api.write(bucket=bucket, record=_reading_to_point(reading, host))

        yield write
    finally:
        client.close()


def parse_data_line(line: str) -> Reading | None:
    """Return a Reading for a DATA line, or None if the line is unrelated."""
    match = _DATA_LINE.search(line)
    if match is None:
        return None
    raw_fields = match["fields"].split(",")
    if len(raw_fields) < 22:
        return None
    fields = [_as_number(v.strip()) for v in raw_fields]

    counts_per_m3 = {
        f"{um}um": fields[16 + i] * _COUNTS_DL_TO_M3
        for i, um in enumerate(PARTICLE_BIN_UM)
        if 16 + i < len(fields)
    }
    voc_iaq = float(fields[22]) if len(fields) > 22 else None
    trailing = tuple(fields[23:])

    return Reading(
        utc=match["utc"],
        boot_uptime=match["boot"],
        channel=match["channel"],
        seq=int(match["seq"]),
        temp_c=_fahrenheit_to_celsius(float(fields[0])),
        humidity_pct=float(fields[1]),
        dewpoint_c=_fahrenheit_to_celsius(float(fields[2])),
        pressure_mbar=float(fields[3]),
        adc_volts=float(fields[4]),
        free_heap_bytes=int(fields[5]),
        rssi_dbm=int(fields[6]),
        uptime_s=int(fields[7]),
        pm1_0_cf1=float(fields[8]),
        pm2_5_cf1=float(fields[9]),
        pm10_cf1=float(fields[10]),
        pm1_0_atm=float(fields[11]),
        pm2_5_atm=float(fields[12]),
        pm10_atm=float(fields[13]),
        pm2_5_aqi=int(fields[14]),
        counts_per_m3=counts_per_m3,
        voc_iaq=voc_iaq,
        trailing=trailing,
    )


def stream_readings(
    port: str, baud: int, reconnect_delay: float = 5.0
) -> Iterator[Reading]:
    """Yield Readings from the sensor, reconnecting across serial errors.

    A transient USB/serial hiccup raises SerialException; rather than let it kill
    the process (and invite a systemd restart storm), close the port, wait, and
    reopen. A read timeout returns no bytes and simply keeps the port open.
    """
    while True:
        try:
            with serial.Serial(port, baud, timeout=2) as link:
                while True:
                    raw = link.readline()
                    if not raw:
                        continue  # read timeout: keep the port open and wait
                    try:
                        line = raw.decode("utf-8", errors="replace").rstrip()
                    except UnicodeError:
                        continue
                    reading = parse_data_line(line)
                    if reading is not None:
                        yield reading
        except serial.SerialException as exc:
            print(
                f"serial error, reconnecting in {reconnect_delay:.0f}s: {exc}",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(reconnect_delay)


def _format(r: Reading) -> str:
    counts = " ".join(
        f"{label}={value:,.0f}" for label, value in r.counts_per_m3.items()
    )
    voc = f"{r.voc_iaq:>5.1f}" if r.voc_iaq is not None else "   --"
    return (
        f"{r.utc} ch{r.channel}#{r.seq:>4}  "
        f"{r.temp_c:>5.1f}C {r.humidity_pct:>4.1f}%RH dew={r.dewpoint_c:>4.1f}C  "
        f"{r.pressure_mbar:>7.2f}mbar  "
        f"PM2.5={r.pm2_5_atm:>5.1f}ug aqi={r.pm2_5_aqi:>3}  voc={voc}  "
        f"{r.adc_volts:>4.2f}V  rssi={r.rssi_dbm:>4}dBm up={r.uptime_s}s  counts/m3[{counts}]"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", default=DEFAULT_PORT, help="Serial device path")
    parser.add_argument("--baud", type=int, default=DEFAULT_BAUD)
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit one JSON object per line instead of the human-readable form",
    )
    parser.add_argument(
        "--raw",
        action="store_true",
        help="Dump every decoded line from the serial port verbatim (no parsing)",
    )
    parser.add_argument(
        "--influx",
        action="store_true",
        help="Also upload each reading to InfluxDB 2.x; credentials come from "
             "INFLUXDB_V2_TOKEN / INFLUXDB_V2_ORG (required) and "
             "INFLUXDB_V2_URL / INFLUXDB_V2_BUCKET env vars "
             "(./.env then /etc/influx/.env are auto-loaded)",
    )
    parser.add_argument(
        "--bucket",
        default=None,
        help="Override INFLUXDB_V2_BUCKET (default 'purpleair')",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress stdout output (useful when running as a service with --influx)",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=0,
        help="Stop after N readings (0 = run until interrupted)",
    )
    args = parser.parse_args(argv)
    # Project-local first; setdefault keeps it as the override for /etc/influx/.env.
    _load_env_file(".env")
    _load_env_file("/etc/influx/.env")

    emitted = 0
    try:
        if args.raw:
            with serial.Serial(args.port, args.baud, timeout=2) as link:
                for chunk in link:
                    print(chunk.decode("utf-8", errors="replace").rstrip(), flush=True)
                    emitted += 1
                    if args.count and emitted >= args.count:
                        break
            return 0

        with contextlib.ExitStack() as stack:
            write_influx: Callable[[Reading], None] | None = None
            if args.influx:
                write_influx = stack.enter_context(_influx_writer(args.bucket))

            for reading in stream_readings(args.port, args.baud):
                if not args.quiet:
                    if args.json:
                        print(json.dumps(asdict(reading)), flush=True)
                    else:
                        print(_format(reading), flush=True)
                if write_influx is not None:
                    write_influx(reading)
                emitted += 1
                if args.count and emitted >= args.count:
                    break
    except KeyboardInterrupt:
        return 0
    except serial.SerialException as exc:
        print(f"serial error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
