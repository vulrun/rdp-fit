# Changelog

## 1.0.0 (2026-12-04)

First public release.

- Mirror the screens in use at the RDP client's size while GNOME Remote Desktop has a client.
- Add missing modes on X11: xrandr, or NV-CONTROL on NVIDIA, re-timed to fit the monitor's EDID range.
- Config file for the RDP, monitor and laptop resolutions (`auto` = native size, fastest refresh),
  and for how both screens are used (`extend`, `monitor-only`, `mirror`).
- Apply the configured layout only on events: login, hotplug, lid, resume, RDP ending, config edits.
- `--dry-run`, `--check-config`, `--config`, `--port`, `--verbose`.
- install.sh / uninstall.sh for a per-user systemd service.
