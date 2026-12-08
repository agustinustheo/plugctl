#!/usr/bin/env bash
# Install plugctl into ~/.local/share/plugctl and ~/.local/bin/plugctl.
set -euo pipefail

repo=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
share_dir=$HOME/.local/share/plugctl
bin_dir=$HOME/.local/bin
cfg_dir=$HOME/.config/plugctl

mkdir -p "$share_dir" "$bin_dir" "$cfg_dir"
chmod 700 "$cfg_dir"

if [[ ! -x "$share_dir/.venv/bin/python" ]]; then
  if command -v uv >/dev/null 2>&1; then
    uv venv --quiet "$share_dir/.venv"
    uv pip install --quiet --python "$share_dir/.venv/bin/python" tinytuya cryptography
  elif [[ -x "$HOME/.local/bin/uv" ]]; then
    "$HOME/.local/bin/uv" venv --quiet "$share_dir/.venv"
    "$HOME/.local/bin/uv" pip install --quiet --python "$share_dir/.venv/bin/python" tinytuya cryptography
  else
    python3 -m venv "$share_dir/.venv"
    "$share_dir/.venv/bin/pip" install -q tinytuya cryptography
  fi
fi

install -m 755 "$repo/plugctl.py" "$share_dir/plugctl.py"

cat <<'WRAP' > "$bin_dir/plugctl"
#!/usr/bin/env bash
exec "$HOME/.local/share/plugctl/.venv/bin/python" "$HOME/.local/share/plugctl/plugctl.py" "$@"
WRAP
chmod 755 "$bin_dir/plugctl"

echo "installed: $bin_dir/plugctl"
