"""On-click Tkinter flyout popup displaying provider icons and color-coded usage bars."""
from __future__ import annotations

import datetime as dt
import queue
import sys
import threading
import time

from app.tray_icons import COLORS, capacity_color, draw_provider_badge, remaining

PROVIDER_NAMES = {"codex": "Codex", "claude": "Claude Code", "antigravity": "Antigravity"}
INTERVALS = (2, 5, 10, 30)


def format_updated_at(value) -> str | None:
    """Format an epoch timestamp or ISO-8601 string as a short local time string."""
    if value is None or value == "":
        return None
    try:
        if isinstance(value, (int, float)):
            stamp = dt.datetime.fromtimestamp(float(value))
        else:
            stamp = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone()
        return stamp.strftime("%I:%M %p").lstrip("0")
    except (ValueError, OSError, OverflowError, TypeError):
        return None


def _draw_canvas_bar(canvas, width: int, height: int, value: float | None) -> None:
    """Render a color-coded rounded progress bar onto a Tk Canvas."""
    canvas.delete("all")
    r = height // 2
    if value is None:
        dash_w = max(8, (width - 12) // 3)
        gap = (width - 3 * dash_w) // 2
        y0 = max(1, (height - 4) // 2)
        for idx in range(3):
            x0 = idx * (dash_w + gap)
            canvas.create_rectangle(x0, y0, x0 + dash_w, y0 + 4, fill=COLORS["muted"], outline="")
        return

    outline = COLORS["red"] if value <= 0 else ""
    _round_rect(canvas, 0, 0, width, height, r, fill=COLORS["track"], outline=outline)
    if value <= 0:
        return

    fill_w = max(max(4, height), round(width * value / 100.0))
    fill_w = min(width, fill_w)
    _round_rect(canvas, 0, 0, fill_w, height, min(r, fill_w // 2), fill=capacity_color(value), outline="")


def _round_rect(canvas, x0: int, y0: int, x1: int, y1: int, radius: int, **kwargs) -> None:
    """Draw a smooth pill/rounded rectangle on a Tk Canvas."""
    r = max(1, min(radius, (x1 - x0) // 2, (y1 - y0) // 2))
    points = [
        x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r,
        x1, y1 - r, x1, y1, x1 - r, y1, x0 + r, y1,
        x0, y1, x0, y1 - r, x0, y0 + r, x0, y0,
    ]
    canvas.create_polygon(points, smooth=True, **kwargs)


class TrayFlyout:
    """Thread-safe on-click popup card anchored near the Windows notification area."""

    def __init__(
        self,
        *,
        on_select_cli,
        on_select_interval,
        on_refresh,
        on_open_dashboard,
        on_open_captain,
        on_quit,
    ) -> None:
        self._callbacks = {
            "select_cli": on_select_cli,
            "select_interval": on_select_interval,
            "refresh": on_refresh,
            "dashboard": on_open_dashboard,
            "captain": on_open_captain,
            "quit": on_quit,
        }
        self._queue: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._available = False
        self._closed = False
        self._visible = False
        self._data: dict = {}
        self._offline = False
        self._last_pos: tuple[int, int] | None = None
        self._images: dict[str, object] = {}
        self._root = None
        self._popup = None

    def _ensure_started(self) -> bool:
        if self._closed:
            return False
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="agentbridge-tray-flyout", daemon=True)
            self._thread.start()
            self._ready.wait(timeout=3.0)
        return self._available

    def toggle(self, data: dict, offline: bool = False, cursor_pos: tuple[int, int] | None = None) -> bool:
        """Show or hide the flyout popup. Returns False if Tk UI is unavailable."""
        if not self._ensure_started():
            return False
        self._queue.put(("toggle", data, offline, cursor_pos))
        return True

    def update_data(self, data: dict, offline: bool = False) -> None:
        """Refresh popup contents if the flyout thread is running."""
        if self._available and not self._closed:
            self._queue.put(("update", data, offline))

    def close(self) -> None:
        """Shut down the Tk UI loop cleanly."""
        self._closed = True
        if self._available:
            self._queue.put(("quit",))
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=1.5)

    def _run(self) -> None:
        try:
            import tkinter as tk
            from PIL import ImageTk
        except Exception:
            self._available = False
            self._ready.set()
            return

        try:
            root = tk.Tk()
            root.withdraw()
        except Exception:
            self._available = False
            self._ready.set()
            return

        self._tk = tk
        self._image_tk = ImageTk
        self._root = root
        self._images = {
            key: ImageTk.PhotoImage(draw_provider_badge(key, size=24))
            for key in PROVIDER_NAMES
        }
        self._popup = tk.Toplevel(root)
        self._popup.withdraw()
        self._popup.overrideredirect(True)
        self._popup.attributes("-topmost", True)
        self._popup.configure(bg=COLORS["border"], padx=1, pady=1)
        self._popup.bind("<Escape>", lambda _e: self._hide())
        self._popup.bind("<FocusOut>", self._on_focus_out)

        self._available = True
        self._ready.set()
        root.after(60, self._drain)
        try:
            root.mainloop()
        finally:
            self._available = False

    def _drain(self) -> None:
        if self._closed:
            self._destroy()
            return
        try:
            while True:
                item = self._queue.get_nowait()
                cmd = item[0]
                if cmd == "quit":
                    self._destroy()
                    return
                if cmd == "toggle":
                    _, data, offline, cursor_pos = item
                    self._data = data
                    self._offline = offline
                    if self._visible:
                        self._hide()
                    else:
                        self._show(cursor_pos)
                elif cmd == "update":
                    _, data, offline = item
                    self._data = data
                    self._offline = offline
                    if self._visible:
                        self._render_contents()
        except queue.Empty:
            pass
        self._root.after(60, self._drain)

    def _destroy(self) -> None:
        try:
            self._visible = False
            self._images.clear()
            if self._popup is not None:
                self._popup.destroy()
                self._popup = None
            if self._root is not None:
                self._root.quit()
                self._root.destroy()
                self._root = None
        except Exception:
            pass

    def _on_focus_out(self, _event) -> None:
        if self._visible and self._root is not None:
            self._root.after(80, self._hide_if_unfocused)

    def _hide_if_unfocused(self) -> None:
        if not self._visible or self._popup is None:
            return
        try:
            if self._popup.focus_get() is None:
                self._hide()
        except Exception:
            self._hide()

    def _hide(self) -> None:
        self._visible = False
        if self._popup is not None:
            self._popup.withdraw()

    def _show(self, cursor_pos: tuple[int, int] | None) -> None:
        self._render_contents()
        self._popup.update_idletasks()
        width = max(330, self._popup.winfo_reqwidth())
        height = self._popup.winfo_reqheight()
        screen_w = self._popup.winfo_screenwidth()
        screen_h = self._popup.winfo_screenheight()

        if cursor_pos is None:
            cursor_pos = (self._popup.winfo_pointerx(), self._popup.winfo_pointery())
        cx, cy = cursor_pos
        if cx <= 0 and cy <= 0:
            cx, cy = screen_w - 24, screen_h - 56

        x = max(8, min(cx - width // 2, screen_w - width - 12))
        if cy > screen_h // 2:
            y = max(8, cy - height - 16)
        else:
            y = min(screen_h - height - 12, cy + 16)

        self._popup.geometry(f"{width}x{height}+{x}+{y}")
        self._popup.deiconify()
        self._popup.lift()
        self._popup.focus_force()
        self._visible = True

    def _run_async(self, name: str, *args) -> None:
        cb = self._callbacks.get(name)
        if cb is not None:
            threading.Thread(target=cb, args=args, daemon=True).start()

    def _render_contents(self) -> None:
        tk = self._tk
        for child in self._popup.winfo_children():
            child.destroy()

        container = tk.Frame(self._popup, bg=COLORS["bg"], padx=12, pady=10)
        container.pack(fill="both", expand=True)

        # Header
        header = tk.Frame(container, bg=COLORS["bg"])
        header.pack(fill="x", pady=(0, 8))
        tk.Label(
            header, text="AgentBridge", bg=COLORS["bg"], fg=COLORS["white"],
            font=("Segoe UI", 10, "bold"),
        ).pack(side="left")

        status_color = COLORS["red"] if self._offline or not self._data else COLORS["green"]
        status_text = "Offline" if self._offline or not self._data else "Live"
        tk.Label(
            header, text=f"● {status_text}", bg=COLORS["bg"], fg=status_color,
            font=("Segoe UI", 8, "bold"), padx=8,
        ).pack(side="left")

        self._action_btn(header, "Refresh", lambda: self._run_async("refresh")).pack(side="right")

        config = self._data.get("config") or {}
        selected = list(config.get("selected_clis") or ["antigravity"])
        rate_limits = self._data.get("rate_limits") or {}

        for key in dict.fromkeys([*selected, *PROVIDER_NAMES]):
            self._render_provider_card(container, key, key in selected, len(selected), rate_limits.get(key) or {})

        # Interval selector
        current_interval = config.get("refresh_interval_seconds", 5)
        interval_row = tk.Frame(container, bg=COLORS["bg"])
        interval_row.pack(fill="x", pady=(6, 6))
        tk.Label(
            interval_row, text="Refresh:", bg=COLORS["bg"], fg=COLORS["muted"],
            font=("Segoe UI", 8),
        ).pack(side="left", padx=(0, 6))
        for sec in INTERVALS:
            active = current_interval == sec
            btn = tk.Button(
                interval_row,
                text=f"{sec}s",
                command=lambda s=sec: self._run_async("select_interval", s),
                bg=COLORS["blue"] if active else COLORS["card"],
                fg=COLORS["bg"] if active else COLORS["white"],
                activebackground=COLORS["blue"],
                bd=0, padx=7, pady=2, cursor="hand2",
                font=("Segoe UI", 8, "bold" if active else "normal"),
            )
            btn.pack(side="left", padx=2)

        # Footer actions
        footer = tk.Frame(container, bg=COLORS["bg"])
        footer.pack(fill="x", pady=(4, 0))
        cap = self._data.get("captain") or {}
        cap_active = int(cap.get("active_missions", 0)) + int(cap.get("awaiting_approval", 0)) + int(cap.get("needs_input", 0))
        cap_label = f"Captain ({cap_active})" if cap_active else "Captain"

        self._action_btn(footer, "Dashboard", lambda: (self._hide(), self._run_async("dashboard"))).pack(side="left")
        self._action_btn(footer, cap_label, lambda: (self._hide(), self._run_async("captain"))).pack(side="left", padx=6)
        self._action_btn(footer, "Quit", lambda: (self._hide(), self._run_async("quit"))).pack(side="right")

    def _render_provider_card(self, parent, key: str, is_selected: bool, selected_count: int, limits: dict) -> None:
        tk = self._tk
        card = tk.Frame(parent, bg=COLORS["card"], padx=10, pady=8, highlightbackground=COLORS["track"], highlightthickness=1)
        card.pack(fill="x", pady=3)

        top = tk.Frame(card, bg=COLORS["card"])
        top.pack(fill="x")
        icon_img = self._images.get(key)
        if icon_img is not None:
            tk.Label(top, image=icon_img, bg=COLORS["card"]).pack(side="left", padx=(0, 8))
        tk.Label(
            top, text=PROVIDER_NAMES[key], bg=COLORS["card"], fg=COLORS["white"],
            font=("Segoe UI", 9, "bold"),
        ).pack(side="left")

        can_toggle = (is_selected and selected_count > 1) or (not is_selected and selected_count < 2)
        pin_bg = COLORS["blue"] if is_selected else COLORS["track"]
        pin_fg = COLORS["bg"] if is_selected else COLORS["white"]
        pin_btn = tk.Button(
            top,
            text="In Tray" if is_selected else "Pin",
            command=lambda k=key: self._run_async("select_cli", k),
            state="normal" if can_toggle else "disabled",
            bg=pin_bg, fg=pin_fg, disabledforeground=COLORS["muted"],
            bd=0, padx=8, pady=1, cursor="hand2" if can_toggle else "arrow",
            font=("Segoe UI", 7, "bold"),
        )
        pin_btn.pack(side="right")

        updated_str = format_updated_at(limits.get("updated_at"))
        error_str = limits.get("refresh_error")
        if updated_str or error_str:
            prefix = "Stale · " if limits.get("is_stale") else ""
            meta = f"{prefix}Updated {updated_str}" if updated_str else ""
            if error_str:
                meta = f"{meta} · {error_str}" if meta else str(error_str)
            tk.Label(
                card, text=meta[:58], bg=COLORS["card"],
                fg=COLORS["yellow"] if error_str or limits.get("is_stale") else COLORS["muted"],
                font=("Segoe UI", 7), anchor="w",
            ).pack(fill="x", pady=(3, 0))

        for win_key, label in (("five_hour", "5-hour"), ("weekly", "Weekly")):
            window = limits.get(win_key)
            val = remaining(window)
            row = tk.Frame(card, bg=COLORS["card"])
            row.pack(fill="x", pady=(5, 0))
            tk.Label(
                row, text=label, width=7, anchor="w",
                bg=COLORS["card"], fg=COLORS["muted"], font=("Segoe UI", 8),
            ).pack(side="left")

            bar = tk.Canvas(row, width=155, height=8, bg=COLORS["card"], highlightthickness=0)
            bar.pack(side="left", padx=(4, 8))
            _draw_canvas_bar(bar, 155, 8, val)

            val_text = f"{val:.0f}% left" if val is not None else "Unavailable"
            val_color = capacity_color(val) if val is not None else COLORS["muted"]
            tk.Label(
                row, text=val_text, width=10, anchor="e",
                bg=COLORS["card"], fg=val_color, font=("Segoe UI", 8, "bold"),
            ).pack(side="right")

            reset_str = window.get("reset_str") if isinstance(window, dict) else None
            if reset_str:
                tk.Label(
                    card, text=f"  resets {reset_str}", bg=COLORS["card"], fg=COLORS["muted"],
                    font=("Segoe UI", 7), anchor="w",
                ).pack(fill="x")

    def _action_btn(self, parent, text: str, command):
        return self._tk.Button(
            parent, text=text, command=command,
            bg=COLORS["card"], fg=COLORS["white"],
            activebackground=COLORS["track"], activeforeground=COLORS["white"],
            bd=0, padx=9, pady=3, cursor="hand2", font=("Segoe UI", 8),
        )
