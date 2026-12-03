"""Tests for rdp-fit's decision logic. No display, D-Bus or PyGObject needed."""
import importlib.util
import logging
import os
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("rdp_fit", os.path.join(HERE, "..", "rdp_fit.py"))
rf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rf)
logging.getLogger("rdp-fit").addHandler(logging.NullHandler())
logging.getLogger("rdp-fit").propagate = False


def screen(connector, builtin, sizes, native, name="Screen"):
    """A fake Mutter monitor. SIZES: {(w, h): [rates]}, the first rate of NATIVE is preferred."""
    modes = [(f"{w}x{h}@{r:.3f}", w, h, r, {"is-preferred": (w, h) == native and r == rates[0]})
             for (w, h), rates in sizes.items() for r in rates]
    return {"builtin": builtin, "spec": (connector, "XXX", name, "0"), "modes": modes, "current": None}


ULTRAWIDE = screen("HDMI-0", False, {
    (2560, 1080): [60.0, 120.0, 144.0, 179.997], (1920, 1080): [60.0, 119.88],
    (1600, 900): [60.0], (1440, 810): [60.0], (1366, 768): [74.999], (1280, 720): [60.0],
}, (2560, 1080), "Ultrawide 30")
LAPTOP = screen("eDP-1", True, {
    (1920, 1080): [60.03], (1600, 900): [60.03], (1440, 810): [60.03], (1368, 768): [60.03],
    (1366, 768): [60.03], (1280, 1024): [60.03], (1280, 800): [60.03], (1280, 720): [60.03],
}, (1920, 1080), "Built-in display")
OFFICE = screen("HDMI-0", False, {
    (1440, 900): [59.887, 75.0], (1280, 1024): [60.02, 75.02], (1280, 800): [59.81],
    (1024, 768): [60.0],
}, (1440, 900), "Office 19")

CONF = """
[rdp]
resolution = {rdp}
[monitor]
resolution = {monitor}
[laptop]
resolution = {laptop}
[layout]
both_screens = {both}
laptop_side = {side}
"""


def config(rdp="1366x768", monitor="2560x1080", laptop="1920x1080", both="extend", side="right", text=None):
    with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as f:
        f.write(text if text is not None else
                CONF.format(rdp=rdp, monitor=monitor, laptop=laptop, both=both, side=side))
    try:
        return rf.load_config(f.name)
    finally:
        os.unlink(f.name)


def cfg(**kw):
    settings, problems, _ = config(**kw)
    assert not problems, problems
    return settings


def flat(layout):
    """[(x, y, primary, [(connector, mode)])] for easy comparison."""
    return [(lm[0], lm[1], lm[4], [tuple(m) for m in lm[5]]) for lm in layout]


class ConfigTests(unittest.TestCase):
    def test_parse_resolution(self):
        self.assertEqual(rf.parse_res("1366x768", False), (1366, 768, None))
        self.assertEqual(rf.parse_res(" 2560X1080@60 ", True), (2560, 1080, 60.0))
        self.assertEqual(rf.parse_res("AUTO", True), "auto")
        self.assertIsNone(rf.parse_res("2560x1080@60", False))  # [rdp] takes no rate
        self.assertIsNone(rf.parse_res("1366*768", True))
        self.assertIsNone(rf.parse_res("", True))

    def test_valid_file(self):
        settings, problems, found = config()
        self.assertTrue(found)
        self.assertEqual(problems, [])
        self.assertEqual(settings["monitor"], (2560, 1080, None))
        self.assertEqual(settings["both_screens"], "extend")

    def test_example_file_is_valid(self):
        settings, problems, found = rf.load_config(os.path.join(HERE, "..", "rdp-fit.conf.example"))
        self.assertTrue(found)
        self.assertEqual(problems, [])
        self.assertEqual(settings["rdp"], (1366, 768, None))

    def test_bad_values_fall_back_with_problems(self):
        settings, problems, _ = config(rdp="big", monitor="1366*768", both="sidebyside", side="up")
        self.assertEqual(settings["rdp"], (1366, 768, None))
        self.assertEqual(settings["monitor"], "auto")
        self.assertEqual(settings["both_screens"], "extend")
        self.assertEqual(settings["laptop_side"], "right")
        self.assertEqual(len(problems), 4)

    def test_unknown_keys_are_reported(self):
        _, problems, _ = config(text="[rdp]\nresolutoin = 1366x768\n[colour]\nx = 1\n")
        self.assertIn("unknown setting [rdp] resolutoin", problems)
        self.assertIn("unknown section [colour]", problems)

    def test_missing_file_uses_defaults(self):
        settings, problems, found = rf.load_config("/nonexistent/rdp-fit.conf")
        self.assertFalse(found)
        self.assertEqual(problems, [])
        self.assertEqual(settings["monitor"], "auto")

    def test_inline_comments(self):
        settings, problems, _ = config(text="[monitor]\nresolution = 1920x1080  # office\n")
        self.assertEqual(problems, [])
        self.assertEqual(settings["monitor"], (1920, 1080, None))


class NormalLayoutTests(unittest.TestCase):
    def both(self):
        return {"HDMI-0": ULTRAWIDE, "eDP-1": LAPTOP}

    def test_lid_closed_monitor_only_fastest_rate(self):
        layout = rf.normal_layout(cfg(), self.both(), lid=True)
        self.assertEqual(flat(layout), [(0, 0, True, [("HDMI-0", "2560x1080@179.997")])])

    def test_pinned_rate(self):
        layout = rf.normal_layout(cfg(monitor="2560x1080@60"), self.both(), lid=True)
        self.assertEqual(layout[0][5][0][1], "2560x1080@60.000")

    def test_extend_sides(self):
        expect = {"right": [(0, 0), (2560, 0)], "left": [(1920, 0), (0, 0)],
                  "above": [(0, 1080), (0, 0)], "below": [(0, 0), (0, 1080)]}
        for side, positions in expect.items():
            with self.subTest(side=side):
                layout = rf.normal_layout(cfg(side=side), self.both(), lid=False)
                self.assertEqual([(lm[0], lm[1]) for lm in layout], positions)
                self.assertTrue(layout[0][4])           # the monitor is primary
                self.assertEqual(layout[0][5][0][0], "HDMI-0")
                self.assertEqual(layout[1][5][0], ["eDP-1", "1920x1080@60.030"])

    def test_monitor_only(self):
        layout = rf.normal_layout(cfg(both="monitor-only"), self.both(), lid=False)
        self.assertEqual([c for lm in layout for c, _ in lm[5]], ["HDMI-0"])

    def test_mirror_picks_biggest_shared_size(self):
        layout = rf.normal_layout(cfg(both="mirror"), self.both(), lid=False)
        self.assertEqual(flat(layout), [(0, 0, True, [("HDMI-0", "1920x1080@119.880"),
                                                      ("eDP-1", "1920x1080@60.030")])])

    def test_mirror_keeps_monitor_shape(self):
        # the office monitor is 16:10: 1280x800 beats the larger but 5:4 1280x1024
        layout = rf.normal_layout(cfg(monitor="auto", both="mirror"),
                                  {"HDMI-0": OFFICE, "eDP-1": LAPTOP}, lid=False)
        self.assertEqual({m.split("@")[0] for _, m in layout[0][5]}, {"1280x800"})

    def test_other_monitor_falls_back_to_native(self):
        layout = rf.normal_layout(cfg(), {"HDMI-0": OFFICE, "eDP-1": LAPTOP}, lid=True)
        self.assertEqual(flat(layout), [(0, 0, True, [("HDMI-0", "1440x900@75.000")])])

    def test_laptop_alone(self):
        layout = rf.normal_layout(cfg(), {"eDP-1": LAPTOP}, lid=False)
        self.assertEqual(flat(layout), [(0, 0, True, [("eDP-1", "1920x1080@60.030")])])

    def test_laptop_alone_even_with_lid_closed(self):
        layout = rf.normal_layout(cfg(), {"eDP-1": LAPTOP}, lid=True)
        self.assertEqual(len(layout), 1)

    def test_all_auto(self):
        layout = rf.normal_layout(cfg(monitor="auto", laptop="auto"), self.both(), lid=False)
        self.assertEqual([m for lm in layout for _, m in lm[5]],
                         ["2560x1080@179.997", "1920x1080@60.030"])

    def test_no_screens(self):
        self.assertEqual(rf.normal_layout(cfg(), {}, lid=False), [])


class RdpLayoutTests(unittest.TestCase):
    def test_screens_used(self):
        both = {"HDMI-0": ULTRAWIDE, "eDP-1": LAPTOP}
        self.assertEqual(rf.rdp_screens(cfg(), both, lid=True), ["HDMI-0"])
        self.assertEqual(rf.rdp_screens(cfg(), both, lid=False), ["HDMI-0", "eDP-1"])
        self.assertEqual(rf.rdp_screens(cfg(both="monitor-only"), both, lid=False), ["HDMI-0"])
        self.assertEqual(rf.rdp_screens(cfg(), {"eDP-1": LAPTOP}, lid=True), ["eDP-1"])

    def test_exact_size_mirrored(self):
        both = {"HDMI-0": ULTRAWIDE, "eDP-1": LAPTOP}
        layout = rf.rdp_layout(cfg(), both, ["HDMI-0", "eDP-1"])
        self.assertEqual(flat(layout), [(0, 0, True, [("HDMI-0", "1366x768@74.999"),
                                                      ("eDP-1", "1366x768@60.030")])])

    def test_closest_shared_size(self):
        settings = cfg(rdp="1360x768")
        layout = rf.rdp_layout(settings, {"HDMI-0": ULTRAWIDE}, ["HDMI-0"])
        self.assertEqual(layout[0][5][0][1], "1366x768@74.999")

    def test_no_shared_size_monitor_wins(self):
        odd = screen("eDP-1", True, {(800, 600): [60.0]}, (800, 600))
        layout = rf.rdp_layout(cfg(), {"HDMI-0": ULTRAWIDE, "eDP-1": odd}, ["HDMI-0", "eDP-1"])
        self.assertEqual(flat(layout), [(0, 0, True, [("HDMI-0", "1366x768@74.999")])])


class TimingTests(unittest.TestCase):
    def test_fit_to_range_raises_refresh(self):
        timing = rf.standard_timing(1366, 768)
        fitted = rf.fit_to_range(timing, (48, 180, 56, 245, 600))
        self.assertEqual(fitted.split()[0], "107.25")  # 75 Hz, 59.85 kHz
        self.assertEqual(fitted.split()[1:], timing.split()[1:])

    def test_fit_to_range_keeps_60_when_it_fits(self):
        timing = rf.standard_timing(1366, 768)
        self.assertEqual(rf.fit_to_range(timing, (48, 75, 30, 83, 170)), timing)
        self.assertEqual(rf.fit_to_range(timing, None), timing)

    def test_fit_to_range_impossible(self):
        self.assertIsNone(rf.fit_to_range(rf.standard_timing(1366, 768), (48, 60, 200, 245, 600)))

    def test_edid_range_from_xrandr(self):
        edid = bytearray(128)
        edid[0:8] = bytes.fromhex("00ffffffffffff00")
        edid[72:90] = bytes([0, 0, 0, 0xFD, 0, 48, 180, 56, 245, 60, 0, 10, 32, 32, 32, 32, 32, 32])
        hexs = edid.hex()
        verbose = ("Screen 0: minimum 8 x 8, current 2560 x 1080, maximum 32767 x 32767\n"
                   "HDMI-0 connected primary 2560x1080+0+0 (0x1) normal\n"
                   "\tEDID: \n" + "".join(f"\t\t{hexs[i:i + 32]}\n" for i in range(0, len(hexs), 32)) +
                   "\tBorderDimensions: 4 \n"
                   "eDP-1 connected (normal left inverted right x axis y axis)\n")
        block = rf.output_block(verbose, "HDMI-0")
        self.assertEqual(rf.edid_range_from(block), (48, 180, 56, 245, 600))
        self.assertIsNone(rf.edid_range_from(rf.output_block(verbose, "eDP-1")))

    def test_panel_timing_clones_same_height_mode(self):
        block = ["  1368x768 (0x1a3) 85.250MHz -HSync +VSync",
                 "        h: width  1368 start 1440 end 1576 total 1784 skew    0 clock  47.79KHz",
                 "        v: height  768 start  771 end  781 total  798           clock  59.88Hz"]
        self.assertEqual(rf.panel_timing_from(block, 1366, 768),
                         "85.250 1366 1440 1576 1784 768 771 781 798 -HSync +VSync")


class MiscTests(unittest.TestCase):
    def test_describe(self):
        self.assertEqual(rf.describe([[0, 0, 1.0, 0, True, [["HDMI-0", "2560x1080@179.997"]]]]),
                         "HDMI-0 2560x1080@180Hz")
        self.assertEqual(rf.describe([[0, 0, 1.0, 0, True, [["A", "1x1@60"], ["B", "1x1@60"]]]]),
                         "A 1x1@60Hz + B 1x1@60Hz (mirrored)")
        self.assertEqual(rf.describe([]), "nothing")

    def test_same_layout_ignores_order(self):
        a = [[0, 0, 1.0, 0, True, [["A", "m1"], ["B", "m2"]]]]
        b = [[0, 0, 1.0, 0, True, [["B", "m2"], ["A", "m1"]]]]
        self.assertTrue(rf.same_layout(a, b))
        self.assertFalse(rf.same_layout(a, [[0, 0, 1.0, 0, True, [["A", "m9"], ["B", "m2"]]]]))

    def test_what_changed(self):
        old = ((("eDP-1", "XXX", "Built-in display", "0"),), True)
        new = ((("HDMI-0", "XXX", "Office 19", "0"), ("eDP-1", "XXX", "Built-in display", "0")), False)
        self.assertEqual(rf.what_changed(old, new), "HDMI-0 plugged in (Office 19), lid opened")
        self.assertEqual(rf.what_changed(new, old), "HDMI-0 unplugged, lid closed")

    def test_rdp_clients_parses_proc(self):
        self.assertIsInstance(rf.rdp_clients(3389), set)


if __name__ == "__main__":
    unittest.main()
