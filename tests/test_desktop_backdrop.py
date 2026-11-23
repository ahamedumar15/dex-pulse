"""The round bot button must not show a dark box: the Windows 11 backdrop is switched off.

Root cause: in dark mode pywebview sets DWMWA_SYSTEMBACKDROP_TYPE=2 (Mica) on every window.
Windows paints that backdrop over the full window rectangle, ignoring the circle region.
"""
import unittest

import desktop


class _FakeDwm:
    def __init__(self, result=0, raises=None):
        self.calls, self.result, self.raises = [], result, raises

    def DwmSetWindowAttribute(self, hwnd, attr, value_ref, size):
        if self.raises:
            raise self.raises
        self.calls.append((hwnd, attr, value_ref._obj.value, size))
        return self.result


class BackdropTests(unittest.TestCase):
    def test_backdrop_is_set_to_none_on_the_button_window(self):
        dwm = _FakeDwm()
        self.assertTrue(desktop._clear_backdrop(1234, dwm))
        self.assertEqual(dwm.calls, [(1234, desktop.DWMWA_SYSTEMBACKDROP_TYPE, desktop.DWMSBT_NONE, 4)])
        self.assertEqual((desktop.DWMWA_SYSTEMBACKDROP_TYPE, desktop.DWMSBT_NONE), (38, 1))

    def test_unsupported_windows_version_is_harmless(self):
        # E_INVALIDARG from Windows 10, which has no system backdrop attribute
        self.assertFalse(desktop._clear_backdrop(1234, _FakeDwm(result=-2147024809)))

    def test_errors_never_escape(self):
        self.assertFalse(desktop._clear_backdrop(1234, _FakeDwm(raises=OSError("no dwmapi"))))

    def test_theme_watch_never_raises_without_dotnet(self):
        desktop._keep_backdrop_off(1234)  # no pythonnet runtime loaded in tests: logged, not raised


if __name__ == "__main__":
    unittest.main()
