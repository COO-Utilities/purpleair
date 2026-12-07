# purpleair

Read live telemetry from a PurpleAir PA-II-ZEN over its USB serial interface,
print it, and optionally log it to InfluxDB 2.x. A Grafana dashboard is included.

## Hardware

The PA-II-ZEN streams ASCII telemetry on its USB-CDC serial port at 115200 baud,
8-N-1. Each Plantower channel (A and B) emits one `DATA` line per second. Units
with a working BME68X also report temperature, humidity, pressure and a VOC index.

Opening the serial port toggles the adapter's DTR/RTS lines, which resets the
sensor. The reader holds the port open, so it resets once at startup; the BME68X
VOC index then reads a default `50.0` until Bosch BSEC finishes its run-in.

## DATA line fields

After the uptime stamp, UTC stamp, channel and sequence number:

| # | field | unit | # | field | unit |
|---|-------|------|---|-------|------|
| 0 | temperature | °F | 11..13 | PM1.0 / PM2.5 / PM10 ATM | µg/m³ |
| 1 | humidity | % | 14..15 | PM2.5 AQI (15 duplicates 14) | index |
| 2 | dewpoint | °F | 16..21 | counts ≥0.3/0.5/1.0/2.5/5.0/10 µm | /0.1 L |
| 3 | pressure | mbar | 22 | VOC / Bosch static-IAQ index | 0-500 |
| 4 | board voltage | V | | | |
| 5 | free heap | bytes | | | |
| 6..7 | RSSI / uptime | dBm, s | | | |
| 8..10 | PM1.0 / PM2.5 / PM10 CF=1 | µg/m³ | | | |

The VOC value is the Bosch IAQ index, not a ppb concentration, and is absent on
units without a working BME68X.

## Device web interface

When on WiFi the sensor also serves its own pages at `http://<sensor>/`, with a
machine-readable snapshot at `http://<sensor>/json`. The pages are: `Live`
(instantaneous), `Average` (120-second average, refreshed every 10 s),
`WiFi Settings`, and `Registration & Map`. The main page shows, per channel A/B:

- Two large tiles: PM2.5 US AQI for channel A and channel B.
- `PM1.0 / PM2.5 / PM10 (µg/m³)` as two rows: CF=1 (top) and ATM (bottom).
- `Particles/deciliter` at ≥0.3/0.5/1.0/2.5/5.0/10 µm, one row per channel.
- On BME68X units, a footer line, e.g.
  `BME680: 80.00°F RH: 17.00% Dew: 31.00°F P: 988.60 hPa AQ: 50.00 ADC: 4.81V`.

The footer `AQ` is the VOC / Bosch static-IAQ index (serial field 22, `gas_680`
in `/json`), and `ADC` is the board voltage (serial field 4). These are the same
quantities this reader logs; the web page averages while the serial stream is
per-second.

## Install

```bash
pip install -e .            # reader only
pip install -e .[influx]    # with InfluxDB upload support
```

## Use

```bash
purpleair-measure --port /dev/ttyUSB0            # human-readable, one line per reading
purpleair-measure --port /dev/ttyUSB0 --json     # one JSON object per line
purpleair-measure --port /dev/ttyUSB0 --raw      # verbatim serial, no parsing
purpleair-measure --port /dev/ttyUSB0 --influx   # also upload to InfluxDB
```

InfluxDB credentials come from the environment: `INFLUXDB_V2_TOKEN` and
`INFLUXDB_V2_ORG` are required, `INFLUXDB_V2_URL` (default `http://localhost:8086`)
and `INFLUXDB_V2_BUCKET` (default `purpleair`) are optional. A `./.env` then
`/etc/influx/.env` are loaded automatically.

## Running as a service

See `systemd/` for a unit that runs the logger on boot and restarts on failure.
The logger rides out transient serial errors by closing and reopening the port,
so a brief USB/sensor hiccup no longer exits the process.

## Grafana

Import `grafana_dashboard.json`. It expects an InfluxDB datasource, a `bucket`
template variable, and a `host` dropdown (populated from the `host` tag) to pick
a sensor. It plots particle counts, PM mass, VOC/IAQ, PM2.5 AQI, environmental
data, RSSI, uptime and board voltage.
