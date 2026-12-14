# -*- coding: utf-8 -*-
"""
PresenceWatch v9 - two-speed, input-first presence detection with idle grace.

Power policy while the screen is off:
  - On AC: hold SystemRequired to keep the system in S0. Modern Standby (S0ix)
    would otherwise freeze WorkBuddy, stop its relay heartbeat, and show this
    PC as offline on the phone. The display still blacks out via SC_MONITORPOWER;
    only the system is pinned, not the screen.
  - On battery: do NOT hold SystemRequired. Let Windows enter S0ix and save
    power. Short absences never reach the screen-off threshold anyway.
  - ExecutionRequired (3) is held throughout so this process itself is never
    frozen mid-ALERT. It does not affect the display or other processes.
  - Power source is rechecked every 0.3s while off, so plugging/unplugging
    mid-absence switches policy immediately. No admin rights required.

Logic:
  - Mouse/keyboard activity = user present: CAMERA IS NOT OPENED AT ALL, and any
    input resets the state machine to CALM (cancels a pending screen-off).
  - Two-speed scan while the screen is on:
      * CALM  (user last seen present): scan every SCAN_CALM seconds (2 min).
        Camera is open <2% of the time. This is the idle/reading state.
      * ALERT (a scan found no face): scan every SCAN_ALERT seconds (15 s) to
        confirm. ABSENT_SCANS (3) consecutive no-face scans -> screen off.
      * Any face or keyboard/mouse input -> back to CALM immediately.
  - Input going idle after activity starts a GRACE_IDLE (30 s) window before
    the first ALERT scan. A paused reader/typist is not someone who stood up;
    this grace window prevents the too-fast screen-off of v6. Any input during
    the grace window cancels it. Total away-to-off time is ~60-70 s.
  - WAKE: mouse / keyboard activity -> instant wake (GetLastInputInfo tick change).
    While the screen is off the camera is NEVER opened: on a monitor attached to
    an Intel GPU, opening the camera while the panel is off crashes pythonw in
    igd9trinity64.dll (0xc0000409). Wake is input-only by design.
  - SC_MONITORPOWER(off) blacks out ALL screens; panel power off only, so
    PD/USB/data channels stay alive.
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

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(BASE_DIR, "presencewatch.log")
LOCK_PATH = os.path.join(BASE_DIR, "presencewatch.lock")

# ---------------- Configuration ----------------
CAMERA_INDEX = 0            # monitor RGB camera (confirmed faces=1)
# Two-speed state machine:
#   CALM  - user last seen present: low-frequency check, camera barely opens.
#   ALERT - a scan found NO face: fast re-check before committing to screen-off.
SCAN_CALM = 120.0           # CALM: seconds between scans (2 min, near-zero camera use)
SCAN_ALERT = 15.0           # ALERT: seconds between confirmation scans after a no-face sighting
GRACE_IDLE = 30.0           # after input stops, wait this long before the first confirm scan.
                            # This separates "paused to read/think" from "stood up".
SCAN_DURATION = 2.0         # seconds camera stays open per scan
SCAN_FRAME_INTERVAL = 0.4   # seconds between frame samples inside the window
ABSENT_SCANS = 3            # consecutive ALERT no-face scans -> screen off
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


# Win32: keep this process runnable through Modern Standby (S0ix).
# On Connected Standby laptops Windows freezes background processes minutes
# after the display goes idle. That freezes this state machine mid-ALERT, so
# confirmation scans never fire and the screen never turns off.
# PowerRequestExecutionRequired (3) is the precise fix: the SYSTEM still enters
# S0ix and saves power, the DISPLAY still turns off, only THIS process stays
# runnable. Verified working on this machine. No admin rights required.
# Do NOT use DisplayRequired (0) - it blocks screen-off.
# Do NOT use SystemRequired (1) - it blocks standby entirely (kills battery
# mobility). Do NOT use AwayModeRequired (2) - same problem.
# NOTE: the enum value is 3. Value 5 is invalid (ERROR_NOT_SUPPORTED).
class REASON_CONTEXT(Structure):
    _fields_ = [("Version", wintypes.ULONG),
                ("Flags", wintypes.ULONG),
                ("Reason", c_void_p)]


kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.PowerCreateRequest.argtypes = [POINTER(REASON_CONTEXT)]
kernel32.PowerCreateRequest.restype = wintypes.HANDLE
kernel32.PowerSetRequest.argtypes = [wintypes.HANDLE, ctypes.c_int]
kernel32.PowerSetRequest.restype = wintypes.BOOL
kernel32.PowerClearRequest.argtypes = [wintypes.HANDLE, ctypes.c_int]
kernel32.PowerClearRequest.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

POWER_REQUEST_CONTEXT_VERSION = 0
POWER_REQUEST_CONTEXT_SIMPLE_STRING = 0x1
PowerRequestExecutionRequired = 3

_power_request = None
_power_reason = None          # keep the wide-string buffer alive


def keep_awake_enable():
    """Register PowerRequestExecutionRequired. Returns True on success."""
    global _power_request, _power_reason
    reason = REASON_CONTEXT()
    reason.Version = POWER_REQUEST_CONTEXT_VERSION
    reason.Flags = POWER_REQUEST_CONTEXT_SIMPLE_STRING
    _power_reason = ctypes.create_unicode_buffer("PresenceWatch presence detection")
    reason.Reason = ctypes.cast(_power_reason, c_void_p)
    req = kernel32.PowerCreateRequest(ctypes.byref(reason))
    if not req or req == wintypes.HANDLE(-1).value:
        log("WARN: PowerCreateRequest failed (err={})".format(ctypes.get_last_error()))
        return False
    if not kernel32.PowerSetRequest(req, PowerRequestExecutionRequired):
        log("WARN: PowerSetRequest failed (err={})".format(ctypes.get_last_error()))
        kernel32.CloseHandle(req)
        return False
    _power_request = req
    log("PowerRequestExecutionRequired registered - S0ix standby preserved, only this process stays runnable")
    return True


def keep_awake_disable():
    global _power_request, _power_reason
    if _power_request:
        kernel32.PowerClearRequest(_power_request, PowerRequestExecutionRequired)
        kernel32.CloseHandle(_power_request)
        _power_request = None
        _power_reason = None


# --- S0ix standby blocker, held ONLY while screen is off ---
# PowerRequestExecutionRequired (3) above keeps ONLY this process runnable;
# the SYSTEM still enters S0ix (Modern Standby) and freezes other background
# processes. WorkBuddy is one of them: its relay heartbeat stops, the phone
# shows this PC as offline until the screen wakes.
# Fix: while the screen is off, additionally register PowerRequestSystemRequired
# (1) to pin the SYSTEM awake. The display still blacks out normally via
# SC_MONITORPOWER(off) - SystemRequired blocks standby, NOT screen-off.
# Released the moment the screen wakes, so no standby is blocked when present.
# Cost: no S0ix power saving during screen-off. Screen is the biggest power
# draw and it is off, so the extra draw is small. Acceptable for a desk PC.
_power_req_sys = None
_power_reason_sys = None
PowerRequestSystemRequired = 1


def standby_block_enable():
    """Pin the system awake (no S0ix) while screen is off. Returns bool."""
    global _power_req_sys, _power_reason_sys
    if _power_req_sys:
        return True
    reason = REASON_CONTEXT()
    reason.Version = POWER_REQUEST_CONTEXT_VERSION
    reason.Flags = POWER_REQUEST_CONTEXT_SIMPLE_STRING
    _power_reason_sys = ctypes.create_unicode_buffer("PresenceWatch screen-off relay keepalive")
    reason.Reason = ctypes.cast(_power_reason_sys, c_void_p)
    req = kernel32.PowerCreateRequest(ctypes.byref(reason))
    if not req or req == wintypes.HANDLE(-1).value:
        log("WARN: SystemRequired PowerCreateRequest failed (err={})".format(ctypes.get_last_error()))
        return False
    if not kernel32.PowerSetRequest(req, PowerRequestSystemRequired):
        log("WARN: SystemRequired PowerSetRequest failed (err={})".format(ctypes.get_last_error()))
        kernel32.CloseHandle(req)
        return False
    _power_req_sys = req
    log("SystemRequired ON - S0ix blocked while screen off (WorkBuddy relay stays alive)")
    return True


def standby_block_disable():
    global _power_req_sys, _power_reason_sys
    if _power_req_sys:
        kernel32.PowerClearRequest(_power_req_sys, PowerRequestSystemRequired)
        kernel32.CloseHandle(_power_req_sys)
        _power_req_sys = None
        _power_reason_sys = None
        log("SystemRequired OFF - S0ix standby restored")


# --- Power source: AC (plugged in) vs battery ---
# Policy: on AC, pin the system awake while screen is off so WorkBuddy's relay
# heartbeat survives (phone stays online). On battery, let Windows enter S0ix
# normally - short absences do not reach the screen-off threshold anyway, and
# long absences should save power. Unknown state -> treat as AC (safer: keeps
# phone online rather than silently dropping the relay).
class SYSTEM_POWER_STATUS(Structure):
    _fields_ = [("ACLineStatus", wintypes.BYTE),
                ("BatteryFlag", wintypes.BYTE),
                ("BatteryLifePercent", wintypes.BYTE),
                ("Reserved1", wintypes.BYTE),
                ("BatteryLifeTime", wintypes.DWORD),
                ("BatteryFullLifeTime", wintypes.DWORD)]


kernel32.GetSystemPowerStatus.argtypes = [POINTER(SYSTEM_POWER_STATUS)]
kernel32.GetSystemPowerStatus.restype = wintypes.BOOL


def on_ac_power():
    s = SYSTEM_POWER_STATUS()
    if kernel32.GetSystemPowerStatus(ctypes.byref(s)):
        return s.ACLineStatus == 1
    return True  # unknown -> assume AC, keep the relay alive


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
    log("=== PresenceWatch v9 start (AC/DC-aware standby policy, two-speed CALM/ALERT) ===")

    lock = acquire_lock()
    if lock is None:
        log("Another instance already running. Exit.")
        return 1

    # Ensure screens are on at startup (recover from a killed run).
    screen_on()
    log("Startup: broadcast MONITOR_ON")
    keep_awake_enable()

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
        keep_awake_disable()
        release_lock(lock)
        return 0

    cascade_path = os.path.join(cv2.data.haarcascades, "haarcascade_frontalface_default.xml")
    cascade = cv2.CascadeClassifier(cascade_path)
    if cascade.empty():
        log("ERROR: face cascade not loaded")
        release_lock(lock)
        return 1

    log("v9: AC->pin system / battery->allow S0ix. Two-speed scan. CALM={:.0f}s (camera 0 most of the time), "
        "GRACE_IDLE={:.0f}s after input stops, ALERT={:.0f}s between confirm scans, "
        "ABSENT_SCANS={}, INPUT_ACTIVE_WINDOW={:.0f}s. "
        "Any input/face -> CALM. Screen off: camera never opened (Intel crash fix), "
        "wake by mouse/keyboard only.".format(
            SCAN_CALM, GRACE_IDLE, SCAN_ALERT, ABSENT_SCANS, INPUT_ACTIVE_WINDOW))

    is_off = False
    ac_at_off = False                    # power source captured when screen went off
    mode = "CALM"                        # CALM (user present) / ALERT (no face seen)
    absent_scans = 0                     # consecutive no-face scans, only counted in ALERT
    input_baseline = last_input_tick()   # tick captured whenever screen goes off
    tick_seen = input_baseline           # last observed input tick (any state)
    # Backdate the idle clock so a fresh start does not treat the first few
    # seconds of stillness as "user stood up" and fire an immediate ALERT.
    last_input_time = time.monotonic() - INPUT_ACTIVE_WINDOW
    next_scan_at = time.monotonic() + SCAN_CALM   # first scan after a calm period
    was_input_active = False             # edge detector: input just went idle = "stood up"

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

    def to_calm(reason):
        """Back to low-frequency monitoring: user is known present."""
        nonlocal mode, absent_scans, next_scan_at
        mode = "CALM"
        absent_scans = 0
        next_scan_at = time.monotonic() + SCAN_CALM
        log("MODE: CALM ({}) -> next scan in {:.0f}s".format(reason, SCAN_CALM))

    def to_alert(reason, delay=None):
        """No face or input just stopped: confirm before turning screen off."""
        nonlocal mode, next_scan_at
        mode = "ALERT"
        wait = SCAN_ALERT if delay is None else delay
        next_scan_at = time.monotonic() + wait
        log("MODE: ALERT ({}) -> next scan in {:.0f}s".format(reason, wait))

    try:
        while True:
            # Poll every 0.3s. React to input instantly; scan only when due.
            now = time.monotonic()
            changed = check_input(now)
            input_idle = now - last_input_time

            # ---- SCREEN OFF: camera never opens (Intel driver crash). ----
            if is_off:
                # Track power source while off. AC -> pin system awake so the
                # WorkBuddy relay survives S0ix (phone online). Battery -> allow
                # S0ix so the laptop can actually sleep. Switch either way mid-
                # absence is handled here, not just at screen-off time.
                ac_now = on_ac_power()
                if ac_now != ac_at_off:
                    ac_at_off = ac_now
                    if ac_now:
                        standby_block_enable()
                        log("POWER: AC attached while off -> pin system (relay online)")
                    else:
                        standby_block_disable()
                        log("POWER: on battery while off -> allow S0ix standby")
                if changed:
                    t = last_input_tick()
                    if t is not None and input_baseline is not None and t != input_baseline:
                        if screen_on():
                            old_baseline = input_baseline
                            is_off = False
                            input_baseline = t
                            standby_block_disable()   # screen up -> allow S0ix again
                            to_calm("wake by keyboard/mouse (tick {}->{})".format(old_baseline, t))
                            log("ON: user input -> global screen on")
                        else:
                            log("ERROR: MONITOR_ON broadcast returned False")
                time.sleep(0.3)
                continue

            # ---- SCREEN ON ----
            # Keyboard/mouse input is the strongest presence signal. Any input
            # means the user is here, including head-down typing -> kill ALERT.
            if changed:
                if mode != "CALM" or absent_scans:
                    to_calm("keyboard/mouse activity")
                else:
                    # Still CALM, just refresh the due time from now.
                    next_scan_at = now + SCAN_CALM
                was_input_active = True
            else:
                # Edge detector: input JUST crossed from active to idle.
                # Do NOT scan immediately - a paused reader/typist is not a
                # person who stood up. Wait GRACE_IDLE seconds first, then
                # confirm with repeated scans. Any input in the grace window
                # cancels this and returns to CALM.
                # Fires once per idle period (not every 0.3s).
                if was_input_active and input_idle >= INPUT_ACTIVE_WINDOW:
                    was_input_active = False
                    if mode == "CALM":
                        to_alert("input went idle", delay=GRACE_IDLE)

            time.sleep(0.3)
            now = time.monotonic()
            input_idle = now - last_input_time

            # ---- due scan ----
            if now >= next_scan_at and input_idle >= INPUT_ACTIVE_WINDOW:
                found, frames = one_scan()
                # Input during the scan window (typing with head down) wins.
                if check_input(time.monotonic()):
                    found = True
                    to_calm("input during scan")
                elif found:
                    to_calm("face detected")
                else:
                    absent_scans += 1
                    if absent_scans >= ABSENT_SCANS:
                        if screen_off():
                            is_off = True
                            input_baseline = last_input_tick()
                            ac_at_off = on_ac_power()
                            if ac_at_off:
                                standby_block_enable()  # AC: pin system (WorkBuddy relay online)
                            else:
                                standby_block_disable()  # battery: allow S0ix standby
                            log("OFF: {} no-face ALERT scans + input idle {:.1f}s -> screen off [{}]".format(
                                absent_scans, input_idle, "AC" if ac_at_off else "BATTERY"))
                            absent_scans = 0
                        else:
                            log("ERROR: MONITOR_OFF broadcast returned False")
                    else:
                        to_alert("no face ({}/{})".format(absent_scans, ABSENT_SCANS))
                log("SCAN: face={} frames={} mode={} absent={} off={} input_idle={:.1f}s".format(
                    found, frames, mode, absent_scans, is_off, input_idle))

    except KeyboardInterrupt:
        log("Interrupted by user")
    finally:
        if is_off:
            screen_on()
            log("Exit: broadcast MONITOR_ON")
        standby_block_disable()   # never leave the system pinned awake on exit
        keep_awake_disable()
        release_lock(lock)
    return 0


if __name__ == "__main__":
    sys.exit(run())
