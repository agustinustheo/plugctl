# plugctl

Local-only command-line tool and SQLite power logger for Tuya v3.5 smart plugs.
All requests stay on the local network over TCP port 6668. No cloud access is
needed after initial key extraction.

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
