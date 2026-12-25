import ctypes
from ctypes import Structure, byref, sizeof, c_void_p, wintypes

u = ctypes.WinDLL("user32", use_last_error=True)


class MOUSEINPUT(Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", c_void_p)]


class INPUT(Structure):
    _fields_ = [("type", wintypes.DWORD), ("mi", MOUSEINPUT)]


mi = MOUSEINPUT(10, 10, 0, 0x0001, 0, None)  # MOUSEEVENTF_MOVE
inp = INPUT()
inp.type = 0  # INPUT_MOUSE
inp.mi = mi
inp2 = INPUT()
inp2.type = 0
inp2.mi = MOUSEINPUT(0, 0, 0, 0x0002, 0, None)  # LEFTDOWN
k = ctypes.WinDLL("kernel32", use_last_error=True)
k.SetLastError(0)
n = u.SendInput(2, byref(inp), sizeof(INPUT))
err = ctypes.get_last_error()
print(f"SendInput (move+down) -> {'OK(' + str(n) + ')' if n else 'FAIL err=' + str(err)}")
print("sizeof(INPUT) =", sizeof(INPUT), "(expect 40)")