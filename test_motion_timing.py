"""Deterministic timing checks. No Tk windows or actual Windows API calls."""
import ctypes
import math
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import motion_timing as timing


class SpringTests(unittest.TestCase):
    def test_showcase_solution_is_independent_of_refresh_rate(self):
        for hz in (60, 120, 200, 240):
            with self.subTest(hz=hz):
                spring = timing.Spring(0., 100.)
                for _ in range(hz//10):
                    spring.advance(1/hz, 1/hz)
                self.assertAlmostEqual(spring.value, 71.6077663845)
                self.assertAlmostEqual(spring.velocity, 605.7046033716)
                path = [spring.advance(1/hz, 1/hz) for _ in range(hz//2)]
                self.assertTrue(101 < max(path) < 101.2)
                self.assertTrue(spring.done)
                self.assertEqual((spring.value, spring.velocity), (100., 0.))

    def test_blocked_layout_and_stalls_do_not_create_a_backlog(self):
        spring = timing.Spring(0., 100.)
        self.assertEqual(spring.advance(0, 1/60), 0.)
        self.assertAlmostEqual(spring.advance(.115, 1/60), 5.3515294452)
        self.assertAlmostEqual(spring.advance(.085, 1/60), 32.3009916873)
        self.assertEqual(spring.advance(.22, 1/60), 100.)
        self.assertTrue(spring.done)
        self.assertEqual(timing.Spring(1., 10.).advance(.81, 1/60), 10.)
        self.assertLess(timing.Spring(0., 100.).advance(.2, 1/240), .5)

    def test_reversal_keeps_subpixel_position_and_velocity_even_at_target(self):
        old = timing.Spring(0., 310.)
        for _ in range(6):
            old.advance(.01, .01)
        reverse = timing.Spring(round(old.value), 0., previous=old)
        self.assertEqual((reverse.value, reverse.velocity), (old.value, old.velocity))
        self.assertGreater(reverse.advance(.001, .01), old.value)
        for _ in range(70):
            reverse.advance(.01, .01)
        self.assertEqual((reverse.value, reverse.velocity), (0., 0.))
        crossing = timing.Spring(old.value, old.value, previous=old)
        self.assertFalse(crossing.done)
        self.assertGreater(crossing.advance(.005, .01), old.value)
        self.assertTrue(timing.Spring(2, 0, previous=timing.Spring(0, 2)).done)

    def test_simultaneous_axes_share_one_sample_and_settle_together(self):
        route = timing.Spring((0., 250.), (500., 0.), frequency=3.55, damping=.86, precision=.05)
        for _ in range(9):
            x, y = route.advance(.006, .006)
            self.assertAlmostEqual(x + 2*y, 500.)
        new = timing.Spring((0., 0.), (800., 30.), previous=route)
        self.assertEqual(new.value, route.value)
        self.assertEqual(new.velocity, route.velocity)
        for _ in range(150):
            new.advance(.006, .006)
        self.assertEqual(new.value, (800., 30.))
        self.assertEqual(new.velocity, (0., 0.))

    def test_near_critical_and_overdamped_motion_are_stable(self):
        for damping in (.999999, 1., 1.000001, 1.4):
            spring = timing.Spring(0., 1., damping=damping, precision=.00001)
            points = [spring.advance(.01, .01) for _ in range(200)]
            self.assertEqual(points, sorted(points))
            self.assertEqual(points[-1], 1.)
        for args in (dict(frequency=0), dict(damping=math.inf), dict(precision=math.nan)):
            with self.assertRaises(ValueError):
                timing.Spring(0., 1., **args)
        for start, end in ((0, (1,)), ((0, 1), (1,)), ((), ()), (math.nan, 1)):
            with self.assertRaises(ValueError):
                timing.Spring(start, end)


class FramePacerTests(unittest.TestCase):
    def test_sustained_paint_load_does_not_oscillate_between_rates(self):
        for hz, cost, stride in ((200, .006, 2), (240, .006, 2), (240, .009, 3)):
            pacer = timing.FramePacer()
            pacer.reset(hz)
            now = 0.
            for i in range(250):
                now += pacer.delay_ms(now)/1000 + .0007
                pacer.tick(now)
                now += cost
                if i >= 4:
                    self.assertEqual(pacer.stride, stride)
            for _ in range(250):
                now += pacer.delay_ms(now)/1000 + .0005
                pacer.tick(now)
                now += .0005
            self.assertEqual(pacer.stride, 1)

    def test_fractional_millisecond_budget_includes_render_time(self):
        pacer = timing.FramePacer()
        for hz in (60, 75, 144, 165, 200, 240):
            pacer.reset(hz)
            now = 0.
            for i in range(hz):
                delay = pacer.delay_ms(now)
                self.assertGreaterEqual(delay, 1)
                now += delay/1000
                pacer.tick(now)
                self.assertAlmostEqual(now, (i+1)/hz, delta=.00051)
                now += .00075
            self.assertEqual(pacer.stride, 1)

    def test_stall_is_skipped_and_only_sustained_load_changes_stride(self):
        pacer = timing.FramePacer()
        pacer.reset(240)
        pacer.tick(1.)
        pacer.tick(1.1)
        self.assertEqual(pacer.delay_ms(1.1), 4)
        self.assertEqual(pacer.stride, 1)
        now = 1.1
        for _ in range(2):
            now += 1/240
            pacer.tick(now)
        for _ in range(3):
            now += 1/60
            pacer.tick(now)
        self.assertEqual(pacer.stride, 4)
        for _ in range(200):
            now += pacer.period
            pacer.tick(now)
        self.assertEqual(pacer.stride, 1)
        self.assertEqual(pacer.delay_ms(now+.4), 4)
        pacer.reset(200)
        self.assertEqual(pacer.delay_ms(now), 5)
        pacer.reset(1)
        self.assertEqual(pacer.delay_ms(now), 17)


class WindowsDisplayTests(unittest.TestCase):
    def display(self, build=19041):
        self.user, self.timer = Mock(), Mock()
        self.timer.timeBeginPeriod.return_value = 0
        with patch.object(ctypes, "WinDLL", create=True, side_effect=[self.user, self.timer]), \
                patch.object(sys, "getwindowsversion", create=True, return_value=SimpleNamespace(build=build)):
            return timing.WindowsDisplay()

    @unittest.skipUnless(sys.platform == "win32", "Windows structure packing")
    def test_wide_display_struct_layout(self):
        self.assertEqual(ctypes.sizeof(timing._MonitorInfo), 104)
        self.assertEqual(ctypes.sizeof(timing._DisplayMode), 220)
        self.assertEqual(timing._DisplayMode.dmDisplayFrequency.offset, 184)

    def test_window_monitor_change_mode_cache_and_safe_fallback(self):
        display = self.display()
        self.user.MonitorFromWindow.return_value = 123
        modes = {"LCD123": 240, "LCD456": 200}

        def info(monitor, out):
            data = ctypes.cast(out, ctypes.POINTER(timing._MonitorInfo)).contents
            self.assertEqual(data.cbSize, ctypes.sizeof(data))
            data.szDevice = f"LCD{monitor}"
            return True

        def query(device, index, out):
            data = ctypes.cast(out, ctypes.POINTER(timing._DisplayMode)).contents
            self.assertEqual(index, -1)
            self.assertEqual((data.dmSize, data.dmDriverExtra), (ctypes.sizeof(data), 0))
            data.dmDisplayFrequency = modes[device]
            return True

        self.user.GetMonitorInfoW.side_effect = info
        self.user.EnumDisplaySettingsW.side_effect = query
        self.assertEqual(display.refresh_rate(11, 0.), 240)
        self.user.MonitorFromWindow.assert_called_with(11, 2)
        self.assertEqual(display.refresh_rate(11, .2), 240)
        self.assertEqual(self.user.EnumDisplaySettingsW.call_count, 1)
        self.user.MonitorFromWindow.return_value = 456
        self.assertEqual(display.refresh_rate(11, .25), 200)
        modes["LCD456"] = 144
        self.assertEqual(display.refresh_rate(11, 3.), 144)
        modes["LCD456"] = 1
        self.assertEqual(display.refresh_rate(11, 6.), 60)
        self.user.MonitorFromWindow.return_value = None
        self.assertEqual(display.refresh_rate(11, 6.1), 60)

    def test_precision_is_balanced_and_never_requested_on_older_systems(self):
        display = self.display()
        for enabled in (True, True, False, False):
            display.precision(enabled)
        self.timer.timeBeginPeriod.assert_called_once_with(1)
        self.timer.timeEndPeriod.assert_called_once_with(1)
        self.timer.timeBeginPeriod.return_value = 97
        display.precision(True)
        display.precision(False)
        self.timer.timeEndPeriod.assert_called_once_with(1)
        legacy = self.display(18363)
        legacy.precision(True)
        legacy.precision(False)
        self.timer.timeBeginPeriod.assert_not_called()
        self.timer.timeEndPeriod.assert_not_called()


if __name__ == "__main__":
    unittest.main()
