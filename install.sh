#!/usr/bin/env bash
# Install rdp-fit for the current user. No root needed.
#
#   ./install.sh                 install, enable and start the service
#   ./install.sh --no-start      install the files only
#   ./install.sh --link          link the program to this checkout instead of copying it
#   ./install.sh --config PATH   use the config file at PATH (created if missing)
#   ./install.sh --port PORT     watch another RDP port (default 3389)
#
# Files: ~/.local/bin/rdp-fit, ~/.config/rdp-fit/rdp-fit.conf (kept if it
# exists), ~/.config/systemd/user/rdp-fit.service. PREFIX and XDG_CONFIG_HOME
# are honoured.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
prefix="${PREFIX:-$HOME/.local}"
bin="$prefix/bin/rdp-fit"
config_home="${XDG_CONFIG_HOME:-$HOME/.config}"
conf="$config_home/rdp-fit/rdp-fit.conf"
unit_dir="$config_home/systemd/user"
start=1
link=0
custom_conf=""
port=""

die() { echo "install.sh: $*" >&2; exit 1; }
warn() { echo "install.sh: warning: $*" >&2; }

while [ $# -gt 0 ]; do
  case "$1" in
    --no-start) start=0 ;;
    --link) link=1 ;;
    --config) [ $# -ge 2 ] || die "--config needs a path"; custom_conf="$2"; shift ;;
    --port) [ $# -ge 2 ] || die "--port needs a number"; port="$2"; shift ;;
    -h|--help) sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown option: $1 (see --help)" ;;
  esac
  shift
done

# ---- checks
[ "$(id -u)" -ne 0 ] || die "run this as your own user, not as root"
[ -x /usr/bin/python3 ] || die "/usr/bin/python3 not found"
/usr/bin/python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' || die "Python 3.9 or newer is needed"
/usr/bin/python3 -c 'import gi; gi.require_version("Gio", "2.0")' 2>/dev/null \
  || die "PyGObject is missing (Debian/Ubuntu: sudo apt install python3-gi)"
if [ -n "$port" ]; then
  case "$port" in ''|*[!0-9]*) die "--port must be a number" ;; esac
fi
case "$custom_conf$bin" in *'"'*|*\\*) die "paths with \" or \\ aren't supported" ;; esac
command -v xrandr >/dev/null || warn "xrandr not found: missing modes can't be added (Debian/Ubuntu: sudo apt install x11-xserver-utils)"
command -v grdctl >/dev/null || warn "GNOME Remote Desktop (grdctl) not found: nothing will connect over RDP"
[ "${XDG_SESSION_TYPE:-}" != "wayland" ] || warn "this is a Wayland session; rdp-fit is tested on GNOME on Xorg only"

# ---- program
mkdir -p "$(dirname "$bin")" "$unit_dir"
if [ "$link" = 1 ]; then
  ln -sfn "$here/rdp_fit.py" "$bin"
  echo "program: $bin -> $here/rdp_fit.py"
else
  rm -f "$bin"
  install -m 755 "$here/rdp_fit.py" "$bin"
  echo "program: $bin"
fi

# ---- config
if [ -n "$custom_conf" ]; then
  custom_conf="$(realpath -m "$custom_conf")"
  conf="$custom_conf"
fi
if [ -e "$conf" ]; then
  echo "config:  $conf (kept)"
else
  mkdir -p "$(dirname "$conf")"
  install -m 644 "$here/rdp-fit.conf.example" "$conf"
  echo "config:  $conf (new: edit it to set your sizes)"
fi

# ---- systemd user unit (ExecStart, and Environment for a custom config or port)
BIN="$bin" CONF="$custom_conf" PORT="$port" awk '
  function q(s) { gsub(/%/, "%%", s); return "\"" s "\"" }
  /^ExecStart=/ {
    print "ExecStart=" q(ENVIRON["BIN"])
    if (ENVIRON["CONF"] != "") print "Environment=" q("RDP_FIT_CONFIG=" ENVIRON["CONF"])
    if (ENVIRON["PORT"] != "") print "Environment=" q("RDP_FIT_PORT=" ENVIRON["PORT"])
    next
  }
  { print }' "$here/systemd/rdp-fit.service" > "$unit_dir/rdp-fit.service"
echo "service: $unit_dir/rdp-fit.service"

check_args=(--check-config --config "$conf")
"$bin" "${check_args[@]}" >/dev/null || { "$bin" "${check_args[@]}" || true; warn "the config has problems (above); defaults are used for those settings"; }

case ":$PATH:" in *":$(dirname "$bin"):"*) ;; *) warn "$(dirname "$bin") isn't on your PATH; run rdp-fit with its full path" ;; esac

# ---- start (only the unit written above: never one systemd loads from elsewhere)
if command -v systemctl >/dev/null && systemctl --user show-environment >/dev/null 2>&1; then
  systemctl --user daemon-reload
  loaded="$(systemctl --user show -p FragmentPath --value rdp-fit.service 2>/dev/null || true)"
  if [ "$loaded" != "$unit_dir/rdp-fit.service" ]; then
    warn "systemd loads rdp-fit.service from ${loaded:-nowhere}, not $unit_dir; leaving it alone"
    echo "To use this install, copy $unit_dir/rdp-fit.service to ~/.config/systemd/user/ and run:"
    echo "  systemctl --user daemon-reload && systemctl --user enable --now rdp-fit.service"
  elif [ "$start" = 1 ]; then
    systemctl --user enable rdp-fit.service >/dev/null 2>&1
    systemctl --user restart rdp-fit.service
    echo "started: rdp-fit runs now and with every graphical login"
    echo "  status: systemctl --user status rdp-fit    logs: journalctl --user -u rdp-fit -f"
  else
    echo "not started. To start it:  systemctl --user enable --now rdp-fit.service"
  fi
else
  echo "systemd user session not reachable. From a desktop session run:"
  echo "  systemctl --user daemon-reload && systemctl --user enable --now rdp-fit.service"
fi
