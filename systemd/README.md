# systemd unit

`purpleair-measure.service` runs the reader as a service that starts on boot and
restarts on failure, replacing a manually launched process.

The unit ships with placeholder paths (`User=purpleair`, `/opt/purpleair`,
`/dev/ttyUSB0`). Edit `User`, `WorkingDirectory`, `ExecStart` and `--port` to match
your host before installing. `ExecStart` points at the `purpleair-measure` console
script from `pip install .`. InfluxDB credentials are read by `measure.py` from
`/etc/influx/.env` (then `./.env`), so none are stored here.

## Install

```bash
sudo cp purpleair-measure.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now purpleair-measure.service
systemctl status purpleair-measure.service
journalctl -u purpleair-measure.service -f
```
