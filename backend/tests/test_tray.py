import importlib
import importlib.util
import sys

import pytest


@pytest.fixture
def tray(monkeypatch):
    if importlib.util.find_spec('pystray') is None or importlib.util.find_spec('PIL') is None:
        pytest.skip('cross-platform tray dependencies are not installed')
    monkeypatch.setenv('PYSTRAY_BACKEND', 'dummy')
    monkeypatch.setenv('PROXY_ADMIN_TOKEN', 'test-token')
    sys.modules.pop('app.tray', None)
    return importlib.import_module('app.tray')


def test_remaining_and_icon(tray):
    from app.tray_icons import COLORS, capacity_color, draw_provider_badge

    assert tray.remaining({'used_percent': 30}) == 70
    assert tray.remaining({'used_percent': 120}) == 0
    assert tray.remaining(None) is None
    assert '70% left · resets tomorrow' in tray.detail({'used_percent': 30, 'reset_str': 'tomorrow'})
    assert capacity_color(75) == COLORS['green']
    assert capacity_color(20) == COLORS['yellow']
    assert capacity_color(10) == COLORS['red']
    for name in ('codex', 'claude', 'antigravity'):
        badge = draw_provider_badge(name, size=24)
        assert badge.size == (24, 24)
        assert badge.getpixel((12, 12))[3] > 0

    data = {'config': {'selected_clis': ['codex', 'claude']},
            'rate_limits': {'codex': {'five_hour': {'used_percent': 30}}}}
    assert tray.usage_icon(data).size == (64, 64)
    assert tray.usage_icon({}, offline=True).size == (64, 64)


def test_selection_uses_shared_config(tray, monkeypatch):
    instance = tray.Tray()
    instance.data = {'config': {'selected_clis': ['codex']}, 'rate_limits': {}}
    sent = []
    monkeypatch.setattr(tray, 'request', lambda path, body: sent.append((path, body)))
    monkeypatch.setattr(instance, 'update', lambda: None)
    instance.select('claude')
    assert sent == [('/admin/status-bar/config', {'selected_clis': ['codex', 'claude']})]
    instance.select('codex')
    assert len(sent) == 1  # At least one provider must remain selected.
    assert instance.menu() is not None


def test_single_and_dual_provider_bars_and_colors(tray):
    from PIL import ImageColor
    from app.tray_icons import COLORS, PROVIDER_ACCENTS

    green = ImageColor.getrgb(COLORS['green'])
    yellow = ImageColor.getrgb(COLORS['yellow'])
    red = ImageColor.getrgb(COLORS['red'])
    track = ImageColor.getrgb(COLORS['track'])
    muted = ImageColor.getrgb(COLORS['muted'])

    # Single provider: 1 colored dot on left + dual 5h (y=10..27) and weekly (y=36..53) bars on right.
    claude_data = {
        'config': {'selected_clis': ['claude']},
        'rate_limits': {'claude': {'five_hour': {'used_percent': 80}, 'weekly': {'used_percent': 95}}},
    }
    icon_claude = tray.usage_icon(claude_data)
    assert icon_claude.getpixel((0, 0))[3] == 0
    assert icon_claude.getpixel((11, 32))[:3] == ImageColor.getrgb(PROVIDER_ACCENTS['claude'])
    assert icon_claude.getpixel((28, 18))[:3] == yellow  # 20% 5h left -> yellow
    assert icon_claude.getpixel((27, 44))[:3] == red      # 5% weekly left -> red

    # Two providers: 1 dot per provider on left shared by 5h (top) + weekly (bottom) bars on right.
    dual = {
        'config': {'selected_clis': ['codex', 'antigravity']},
        'rate_limits': {
            'codex': {'five_hour': {'used_percent': 'NaN'}, 'weekly': {'used_percent': 50}},
            'antigravity': {'five_hour': {'used_percent': 95}, 'weekly': {'used_percent': 20}},
        },
    }
    assert tray.primary_usage(dual) == ('Codex', 'Weekly', 50)
    dual_icon = tray.usage_icon(dual)
    assert dual_icon.getpixel((0, 0))[3] == 0
    assert dual_icon.getpixel((9, 15))[:3] == ImageColor.getrgb(PROVIDER_ACCENTS['codex'])
    assert dual_icon.getpixel((28, 7))[:3] == muted    # Codex missing 5h -> dashes
    assert dual_icon.getpixel((28, 22))[:3] == green   # Codex 50% weekly -> green
    assert dual_icon.getpixel((55, 22))[:3] == track   # Codex unfilled weekly track
    assert dual_icon.getpixel((9, 49))[:3] == ImageColor.getrgb(PROVIDER_ACCENTS['antigravity'])
    assert dual_icon.getpixel((23, 41))[:3] == red     # Antigravity 5% 5h -> red
    assert dual_icon.getpixel((28, 56))[:3] == green   # Antigravity 80% weekly -> green

    # Exhausted 0% weekly -> empty track; missing data -> muted dashes.
    dual['rate_limits']['codex']['weekly']['used_percent'] = 100
    assert tray.usage_icon(dual).getpixel((28, 22))[:3] == track
    dual['rate_limits'].pop('codex')
    assert tray.primary_usage(dual) == ('Codex', None, None)
    assert tray.usage_icon(dual).getpixel((28, 22))[:3] == muted


def test_tooltip_and_flyout_helpers(tray):
    data = {
        'config': {'selected_clis': ['codex', 'claude'], 'indicator_enabled': True},
        'rate_limits': {
            'codex': {'five_hour': {'used_percent': 28}, 'weekly': {'used_percent': 15}},
            'claude': {'five_hour': {'used_percent': 82}},
        },
    }
    tip = tray.format_tooltip(data)
    assert 'Codex: 5h 72% · Wk 85%' in tip
    assert 'Claude: 5h 18%' in tip
    assert len(tip) <= 127
    assert tray.format_tooltip({}, offline=True) == 'AgentBridge: gateway unavailable'

    from app.tray_flyout import format_updated_at
    assert format_updated_at('2026-11-30T10:15:00Z') is not None
    assert format_updated_at(1700000000) is not None


def test_refresh_interval_menu_and_selection(tray, monkeypatch):
    instance = tray.Tray()
    instance.data = {'config': {'refresh_interval_seconds': 5, 'selected_clis': ['antigravity']}, 'rate_limits': {}}
    sent = []
    monkeypatch.setattr(tray, 'request', lambda path, body: sent.append((path, body)))
    monkeypatch.setattr(instance, 'update', lambda: None)
    instance.select_interval(2)
    assert sent == [('/admin/status-bar/config', {'refresh_interval_seconds': 2})]
    assert instance.refresh_event.is_set()

    menu = instance.menu()
    assert menu.items[0].default is True
    interval_item = next(item for item in menu.items if getattr(item, 'text', '') == 'Refresh interval')
    sub_texts = [sub.text for sub in interval_item.submenu.items]
    assert any('2 seconds (Accurate, consumes battery)' in text for text in sub_texts)
    assert any('5 seconds (Balanced)' in text for text in sub_texts)
    assert any('10 seconds (Battery saver)' in text for text in sub_texts)
    assert any('30 seconds (Maximum battery saver)' in text for text in sub_texts)


def test_compact_display_and_refresh_settings(tray):
    compact = tray.usage_icon({'config': {'display_mode': 'compact'}})
    bars = tray.usage_icon({'config': {'display_mode': 'bars', 'selected_clis': ['codex']}})
    assert compact.getpixel((0, 0))[3] == 0
    assert bars.getpixel((0, 0))[3] == 0
    assert bars.getpixel((30, 18)) != compact.getpixel((30, 18))


def test_status_bar_config_rejects_invalid_display_and_interval():
    from pydantic import ValidationError
    from app.status_bar_config import StatusBarConfig
    assert StatusBarConfig().display_mode == 'bars'
    assert StatusBarConfig(refresh_interval_seconds=2, display_mode='compact').refresh_interval_seconds == 2
    with pytest.raises(ValidationError):
        StatusBarConfig(display_mode='widget')
    for seconds in (2, 5, 10, 30):
        assert StatusBarConfig(refresh_interval_seconds=seconds).refresh_interval_seconds == seconds
    for seconds in (1, 3, 4, 300):
        with pytest.raises(ValidationError):
            StatusBarConfig(refresh_interval_seconds=seconds)


def test_indicator_defaults_on_and_config_persists(tmp_path, monkeypatch):
    from app import status_bar_config
    path = tmp_path / 'status_bar_config.json'
    monkeypatch.setattr(status_bar_config, '_config_file_path', lambda: path)
    assert status_bar_config.load_status_bar_config().indicator_enabled is True
    path.write_text('{"display_mode":"compact"}')
    assert status_bar_config.load_status_bar_config().indicator_enabled is True
    config = status_bar_config.load_status_bar_config()
    config.indicator_enabled = False
    status_bar_config.save_status_bar_config(config)
    assert status_bar_config.load_status_bar_config().indicator_enabled is False


def test_tray_visibility_changes_without_stopping_polling(tray, monkeypatch):
    from types import SimpleNamespace
    instance = tray.Tray()
    instance.icon = SimpleNamespace(icon=None, title='', menu=None, visible=True, update_menu=lambda: None)
    response = {'config': {'indicator_enabled': False}, 'rate_limits': {}}
    monkeypatch.setattr(tray, 'request', lambda path: response)
    instance.update()
    assert instance.icon.visible is False
    assert not instance.stopped.is_set()
    def offline(path):
        raise OSError('offline')
    monkeypatch.setattr(tray, 'request', offline)
    instance.update()
    assert instance.icon.visible is False
    response['config']['indicator_enabled'] = True
    monkeypatch.setattr(tray, 'request', lambda path: response)
    instance.update()
    assert instance.icon.visible is True


def test_legacy_interval_migration_preserves_other_settings(tmp_path, monkeypatch):
    from app import status_bar_config
    path = tmp_path / 'status_bar_config.json'
    monkeypatch.setattr(status_bar_config, '_config_file_path', lambda: path)
    path.write_text('{"refresh_interval_seconds": 3, "display_mode": "compact"}')
    config = status_bar_config.load_status_bar_config()
    assert config.refresh_interval_seconds == 2
    assert config.display_mode == 'compact'
