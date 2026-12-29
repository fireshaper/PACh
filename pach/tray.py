"""The icon by the clock on Windows, and the few other things asked of Windows itself."""

from __future__ import annotations

import ctypes
import threading
import time
from ctypes import wintypes as w
from pathlib import Path

user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)

WM_DESTROY, WM_CLOSE, WM_ENDSESSION, WM_COMMAND = 0x02, 0x10, 0x16, 0x111
WM_LBUTTONUP, WM_RBUTTONUP = 0x202, 0x205
WM_ICON = 0x8000 + 1            # what Windows tells us of the icon with
ADD, MODIFY, DELETE = 0, 1, 2
MESSAGE, ICON, TIP = 1, 2, 4
OPEN, FOLDER, QUIT = 1, 2, 3    # the menu
SYNCHRONIZE = 0x100000


class WNDCLASS(ctypes.Structure):
    _fields_ = [("style", w.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", w.HINSTANCE), ("hIcon", w.HICON),
                ("hCursor", w.HANDLE), ("hbrBackground", w.HBRUSH), ("lpszMenuName", w.LPCWSTR),
                ("lpszClassName", w.LPCWSTR)]


class NOTIFYICONDATA(ctypes.Structure):
    _fields_ = [("cbSize", w.DWORD), ("hWnd", w.HWND), ("uID", w.UINT), ("uFlags", w.UINT),
                ("uCallbackMessage", w.UINT), ("hIcon", w.HICON), ("szTip", w.WCHAR * 128),
                ("dwState", w.DWORD), ("dwStateMask", w.DWORD), ("szInfo", w.WCHAR * 256),
                ("uVersion", w.UINT), ("szInfoTitle", w.WCHAR * 64), ("dwInfoFlags", w.DWORD),
                ("guidItem", ctypes.c_byte * 16), ("hBalloonIcon", w.HICON)]


def _says(f, result, *args):
    f.restype, f.argtypes = result, args


# Handles are 64 bits wide; left to itself ctypes would cut them to 32.
_says(user32.DefWindowProcW, LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
_says(user32.RegisterClassW, w.ATOM, ctypes.POINTER(WNDCLASS))
_says(user32.CreateWindowExW, w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
      ctypes.c_int, w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID)
_says(user32.DestroyWindow, w.BOOL, w.HWND)
_says(user32.FindWindowW, w.HWND, w.LPCWSTR, w.LPCWSTR)
_says(user32.PostMessageW, w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
_says(user32.PostQuitMessage, None, ctypes.c_int)
_says(user32.GetMessageW, ctypes.c_int, ctypes.POINTER(w.MSG), w.HWND, w.UINT, w.UINT)
_says(user32.DispatchMessageW, LRESULT, ctypes.POINTER(w.MSG))
_says(user32.RegisterWindowMessageW, w.UINT, w.LPCWSTR)
_says(user32.LoadImageW, w.HANDLE, w.HINSTANCE, w.LPCWSTR, w.UINT, ctypes.c_int, ctypes.c_int, w.UINT)
_says(user32.LoadIconW, w.HICON, w.HINSTANCE, w.LPVOID)
_says(user32.CreatePopupMenu, w.HMENU)
_says(user32.AppendMenuW, w.BOOL, w.HMENU, w.UINT, ctypes.c_size_t, w.LPCWSTR)
_says(user32.SetMenuDefaultItem, w.BOOL, w.HMENU, w.UINT, w.UINT)
_says(user32.TrackPopupMenu, w.BOOL, w.HMENU, w.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.HWND, w.LPVOID)
_says(user32.DestroyMenu, w.BOOL, w.HMENU)
_says(user32.SetForegroundWindow, w.BOOL, w.HWND)
_says(user32.GetCursorPos, w.BOOL, ctypes.POINTER(w.POINT))
_says(user32.MessageBoxW, ctypes.c_int, w.HWND, w.LPCWSTR, w.LPCWSTR, w.UINT)
_says(shell32.Shell_NotifyIconW, w.BOOL, w.DWORD, ctypes.POINTER(NOTIFYICONDATA))
_says(kernel32.GetModuleHandleW, w.HMODULE, w.LPCWSTR)
_says(kernel32.CreateMutexW, w.HANDLE, w.LPVOID, w.BOOL, w.LPCWSTR)
_says(kernel32.OpenMutexW, w.HANDLE, w.DWORD, w.BOOL, w.LPCWSTR)
_says(kernel32.CloseHandle, w.BOOL, w.HANDLE)


def complain(text: str) -> None:
    user32.MessageBoxW(None, text, "PACh", 0x10 | 0x10000)      # an error, in front of other windows


class Only:
    """Held by the one PACh of a data folder for as long as it runs. Windows lets go of it if PACh dies."""

    def __init__(self, name: str):
        self._handle = kernel32.CreateMutexW(None, False, name)
        self.mine = bool(self._handle) and ctypes.get_last_error() != 183       # it was there already
        if not self.mine:
            self.release()

    def release(self) -> None:
        if self._handle:
            kernel32.CloseHandle(self._handle)
            self._handle = None


def running(name: str) -> bool:
    handle = kernel32.OpenMutexW(SYNCHRONIZE, False, name)
    if handle:
        kernel32.CloseHandle(handle)
    return bool(handle)


def quit_running(name: str, wait: float = 30) -> bool:
    """Ask the running PACh to stop, and wait until it has. True if none is left running."""
    until = time.monotonic() + wait
    while running(name):
        window = user32.FindWindowW(name, None)         # there a moment after it starts
        if window:
            user32.PostMessageW(window, WM_CLOSE, 0, 0)
        if time.monotonic() > until:
            return False
        time.sleep(0.25)
    return True


class Icon:
    """PACh's icon by the clock: a click opens the dashboard, a right click the menu. It has a thread
    of its own, and a window nobody sees, which is how Windows and a second PACh reach this one."""

    def __init__(self, name: str, tip: str, picture: Path, opened, folder, quit):
        self.name, self.tip, self.picture = name, tip, picture
        self.does = {OPEN: opened, FOLDER: folder, QUIT: quit}
        self.window = None
        self._up, self._gone = threading.Event(), threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="tray")

    def start(self) -> None:
        self._thread.start()
        self._up.wait(10)

    def stop(self) -> None:
        self._gone.set()
        if self.window:
            user32.PostMessageW(self.window, WM_CLOSE, 0, 0)
            self._thread.join(5)

    def _run(self) -> None:
        try:
            here = kernel32.GetModuleHandleW(None)
            self._proc = WNDPROC(self._message)         # kept, or Python would throw it away while in use
            kind = WNDCLASS(lpfnWndProc=self._proc, hInstance=here, lpszClassName=self.name)
            user32.RegisterClassW(ctypes.byref(kind))
            # Explorer says this when it starts again, having lost every icon.
            self._again = user32.RegisterWindowMessageW("TaskbarCreated")
            self.window = user32.CreateWindowExW(0, self.name, "PACh", 0, 0, 0, 0, 0, None, None, here, None)
            self._show()
        finally:
            self._up.set()
        message = w.MSG()
        while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
            user32.DispatchMessageW(ctypes.byref(message))

    def _data(self) -> NOTIFYICONDATA:
        return NOTIFYICONDATA(cbSize=ctypes.sizeof(NOTIFYICONDATA), hWnd=self.window, uID=1)

    def _show(self) -> None:
        data = self._data()
        data.uFlags, data.uCallbackMessage, data.szTip = MESSAGE | ICON | TIP, WM_ICON, self.tip
        size = user32.GetSystemMetrics(49) or 16
        data.hIcon = (user32.LoadImageW(None, str(self.picture), 1, size, size, 0x10)
                      or user32.LoadIconW(None, 32512))
        # At sign-in PACh can be up before the taskbar is. "TaskbarCreated" follows then.
        shell32.Shell_NotifyIconW(ADD, ctypes.byref(data))

    def _menu(self) -> None:
        menu = user32.CreatePopupMenu()
        user32.AppendMenuW(menu, 0, OPEN, "Open PACh")
        user32.AppendMenuW(menu, 0, FOLDER, "Open the data folder")
        user32.AppendMenuW(menu, 0x800, 0, None)
        user32.AppendMenuW(menu, 0, QUIT, "Quit")
        user32.SetMenuDefaultItem(menu, OPEN, 0)
        at = w.POINT()
        user32.GetCursorPos(ctypes.byref(at))
        user32.SetForegroundWindow(self.window)         # or the menu stays when you click elsewhere
        user32.TrackPopupMenu(menu, 0x20, at.x, at.y, 0, self.window, None)
        user32.DestroyMenu(menu)

    def _do(self, what: int) -> None:
        try:
            self.does[what]()
        except Exception as e:          # no browser to open it with, say; the icon must live on
            print(f"The icon could not do that: {e!r}", flush=True)

    def _message(self, window, message, wide, long) -> int:
        if message == WM_ICON:
            if long == WM_LBUTTONUP:
                self._do(OPEN)
            elif long == WM_RBUTTONUP:
                self._menu()
            return 0
        if message == WM_COMMAND and (wide & 0xFFFF) in self.does:
            self._do(wide & 0xFFFF)
            return 0
        if message == WM_CLOSE:
            if self._gone.is_set():     # PACh has stopped, and the icon goes with it
                user32.DestroyWindow(window)
            else:
                self._do(QUIT)
            return 0
        if message == WM_ENDSESSION and wide:
            # Windows is shutting down and ends us once this returns: let PACh close its record first.
            self._do(QUIT)
            self._gone.wait(4)
            return 0
        if message == WM_DESTROY:
            shell32.Shell_NotifyIconW(DELETE, ctypes.byref(self._data()))
            user32.PostQuitMessage(0)
            return 0
        if message == getattr(self, "_again", None):
            self._show()
            return 0
        return user32.DefWindowProcW(window, message, wide, long)
