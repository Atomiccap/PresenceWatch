# -*- coding: utf-8 -*-
"""
PresenceWatch v5 - input-first presence detection, camera only when idle.

Logic:
  - Mouse/keyboard activity within INPUT_ACTIVE_WINDOW = user present:
      * CAMERA IS NOT OPENED AT ALL (saves camera life and memory/CPU)
      * screen is kept on (never off while typing)
  - Only when input has been idle do we sample the monitor RGB camera (index 0).
    NO face for ABSENT_SCANS consecutive scans -> SC_MONITORPOWER(off): ALL
    screens fully black (panel power off, PD/USB/data channels untouched).
  - WAKE (either signal, whichever first):
      * mouse / keyboard activity -> instant wake (GetLastInputInfo tick change)
      * face reappears on a scan -> wake fallback (if user sits still)
  - Why keep face detection at all: a user reading/thinking without touching
    input would otherwise be mistaken for away. Face covers that case.
  - Main monitor OSD "Smart Energy" must be OFF so there is one controller only.
  - All processing local. No image saved, no network call.
"""
import sys
import os
import time
import ctypes
from ctypes import wintypes, Structure, POINTER, WINFUNCTYPE, c_void_p
from datetime import datetime

import cv2

# Runtime files live next to this script. The install folder must be writable.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(BASE_DIR, "presencewatch.log")
LOCK_PATH = os.path.join(BASE_DIR, "presencewatch.lock")

# ---------------- Configuration ----------------
# Run probe_cameras.py and probe_faces.py first to find the index that sees you.
CAMERA_INDEX = 0            # OpenCV camera index (0 = first camera)
# Intermittent scan: camera is OPEN only during a short window, then fully closed.
SCAN_INTERVAL = 20.0        # seconds between the START of each scan cycle
SCAN_DURATION = 2.0         # seconds camera stays open per scan
SCAN_FRAME_INTERVAL = 0.4   # seconds between frame samples inside the window
ABSENT_SCANS = 2            # consecutive scans with NO face -> screen off
PRESENT_SCANS = 1           # consecutive scans WITH face -> screen on
# Suppress screen-off if user typed / moved mouse within this many seconds.
# Rationale: looking down to type hides the face, but keyboard input proves presence.
INPUT_ACTIVE_WINDOW = 6.0
# ------------------------------------------------

# Win32: broadcast WM_SYSCOMMAND/SC_MONITORPOWER to all windows
HWND_BROADCAST = 0xFFFF
WM_SYSCOMMAND = 0x0112
SC_MONITORPOWER = 0xF170
MONITOR_ON = -1
MONITOR_OFF = 2

user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.SendNotifyMessageW.argtypes = [wintypes.HWND, wintypes.UINT,
                                      wintypes.WPARAM, wintypes.LPARAM]
user32.SendNotifyMessageW.restype = wintypes.BOOL


def screen_off():
    return bool(user32.SendNotifyMessageW(
        HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER, MONITOR_OFF))


def screen_on():
    return bool(user32.SendNotifyMessageW(
        HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER, MONITOR_ON))


# Win32: last user input tick (mouse / keyboard), ms since system boot.
class LASTINPUTINFO(Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


user32.GetLastInputInfo.argtypes = [POINTER(LASTINPUTINFO)]
user32.GetLastInputInfo.restype = wintypes.BOOL


def last_input_tick():
    lii = LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if user32.GetLastInputInfo(ctypes.byref(lii)):
        return lii.dwTime
    return None


def log(msg):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = "[{}] {}\n".format(ts, msg)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass
    try:
        print(line, end="")
    except Exception:
        pass


# ---------------- DDC/CI (status read only) ----------------
class RECT(Structure):
    _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                ("right", wintypes.LONG), ("bottom", wintypes.LONG)]


class PHYSICAL_MONITOR(Structure):
    _fields_ = [("hPhysicalMonitor", wintypes.HANDLE),
                ("szPhysicalMonitorDescription", wintypes.WCHAR * 128)]


MONITORENUMPROC = WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR,
                              wintypes.HDC, POINTER(RECT), wintypes.LPARAM)

dxva2 = ctypes.WinDLL("dxva2", use_last_error=True)
user32.EnumDisplayMonitors.argtypes = [wintypes.HDC, c_void_p, MONITORENUMPROC, wintypes.LPARAM]
user32.EnumDisplayMonitors.restype = wintypes.BOOL
dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR.argtypes = [wintypes.HMONITOR, POINTER(wintypes.DWORD)]
dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR.restype = wintypes.BOOL
dxva2.GetPhysicalMonitorsFromHMONITOR.argtypes = [wintypes.HMONITOR, wintypes.DWORD, POINTER(PHYSICAL_MONITOR)]
dxva2.GetPhysicalMonitorsFromHMONITOR.restype = wintypes.BOOL
dxva2.GetMonitorBrightness.argtypes = [wintypes.HANDLE, POINTER(wintypes.DWORD),
                                       POINTER(wintypes.DWORD), POINTER(wintypes.DWORD)]
dxva2.GetMonitorBrightness.restype = wintypes.BOOL
dxva2.DestroyPhysicalMonitor.argtypes = [wintypes.HANDLE]
dxva2.DestroyPhysicalMonitor.restype = wintypes.BOOL


class DDCController:
    def __init__(self):
        self.monitors = []

        def cb(hmon, hdc, rc, data):
            n = wintypes.DWORD(0)
            if dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR(hmon, ctypes.byref(n)) and n.value > 0:
                arr = (PHYSICAL_MONITOR * n.value)()
                if dxva2.GetPhysicalMonitorsFromHMONITOR(hmon, n.value, arr):
                    for pm in arr:
                        self.monitors.append((pm.hPhysicalMonitor, pm.szPhysicalMonitorDescription))
            return True

        proc = MONITORENUMPROC(cb)
        user32.EnumDisplayMonitors(None, None, proc, 0)

    def all(self):
        return [(d, self.get(h)) for h, d in self.monitors]

    def get(self, handle):
        mn, cur, mx = wintypes.DWORD(), wintypes.DWORD(), wintypes.DWORD()
        ok = dxva2.GetMonitorBrightness(handle, ctypes.byref(mn), ctypes.byref(cur), ctypes.byref(mx))
        return int(cur.value) if ok else None

    def close(self):
        for h, _ in self.monitors:
            try:
                dxva2.DestroyPhysicalMonitor(h)
            except Exception:
                pass


# ---------------- Single instance lock ----------------
def acquire_lock():
    import msvcrt
    fh = open(LOCK_PATH, "a+")
    try:
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        fh.close()
        return None
    return fh


def release_lock(lock):
    try:
        import msvcrt
        msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
    except Exception:
        pass
    try:
        lock.close()
    except Exception:
        pass


# ---------------- Main ----------------
def run():
    log("=== PresenceWatch v5 start (input-first, camera only when idle) ===")

    lock = acquire_lock()
    if lock is None:
        log("Another instance already running. Exit.")
        return 1

    # Ensure screens are on at startup (recover from a killed run).
    screen_on()
    log("Startup: broadcast MONITOR_ON")

    # Test mode: verify broadcast off/on and camera survival while screen off.
    if "--test-screenoff" in sys.argv:
        d = DDCController()
        log("TEST before: " + str(d.all()))
        d.close()
        log("TEST: broadcasting MONITOR_OFF for 3 seconds...")
        screen_off()

        cap_t = cv2.VideoCapture(CAMERA_INDEX, cv2.CAP_DSHOW)
        frames_ok = 0
        for _ in range(6):
            time.sleep(0.5)
            if cap_t.isOpened():
                ok, _ = cap_t.read()
                if ok:
                    frames_ok += 1
        cap_t.release()
        log("TEST: camera frames readable while screen off = {}/6".format(frames_ok))

        log("TEST: broadcasting MONITOR_ON...")
        screen_on()
        time.sleep(2)
        d = DDCController()
        log("TEST after: " + str(d.all()))
        d.close()
        release_lock(lock)
        return 0

    cascade_path = os.path.join(cv2.data.haarcascades, "haarcascade_frontalface_default.xml")
    cascade = cv2.CascadeClassifier(cascade_path)
    if cascade.empty():
        log("ERROR: face cascade not loaded")
        release_lock(lock)
        return 1

    log("v5: scan every {:.0f}s (camera open {:.1f}s), ABSENT_SCANS={}, PRESENT_SCANS={}, "
        "INPUT_ACTIVE_WINDOW={:.0f}s; SKIP camera while input active; wake by input OR face".format(
            SCAN_INTERVAL, SCAN_DURATION, ABSENT_SCANS, PRESENT_SCANS, INPUT_ACTIVE_WINDOW))

    is_off = False
    absent_scans = 0
    present_scans = 0
    input_baseline = last_input_tick()   # tick captured whenever screen goes off
    tick_seen = input_baseline           # last observed input tick (any state)
    last_input_time = time.monotonic()   # when input was last observed to change

    def one_scan():
        """Open camera, sample for SCAN_DURATION seconds, close it. Return (face_found, frames_read)."""
        cap = cv2.VideoCapture(CAMERA_INDEX, cv2.CAP_DSHOW)
        if not cap.isOpened():
            return False, 0
        face_found = False
        frames = 0
        deadline = time.monotonic() + SCAN_DURATION
        try:
            while time.monotonic() < deadline:
                ok, frame = cap.read()
                if ok and frame is not None:
                    frames += 1
                    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                    faces = cascade.detectMultiScale(
                        gray, scaleFactor=1.1, minNeighbors=5, minSize=(60, 60))
                    if len(faces) > 0:
                        face_found = True
                time.sleep(SCAN_FRAME_INTERVAL)
        finally:
            cap.release()
        return face_found, frames

    def check_input(now):
        """Refresh input-activity timestamp. Returns True if input tick changed."""
        nonlocal tick_seen, last_input_time
        t = last_input_tick()
        changed = (t is not None and tick_seen is not None and t != tick_seen)
        if changed:
            tick_seen = t
            last_input_time = now
        return changed

    try:
        while True:
            cycle_start = time.monotonic()

            # Refresh input state BEFORE deciding to scan.
            check_input(cycle_start)
            input_idle = cycle_start - last_input_time

            # If user typed / moved mouse recently, skip the camera ENTIRELY.
            # Keyboard/mouse activity is a stronger presence signal than a face;
            # this also saves camera life when the user is actively working.
            if (not is_off) and input_idle < INPUT_ACTIVE_WINDOW:
                found, frames, skipped = True, 0, True
            else:
                f, fr = one_scan()
                found, frames, skipped = f, fr, False

            # Input during the 2s scan window (e.g. typing with head down).
            check_input(time.monotonic())

            if found:
                present_scans += 1
                absent_scans = 0
            else:
                absent_scans += 1
                present_scans = 0

            now = time.monotonic()
            input_idle = now - last_input_time
            log("SCAN: face={} frames={} skipped={} present={} absent={} off={} input_idle={:.1f}s".format(
                found, frames, skipped, present_scans, absent_scans, is_off, input_idle))

            # --- WAKE (only when off): any new input, or a face on scan ---
            if is_off:
                t = last_input_tick()
                woke = False
                if t is not None and input_baseline is not None and t != input_baseline:
                    if screen_on():
                        old_baseline = input_baseline
                        is_off = False
                        absent_scans = 0
                        present_scans = 0
                        input_baseline = t
                        log("ON: user input (mouse/keyboard) -> global screen on (tick {}->{})".format(
                            old_baseline, t))
                        woke = True
                    else:
                        log("ERROR: MONITOR_ON broadcast returned False")
                if not woke and present_scans >= PRESENT_SCANS:
                    if screen_on():
                        is_off = False
                        absent_scans = 0
                        present_scans = 0
                        log("ON: face detected -> global screen on")
                    else:
                        log("ERROR: MONITOR_ON broadcast returned False")

            # --- OFF: no face for N scans AND no recent input ---
            if not is_off and absent_scans >= ABSENT_SCANS:
                if input_idle < INPUT_ACTIVE_WINDOW:
                    log("HOLD: no face but input {:.1f}s ago (typing?) -> keep screen on".format(input_idle))
                elif screen_off():
                    is_off = True
                    input_baseline = last_input_tick()  # arm input-wake from now
                    log("OFF: {} no-face scans + input idle {:.1f}s -> global screen off "
                        "(baseline={})".format(absent_scans, input_idle, input_baseline))
                else:
                    log("ERROR: MONITOR_OFF broadcast returned False")

            # Sleep rest of interval; camera fully closed. Poll input every 0.3s
            # in BOTH states: track activity when on, instant wake when off.
            elapsed = time.monotonic() - cycle_start
            remaining = SCAN_INTERVAL - elapsed
            if remaining > 0:
                sleep_end = time.monotonic() + remaining
                while time.monotonic() < sleep_end:
                    time.sleep(0.3)
                    changed = check_input(time.monotonic())
                    if is_off and changed:
                        t = last_input_tick()
                        if screen_on():
                            old_baseline = input_baseline
                            is_off = False
                            absent_scans = 0
                            present_scans = 0
                            input_baseline = t
                            log("ON: user input (mouse/keyboard) -> global screen on (tick {}->{})".format(
                                old_baseline, t))
                        else:
                            log("ERROR: MONITOR_ON broadcast returned False")
                        break

    except KeyboardInterrupt:
        log("Interrupted by user")
    finally:
        if is_off:
            screen_on()
            log("Exit: broadcast MONITOR_ON")
        release_lock(lock)
    return 0


if __name__ == "__main__":
    sys.exit(run())
