# rdp-fit

**Fit your Linux screens to the computer you connect from, while GNOME Remote Desktop shares them.**

GNOME's *Desktop Sharing* (GNOME Remote Desktop over RDP) shows your real desktop at its
current size. Connect from a smaller screen, say a 1366x768 laptop to a 2560x1080
ultrawide, and you get scrollbars or a shrunken, blurry picture. rdp-fit notices the RDP
connection, switches your screens to the client's size, and switches them back when you
disconnect. It also keeps your monitor and laptop resolutions the way you set them, in one
small config file.

Priority: **RDP > external monitor > laptop screen**.

## Features

- **RDP connected:** every screen in use shows the same picture at your RDP size
  (for example 1366x768). If a screen doesn't offer that size, rdp-fit adds it (X11),
  including on NVIDIA's driver, where `xrandr --addmode` doesn't work.
- **RDP gone:** back to your configured layout about 5 seconds after the client leaves.
- **Monitor and laptop:** a resolution for each (or `auto`: native size at the fastest
  refresh rate), and how both screens are used together: `extend`, `monitor-only` or `mirror`.
- **Any monitor:** a monitor that can't show the size you set gets its own native size,
  so plugging in a different monitor just works.
- **Applies only when something changes:** login, monitor plugged or unplugged, lid
  opened or closed, resume from suspend, RDP ending, or a config edit. A resolution you
  change by hand in Settings stays until the next of these.
- **Leaves GNOME's settings alone:** changes are temporary, so `~/.config/monitors.xml` is
  never written and there is no "Keep these changes?" prompt.
- No root, no daemon of its own: one Python file running as a systemd user service.

## Requirements

- GNOME with **Desktop Sharing** enabled over RDP (`gnome-remote-desktop`).
- Python 3.9+ with **PyGObject** (`python3-gi`), plus `xrandr` and `cvt`
  (Debian/Ubuntu: `x11-xserver-utils`, `xserver-xorg-core`).
- NVIDIA proprietary driver (optional): `libxnvctrl0` (installed with `nvidia-settings`)
  and the X config snippet in [`extras/nvidia`](extras/nvidia), see [NVIDIA](#nvidia).

Tested on Ubuntu 24.04, GNOME 46, an **Xorg** session, with NVIDIA + Intel hybrid graphics.
On Wayland, switching between the sizes a screen already offers should work, but modes
can't be added. Wayland is untested.

## Install

```sh
git clone https://github.com/OWNER/rdp-fit.git
cd rdp-fit
./install.sh
```

This installs `~/.local/bin/rdp-fit`, a config at `~/.config/rdp-fit/rdp-fit.conf`
(an existing one is kept) and the user service `rdp-fit.service`, which starts now and with
every graphical login.

| Option | What it does |
|---|---|
| `--no-start` | install the files only |
| `--link` | link the program to the checkout instead of copying it (for development) |
| `--config PATH` | use a config file somewhere else (created if missing) |
| `--port PORT` | watch another RDP port (default 3389) |

## Configure

Edit `~/.config/rdp-fit/rdp-fit.conf`. Changes take effect within about 2 seconds;
no restart needed.

```ini
[rdp]
resolution = 1366x768      # the size of the screen you connect from, or auto

[monitor]
resolution = auto          # WIDTHxHEIGHT, WIDTHxHEIGHT@HZ, or auto

[laptop]
resolution = auto

[layout]
both_screens = extend      # extend, monitor-only, mirror
laptop_side = right        # with extend: right, left, above, below
```

| Setting | Values | Meaning |
|---|---|---|
| `[rdp] resolution` | `WIDTHxHEIGHT`, `auto` | Size of the desktop while an RDP client is connected. `auto`: RDP changes nothing. |
| `[monitor] resolution` | `WIDTHxHEIGHT`, `WIDTHxHEIGHT@HZ`, `auto` | Any external monitor. Without `@HZ` the fastest refresh rate is used. `auto` = native size, fastest rate. |
| `[laptop] resolution` | same as above | The built-in screen. |
| `[layout] both_screens` | `extend`, `monitor-only`, `mirror` | Without RDP, with a monitor plugged in and the lid open. `mirror` uses the biggest size both screens share. |
| `[layout] laptop_side` | `right`, `left`, `above`, `below` | Where the laptop screen sits, with `extend`. The monitor is always the main screen. |

During RDP, the laptop screen joins the mirror only when its lid is open and
`both_screens` isn't `monitor-only`.

## Check what it's doing

```sh
rdp-fit --dry-run          # screens found, and what rdp-fit would set; changes nothing
rdp-fit --check-config     # config problems (exit status 1 if any)
systemctl --user status rdp-fit
journalctl --user -u rdp-fit -f
```

```
$ rdp-fit --dry-run
rdp-fit 1.0.0
config:   /home/you/.config/rdp-fit/rdp-fit.conf
settings: rdp 1366x768, monitor 2560x1080, laptop 1920x1080, both screens: extend (laptop right)
session:  X11, lid closed, RDP clients on port 3389: 0
screens:
  HDMI-0     external  now 2560x1080@180Hz  native 2560x1080, 89 modes
  eDP-1-1    built-in  now off              native 1920x1080, 21 modes
without RDP it sets: HDMI-0 2560x1080@180Hz
with RDP it sets:    HDMI-0 1366x768@75Hz
```

## How it works

1. Once a second it reads `/proc/net/tcp` for an established connection on the RDP port.
   It reads no traffic and needs no root.
2. After two checks in a row with a client, it reads the screens from Mutter
   (`org.gnome.Mutter.DisplayConfig` on D-Bus) and picks the screens to use: external
   monitors first, the laptop panel if its lid is open.
3. If a screen lacks the RDP size, it adds the mode on X11: `xrandr --newmode/--addmode`,
   or NV-CONTROL on NVIDIA (see below). It then makes GNOME re-read the mode list by
   growing the framebuffer by one pixel and back.
4. It applies the layout with `ApplyMonitorsConfig` as a temporary configuration, and
   re-checks it every 3 seconds while the client stays connected.
5. After five checks with no client, it applies your configured layout.
6. Outside RDP it watches the connected screens, the lid (UPower), suspend (clock drift)
   and the config file. On a change it applies your layout, and for 8 seconds puts it back
   if GNOME re-arranges the screens on its own.

## NVIDIA

- The proprietary driver refuses `xrandr --addmode` for every mode (`BadMatch`), so
  rdp-fit adds modes through NV-CONTROL (`libXNVCtrl`, `NV_CTRL_STRING_ADD_MODELINE`).
- On digital outputs (HDMI, DisplayPort, DVI) the driver drops modes the monitor doesn't
  list in its EDID. Install [`extras/nvidia/20-nvidia-allow-non-edid-modes.conf`](extras/nvidia/20-nvidia-allow-non-edid-modes.conf)
  to allow them, then log out and back in. Keep its `Driver` line: without it, hybrid
  laptops can lose the built-in screen.
- Monitors limit the horizontal frequency they accept. For example, one ultrawide needs
  at least 56 kHz, and 1366x768 at 60 Hz is only 47.7 kHz. rdp-fit reads the limits from
  the EDID and picks the lowest common refresh rate that fits, here 75 Hz. The log says
  `added 1366x768@75 to HDMI-0 through NV-CONTROL`.
- Scaling instead of a real mode (`xrandr --scale-from`, NVIDIA `ViewPortIn`) doesn't
  work under GNOME: Mutter resets the screen size within seconds.

## Troubleshooting

| Problem | What to do |
|---|---|
| `the driver refused 1366x768 on HDMI-0` | NVIDIA: install the `extras/nvidia` snippet and log in again. Until then rdp-fit uses the closest size all screens share. |
| Nothing happens on connect | Check `grdctl status`. If `xrdp` is installed and running, it holds port 3389 and Desktop Sharing moves to 3390: stop xrdp, or install with `--port`. |
| Nothing works after a reboot | Desktop Sharing and rdp-fit run inside your session. Log in at the machine once. |
| The layout jumps back after running `xrandr` | Plain `xrandr` re-probes the outputs and GNOME re-applies its saved layout. Use `xrandr --current`. |
| The laptop screen went dark after an X config change | A `/etc/X11/xorg.conf.d` `OutputClass` without a `Driver` line. See `extras/nvidia`. |

Please include `rdp-fit --dry-run` and `journalctl --user -u rdp-fit -n 50` in bug reports.

## Uninstall

```sh
./uninstall.sh            # keeps ~/.config/rdp-fit
./uninstall.sh --purge    # removes it too
```

A config file you placed elsewhere with `--config` is never removed.

## Development

```sh
python3 -m unittest discover -s tests -v   # no display needed
./install.sh --link                        # run the checkout as the service
```

The decision logic (`normal_layout`, `rdp_layout`, `load_config`, timing helpers) is pure
and covered by the tests. D-Bus and X11 calls are kept apart from it.

## License

[MIT](LICENSE)
