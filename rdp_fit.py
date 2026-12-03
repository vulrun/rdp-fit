#!/usr/bin/python3 -I
"""rdp-fit: fit your screens to an RDP client while GNOME Remote Desktop shares
them, and keep your monitor and laptop resolutions the way you set them.

Priority: RDP > external monitor > laptop screen.

While an RDP client is connected to GNOME Remote Desktop's screen sharing (and
[rdp] resolution is a size):
  * every screen in use shows the same picture (mirror) at that size. External
    monitors come first; the laptop panel joins when its lid is open, unless
    [layout] both_screens = monitor-only;
  * on X11 a missing mode is added: with xrandr where the driver allows it, and
    through NV-CONTROL on NVIDIA outputs (the NVIDIA driver refuses
    `xrandr --addmode`), at the lowest common refresh rate inside the
    monitor's EDID range. Failing that, the closest size all screens share
    is used;
  * the layout is re-checked every few seconds.
With [rdp] resolution = auto, RDP changes nothing.

Otherwise [monitor], [laptop] and [layout] apply, but only on events: start, a
monitor plugged in or out, the lid opened or closed, resume from suspend, the
RDP client leaving, and edits to the config file. A change made by hand in
Settings stays until the next event.

Every change goes through Mutter's DisplayConfig D-Bus API as a temporary
configuration: ~/.config/monitors.xml is never written and GNOME shows no
"keep changes?" prompt.

License: MIT (see LICENSE).
"""
import argparse
import configparser
import glob
import logging
import os
import re
import signal
import subprocess
import sys
import time

try:
    import gi

    gi.require_version("Gio", "2.0")
    from gi.repository import Gio, GLib
    DBusError = GLib.Error
except (ImportError, ValueError):  # the decision logic and tests work without PyGObject
    Gio = GLib = None

    class DBusError(Exception):
        """Stands in for GLib.Error when PyGObject isn't installed."""

__version__ = "1.0.0"

log = logging.getLogger("rdp-fit")

DEFAULT_PORT = 3389
POLL = 1.0            # seconds between checks
CONNECT_AFTER = 2     # checks in a row with a client before switching to the RDP layout
DISCONNECT_AFTER = 5  # checks in a row without a client before switching back
REASSERT_EVERY = 3    # seconds between layout re-checks while RDP is on
SETTLE = 8            # seconds after an event in which GNOME's own re-layout is undone

DEFAULTS = {"rdp": "1366x768", "monitor": "auto", "laptop": "auto",
            "both_screens": "extend", "laptop_side": "right"}
CHOICES = {"both_screens": ("extend", "monitor-only", "mirror"),
           "laptop_side": ("right", "left", "above", "below")}
KNOWN = {"rdp": {"resolution"}, "monitor": {"resolution"}, "laptop": {"resolution"},
         "layout": {"both_screens", "laptop_side"}}
RES = re.compile(r"^(\d{3,5})x(\d{3,5})(?:@(\d+(?:\.\d+)?))?$")

DBUS = ("org.gnome.Mutter.DisplayConfig", "/org/gnome/Mutter/DisplayConfig",
        "org.gnome.Mutter.DisplayConfig")
CFG_TYPE = "(uua(iiduba(ssa{sv}))a{sv})"
TEMPORARY = 1
LOOPBACK = ("0100007F", "00000000000000000000000001000000")
# VESA DMT timings for sizes cvt would round (it pads widths to multiples of 8)
DMT = {(1366, 768): "85.5 1366 1436 1579 1792 768 771 774 798 +HSync +VSync",
       (1360, 768): "85.5 1360 1424 1536 1792 768 771 777 795 +HSync +VSync"}
NV_TARGET_DISPLAY, NV_STRING_DISPLAY_NAME_RANDR, NV_STRING_ADD_MODELINE = 8, 51, 10

mode_failed = set()   # (connector, width, height) the driver refused this session


# ---------- config ----------

def default_config_path():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "rdp-fit", "rdp-fit.conf")


def parse_res(value, allow_rate):
    """'auto', or (width, height, rate or None); None when VALUE doesn't parse."""
    v = value.strip().lower()
    if v == "auto":
        return "auto"
    m = RES.match(v)
    if not m or (m.group(3) and not allow_rate):
        return None
    return (int(m.group(1)), int(m.group(2)), float(m.group(3)) if m.group(3) else None)


def show_res(v):
    if v == "auto":
        return "auto"
    return f"{v[0]}x{v[1]}" + (f"@{v[2]:g}" if v[2] else "")


def load_config(path):
    """Return (settings, problems, found). Bad or missing values use the defaults."""
    problems = []
    cp = configparser.ConfigParser(inline_comment_prefixes=("#", ";"))
    found = False
    try:
        found = bool(cp.read(path))
    except configparser.Error as e:
        problems.append(f"can't parse {path}: {e}")
        cp = configparser.ConfigParser()
    for section in cp.sections():
        if section not in KNOWN:
            problems.append(f"unknown section [{section}]")
            continue
        for key in cp[section]:
            if key not in KNOWN[section]:
                problems.append(f"unknown setting [{section}] {key}")
    cfg = {}
    for section in ("rdp", "monitor", "laptop"):
        allow_rate = section != "rdp"
        raw = cp.get(section, "resolution", fallback=DEFAULTS[section])
        val = parse_res(raw, allow_rate)
        if val is None:
            problems.append(f"[{section}] resolution = {raw.strip()!r} is not "
                            f"WIDTHxHEIGHT{'[@HZ]' if allow_rate else ''} or auto; "
                            f"using {DEFAULTS[section]}")
            val = parse_res(DEFAULTS[section], allow_rate)
        cfg[section] = val
    for key, choices in CHOICES.items():
        raw = cp.get("layout", key, fallback=DEFAULTS[key]).strip().lower()
        if raw not in choices:
            problems.append(f"[layout] {key} = {raw!r} is not one of "
                            f"{', '.join(choices)}; using {DEFAULTS[key]}")
            raw = DEFAULTS[key]
        cfg[key] = raw
    return cfg, problems, found


def describe_config(cfg):
    return (f"rdp {show_res(cfg['rdp'])}, monitor {show_res(cfg['monitor'])}, "
            f"laptop {show_res(cfg['laptop'])}, both screens: {cfg['both_screens']}"
            + (f" (laptop {cfg['laptop_side']})" if cfg["both_screens"] == "extend" else ""))


def config_mtime(path):
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


# ---------- RDP clients, lid, suspend ----------

def rdp_clients(port):
    """Remote peers holding an ESTABLISHED TCP connection to local PORT."""
    peers = set()
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(path) as f:
                next(f)
                for line in f:
                    p = line.split()
                    local, remote, st = p[1], p[2], p[3]
                    if st != "01" or int(local.rsplit(":", 1)[1], 16) != port:
                        continue
                    addr = remote.rsplit(":", 1)[0]
                    if addr.endswith(LOOPBACK[0]) or addr == LOOPBACK[1]:
                        continue
                    peers.add(remote)
        except FileNotFoundError:
            pass
    return peers


def lid_closed():
    try:
        sysbus = Gio.bus_get_sync(Gio.BusType.SYSTEM)
        v = sysbus.call_sync("org.freedesktop.UPower", "/org/freedesktop/UPower",
                             "org.freedesktop.DBus.Properties", "Get",
                             GLib.Variant("(ss)", ("org.freedesktop.UPower", "LidIsClosed")),
                             None, 0, -1, None).unpack()[0]
        return bool(v)
    except DBusError:
        for p in glob.glob("/proc/acpi/button/lid/*/state"):
            with open(p) as f:
                if "closed" in f.read():
                    return True
        return False


def boot_drift():
    """Grows by the time spent suspended (CLOCK_MONOTONIC stops, BOOTTIME doesn't)."""
    return time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic()


# ---------- Mutter display config ----------

_bus = None


def session_bus():
    global _bus
    if _bus is None:
        _bus = Gio.bus_get_sync(Gio.BusType.SESSION)
    return _bus


def get_state():
    return session_bus().call_sync(*DBUS, "GetCurrentState", None, None, 0, -1, None).unpack()


def is_x11(state):
    return state[3].get("renderer") == "xrandr"


def read_screens(state=None):
    """{connector: {builtin, spec, modes: [(id, w, h, rate, props)], current}}."""
    state = state or get_state()
    out = {}
    for spec, modes, props in state[1]:
        ms = [(m[0], m[1], m[2], m[3], dict(m[6])) for m in modes]
        out[spec[0]] = {"builtin": bool(props.get("is-builtin")), "spec": tuple(spec), "modes": ms,
                        "current": next((m[0] for m in ms if m[4].get("is-current")), None)}
    return out


def current_layout(state=None):
    """Live layout as [x, y, scale, transform, primary, [[connector, mode_id]...]]."""
    _, monitors, logical, _ = state or get_state()
    cur = {}
    for spec, modes, _props in monitors:
        for m in modes:
            if m[6].get("is-current"):
                cur[spec[0]] = m[0]
    out = []
    for x, y, scale, tr, prim, specs, _props in logical:
        mons = [[s[0], cur[s[0]]] for s in specs if s[0] in cur]
        if mons:
            out.append([x, y, scale, tr, bool(prim), mons])
    return out


def same_layout(a, b):
    def norm(layout):
        return sorted((lm[0], lm[1], sorted(map(tuple, lm[5]))) for lm in layout)
    return norm(a) == norm(b)


def apply(layout):
    serial = get_state()[0]
    lms = [(int(x), int(y), float(scale), int(tr), bool(prim), [(c, mid, {}) for c, mid in mons])
           for x, y, scale, tr, prim, mons in layout]
    session_bus().call_sync(*DBUS, "ApplyMonitorsConfig",
                            GLib.Variant(CFG_TYPE, (serial, TEMPORARY, lms, {})),
                            None, 0, -1, None)


def fmt_mode(mid):
    """'2560x1080@179.997' -> '2560x1080@180Hz'."""
    size, _, rate = mid.partition("@")
    try:
        return f"{size}@{round(float(rate))}Hz"
    except ValueError:
        return size


def describe(layout):
    if not layout:
        return "nothing"
    text = " + ".join(f"{c} {fmt_mode(m)}" for lm in layout for c, m in lm[5])
    if len(layout) > 1:
        text += " (side by side)"
    elif len(layout[0][5]) > 1:
        text += " (mirrored)"
    return text


def set_layout(layout, why, quiet=False):
    """Apply LAYOUT unless it's live already. If GNOME refuses it, the first
    screen (the monitor when there is one) goes on alone."""
    if not layout:
        return
    if same_layout(current_layout(), layout):
        if not quiet:
            log.info(f"{why}: already {describe(layout)}")
        return
    try:
        apply(layout)
        log.info(f"{why}: {describe(layout)}")
    except DBusError as e:
        solo = [[0, 0, 1.0, 0, True, [layout[0][5][0]]]]
        apply(solo)
        log.warning(f"{why}: GNOME refused {describe(layout)} ({e.message}); {describe(solo)}")


# ---------- choosing modes and layouts (pure: no D-Bus, no X) ----------

def usable(modes):
    return [m for m in modes if not m[4].get("is-interlaced")]


def pick_mode(modes, size, rate=None):
    """Mode id of SIZE closest to RATE, or the fastest one; None if SIZE isn't offered."""
    cands = [m for m in usable(modes) if (m[1], m[2]) == tuple(size)]
    if not cands:
        return None
    if rate:
        return min(cands, key=lambda m: abs(m[3] - rate))[0]
    return max(cands, key=lambda m: m[3])[0]


def native_size(modes):
    pref = [m for m in modes if m[4].get("is-preferred")]
    if pref:
        return pref[0][1], pref[0][2]
    return max(((m[1], m[2]) for m in usable(modes)), key=lambda s: s[0] * s[1])


def has_size(screen, w, h):
    return any((m[1], m[2]) == (w, h) for m in screen["modes"])


def size_of(screen, mid):
    m = next(m for m in screen["modes"] if m[0] == mid)
    return m[1], m[2]


def score(s, w, h):
    return abs(s[0] - w) + abs(s[1] - h) + abs(s[0] / s[1] - w / h) * 1000


def split_screens(screens):
    ext = sorted(c for c, s in screens.items() if not s["builtin"])
    lap = sorted(c for c, s in screens.items() if s["builtin"])
    return ext, lap


def laptop_in_use(cfg, ext, lap, lid):
    """With no monitor the laptop panel is always used. With one, only when the
    lid is open and both_screens isn't monitor-only."""
    if not lap:
        return False
    return not ext or (not lid and cfg["both_screens"] != "monitor-only")


def rdp_screens(cfg, screens, lid):
    ext, lap = split_screens(screens)
    return ext + (lap[:1] if laptop_in_use(cfg, ext, lap, lid) else [])


def rdp_layout(cfg, screens, use):
    """USE mirrored at the RDP size, or the closest size they all share. With no
    shared size, the first screen (the monitor) alone."""
    w, h = cfg["rdp"][:2]
    use = [c for c in use if c in screens] or sorted(screens)
    if not use:
        return []
    common = set.intersection(*({(m[1], m[2]) for m in usable(screens[c]["modes"])} for c in use))
    if common:
        size = min(common, key=lambda s: score(s, w, h))
        return [[0, 0, 1.0, 0, True, [[c, pick_mode(screens[c]["modes"], size)] for c in use]]]
    first = use[0]
    size = min({(m[1], m[2]) for m in usable(screens[first]["modes"])}, key=lambda s: score(s, w, h))
    return [[0, 0, 1.0, 0, True, [[first, pick_mode(screens[first]["modes"], size)]]]]


def normal_layout(cfg, screens, lid):
    """The screens as the config sets them when no RDP layout is on."""
    ext, lap = split_screens(screens)

    def wanted(c):
        return cfg["laptop"] if screens[c]["builtin"] else cfg["monitor"]

    def mode_for(c):
        want = wanted(c)
        if want != "auto":
            mid = pick_mode(screens[c]["modes"], want[:2], want[2])
            if mid:
                return mid
            log.info(f"{c} doesn't offer {show_res(want)}; using its native size")
        return pick_mode(screens[c]["modes"], native_size(screens[c]["modes"]))

    if not ext:
        return [[0, 0, 1.0, 0, True, [[lap[0], mode_for(lap[0])]]]] if lap else []
    use_lap = laptop_in_use(cfg, ext, lap, lid)
    if use_lap and cfg["both_screens"] == "mirror":
        mirrored = mirror_layout(screens, ext + lap[:1], wanted)
        if mirrored:
            return mirrored
        log.info("mirror: the screens share no size; monitor only")
        use_lap = False
    out, x, tallest = [], 0, 0
    for i, c in enumerate(ext):
        mid = mode_for(c)
        mw, mh = size_of(screens[c], mid)
        out.append([x, 0, 1.0, 0, i == 0, [[c, mid]]])
        x, tallest = x + mw, max(tallest, mh)
    if use_lap:
        c = lap[0]
        mid = mode_for(c)
        lw, lh = size_of(screens[c], mid)
        side = cfg["laptop_side"]
        if side == "right":
            out.append([x, 0, 1.0, 0, False, [[c, mid]]])
        elif side == "below":
            out.append([0, tallest, 1.0, 0, False, [[c, mid]]])
        elif side == "left":
            for lm in out:
                lm[0] += lw
            out.append([0, 0, 1.0, 0, False, [[c, mid]]])
        else:  # above
            for lm in out:
                lm[1] += lh
            out.append([0, 0, 1.0, 0, False, [[c, mid]]])
    return out


def mirror_layout(screens, use, wanted):
    """Same picture on every screen in USE. Size: the first configured size all
    share (monitor before laptop), else the biggest of the shared sizes closest
    in shape to the monitor's own (so a 16:10 monitor isn't given 5:4)."""
    common = set.intersection(*({(m[1], m[2]) for m in usable(screens[c]["modes"])} for c in use))
    if not common:
        return None
    prefs = [native_size(screens[c]["modes"]) if wanted(c) == "auto" else tuple(wanted(c)[:2])
             for c in use]
    size = next((p for p in prefs if p in common), None)
    if size is None:
        shape = prefs[0][0] / prefs[0][1]
        off = {s: abs(s[0] / s[1] - shape) for s in common}
        near = [s for s in common if off[s] <= min(off.values()) + 0.1]
        size = max(near, key=lambda s: s[0] * s[1])
    out = []
    for c in use:
        want = wanted(c)
        rate = want[2] if want != "auto" and tuple(want[:2]) == size else None
        out.append([c, pick_mode(screens[c]["modes"], size, rate)])
    return [[0, 0, 1.0, 0, True, out]]


def what_changed(old, new):
    (old_specs, old_lid), (new_specs, new_lid) = old, new
    bits = [f"{s[0]} plugged in ({s[2] or s[1]})" for s in sorted(set(new_specs) - set(old_specs))]
    bits += [f"{s[0]} unplugged" for s in sorted(set(old_specs) - set(new_specs))]
    if old_lid != new_lid:
        bits.append("lid closed" if new_lid else "lid opened")
    return ", ".join(bits) or "screens changed"


# ---------- adding a missing mode (X11 only) ----------

def x_env():
    """DISPLAY/XAUTHORITY from the running gnome-shell, so a stale systemd
    environment can't point xrandr at the wrong X server."""
    env = dict(os.environ)
    uid = os.getuid()
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            if os.stat(f"/proc/{pid}").st_uid != uid:
                continue
            with open(f"/proc/{pid}/comm") as f:
                if f.read().strip() != "gnome-shell":
                    continue
            with open(f"/proc/{pid}/environ", "rb") as f:
                for kv in f.read().split(b"\0"):
                    k, _, v = kv.decode(errors="replace").partition("=")
                    if k in ("DISPLAY", "XAUTHORITY"):
                        env[k] = v
            break
        except OSError:
            continue
    return env


def xrandr(env, *args):
    # --current: never make the X server re-probe outputs; a probe makes
    # GNOME treat it as a hotplug and re-apply its saved layout.
    try:
        return subprocess.run(["xrandr", "--current", *args], env=env,
                              capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning(f"xrandr failed: {e}")
        return None


def output_block(xrandr_verbose, connector):
    """The lines of `xrandr --verbose` output that belong to CONNECTOR."""
    block, inside = [], False
    for line in xrandr_verbose.splitlines():
        if line and not line[0].isspace():
            if inside:
                break
            inside = line.startswith(connector + " ")
        elif inside:
            block.append(line)
    return block


def panel_timing_from(block, w, h):
    """Clone the nearest same-height mode of a laptop panel with the exact width
    (panels scale any mode up to native, so the timings carry over)."""
    best, i = None, 0
    while i < len(block):
        line = block[i]
        if "MHz" in line and i + 2 < len(block):
            head, hl, vl = line.split(), block[i + 1].split(), block[i + 2].split()
            try:
                clock = head[2].removesuffix("MHz")
                hd, hs, he, ht = int(hl[2]), int(hl[4]), int(hl[6]), int(hl[8])
                vd, vs, ve, vt = int(vl[2]), int(vl[4]), int(vl[6]), int(vl[8])
                flags = [x for x in head[3:] if x.endswith("Sync")]
                if vd == h and hd >= w and hs >= w and (best is None or hd < best[0]):
                    best = (hd, f"{clock} {w} {hs} {he} {ht} {vd} {vs} {ve} {vt} {' '.join(flags)}")
            except (IndexError, ValueError):
                pass
            i += 3
            continue
        i += 1
    return best[1] if best else None


def standard_timing(w, h):
    if (w, h) in DMT:
        return DMT[(w, h)]
    try:
        line = next(ln for ln in subprocess.run(["cvt", str(w), str(h), "60"], capture_output=True,
                                                text=True, timeout=10).stdout.splitlines()
                    if ln.startswith("Modeline"))
    except (OSError, subprocess.TimeoutExpired, StopIteration):
        return None
    f = line.split()[2:]
    if int(f[2]) < w:  # width rounded beyond the sync start: unusable
        return None
    f[1] = str(w)
    return " ".join(f)


def edid_range_from(block):
    """(vmin Hz, vmax Hz, hmin kHz, hmax kHz, max pixel clock MHz) from the EDID
    range-limits descriptor in an output's `xrandr --verbose` block, or None."""
    hexs, in_edid = [], False
    for line in block:
        s = line.strip()
        if s == "EDID:":
            in_edid = True
        elif in_edid:
            if s and all(ch in "0123456789abcdef" for ch in s):
                hexs.append(s)
            else:
                break
    try:
        edid = bytes.fromhex("".join(hexs))
    except ValueError:
        return None
    for off in (54, 72, 90, 108):
        d = edid[off:off + 18]
        if len(d) == 18 and d[:3] == b"\0\0\0" and d[3] == 0xFD:
            fl = d[4]
            return (d[5] + (255 if fl & 1 else 0), d[6] + (255 if fl & 2 else 0),
                    d[7] + (255 if fl & 4 else 0), d[8] + (255 if fl & 8 else 0), d[9] * 10)
    return None


def fit_to_range(timing, rng):
    """Re-time a modeline at the lowest common refresh rate the EDID range
    accepts (same blanking, faster pixel clock). None if none fits."""
    f = timing.split()
    pclk, ht, vt = float(f[0]), int(f[4]), int(f[8])
    if not rng:
        return timing
    vmin, vmax, hmin, hmax, pmax = rng
    for hz in (60, 75, 85, 100, 120, 144):
        clock = pclk if hz == 60 else round(ht * vt * hz / 1e6, 2)
        hfreq, vfreq = clock * 1000 / ht, clock * 1e6 / (ht * vt)
        if hmin <= hfreq <= hmax and vmin <= vfreq <= vmax and (not pmax or clock <= pmax):
            return " ".join([f"{clock:g}", *f[1:]])
    return None


def nv_add_mode(env, connector, w, h, timing):
    """Add a modeline to an NVIDIA output through NV-CONTROL, in a child process
    so an X connection error can't take the watcher down."""
    try:
        r = subprocess.run([sys.executable, "-I", os.path.abspath(__file__), "--nv-add",
                            connector, f'"{w}x{h}" {timing}'],
                           env=env, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning(f"NV-CONTROL helper failed: {e}")
        return False
    return r.returncode == 0


def nv_add_main(connector, modeline):
    """--nv-add CONNECTOR MODELINE: exit 0 added, 1 refused, 2 no such output, 3 no NV-CONTROL."""
    import ctypes
    try:
        x11 = ctypes.CDLL("libX11.so.6")
        nv = ctypes.CDLL("libXNVCtrl.so.0")
    except OSError:
        return 3
    vp, ci, cu = ctypes.c_void_p, ctypes.c_int, ctypes.c_uint
    x11.XOpenDisplay.restype, x11.XOpenDisplay.argtypes = vp, [ctypes.c_char_p]
    x11.XSync.argtypes, x11.XFree.argtypes, x11.XCloseDisplay.argtypes = [vp, ci], [vp], [vp]
    nv.XNVCTRLQueryTargetStringAttribute.argtypes = [vp, ci, ci, cu, cu, ctypes.POINTER(vp)]
    nv.XNVCTRLSetTargetStringAttribute.argtypes = [vp, ci, ci, cu, cu, ctypes.c_char_p]
    errors = []
    handler = ctypes.CFUNCTYPE(ci, vp, vp)(lambda _d, _e: errors.append(1) or 0)
    x11.XSetErrorHandler(handler)
    d = x11.XOpenDisplay(None)
    if not d:
        return 3
    target = None
    for tid in range(32):
        p = vp()
        if nv.XNVCTRLQueryTargetStringAttribute(d, NV_TARGET_DISPLAY, tid, 0,
                                                NV_STRING_DISPLAY_NAME_RANDR, ctypes.byref(p)) and p.value:
            name = ctypes.string_at(p.value).decode(errors="replace")
            x11.XFree(p)
            if name == connector:
                target = tid
                break
    if target is None:
        x11.XCloseDisplay(d)
        return 2
    errors.clear()
    ok = nv.XNVCTRLSetTargetStringAttribute(d, NV_TARGET_DISPLAY, target, 0,
                                            NV_STRING_ADD_MODELINE, modeline.encode())
    x11.XSync(d, 0)
    x11.XCloseDisplay(d)
    return 0 if ok and not errors else 1


def nudge_gnome(env):
    """GNOME on X11 re-reads the mode list only when the screen changes. Grow
    the framebuffer by one pixel and put it back: nothing visible moves."""
    r = xrandr(env)
    try:
        head = r.stdout.split("current ", 1)[1].split(",", 1)[0].split(" x ")
        w, h = int(head[0]), int(head[1])
    except (AttributeError, IndexError, ValueError):
        return
    xrandr(env, "--fb", f"{w + 1}x{h}")
    time.sleep(0.3)
    xrandr(env, "--fb", f"{w}x{h}")


def ensure_modes(screens, use, w, h):
    """Add WxH to every screen in USE that lacks it (X11 only)."""
    todo = [c for c in use if c in screens and (c, w, h) not in mode_failed
            and not has_size(screens[c], w, h)]
    if not todo:
        return
    env = x_env()
    if not env.get("DISPLAY"):
        return
    verbose = xrandr(env, "--verbose")
    blocks = {c: output_block(verbose.stdout if verbose else "", c) for c in todo}
    via_nv = False
    for c in todo:
        timing = ((panel_timing_from(blocks[c], w, h) if screens[c]["builtin"] else None)
                  or standard_timing(w, h))
        if not timing:
            mode_failed.add((c, w, h))
            continue
        f = timing.split()
        name = f"{w}x{h}_{f[0].replace('.', '_')}"
        xrandr(env, "--newmode", name, *f)  # fails harmlessly if it exists
        r = xrandr(env, "--addmode", c, name)
        if r and r.returncode == 0:
            log.info(f"added {w}x{h} to {c} with xrandr")
            continue
        nv_timing = fit_to_range(timing, edid_range_from(blocks[c]))
        if nv_timing and nv_add_mode(env, c, w, h, nv_timing):
            via_nv = True
            nf = nv_timing.split()
            hz = float(nf[0]) * 1e6 / (int(nf[4]) * int(nf[8]))
            log.info(f"added {w}x{h}@{hz:.0f} to {c} through NV-CONTROL")
            continue
        mode_failed.add((c, w, h))
        log.warning(f"the driver refused {w}x{h} on {c}; using the closest shared size")
    if via_nv:
        nudge_gnome(env)
    for _ in range(6):  # give GNOME a moment to see the new modes
        time.sleep(0.5)
        now = read_screens()
        if all((c, w, h) in mode_failed or has_size(now[c], w, h) for c in todo if c in now):
            break


# ---------- actions ----------

def apply_rdp(cfg, why, quiet=False):
    state = get_state()
    screens, lid = read_screens(state), lid_closed()
    use = rdp_screens(cfg, screens, lid)
    w, h = cfg["rdp"][:2]
    if is_x11(state) and any(not has_size(screens[c], w, h) for c in use):
        ensure_modes(screens, use, w, h)
        screens = read_screens()
    set_layout(rdp_layout(cfg, screens, use), why, quiet)


def apply_normal(cfg, why):
    layout = normal_layout(cfg, read_screens(), lid_closed())
    set_layout(layout, why)
    return layout


def dry_run(cfg, path, found, port):
    state = get_state()
    screens, lid = read_screens(state), lid_closed()
    print(f"rdp-fit {__version__}")
    print(f"config:   {path}{'' if found else '  (not found: defaults)'}")
    print(f"settings: {describe_config(cfg)}")
    print(f"session:  {'X11' if is_x11(state) else 'not X11 (modes cannot be added)'}, "
          f"lid {'closed' if lid else 'open'}, RDP clients on port {port}: {len(rdp_clients(port))}")
    print("screens:")
    for c, s in sorted(screens.items(), key=lambda kv: (kv[1]["builtin"], kv[0])):
        nw, nh = native_size(s["modes"])
        cur = fmt_mode(s["current"]) if s["current"] else "off"
        print(f"  {c:<10} {'built-in' if s['builtin'] else 'external':<8}  now {cur:<16} "
              f"native {nw}x{nh}, {len(s['modes'])} modes")
    print(f"without RDP it sets: {describe(normal_layout(cfg, screens, lid))}")
    if cfg["rdp"] == "auto":
        print("with RDP it sets:    nothing ([rdp] resolution = auto)")
    else:
        w, h = cfg["rdp"][:2]
        use = rdp_screens(cfg, screens, lid)
        missing = [c for c in use if not has_size(screens[c], w, h)]
        note = f"  (would first add {w}x{h} to {', '.join(missing)})" if missing else ""
        print(f"with RDP it sets:    {describe(rdp_layout(cfg, screens, use))}{note}")
    return 0


def run(path, port):
    cfg, problems, found = load_config(path)
    cfg_seen = config_mtime(path)
    log.info(f"rdp-fit {__version__}: watching port {port}; {describe_config(cfg)}")
    if not found:
        log.info(f"{path} not found; using defaults")
    for p in problems:
        log.warning(f"config: {p}")
    rdp_on = False
    seen = CONNECT_AFTER if rdp_clients(port) else 0  # a client already on (restart mid-session)
    gone = 0
    pending = "start"         # an event that still needs the configured layout
    sig, stable = None, 0     # connected screens + lid, and how many checks it has held
    drift = boot_drift()
    last_keep = 0.0
    settled, settle_until = None, 0.0
    last_err = None

    def stop(*_):
        if rdp_on:
            try:
                apply_normal(cfg, "rdp-fit stopping")
            except Exception as e:  # the session may already be gone at logout
                log.warning(f"switching back at stop failed: {e}")
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while True:
        if rdp_clients(port):
            seen, gone = seen + 1, 0
        else:
            seen, gone = 0, gone + 1
        now = time.monotonic()
        try:
            m = config_mtime(path)
            if m != cfg_seen:
                cfg_seen = m
                cfg, problems, _ = load_config(path)
                log.info(f"config changed: {describe_config(cfg)}")
                for p in problems:
                    log.warning(f"config: {p}")
                pending = "config changed"
            d = boot_drift()
            if d - drift > 3:
                pending = "resumed from suspend"
            drift = d
            s = (tuple(sorted(scr["spec"] for scr in read_screens().values())), lid_closed())
            if s != sig:
                if sig is not None:
                    pending = what_changed(sig, s)
                sig, stable = s, 0
            else:
                stable += 1

            rdp_wanted = cfg["rdp"] != "auto"
            if not rdp_on and rdp_wanted and seen >= CONNECT_AFTER:
                rdp_on, pending, settled = True, None, None
                apply_rdp(cfg, "RDP client connected")
                last_keep = now
            elif rdp_on and (gone >= DISCONNECT_AFTER or not rdp_wanted):
                rdp_on = False
                if gone >= DISCONNECT_AFTER:
                    pending = "RDP client gone"
            elif rdp_on and (pending or now - last_keep >= REASSERT_EVERY):
                apply_rdp(cfg, f"RDP ({pending})" if pending else "RDP", quiet=not pending)
                pending, last_keep = None, now

            if not rdp_on:
                if pending:
                    if stable >= 1:  # wait one check so GNOME finishes its own re-layout
                        settled = apply_normal(cfg, pending)
                        pending, settle_until = None, now + SETTLE
                elif settled and now < settle_until:
                    if not same_layout(current_layout(), settled):
                        set_layout(settled, "GNOME re-laid out the screens; put back")
                else:
                    settled = None
            last_err = None
        except DBusError as e:  # GNOME busy or restarting: try again next round
            msg = f"display call failed: {e.message}"
            if msg != last_err:
                log.warning(msg)
            last_err = msg
        except Exception as e:  # a bug: say so once, keep watching
            msg = f"error: {type(e).__name__}: {e}"
            if msg != last_err:
                log.exception(msg)
            last_err = msg
        time.sleep(POLL)


# ---------- command line ----------

class _Formatter(logging.Formatter):
    def format(self, record):
        text = super().format(record)
        return text if record.levelno < logging.WARNING else f"{record.levelname.lower()}: {text}"


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 3 and argv[0] == "--nv-add":  # internal helper, see nv_add_mode()
        return nv_add_main(argv[1], argv[2])
    p = argparse.ArgumentParser(
        prog="rdp-fit",
        description="Fit your screens to an RDP client while GNOME Remote Desktop shares them, "
                    "and keep monitor and laptop resolutions as configured.")
    p.add_argument("-c", "--config", metavar="PATH",
                   default=os.environ.get("RDP_FIT_CONFIG") or default_config_path(),
                   help="config file (default: $RDP_FIT_CONFIG or %(default)s)")
    p.add_argument("-p", "--port", type=int, metavar="PORT",
                   default=int(os.environ.get("RDP_FIT_PORT", DEFAULT_PORT)),
                   help="RDP port to watch (default: $RDP_FIT_PORT or %(default)s)")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="show the screens and what rdp-fit would set, then exit; changes nothing")
    mode.add_argument("--check-config", action="store_true",
                      help="check the config file and exit (status 1 if it has problems)")
    p.add_argument("-v", "--verbose", action="store_true", help="log more detail")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = p.parse_args(argv)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_Formatter("%(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.DEBUG if args.verbose else logging.INFO)

    if args.check_config:
        cfg, problems, found = load_config(args.config)
        print(f"{args.config}: {'found' if found else 'not found, defaults used'}")
        print(f"settings: {describe_config(cfg)}")
        for prob in problems:
            print(f"problem: {prob}")
        return 1 if problems else 0
    if Gio is None:
        log.error("PyGObject is required (Debian/Ubuntu: sudo apt install python3-gi)")
        return 2
    try:
        if args.dry_run:
            cfg, problems, found = load_config(args.config)
            for prob in problems:
                print(f"problem: {prob}")
            return dry_run(cfg, args.config, found, args.port)
        return run(args.config, args.port)
    except DBusError as e:
        log.error(f"can't reach GNOME's display settings over D-Bus: {e.message}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
