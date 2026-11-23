"""DEX Pulse desktop assistant: a floating bot button that stays on screen.

    python desktop.py

Shows a small always-on-top bot button in the bottom-right corner of the screen.
Clicking it opens or closes the chat window only; it does not open the dashboard.
Drag the button to move it. Right-click it to quit.

It also starts monitoring unless the dashboard (or run_agent.py) already does,
so no browser needs to be open. Same rules as the dashboard chat: Claude answers
from measured data and can prepare a fix; only your Approve click runs it.
"""
import ctypes
import logging
import sys
import threading
import webbrowser
from pathlib import Path

import webview

import actions
import agent
import ai
import chat
import config
import db

log = logging.getLogger("dex.desktop")

UI_DIR = Path(__file__).resolve().parent / "desktop_ui"
BUBBLE_SIZE = 64          # the round button fills its (circle-clipped) window
CHAT_W, CHAT_H = 400, 620
GAP = 10                  # space between the button and the chat window
APPROVER = "employee (via desktop chat)"
SOURCE_LABEL = {"claude_cli": "Claude (via Claude Code)", "wif": "Claude API", "api_key": "Claude API",
                "rules": "Rule-based fallback", "system": ""}


def card(issue_id: int) -> dict | None:
    """Everything the chat needs to draw a fix card for one issue."""
    issue = db.get_issue(int(issue_id))
    rec = ((issue or {}).get("ai_summary") or {}).get("recommendation")
    if not issue or not rec:
        return None
    d, action, status = rec["dry_run"], rec["recommended_action"], issue["status"]
    return {
        "id": issue["id"],
        "title": actions.ACTION_LABEL[action].format(target=rec.get("action_target")),
        "status": status,
        "will": d.get("will", ""),
        "warnings": d.get("warnings") or [],
        "rollback": d.get("rollback", ""),
        "can_act": status in ("open", "deferred") and action != "none" and bool(d.get("allowed")),
        "go_label": "Fix now" if status == "deferred" else "Approve",
        "no_fix": status in ("open", "deferred") and action == "none",
        "outcome": ((issue.get("ai_summary") or {}).get("outcome") or {}).get("text"),
        "verify_sec": int(config.VERIFY_WAIT_SEC),
    }


class Desktop:
    """Owns both windows and the conversation. Kept private (underscore) so pywebview
    does not expose window objects to the page."""

    def __init__(self):
        self._history: list[dict] = []
        self._lock = threading.Lock()
        self._bubble = None
        self._chat = None
        self._chat_open = False
        self._placed_at = None     # where we last put the chat; None = never shown
        self._quitting = False
        self._monitor = None
        self._owns_monitor = False

    # ---------- window management ----------

    def _place_chat(self) -> None:
        """Open the chat next to the bot button, using its current (possibly resized) size.
        If the user has moved the chat (or resized it from the top/left), leave it where it is."""
        c = self._chat
        if self._placed_at is not None and (c.x, c.y) != self._placed_at:
            return
        w, h = c.width, c.height
        bx, by = self._bubble.x, self._bubble.y
        x = max(0, bx + BUBBLE_SIZE - w)
        y = by - h - GAP
        if y < 0:  # button near the top of the screen: open below it
            y = by + BUBBLE_SIZE + GAP
        c.move(x, y)
        self._placed_at = (x, y)

    def toggle_chat(self) -> bool:
        with self._lock:
            if self._chat_open:
                self._chat.hide()
                self._chat_open = False
            else:
                _make_resizable(self._chat)
                self._place_chat()
                self._chat.show()
                self._chat_open = True
                self._chat.evaluate_js("window.dexOnShow && window.dexOnShow()")
            return self._chat_open

    def hide_chat(self) -> None:
        with self._lock:
            if self._chat_open:
                self._chat.hide()
                self._chat_open = False

    def _on_chat_closing(self):
        """Alt+F4 on the chat hides it (the bot button needs the window later). Only quit() closes it."""
        if not self._quitting:
            self.hide_chat()
            return False   # cancel the close
        return True

    def quit(self) -> None:
        self._quitting = True
        agent.stop(self._monitor, self._owns_monitor)
        for w in (self._chat, self._bubble):
            try:
                w.destroy()
            except Exception:
                pass


class BubbleApi:
    def __init__(self, app: Desktop):
        self._app = app

    def toggle(self) -> bool:
        return self._app.toggle_chat()

    def status(self) -> dict:
        return {"waiting": len(actions.fixes_waiting()), "open": self._app._chat_open}

    def quit(self) -> None:
        self._app.quit()


class ChatApi:
    def __init__(self, app: Desktop):
        self._app = app

    def hello(self) -> dict:
        return {"backend": ai.status()["label"],
                "waiting": len(actions.fixes_waiting()),
                "history": [self._for_page(m) for m in self._app._history]}

    def _for_page(self, m: dict) -> dict:
        return {"role": m["role"], "content": m["content"],
                "source": SOURCE_LABEL.get(m.get("source", ""), m.get("source", "")),
                "cards": [c for c in (card(i) for i in m.get("proposals") or []) if c]}

    def ask(self, text: str) -> dict:
        text = (text or "").strip()
        if not text:
            return {}
        history = [{"role": m["role"], "content": m["content"]} for m in self._app._history]
        self._app._history.append({"role": "user", "content": text})
        reply = chat.answer(text, history)
        msg = {"role": "assistant", "content": reply["text"], "source": reply["source"],
               "proposals": reply.get("proposals") or []}
        self._app._history.append(msg)
        return self._for_page(msg)

    def card(self, issue_id: int) -> dict | None:
        return card(issue_id)

    def approve(self, issue_id: int) -> dict:
        res = actions.approve(int(issue_id), approver=APPROVER)
        if res["executed"]:
            text = (f"Done: {res['result']}. I'm measuring for {int(config.VERIFY_WAIT_SEC)} s "
                    "to check whether it actually helped.")
        else:
            text = f"I didn't run it: {res['reason']}"
        msg = {"role": "assistant", "content": text, "source": "system",
               "proposals": [int(issue_id)] if res["executed"] else []}
        self._app._history.append(msg)
        return self._for_page(msg)

    def reject(self, issue_id: int) -> dict:
        actions.reject(int(issue_id), approver=APPROVER, reason="rejected in desktop chat")
        msg = {"role": "assistant", "content": "OK, I won't change anything. It's logged as rejected.",
               "source": "system"}
        self._app._history.append(msg)
        return self._for_page(msg)

    def clear(self) -> None:
        self._app._history.clear()

    def hide(self) -> None:
        self._app.hide_chat()

    def open_dashboard(self) -> None:
        webbrowser.open(config.DASHBOARD_URL)


DWMWA_SYSTEMBACKDROP_TYPE = 38   # Windows 11 22H2+
DWMSBT_NONE = 1


def _clear_backdrop(hwnd: int, dwmapi=None) -> bool:
    """Turn off the Windows 11 system backdrop (Mica) for one window. Returns True on success.

    In dark mode pywebview gives every window a Mica backdrop. Windows paints it over the
    window's whole rectangle and ignores the circle region, so the round button showed a
    dark-grey box around it. Older Windows versions don't know the attribute; that is fine.
    """
    try:
        dwmapi = dwmapi or ctypes.windll.dwmapi
        value = ctypes.c_int(DWMSBT_NONE)
        return dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_SYSTEMBACKDROP_TYPE, ctypes.byref(value),
                                            ctypes.sizeof(value)) == 0
    except Exception as exc:
        log.debug("Could not turn off the window backdrop: %s", exc)
        return False


def _keep_backdrop_off(hwnd: int) -> None:
    """pywebview re-applies Mica when the Windows theme changes; switch it off again after it.

    Our handler is added after pywebview's own (which it adds when the window is created),
    so it runs last and wins.
    """
    try:
        from Microsoft.Win32 import SystemEvents  # pythonnet, already loaded by pywebview on Windows
        SystemEvents.UserPreferenceChanged += lambda _sender, _event: _clear_backdrop(hwnd)
    except Exception as exc:
        log.debug("Could not watch for theme changes: %s", exc)


def _make_round(window) -> None:
    """Clip the button window to a circle (Windows). pywebview's transparent windows
    show a grey square on Windows, so a window region is used instead, and the system
    backdrop that would still paint the full rectangle is turned off."""
    try:
        hwnd = window.native.Handle.ToInt32()
        scale = webview.screens[0].scale if webview.screens else 1.0
        d = int(round(BUBBLE_SIZE * scale))
        region = ctypes.windll.gdi32.CreateEllipticRgn(0, 0, d + 1, d + 1)
        ctypes.windll.user32.SetWindowRgn(hwnd, region, True)  # the window now owns the region
    except Exception:
        log.exception("Could not make the bot button round; it stays square")
        return
    _clear_backdrop(hwnd)
    _keep_backdrop_off(hwnd)


_resizable_done: set[int] = set()


def _make_resizable(window) -> None:
    """Give the frameless chat window a native resize border (all edges and corners,
    Windows snap included) without adding a title bar. Our own header stays the title bar."""
    if sys.platform != "win32":
        return
    try:
        hwnd = window.native.Handle.ToInt32()
        if hwnd in _resizable_done:
            return
        GWL_STYLE, WS_THICKFRAME, WS_CAPTION = -16, 0x00040000, 0x00C00000
        u = ctypes.windll.user32
        style = u.GetWindowLongW(hwnd, GWL_STYLE)
        u.SetWindowLongW(hwnd, GWL_STYLE, (style | WS_THICKFRAME) & ~WS_CAPTION)
        SWP_NOMOVE, SWP_NOSIZE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_FRAMECHANGED = 0x2, 0x1, 0x4, 0x10, 0x20
        u.SetWindowPos(hwnd, 0, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)
        _resizable_done.add(hwnd)
    except Exception:
        log.exception("Could not make the chat window resizable")


def build(app: Desktop | None = None) -> Desktop:
    """Create (not show) both windows. Call webview.start() afterwards."""
    app = app or Desktop()
    screen = webview.screens[0] if webview.screens else None
    sw, sh = (screen.width, screen.height) if screen else (1366, 768)
    bx, by = sw - BUBBLE_SIZE - 24, sh - BUBBLE_SIZE - 72   # clear of the taskbar

    on_windows = sys.platform == "win32"
    app._bubble = webview.create_window(
        "DEX Pulse", html=(UI_DIR / "bubble.html").read_text(encoding="utf-8"),
        js_api=BubbleApi(app), width=BUBBLE_SIZE, height=BUBBLE_SIZE, x=bx, y=by,
        min_size=(BUBBLE_SIZE, BUBBLE_SIZE),   # pywebview's default minimum is 200 x 100
        frameless=True, transparent=not on_windows, on_top=True, resizable=False, shadow=False,
        focus=False, easy_drag=False, background_color="#0F6E6E")
    if on_windows:
        app._bubble.events.shown += lambda: _make_round(app._bubble)
    app._chat = webview.create_window(
        "DEX Pulse assistant", html=(UI_DIR / "chat.html").read_text(encoding="utf-8"),
        js_api=ChatApi(app), width=CHAT_W, height=CHAT_H,
        x=max(0, bx + BUBBLE_SIZE - CHAT_W), y=max(0, by - CHAT_H - GAP),
        frameless=True, on_top=True, resizable=True, min_size=(340, 420), hidden=True,
        shadow=True, background_color="#FFFFFF")
    app._chat.events.closing += app._on_chat_closing
    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)-12s %(message)s", datefmt="%H:%M:%S")
    _monitor, owner = agent.start(role="desktop app")
    print(f"DEX Pulse desktop assistant on {config.DEVICE_ID} (AI: {ai.status()['label']}). "
          + ("Monitoring here." if owner else f"Monitoring already runs in {agent.monitor_location()}."))
    print("Click the bot button to open or close the chat. Right-click it to quit.")
    app = build()
    app._monitor, app._owns_monitor = _monitor, owner
    try:
        webview.start()
    finally:
        agent.stop(_monitor, owner)


if __name__ == "__main__":
    main()
