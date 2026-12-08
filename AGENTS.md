# Agent instructions

- Do not commit secrets: `devices.json`, local keys, Wi-Fi passwords, real
  private host addresses, or SQLite databases.
- Keep `plugctl.py` runnable with Python 3.9+ and standard library only for
  offline unit tests.
- Run `python3 -m unittest discover -s tests` before every commit.
- Write documentation in ASD-STE100 Simplified Technical English.
- Do not add a `Co-Authored-By` line or other attribution line to any commit
  message.
