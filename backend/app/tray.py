"""Cross-platform tray client for the local AgentBridge gateway."""
from __future__ import annotations

import json
import os
import sys
import threading
import urllib.parse
import urllib.request
import webbrowser

import pystray

from app.tray_flyout import TrayFlyout, format_updated_at
from app.tray_icons import primary_window_remaining, remaining, render_tray_icon

NAMES = {"codex": "Codex", "claude": "Claude Code", "antigravity": "Antigravity"}
SHORT_NAMES = {"codex": "Codex", "claude": "Claude", "antigravity": "Agy"}
INTERVAL_LABELS = {
    2: "2 seconds (Accurate, consumes battery)",
    5: "5 seconds (Balanced)",
    10: "10 seconds (Battery saver)",
    30: "30 seconds (Maximum battery saver)",
}
BASE = f"http://127.0.0.1:{int(os.environ.get('PROXY_PORT', '43187'))}"
TOKEN = os.environ['PROXY_ADMIN_TOKEN']


def request(path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Authorization": f"Bearer {TOKEN}"}
    if data is not None:
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(BASE + path, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=10) as response:
        return json.load(response)


def primary_usage(data):
    provider = (data.get('config') or {}).get('selected_clis', ['antigravity'])[0]
    windows = (data.get('rate_limits') or {}).get(provider) or {}
    label, value = primary_window_remaining(windows)
    return NAMES.get(provider, provider), label, value


def usage_icon(data, *, offline: bool = False):
    return render_tray_icon(data, offline=offline, size=64)


def unicode_bar(value: float, width: int = 8) -> str:
    filled = round(max(0.0, min(100.0, value)) / 100.0 * width)
    return '[' + ('█' * filled) + ('░' * (width - filled)) + ']'


def detail(window):
    value = remaining(window)
    if value is None:
        return 'Unavailable'
    reset = window.get('reset_str')
    return f'{unicode_bar(value)} {value:.0f}% left' + (f' · resets {reset}' if reset else '')


def format_tooltip(data: dict, *, offline: bool = False) -> str:
    """Build a multi-provider tooltip string fitting within Windows' 127-char limit."""
    if offline or not data:
        return 'AgentBridge: gateway unavailable'
    selected = list((data.get('config') or {}).get('selected_clis') or ['antigravity'])[:2]
    rate_limits = data.get('rate_limits') or {}
    parts = []
    for provider in selected:
        name = SHORT_NAMES.get(provider, provider)
        windows = rate_limits.get(provider) or {}
        five = remaining(windows.get('five_hour'))
        weekly = remaining(windows.get('weekly'))
        metrics = []
        if five is not None:
            metrics.append(f'5h {five:.0f}%')
        if weekly is not None:
            metrics.append(f'Wk {weekly:.0f}%')
        parts.append(f"{name}: {' · '.join(metrics)}" if metrics else f'{name}: unavailable')
    text = ' | '.join(parts) if parts else 'AgentBridge'
    return text[:124] + '...' if len(text) > 127 else text


class Tray:
    def __init__(self):
        self.data = {}
        self.offline = False
        self.stopped = threading.Event()
        self.refresh_event = threading.Event()
        self.indicator_enabled = True
        self.last_notif_id = 0
        self._notifs_primed = False
        self.flyout = TrayFlyout(
            on_select_cli=self.select,
            on_select_interval=self.select_interval,
            on_refresh=self.update,
            on_open_dashboard=self.open_dashboard,
            on_open_captain=self.open_captain,
            on_quit=self.quit,
        )
        self.icon = pystray.Icon('AgentBridge', usage_icon({}), 'AgentBridge')

    def open_dashboard(self):
        webbrowser.open(BASE + '/#admin_token=' + urllib.parse.quote(TOKEN, safe=''))

    def open_captain(self):
        webbrowser.open(BASE + '/#admin_token=' + urllib.parse.quote(TOKEN, safe='') + '&tab=captain')

    def toggle_flyout(self, *_args):
        self.flyout.toggle(self.data, offline=self.offline)

    def update(self):
        try:
            self.data = request('/admin/status-bar')
            self.offline = False
            self.indicator_enabled = self.data.get('config', {}).get('indicator_enabled', True)
            self.icon.icon = usage_icon(self.data)
            self.icon.title = format_tooltip(self.data)
            notifs = (self.data.get('captain') or {}).get('notifications') or []
            if not self._notifs_primed:
                self.last_notif_id = max((n.get('id', 0) for n in notifs), default=0)
                self._notifs_primed = True
            else:
                for n in notifs:
                    nid = int(n.get('id', 0))
                    if nid > self.last_notif_id:
                        self.last_notif_id = nid
                        try:
                            self.icon.notify(n.get('body') or '', f"[{n.get('project_name', 'Captain')}] {n.get('title', 'Update')}")
                        except Exception:
                            pass
        except Exception:
            self.data = {}
            self.offline = True
            self.icon.icon = usage_icon({}, offline=True)
            self.icon.title = format_tooltip({}, offline=True)
        self.flyout.update_data(self.data, offline=self.offline)
        self.icon.menu = self.menu()
        self.icon.update_menu()
        self.icon.visible = self.indicator_enabled

    def select(self, name):
        selected = list(self.data.get('config', {}).get('selected_clis', ['antigravity']))
        if name in selected and len(selected) > 1:
            selected.remove(name)
        elif name not in selected and len(selected) < 2:
            selected.append(name)
        else:
            return
        try:
            request('/admin/status-bar/config', {'selected_clis': selected})
        finally:
            self.update()

    def select_interval(self, seconds):
        try:
            request('/admin/status-bar/config', {'refresh_interval_seconds': seconds})
        finally:
            self.refresh_event.set()
            self.update()

    def menu(self):
        selected = self.data.get('config', {}).get('selected_clis', ['antigravity'])
        limits = self.data.get('rate_limits') or {}
        items = [pystray.MenuItem('Show usage popup', self.toggle_flyout, default=True), pystray.Menu.SEPARATOR]
        if not self.data:
            items.append(pystray.MenuItem('Gateway unavailable', None, enabled=False))
        for name in dict.fromkeys([*selected, *NAMES]):
            label = NAMES[name]
            windows = limits.get(name) or {}
            items.append(pystray.MenuItem(label, None, enabled=False))
            updated = format_updated_at(windows.get('updated_at'))
            err = windows.get('refresh_error')
            if updated or err:
                prefix = 'Stale · ' if windows.get('is_stale') else ''
                status = f'  {prefix}Updated {updated}' if updated else ''
                if err:
                    status = f'{status} · {err}' if status else f'  {err}'
                items.append(pystray.MenuItem(status, None, enabled=False))
            items += [pystray.MenuItem('  5-hour: ' + detail(windows.get('five_hour')), None, enabled=False),
                      pystray.MenuItem('  Weekly: ' + detail(windows.get('weekly')), None, enabled=False)]

        def action(name):
            return lambda icon, item: self.select(name)

        choices = [pystray.MenuItem(label, action(name),
                    checked=lambda item, n=name: n in self.data.get('config', {}).get('selected_clis', ['antigravity']),
                    enabled=(name in selected and len(selected) > 1) or (name not in selected and len(selected) < 2))
                   for name, label in NAMES.items()]

        def interval_action(seconds):
            return lambda icon, item: self.select_interval(seconds)

        interval_choices = [pystray.MenuItem(INTERVAL_LABELS.get(seconds, f'{seconds} seconds'),
                            interval_action(seconds),
                            checked=lambda item, value=seconds: self.data.get('config', {}).get('refresh_interval_seconds', 5) == value,
                            enabled=bool(self.data)) for seconds in (2, 5, 10, 30)]
        cap = self.data.get('captain') or {}
        cap_active = int(cap.get('active_missions', 0)) + int(cap.get('awaiting_approval', 0)) + int(cap.get('needs_input', 0))
        cap_label = f'Open Captain ({cap_active} active)' if cap_active else 'Open Captain'
        items.extend([pystray.Menu.SEPARATOR, pystray.MenuItem('Providers in tray (up to 2)', pystray.Menu(*choices)),
                      pystray.MenuItem('Refresh interval', pystray.Menu(*interval_choices)),
                      pystray.MenuItem(cap_label, lambda: self.open_captain()),
                      pystray.MenuItem('Open dashboard', lambda: self.open_dashboard()),
                      pystray.MenuItem('Refresh', lambda: self.update()),
                      pystray.MenuItem('Quit tray', self.quit)])
        return pystray.Menu(*items)

    def quit(self):
        self.flyout.close()
        self.stopped.set()
        self.refresh_event.set()
        self.icon.stop()

    def poll(self):
        while not self.stopped.is_set():
            self.update()
            interval = self.data.get('config', {}).get('refresh_interval_seconds', 5)
            self.refresh_event.wait(max(2, min(300, int(interval))))
            self.refresh_event.clear()

    def run(self):
        # pystray invokes setup on a worker only after the native event loop is ready.
        # Keep polling while hidden so the dashboard can turn the icon back on.
        self.icon.run(setup=lambda icon: self.poll())


if __name__ == '__main__':
    Tray().run()
