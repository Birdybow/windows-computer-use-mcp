"""Computer-use MCP server for Claude Code on Windows.

Gives Claude screenshots and mouse/keyboard control, per monitor, with
coordinates in each screenshot's own coordinate system. Includes a red STOP
button for the user, a red ring around the monitor Claude is working on, and
an automatic pause when the user touches the mouse or keyboard.

Run: .venv\\Scripts\\python.exe server.py   (stdio, started by Claude Code)
License: MIT
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import io
import time

# --- DPI: must be set before anything reads screen geometry ------------------
try:
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # per-monitor v2
except Exception:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        ctypes.windll.user32.SetProcessDPIAware()

import mss
from PIL import Image as PILImage
from mcp.server.fastmcp import FastMCP, Image

user32 = ctypes.windll.user32
mcp = FastMCP("computer")

DEFAULT_MAX_EDGE = 1280  # longest side of screenshots sent to Claude
JPEG_QUALITY = 70

# --- Win32 SendInput ---------------------------------------------------------
INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0002, 0x0004
MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x0008, 0x0010
MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP = 0x0020, 0x0040
MOUSEEVENTF_WHEEL, MOUSEEVENTF_HWHEEL = 0x0800, 0x1000
KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP, KEYEVENTF_UNICODE = 0x0001, 0x0002, 0x0004
ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
                ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("u", _INPUTUNION)]


user32.SendInput.argtypes = (wt.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
user32.SendInput.restype = wt.UINT


def _send(*inputs: INPUT) -> None:
    arr = (INPUT * len(inputs))(*inputs)
    n = user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))
    if n != len(inputs):
        raise RuntimeError(f"SendInput only sent {n}/{len(inputs)} events "
                           "(blocked, e.g. by UAC, an elevated window or a locked screen)")


def _mouse(flags: int, data: int = 0) -> INPUT:
    return INPUT(type=INPUT_MOUSE, u=_INPUTUNION(mi=MOUSEINPUT(0, 0, data & 0xFFFFFFFF, flags, 0, 0)))


def _key(vk: int = 0, scan: int = 0, flags: int = 0) -> INPUT:
    return INPUT(type=INPUT_KEYBOARD, u=_INPUTUNION(ki=KEYBDINPUT(vk, scan, flags, 0, 0)))


def _cursor() -> tuple[int, int]:
    p = wt.POINT()
    user32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


# --- Monitors and coordinates ------------------------------------------------
def _monitors() -> list[dict]:
    with mss.mss() as s:
        return [dict(m) for m in s.monitors[1:]]  # 0 = the whole virtual desktop


def _primary_index(mons: list[dict]) -> int:
    for i, m in enumerate(mons, 1):
        if m["left"] == 0 and m["top"] == 0:
            return i
    return 1


_state: dict = {"last_monitor": None, "scale": {}, "expected_cursor": None}


def _scale_for(mon: dict, max_edge: int) -> float:
    return min(1.0, max_edge / max(mon["width"], mon["height"]))


def _resolve(monitor: int | None) -> tuple[int, dict]:
    mons = _monitors()
    if monitor is None:
        monitor = _state["last_monitor"] or _primary_index(mons)
    if not 1 <= monitor <= len(mons):
        raise ValueError(f"Unknown monitor {monitor}. Valid: 1..{len(mons)} (see list_monitors)")
    return monitor, mons[monitor - 1]


def _to_physical(x: float, y: float, monitor: int | None) -> tuple[int, int, int]:
    idx, mon = _resolve(monitor)
    scale = _state["scale"].get(idx) or _scale_for(mon, DEFAULT_MAX_EDGE)
    px = mon["left"] + round(x / scale)
    py = mon["top"] + round(y / scale)
    px = max(mon["left"], min(mon["left"] + mon["width"] - 1, px))
    py = max(mon["top"], min(mon["top"] + mon["height"] - 1, py))
    return px, py, idx


def _to_shot(px: int, py: int) -> tuple[int, float, float] | None:
    for i, mon in enumerate(_monitors(), 1):
        if mon["left"] <= px < mon["left"] + mon["width"] and mon["top"] <= py < mon["top"] + mon["height"]:
            scale = _state["scale"].get(i) or _scale_for(mon, DEFAULT_MAX_EDGE)
            return i, round((px - mon["left"]) * scale), round((py - mon["top"]) * scale)
    return None


# --- Safety: pause if the user is using the mouse or keyboard -----------------
# The keyboard hook below stores ONLY the time of the last real (non-injected)
# key press. It never records which key was pressed.
TOLERANCE = 8
KEY_WINDOW_S = 3.0  # a real key press this recent = the user is typing
_state["user_key_t"] = 0.0
_state["guard_reset_t"] = 0.0

import threading

LRESULT = ctypes.c_ssize_t
_HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wt.WPARAM, wt.LPARAM)


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wt.DWORD), ("scanCode", wt.DWORD), ("flags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]


user32.CallNextHookEx.argtypes = (wt.HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM)
user32.CallNextHookEx.restype = LRESULT
user32.SetWindowsHookExW.argtypes = (ctypes.c_int, _HOOKPROC, wt.HINSTANCE, wt.DWORD)
user32.SetWindowsHookExW.restype = wt.HHOOK


def _kb_proc(n_code, w_param, l_param):
    if n_code >= 0:
        info = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
        if not info.flags & 0x10:  # LLKHF_INJECTED not set = a real key press
            _state["user_key_t"] = time.monotonic()
    return user32.CallNextHookEx(None, n_code, w_param, l_param)


_kb_cb = _HOOKPROC(_kb_proc)


def _hook_thread() -> None:
    hmod = ctypes.windll.kernel32.GetModuleHandleW(None)
    if not user32.SetWindowsHookExW(13, _kb_cb, hmod, 0):  # WH_KEYBOARD_LL
        return
    msg = wt.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        pass


threading.Thread(target=_hook_thread, daemon=True).start()


def _user_typing() -> bool:
    t = _state["user_key_t"]
    return t > _state["guard_reset_t"] and time.monotonic() - t < KEY_WINDOW_S


# --- Red STOP button (locks everything until the user clicks it again) -------
_stopped = threading.Event()
_state["stop_rect"] = None  # (l, t, r, b) in physical px
_button_started = threading.Event()
user32.GetAncestor.argtypes = (wt.HWND, wt.UINT)
user32.GetAncestor.restype = wt.HWND
user32.SetWindowDisplayAffinity.argtypes = (wt.HWND, wt.DWORD)
STOP_MSG = ("STOPPED: the user pressed the red STOP button. Do not take any more actions and "
            "do not retry. Tell the user in the console that you are stopped and wait. "
            "(They unlock it by clicking the button again.)")


def _button_thread() -> None:
    import tkinter as tk

    root = tk.Tk()
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    w, h = 260, 64
    mons = _monitors()
    p = mons[_primary_index(mons) - 1]
    x, y = p["left"] + p["width"] - w - 20, p["top"] + p["height"] - h - 90
    root.geometry(f"{w}x{h}+{x}+{y}")
    btn = tk.Button(root, font=("Segoe UI", 15, "bold"), bd=0, cursor="hand2")
    btn.place(x=0, y=0, width=w - 18, height=h)
    grip = tk.Label(root, text="⋮", bg="#444", fg="white", font=("Segoe UI", 14), cursor="fleur")
    grip.place(x=w - 18, y=0, width=18, height=h)

    def render():
        if _stopped.is_set():
            btn.config(text="STOPPED – click to\nlet Claude continue", bg="#333", fg="#ffcc00",
                       activebackground="#555", font=("Segoe UI", 11, "bold"))
        else:
            btn.config(text="■  STOPP CLAUDE", bg="#d32f2f", fg="white",
                       activebackground="#b71c1c", font=("Segoe UI", 15, "bold"))

    def toggle():
        _stopped.clear() if _stopped.is_set() else _stopped.set()
        render()

    btn.config(command=toggle)
    render()

    drag = {}
    grip.bind("<ButtonPress-1>", lambda e: drag.update(x=e.x_root - root.winfo_x(), y=e.y_root - root.winfo_y()))
    grip.bind("<B1-Motion>", lambda e: root.geometry(f"+{e.x_root - drag['x']}+{e.y_root - drag['y']}"))

    root.update_idletasks()
    hwnd = user32.GetAncestor(root.winfo_id(), 2)  # GA_ROOT
    user32.SetWindowDisplayAffinity(hwnd, 0x11)  # WDA_EXCLUDEFROMCAPTURE: invisible in screenshots

    def tick():
        rx, ry = root.winfo_rootx(), root.winfo_rooty()
        _state["stop_rect"] = (rx - 10, ry - 10, rx + root.winfo_width() + 10, ry + root.winfo_height() + 10)
        root.attributes("-topmost", True)
        root.lift()
        root.after(1000, tick)

    tick()
    try:
        _border_setup(root)
    except Exception:
        pass  # the ring is only a visual aid; the STOP button must work regardless
    _button_started.set()
    root.mainloop()


def _ensure_button() -> None:
    if not _button_started.is_set() and not _state.get("button_thread"):
        _state["button_thread"] = True
        threading.Thread(target=_button_thread, daemon=True).start()
        _button_started.wait(5)


# --- Red ring around the monitor Claude is working on ------------------------
BORDER_PX = 6
BORDER_COLOR = "#ff0000"
BORDER_IDLE_S = 300  # the ring hides itself after this long without actions
_state["active_monitor"] = None
_state["active_t"] = 0.0

user32.SetWindowPos.argtypes = (wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, wt.UINT)
user32.SetWindowPos.restype = wt.BOOL
user32.ShowWindow.argtypes = (wt.HWND, ctypes.c_int)
user32.GetWindowLongW.argtypes = (wt.HWND, ctypes.c_int)
user32.SetWindowLongW.argtypes = (wt.HWND, ctypes.c_int, ctypes.c_long)
user32.SetLayeredWindowAttributes.argtypes = (wt.HWND, wt.DWORD, ctypes.c_ubyte, wt.DWORD)
HWND_TOPMOST = ctypes.c_void_p(-1)
SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x0010, 0x0040
# WS_EX_TRANSPARENT | WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TOPMOST
EX_CLICKTHROUGH = 0x20 | 0x80000 | 0x80 | 0x08000000 | 0x08


def _mark_active(idx: int) -> None:
    """Shows/moves the red ring to the monitor Claude is using now."""
    _ensure_button()
    _state["active_monitor"] = idx
    _state["active_t"] = time.monotonic()


def _border_setup(root) -> None:
    """Creates four edge strips (click-through, invisible in screenshots). Runs in the tk thread."""
    import tkinter as tk

    strips = []
    for _ in range(4):
        t = tk.Toplevel(root)
        t.overrideredirect(True)
        t.configure(bg=BORDER_COLOR)
        t.geometry("1x1+0+0")
        t.update_idletasks()
        hwnd = user32.GetAncestor(t.winfo_id(), 2)  # GA_ROOT
        user32.ShowWindow(hwnd, 0)  # SW_HIDE
        user32.SetWindowLongW(hwnd, -20, user32.GetWindowLongW(hwnd, -20) | EX_CLICKTHROUGH)
        user32.SetLayeredWindowAttributes(hwnd, 0, 255, 2)  # LWA_ALPHA, fully opaque
        user32.SetWindowDisplayAffinity(hwnd, 0x11)  # WDA_EXCLUDEFROMCAPTURE
        strips.append((t, hwnd))
    shown = {"idx": None, "n": 0}

    def place(mon: dict) -> None:
        l, t_, w, h, b = mon["left"], mon["top"], mon["width"], mon["height"], BORDER_PX
        rects = [(l, t_, w, b), (l, t_ + h - b, w, b), (l, t_, b, h), (l + w - b, t_, b, h)]
        for (_, hwnd), (x, y, rw, rh) in zip(strips, rects):
            user32.SetWindowPos(hwnd, HWND_TOPMOST, x, y, rw, rh, SWP_NOACTIVATE | SWP_SHOWWINDOW)

    def border_tick():
        idx = _state["active_monitor"]
        if idx and time.monotonic() - _state["active_t"] > BORDER_IDLE_S:
            idx = _state["active_monitor"] = None
        shown["n"] += 1
        if idx != shown["idx"] or (idx and shown["n"] % 4 == 0):  # move, or keep on top
            try:
                mons = _monitors()
                if idx and 1 <= idx <= len(mons):
                    place(mons[idx - 1])
                else:
                    idx = None
                    for _, hwnd in strips:
                        user32.ShowWindow(hwnd, 0)
            except Exception:
                pass
            shown["idx"] = idx
        root.after(250, border_tick)

    border_tick()


def _check_stop() -> None:
    if _stopped.is_set():
        raise RuntimeError(STOP_MSG)


def _not_on_button(px: int, py: int) -> None:
    r = _state["stop_rect"]
    if r and r[0] <= px <= r[2] and r[1] <= py <= r[3]:
        raise RuntimeError("Refused: that point is on the user's STOP button. It is for the user only.")


def _guard() -> None:
    _ensure_button()
    _check_stop()
    exp = _state["expected_cursor"]
    cur = _cursor()
    moved = exp is not None and (abs(cur[0] - exp[0]) > TOLERANCE or abs(cur[1] - exp[1]) > TOLERANCE)
    if moved or _user_typing():
        _state["expected_cursor"] = None
        _state["guard_reset_t"] = time.monotonic()
        what = "moved the mouse" if moved else "used the keyboard"
        raise RuntimeError(
            f"PAUSE: the user {what} just now, so the action was NOT performed. Take a new "
            "screenshot and check that everything is as expected before you try again. If they "
            "seem to be working actively, or something has changed, ask them in the console first.")


def _remember_cursor() -> None:
    _state["expected_cursor"] = _cursor()


def _move_to(px: int, py: int) -> None:
    user32.SetCursorPos(px, py)
    time.sleep(0.02)


# --- Screenshots -------------------------------------------------------------
def _grab(idx: int, mon: dict, max_edge: int) -> tuple[bytes, int, int]:
    with mss.mss() as s:
        raw = s.grab(mon)
    img = PILImage.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    scale = _scale_for(mon, max_edge)
    if scale < 1.0:
        img = img.resize((round(img.width * scale), round(img.height * scale)), PILImage.Resampling.LANCZOS)
    _state["scale"][idx] = scale
    _state["last_monitor"] = idx
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=JPEG_QUALITY)
    return buf.getvalue(), img.width, img.height


def _shot_result(monitor: int | None, max_edge: int = DEFAULT_MAX_EDGE, note: str = "") -> list:
    _check_stop()
    idx, mon = _resolve(monitor)
    _mark_active(idx)
    data, w, h = _grab(idx, mon, max_edge)
    c = _to_shot(*_cursor())
    cur = f"mouse pointer on monitor {c[0]} ({c[1]},{c[2]})" if c else "mouse pointer outside the monitors"
    text = (f"{note}Monitor {idx}: image {w}x{h} (physical {mon['width']}x{mon['height']}). "
            f"Use coordinates in this image with monitor={idx}. {cur}.")
    _remember_cursor()
    return [text, Image(data=data, format="jpeg")]


# --- Key presses -------------------------------------------------------------
VK = {
    "enter": 0x0D, "return": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B, "space": 0x20,
    "backspace": 0x08, "delete": 0x2E, "del": 0x2E, "insert": 0x2D, "home": 0x24, "end": 0x23,
    "pageup": 0x21, "pagedown": 0x22, "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B, "cmd": 0x5B,
    "capslock": 0x14, "printscreen": 0x2C, "menu": 0x5D, "apps": 0x5D,
    "volumeup": 0xAF, "volumedown": 0xAE, "volumemute": 0xAD,
}
VK.update({f"f{i}": 0x6F + i for i in range(1, 25)})
EXTENDED = {0x2E, 0x2D, 0x24, 0x23, 0x21, 0x22, 0x25, 0x26, 0x27, 0x28, 0x5B, 0x5D}


def _vk_for(name: str) -> int:
    n = name.strip().lower()
    if n in VK:
        return VK[n]
    if len(n) == 1:
        r = user32.VkKeyScanW(ord(n))
        if r == -1 or r == 0xFFFF:
            raise ValueError(f"Cannot look up key '{name}'")
        return r & 0xFF
    raise ValueError(f"Unknown key '{name}'")


def _press_combo(combo: str) -> None:
    keys = [_vk_for(k) for k in combo.replace(" ", "").split("+") if k]
    flags = lambda v: KEYEVENTF_EXTENDEDKEY if v in EXTENDED else 0
    try:
        _send(*[_key(v, flags=flags(v)) for v in keys])
        time.sleep(0.03)
    finally:  # never leave a key held down
        _send(*[_key(v, flags=flags(v) | KEYEVENTF_KEYUP) for v in reversed(keys)])


def _type_unicode(text: str, delay: float) -> None:
    for ch in text:
        _check_stop()
        if ch == "\n":
            _press_combo("enter")
        elif ch == "\t":
            _press_combo("tab")
        else:
            units = ch.encode("utf-16-le")
            codes = [int.from_bytes(units[i:i + 2], "little") for i in range(0, len(units), 2)]
            downs = [_key(scan=c, flags=KEYEVENTF_UNICODE) for c in codes]
            ups = [_key(scan=c, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP) for c in codes]
            _send(*downs, *ups)
        if delay:
            time.sleep(delay)


# --- Tools -------------------------------------------------------------------
@mcp.tool()
def list_monitors() -> str:
    """Lists the monitors with index, position and size (physical pixels).
    The index is used as `monitor` in the other tools."""
    mons = _monitors()
    p = _primary_index(mons)
    lines = []
    for i, m in enumerate(mons, 1):
        orient = "portrait" if m["height"] > m["width"] else "landscape"
        lines.append(f"{i}: {m['width']}x{m['height']} {orient} at ({m['left']},{m['top']})"
                     + ("  [PRIMARY]" if i == p else ""))
    return "\n".join(lines)


@mcp.tool()
def screenshot(monitor: int | None = None, max_edge: int = DEFAULT_MAX_EDGE) -> list:
    """Takes a screenshot of one monitor (default: last used, otherwise primary).
    max_edge = longest side in pixels (lower = cheaper, higher = more detail, max 1920).
    Coordinates you see in the image are used directly in click/move/drag with the same monitor."""
    return _shot_result(monitor, max(320, min(1920, max_edge)))


@mcp.tool()
def zoom(x: int, y: int, width: int, height: int, monitor: int | None = None) -> list:
    """Magnifies a region (screenshot coordinates) to read small details.
    Does NOT change the coordinate system – keep clicking with coordinates from a normal screenshot."""
    _check_stop()
    idx, mon = _resolve(monitor)
    _mark_active(idx)
    scale = _state["scale"].get(idx) or _scale_for(mon, DEFAULT_MAX_EDGE)
    left = max(mon["left"], min(mon["left"] + mon["width"] - 1, mon["left"] + round(x / scale)))
    top = max(mon["top"], min(mon["top"] + mon["height"] - 1, mon["top"] + round(y / scale)))
    region = {"left": left, "top": top,
              "width": max(1, min(round(width / scale), mon["left"] + mon["width"] - left)),
              "height": max(1, min(round(height / scale), mon["top"] + mon["height"] - top))}
    with mss.mss() as s:
        raw = s.grab(region)
    img = PILImage.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    f = min(4.0, 1280 / max(img.width, img.height))
    if f != 1.0:
        img = img.resize((round(img.width * f), round(img.height * f)), PILImage.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return [f"Zoom of monitor {idx} ({x},{y}) {width}x{height}", Image(data=buf.getvalue(), format="png")]


def _after(msg: str, screenshot_after: bool, idx: int) -> str | list:
    _mark_active(idx)
    _remember_cursor()
    if screenshot_after:
        time.sleep(0.4)
        return _shot_result(idx, note=msg + " ")
    return msg


_BTN = {"left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
        "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
        "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP)}


def _button(name: str) -> tuple[int, int]:
    b = _BTN.get(name.strip().lower())
    if not b:
        raise ValueError(f"Unknown mouse button '{name}'. Use left, right or middle.")
    return b


@mcp.tool()
def click(x: int, y: int, monitor: int | None = None, button: str = "left", clicks: int = 1,
          modifiers: str = "", screenshot_after: bool = False):
    """Clicks at (x,y) in the screenshot of `monitor`. button: left/right/middle.
    clicks=2 for a double click. modifiers e.g. "ctrl" or "ctrl+shift"."""
    _guard()
    px, py, idx = _to_physical(x, y, monitor)
    _not_on_button(px, py)
    down, up = _button(button)
    mods = [_vk_for(m) for m in modifiers.split("+") if m.strip()]
    _move_to(px, py)
    try:
        if mods:
            _send(*[_key(v) for v in mods])
        for _ in range(max(1, clicks)):
            _send(_mouse(down), _mouse(up))
            time.sleep(0.05)
    finally:  # never leave a modifier held down
        if mods:
            _send(*[_key(v, flags=KEYEVENTF_KEYUP) for v in reversed(mods)])
    return _after(f"{button} click x{clicks} on monitor {idx} ({x},{y}).", screenshot_after, idx)


@mcp.tool()
def move(x: int, y: int, monitor: int | None = None):
    """Moves the mouse pointer to (x,y) without clicking (e.g. for hover menus)."""
    _guard()
    px, py, idx = _to_physical(x, y, monitor)
    _not_on_button(px, py)
    _move_to(px, py)
    return _after(f"Mouse pointer moved to monitor {idx} ({x},{y}).", False, idx)


@mcp.tool()
def drag(x1: int, y1: int, x2: int, y2: int, monitor: int | None = None,
         button: str = "left", screenshot_after: bool = False):
    """Drags from (x1,y1) to (x2,y2) on the same monitor with the mouse button held down."""
    _guard()
    ax, ay, idx = _to_physical(x1, y1, monitor)
    bx, by, _ = _to_physical(x2, y2, idx)
    _not_on_button(ax, ay)
    _not_on_button(bx, by)
    down, up = _button(button)
    _move_to(ax, ay)
    _send(_mouse(down))
    try:
        steps = 20
        for i in range(1, steps + 1):
            _check_stop()
            _move_to(round(ax + (bx - ax) * i / steps), round(ay + (by - ay) * i / steps))
        time.sleep(0.05)
    finally:  # never leave the mouse button held down
        _send(_mouse(up))
    return _after(f"Dragged from ({x1},{y1}) to ({x2},{y2}) on monitor {idx}.", screenshot_after, idx)


@mcp.tool()
def scroll(x: int, y: int, amount: int, monitor: int | None = None, horizontal: bool = False,
           screenshot_after: bool = False):
    """Scrolls at (x,y). amount > 0 = up (or right with horizontal), < 0 = down/left.
    1 = one wheel notch (usually 3 lines)."""
    _guard()
    px, py, idx = _to_physical(x, y, monitor)
    _not_on_button(px, py)
    _move_to(px, py)
    flag = MOUSEEVENTF_HWHEEL if horizontal else MOUSEEVENTF_WHEEL
    for _ in range(abs(amount)):
        _check_stop()
        _send(_mouse(flag, 120 if amount > 0 else -120))
        time.sleep(0.02)
    return _after(f"Scrolled {amount} at ({x},{y}) on monitor {idx}.", screenshot_after, idx)


@mcp.tool()
def type_text(text: str, delay_ms: int = 5, screenshot_after: bool = False):
    """Types text into the focused window (full Unicode). \\n gives Enter."""
    _guard()
    start = time.monotonic()
    _type_unicode(text, delay_ms / 1000)
    time.sleep(0.05)
    idx = _state["last_monitor"] or _primary_index(_monitors())
    msg = f"Typed {len(text)} characters."
    if _state["user_key_t"] > start:
        msg += (" WARNING: the user pressed keys at the same time – the text may be mixed. "
                "Take a screenshot and check, and ask the user before you continue.")
    return _after(msg, screenshot_after, idx)


@mcp.tool()
def key(combo: str, repeat: int = 1, screenshot_after: bool = False):
    """Presses a key or combination, e.g. "enter", "ctrl+s", "alt+tab", "win+r",
    "ctrl+shift+esc", "f5". Key names: enter tab esc space backspace delete home end
    pageup pagedown left up right down ctrl shift alt win f1-f24, or a single character."""
    _guard()
    for _ in range(max(1, repeat)):
        _check_stop()
        _press_combo(combo)
        time.sleep(0.03)
    idx = _state["last_monitor"] or _primary_index(_monitors())
    return _after(f"Pressed {combo}" + (f" x{repeat}" if repeat > 1 else "") + ".", screenshot_after, idx)


@mcp.tool()
def cursor_position() -> str:
    """Where the mouse pointer is now, in screenshot coordinates."""
    c = _to_shot(*_cursor())
    return f"Monitor {c[0]} ({c[1]},{c[2]})" if c else "Outside the known monitors"


@mcp.tool()
def wait(seconds: float = 1.0, screenshot_after: bool = True, monitor: int | None = None):
    """Waits (max 30 s), e.g. while a program starts, then takes a screenshot."""
    time.sleep(max(0.0, min(30.0, seconds)))
    if screenshot_after:
        return _shot_result(monitor)
    return f"Waited {seconds} s."


@mcp.tool()
def done() -> str:
    """Removes the red ring around the monitor. ALWAYS call this when the task on the PC is
    finished (or when you hand back control and wait for the user)."""
    _state["active_monitor"] = None
    return "Red ring removed. The user can see that you are done."


if __name__ == "__main__":
    mcp.run()
