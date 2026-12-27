<div align="center">
  <img src="docs/logo.svg" alt="plugctl logo" width="88" height="88" />
  <h1>plugctl</h1>
  <p>Control smart plugs and log their power use from the command line, without the cloud.</p>
  <p>
    <a href="https://github.com/agustinustheo/plugctl/actions/workflows/tests.yml"><img src="https://github.com/agustinustheo/plugctl/actions/workflows/tests.yml/badge.svg?branch=main" alt="tests" /></a>
    <a href="pyproject.toml"><img src=".github/badges/python.svg" alt="Python 3.9 or newer" /></a>
    <a href="#tuya-plugs"><img src=".github/badges/firmware.svg" alt="Tuya v3.5 and ESPHome firmware" /></a>
    <a href="LICENSE"><img src=".github/badges/license.svg" alt="MIT license" /></a>
  </p>
</div>

plugctl works with two kinds of firmware: the original Tuya v3.5 firmware and
ESPHome. All requests stay on the local network.

You use the same commands for both. The `backend` setting of each plug in
`devices.json` tells plugctl which firmware the plug has, so one installation
can control a mix of the two.

| | Tuya firmware | ESPHome firmware |
|---|---|---|
| `backend` | `tuya` (default) | `esphome` |
| Connection | Tuya v3.5 protocol, TCP port 6668 | HTTP API of the `web_server` component, port 80 |
| Needs | Device ID and 16-character local key | `web_server` in the ESPHome configuration |
| `status`, `on`, `off`, `toggle`, `watch` | Yes | Yes |
| `record`, `daemon`, `usage` | Yes | Yes |
| `countdown`, `config` | Yes | No |

Tuya plugs need no cloud access after you get the local key.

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
   `600` and fill in each plug. The file has one example for each firmware.
3. Optional: create `~/.config/plugctl/usage.env` to set remote logger failover
   hosts or a default tariff:

```sh
PLUGCTL_USAGE_HOSTS="host-primary,host-backup"
# PLUGCTL_RATE="1444.70"
# PLUGCTL_CURRENCY="IDR"
```

## Tuya plugs

Set `id` to the Tuya device ID and `key` to the local key. `version` is the
protocol version (default `3.5`). A plug without a `backend` setting is a Tuya
plug, so an older `devices.json` works without changes.

## ESPHome plugs

Set `"backend": "esphome"` for a plug with ESPHome firmware. It needs no `key`
and no `version`. The `id` can be any unique text. If the plug had Tuya firmware
before, keep its old `id`, so that its new samples continue its history in the
database.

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

## License

[MIT](LICENSE)
