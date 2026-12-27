# plugctl

Local-only command-line tool and SQLite power logger for smart plugs with
Tuya v3.5 firmware or ESPHome firmware. All requests stay on the local network.
Tuya plugs use TCP port 6668. No cloud access is needed after initial key
extraction. ESPHome plugs use the HTTP API of the ESPHome `web_server`
component on port 80.

## Features

- Direct local control (`status`, `on`, `off`, `toggle`, `countdown`, `config`,
  `watch`, `rename`, `list`).
- Automatic retries for concurrent multi-host access.
- Local SQLite power logging (`record` and wall-clock-aligned `daemon` with
  `--offset` for staggered primary and backup pollers).
- Energy usage reporting (`usage`) with kWh integration, average/min/max watts,
  ON duration, optional cost estimate, and SSH failover across logger hosts.

## Setup

1. Run `./install.sh` to create the isolated Python environment in
   `~/.local/share/plugctl/.venv` and install `~/.local/bin/plugctl`.
2. Copy `devices.example.json` to `~/.config/plugctl/devices.json` with mode
   `600` and fill in each plug's IP, device ID, and 16-character local key.
3. Optional: create `~/.config/plugctl/usage.env` to set remote logger failover
   hosts or a default tariff:

```sh
PLUGCTL_USAGE_HOSTS="host-primary,host-backup"
# PLUGCTL_RATE="1444.70"
# PLUGCTL_CURRENCY="IDR"
```

## ESPHome plugs

Set `"backend": "esphome"` for a plug with ESPHome firmware. It needs no `key`
and no `version`. Keep the old `id` of a plug that had Tuya firmware, so that
its new samples continue its history in the database.

plugctl reads the entities `Power Outlet` (switch), `Power`, `Current`,
`Voltage` and `Energy` (sensors) and `LED Mode` (select). If the names on your
plug are different, set them in `entities`:

```json
{
  "alias": "plug3",
  "name": "Smart Plug 3",
  "id": "REPLACE_WITH_DEVICE_ID_3",
  "ip": "192.0.2.12",
  "backend": "esphome",
  "calibrated": false,
  "entities": {"switch": "Relay"}
}
```

`status`, `on`, `off`, `toggle`, `watch`, `record` and `daemon` work with
ESPHome plugs. `countdown` and `config` work only with Tuya plugs.

Set `"calibrated": false` while the power meter of a plug is not calibrated.
Then `status` marks the plug with `*`, `record` and `daemon` store each sample
with `calibrated = 0`, and `usage` marks the plug with `*` when its window
has such samples. Remove the setting after you calibrate the meter. A database
from an older plugctl gets the `calibrated` column when plugctl opens it. Old
samples get the value 1.

## Usage

```bash
plugctl status
plugctl on plug1
plugctl off plug1
plugctl toggle plug1
plugctl watch
plugctl config plug1 --power-on off --led relay --child-lock off
plugctl daemon --interval 30 --offset 0
plugctl usage --last 24h
plugctl usage --today --rate 1444.70 --currency IDR
```

## Tests

```bash
python3 -m unittest discover -s tests
```
