# systemd unit

`purpleair-measure.service` runs the reader as a service that starts on boot and
restarts on failure, replacing a manually launched process.

Paths match the deployment host (user `pidev`, venv `~/apps/pivenv`, app
`~/apps/purpleair`, serial `/dev/ttyUSB0`); adjust for other hosts. InfluxDB
credentials are read by `measure.py` from `/etc/influx/.env` (then `./.env`), so
none are stored here.

## Install

```bash
sudo cp purpleair-measure.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now purpleair-measure.service
systemctl status purpleair-measure.service
journalctl -u purpleair-measure.service -f
```
