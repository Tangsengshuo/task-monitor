"""Apply a dark Windows acrylic backdrop to the mapped Tk wrapper."""
import ctypes
from ctypes import wintypes
import sys

# 32% reproduces the original 0xAE tint alpha with integer arithmetic.
DEFAULT_TRANSPARENCY = 32


def transparency_percent(value):
    if type(value) is not int:
        return DEFAULT_TRANSPARENCY
    return max(0, min(100, value))


class _Accent(ctypes.Structure):
    _fields_ = [('state', ctypes.c_int), ('flags', wintypes.DWORD),
                ('gradient', wintypes.DWORD), ('animation', wintypes.DWORD)]


class _CompositionData(ctypes.Structure):
    _fields_ = [('attribute', ctypes.c_int), ('value', ctypes.c_void_p),
                ('size', ctypes.c_size_t)]


def apply_glass(root, enabled, transparency=DEFAULT_TRANSPARENCY):
    """Return whether the requested appearance was applied. Never fade the Tk text."""
    if sys.platform != 'win32':
        return not enabled
    import winreg
    try:
        if enabled:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                    r'Software\Microsoft\Windows\CurrentVersion\Themes\Personalize') as key:
                    if not winreg.QueryValueEx(key, 'EnableTransparency')[0]:
                        return False
            except FileNotFoundError:
                pass
            class HighContrast(ctypes.Structure):
                _fields_ = [('size', wintypes.UINT), ('flags', wintypes.DWORD), ('scheme', wintypes.LPWSTR)]
            contrast = HighContrast()
            contrast.size = ctypes.sizeof(contrast)
            if (ctypes.windll.user32.SystemParametersInfoW(0x42, contrast.size, ctypes.byref(contrast), 0)
                    and contrast.flags & 1):
                return False
        hwnd = wintypes.HWND(int(root.wm_frame(), 0))
        if not hwnd.value:
            return False
        set_attribute = ctypes.windll.user32.SetWindowCompositionAttribute
        set_attribute.argtypes = (wintypes.HWND, ctypes.POINTER(_CompositionData))
        set_attribute.restype = wintypes.BOOL
        # WCA_ACCENT_POLICY; acrylic's tint is expressed as AABBGGRR.
        # A zero alpha disables acrylic on some Windows builds. Keep the blur
        # active at the clearest end without changing the opacity of any text.
        alpha = max(1, 255 - transparency_percent(transparency) * 255 // 100)
        tint = (alpha << 24) | 0x160D06
        policy = _Accent(4 if enabled else 0, 0, tint if enabled else 0, 0)
        data = _CompositionData(19, ctypes.addressof(policy), ctypes.sizeof(policy))
        if not set_attribute(hwnd, ctypes.byref(data)):
            return False
        return True
    except (AttributeError, OSError, ValueError):
        return False
