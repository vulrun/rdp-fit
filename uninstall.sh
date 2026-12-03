#!/usr/bin/env bash
# Remove rdp-fit for the current user.
#
#   ./uninstall.sh           stop it and remove the program and service; keep the config
#   ./uninstall.sh --purge   also remove ~/.config/rdp-fit
#
# If rdp-fit is stopped while an RDP client is connected, it first switches the
# screens back to the configured layout.
set -euo pipefail

prefix="${PREFIX:-$HOME/.local}"
config_home="${XDG_CONFIG_HOME:-$HOME/.config}"
unit="$config_home/systemd/user/rdp-fit.service"
purge=0

case "${1:-}" in
  "") ;;
  --purge) purge=1 ;;
  -h|--help) sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  *) echo "uninstall.sh: unknown option: $1 (see --help)" >&2; exit 1 ;;
esac

systemd_ok() { command -v systemctl >/dev/null && systemctl --user show-environment >/dev/null 2>&1; }

# Stop and disable only the unit this script removes, never one loaded from elsewhere.
if systemd_ok; then
  loaded="$(systemctl --user show -p FragmentPath --value rdp-fit.service 2>/dev/null || true)"
  if [ "$loaded" = "$unit" ]; then
    systemctl --user disable --now rdp-fit.service >/dev/null 2>&1 || true
  elif [ -n "$loaded" ]; then
    echo "uninstall.sh: systemd runs rdp-fit.service from $loaded, not $unit; leaving it running" >&2
  fi
fi
rm -f "$unit" "$prefix/bin/rdp-fit"
if systemd_ok; then
  systemctl --user daemon-reload
fi
echo "removed: $prefix/bin/rdp-fit and $unit"

if [ "$purge" = 1 ]; then
  rm -rf "$config_home/rdp-fit"
  echo "removed: $config_home/rdp-fit"
else
  echo "kept:    $config_home/rdp-fit (remove with --purge)"
fi
echo "Your screens keep their current layout; change it in Settings > Displays if needed."
