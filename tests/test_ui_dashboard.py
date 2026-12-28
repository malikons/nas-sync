"""The dashboard, pausing, settings and timers."""
import time
import pytest
from textual.widgets import Button, Checkbox, Input, Static, TabbedContent
from uitools import *          # noqa: F401,F403  helpers and the home fixture
from uitools import c, ui


@pytest.mark.asyncio
async def test_pause_and_remove_show_timer_problems(home, monkeypatch):
    h, nas = home; p = one_pair(h, nas); c.apply_schedule(p)
    monkeypatch.setenv("FAKE_SYSTEMCTL_FAIL", "disable")
    seen = []
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        monkeypatch.setattr(app, "notify", lambda text, **k: seen.append(text))
        await until(pilot, lambda: isinstance(app.screen, ui.Dashboard), "dashboard")
        monkeypatch.setattr(app.screen, "notify", lambda text, **k: seen.append(text))
        await pilot.press("p"); await until(pilot, lambda: c.load_pairs()[0].paused and seen, "pause")
        assert any("couldn't be paused" in t for t in seen), seen
        seen.clear(); await pilot.press("e"); await pilot.pause(0.3)
        await click(pilot, "#remove"); await click(pilot, "#yes")
        await until(pilot, lambda: not c.load_pairs() and seen, "removed")
        assert any("wasn't removed cleanly" in t for t in seen), seen


@pytest.mark.asyncio
async def test_next_sync_comes_from_the_timer(home, monkeypatch):
    h, nas = home; p = one_pair(h, nas)
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        await until(pilot, lambda: isinstance(app.screen, ui.Dashboard), "dashboard")
        await until(pilot, lambda: cell(app, "docs", "Next sync") == "not scheduled", "timer off")
        c.apply_schedule(p); monkeypatch.setenv("FAKE_TIMER_REALTIME", f"@{int(time.time()) + 7 * 60 + 30}")
        app.screen.check_timers()
        await until(pilot, lambda: cell(app, "docs", "Next sync") == "in 8 min", "timer time")
        c.write_state(p, status="ok", finished=time.time())
        monkeypatch.setenv("FAKE_SYSTEMCTL_FAIL", "show"); app.screen.check_timers()       # systemd can't tell
        await until(pilot, lambda: cell(app, "docs", "Next sync") == f"about in {p.interval} min", "estimate")


@pytest.mark.asyncio
@pytest.mark.parametrize("err", [c.SyncError("The settings are in use elsewhere."), PermissionError(13, "Permission denied")])
async def test_settings_errors_are_shown_not_crashes(home, monkeypatch, err):
    h, nas = home; p = one_pair(h, nas); c.apply_schedule(p)
    seen = []
    app = ui.NasSync()

    def boom(*a, **k):
        raise err
    async with app.run_test(size=(110, 36)) as pilot:
        monkeypatch.setattr(app, "notify", lambda text, **k: seen.append(text))
        await until(pilot, lambda: isinstance(app.screen, ui.Dashboard), "dashboard")
        monkeypatch.setattr(app.screen, "notify", lambda text, **k: seen.append(text))
        monkeypatch.setattr(c, "change_pair", boom); monkeypatch.setattr(c, "update_pairs", boom)
        await pilot.press("p"); await until(pilot, lambda: seen, "pause refused")
        assert not c.load_pairs()[0].paused
        await pilot.press("e"); await until(pilot, lambda: isinstance(app.screen, ui.Settings), "settings")
        monkeypatch.setattr(app.screen, "notify", lambda text, **k: seen.append(text))
        await pilot.press("ctrl+s"); await pilot.pause(0.3)
        assert isinstance(app.screen, ui.Settings) and str(app.screen.query_one("#rule-err", Static).render())
        seen.clear(); await click(pilot, "#remove"); await click(pilot, "#yes")
        await until(pilot, lambda: seen, "remove refused")
        assert app.is_running and [x.id for x in c.load_pairs()] == ["docs"]
        assert (c.units_dir() / "nas-sync-docs.timer").exists()       # nothing half-done: the timer stays
        monkeypatch.undo()


@pytest.mark.asyncio
async def test_timer_write_failure_after_saving_settings_is_a_warning(home, monkeypatch):
    h, nas = home; p = one_pair(h, nas)
    seen = []
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        monkeypatch.setattr(app, "notify", lambda text, **k: seen.append(text))
        await until(pilot, lambda: isinstance(app.screen, ui.Dashboard), "dashboard")
        monkeypatch.setattr(c, "apply_schedule", lambda p: (_ for _ in ()).throw(PermissionError(13, "Permission denied")))
        await pilot.press("e"); await until(pilot, lambda: isinstance(app.screen, ui.Settings), "settings")
        monkeypatch.setattr(app.screen, "notify", lambda text, **k: seen.append(text))
        await pilot.press("ctrl+s")
        await until(pilot, lambda: isinstance(app.screen, ui.Dashboard), "back on the dashboard")
        assert app.is_running and any("Permission denied" in t for t in seen), seen


@pytest.mark.asyncio
async def test_settings_saved_twice_or_left_while_saving(home, monkeypatch):
    h, nas = home; p = one_pair(h, nas)
    slow(monkeypatch, "apply_schedule", lambda *a: True, 0.8)
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        await until(pilot, lambda: isinstance(app.screen, ui.Dashboard), "dashboard")
        await pilot.press("e"); await until(pilot, lambda: isinstance(app.screen, ui.Settings), "settings")
        await pilot.press("ctrl+s"); await pilot.press("ctrl+s"); await pilot.pause(2.0)
        assert app.is_running and isinstance(app.screen, ui.Dashboard)
        await pilot.press("e"); await until(pilot, lambda: isinstance(app.screen, ui.Settings), "settings again")
        await pilot.press("ctrl+s"); await pilot.press("escape"); await pilot.pause(1.2)
        assert app.is_running and isinstance(app.screen, ui.Dashboard)


@pytest.mark.asyncio
async def test_a_sync_that_never_started_is_reported_on_any_screen(home, monkeypatch):
    h, nas = home; p = one_pair(h, nas)
    seen, pending = [], [(p, "The sync of “Docs” didn't start: boom")]
    monkeypatch.setattr(c, "failed_requests", lambda: [pending.pop()] if pending else [])
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        monkeypatch.setattr(app, "notify", lambda text, **k: seen.append(text))
        await until(pilot, lambda: isinstance(app.screen, ui.Dashboard), "dashboard")
        await pilot.press("l")
        await until(pilot, lambda: any("didn't start: boom" in t for t in seen), "reported")
        await pilot.pause(2.5); assert len([t for t in seen if "boom" in t]) == 1


@pytest.mark.asyncio
async def test_history_shows_conflicts_and_says_when_a_list_is_cut(home, monkeypatch):
    h, nas = home; p = one_pair(h, nas)
    c._add_history(p, {"time": time.time(), "seconds": 3.0, "up": 450, "down": 0, "del_local": 0, "del_remote": 0,
                       "conflicts": 2, "failed": [], "n_failed": 0,
                       "items": {"up": [f"f{i}" for i in range(200)], "conflicts": ["a.txt", "b.txt"]}})
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        await until(pilot, lambda: isinstance(app.screen, ui.Dashboard), "dashboard")
        await until(pilot, lambda: "2 changed on both sides" in str(app.screen.query_one("#detail-text", Static).render()), "summary")
        await pilot.press("l"); await until(pilot, lambda: isinstance(app.screen, ui.Activity), "log")
        await until(pilot, lambda: "and 250 more" in str(app.screen.query_one("#hist-text", Static).render()), "cut list")


@pytest.mark.asyncio
async def test_sync_now_that_cant_start_is_an_error_not_a_crash(home, monkeypatch):
    h, nas = home; p = one_pair(h, nas)
    monkeypatch.setattr(c, "start_run", lambda *a: (_ for _ in ()).throw(PermissionError(13, "Permission denied", "/x/starts")))
    seen = []
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        await until(pilot, lambda: isinstance(app.screen, ui.Dashboard), "dashboard")
        monkeypatch.setattr(app.screen, "notify", lambda text, **k: seen.append(text))
        await pilot.press("s"); await pilot.pause(0.2)
        assert app.is_running and any("Permission denied" in t for t in seen), seen


@pytest.mark.asyncio
async def test_a_second_save_while_saving_is_refused_not_lost(home, monkeypatch):
    h, nas = home; p = one_pair(h, nas)
    slow(monkeypatch, "apply_schedule", lambda *a: True, 1.0)
    seen = []
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        await until(pilot, lambda: isinstance(app.screen, ui.Dashboard), "dashboard")
        await pilot.press("e"); await until(pilot, lambda: isinstance(app.screen, ui.Settings), "settings")
        monkeypatch.setattr(app.screen, "notify", lambda text, **k: seen.append(text))
        await pilot.press("ctrl+s"); await pilot.pause(0.1)
        app.screen.query_one("#name", Input).value = "Changed"; await pilot.pause()
        await pilot.press("ctrl+s"); await pilot.pause(0.1)
        assert c.load_pairs()[0].name == "Docs" and any("still being saved" in t for t in seen), seen
