"""
secure_viewer.py
────────────────────────────────────────────────────────────────────────────
Secure Dashboard Viewer for Windows

Uses Windows API  SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)
→ Any screenshot / screen recording / OBS capture shows PURE BLACK
→ The window looks completely normal to the person sitting at the PC

Usage:
    1. Start the server first:   python app.py
    2. Then run this viewer:     python secure_viewer.py

Requirements:
    pip install pywebview
────────────────────────────────────────────────────────────────────────────
"""

import ctypes
import ctypes.wintypes
import threading
import time
import sys
import os
import webview

# ── Config ────────────────────────────────────────────────────────────────────
SERVER_URL       = "http://127.0.0.1:5004"
WINDOW_TITLE     = "Trading Dashboard  [SECURE]"
WINDOW_WIDTH     = 1400
WINDOW_HEIGHT    = 900
SERVER_WAIT_SECS = 5          # seconds to wait for server to be ready

# Windows API constant
WDA_EXCLUDEFROMCAPTURE = 0x00000011   # Black in ALL capture tools

# ── Apply capture-protection to the window ────────────────────────────────────
def apply_capture_protection(hwnd: int) -> bool:
    """
    Call SetWindowDisplayAffinity with WDA_EXCLUDEFROMCAPTURE.
    Returns True on success, False if the API call failed.
    Requires Windows 10 2004 (build 19041) or later.
    """
    try:
        user32 = ctypes.windll.user32
        result = user32.SetWindowDisplayAffinity(
            ctypes.wintypes.HWND(hwnd),
            ctypes.c_uint(WDA_EXCLUDEFROMCAPTURE)
        )
        return bool(result)
    except Exception as e:
        print(f"[secure_viewer] SetWindowDisplayAffinity failed: {e}")
        return False


def find_and_protect_window(title: str, retries: int = 20, delay: float = 0.5):
    """
    Poll for the window handle by title, then apply capture protection.
    Runs in a background thread so it doesn't block webview startup.
    """
    user32 = ctypes.windll.user32
    hwnd = None

    for _ in range(retries):
        hwnd = user32.FindWindowW(None, title)
        if hwnd:
            break
        time.sleep(delay)

    if not hwnd:
        print("[secure_viewer] WARNING: Could not find window handle — "
              "capture protection NOT applied.")
        return

    ok = apply_capture_protection(hwnd)
    if ok:
        print(f"[secure_viewer] ✅ Capture protection ACTIVE  (hwnd={hwnd})")
        print("[secure_viewer]    Screenshots / screen recordings → BLACK")
    else:
        err = ctypes.get_last_error()
        print(f"[secure_viewer] ⚠️  Capture protection FAILED  "
              f"(hwnd={hwnd}, error={err})")
        print("[secure_viewer]    Requires Windows 10 build 19041+")


# ── Wait for server ───────────────────────────────────────────────────────────
def wait_for_server(url: str, timeout: int = 30):
    """Block until the Flask server responds, or timeout."""
    import urllib.request
    import urllib.error

    print(f"[secure_viewer] Waiting for server at {url} ...")
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            urllib.request.urlopen(url, timeout=2)
            print("[secure_viewer] Server is ready ✅")
            return True
        except Exception:
            time.sleep(1)
    print("[secure_viewer] ⚠️  Server did not respond — opening anyway.")
    return False


# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    print("=" * 60)
    print("  SECURE DASHBOARD VIEWER")
    print("  Screenshots / recordings will show BLACK")
    print("=" * 60)

    # Wait for Flask server
    wait_for_server(SERVER_URL, timeout=SERVER_WAIT_SECS)

    # Start protection thread BEFORE creating the window
    protect_thread = threading.Thread(
        target=find_and_protect_window,
        args=(WINDOW_TITLE,),
        daemon=True
    )
    protect_thread.start()

    # Create the webview window
    window = webview.create_window(
        title=WINDOW_TITLE,
        url=SERVER_URL,
        width=WINDOW_WIDTH,
        height=WINDOW_HEIGHT,
        resizable=True,
        min_size=(800, 600),
        text_select=False,          # disable text selection inside webview
        confirm_close=True,         # ask before closing
    )

    # Start webview (blocking — runs until window is closed)
    webview.start(debug=False)


if __name__ == "__main__":
    # Must run on Windows
    if sys.platform != "win32":
        print("ERROR: secure_viewer.py only works on Windows.")
        sys.exit(1)

    main()
