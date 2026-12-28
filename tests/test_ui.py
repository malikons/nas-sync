"""Drives the real app through setup and the day-to-day screens."""
import asyncio, os, shutil, sys, time
from pathlib import Path
import pytest
sys.path.insert(0, str(Path(__file__).parents[1]))
from textual.widgets import Button, Checkbox, Input, Static, TabbedContent
from nassync import core as c, ui

SHOTS = os.environ.get("SHOTS")


def mounted(screen, kind):
    """The screen is of this kind and fully mounted: isinstance alone is true while it is still mounting."""
    return isinstance(screen, kind) and screen.is_mounted


async def until(pilot, ok, what, t=15):
    end = time.time() + t
    while time.time() < end:
        await pilot.pause(0.05)
        try:
            if ok(): return
        except Exception: pass
    raise AssertionError("timed out: " + what)


def snap(app, name):
    if SHOTS: app.save_screenshot(f"{name}.svg", path=SHOTS)


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"; h.mkdir()
    monkeypatch.setenv("HOME", str(h)); monkeypatch.setenv("XDG_CONFIG_HOME", str(h / ".config")); monkeypatch.setenv("XDG_DATA_HOME", str(h / ".data"))
    nas = tmp_path / "nas"; nas.mkdir()
    monkeypatch.setattr(c, "network_mounts", lambda *a: [(str(nas), "192.168.1.20:/volume1/data", "nfs"), ("/mnt/media", "192.168.1.20:/volume1/media", "nfs")])
    monkeypatch.setattr(c, "is_network_path", lambda p: p.startswith(str(nas)))
    monkeypatch.setattr(c, "scheduler_ok", lambda: True)
    return h, nas


async def click(pilot, sel):
    b = pilot.app.screen.query_one(sel, Button); b.scroll_visible(animate=False); b.press(); await pilot.pause(0.1)


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [(110, 36), (80, 24)])
async def test_everything(home, size):
    h, nas = home; big = size[0] == 110; tag = "" if big else "small-"
    (h / "Sync").mkdir()
    for i in range(6): (h / "Sync" / f"part-{i}.stl").write_text("x" * 5000)
    (nas / "Sync" / "Photos").mkdir(parents=True); (nas / "Sync" / "Photos" / "a [1].jpg").write_text("y" * 9000)
    app = ui.NasSync()
    async with app.run_test(size=size) as pilot:
        s = lambda: app.screen
        await until(pilot, lambda: not s().query_one("#next").disabled, "checks"); snap(app, tag + "1-check"); await click(pilot, "#next")
        await until(pilot, lambda: s().mount_root == str(nas), "mounts"); snap(app, tag + "2-nas")
        s().query_one("#want-mount", Checkbox).value = True; await pilot.pause(0.2); snap(app, tag + "2b-mount"); s().query_one("#want-mount", Checkbox).value = False
        await click(pilot, "#next"); assert s().query_one("#remote", Input).value == str(nas / "Sync")
        s().query_one("#remote", Input).value = "/tmp/elsewhere"; await click(pilot, "#next"); assert s().step == "folders" and s().query_one("#notnet").display
        snap(app, tag + "3b-warning"); s().query_one("#remote", Input).value = str(nas / "Sync")
        s().query_one("#name", Input).value = "Workshop"; await pilot.pause(); snap(app, tag + "3-folders"); await click(pilot, "#next")
        s().query_one("#max_delete", Input).value = "0"; await click(pilot, "#next"); assert s().step == "rules"
        s().query_one("#max_delete", Input).value = "20"; await pilot.pause(); snap(app, tag + "4-rules"); await click(pilot, "#next")
        await until(pilot, lambda: "copy 6 files" in str(s().query_one("#compare", Static).render()), "compare"); snap(app, tag + "5-review"); await click(pilot, "#next")
        await until(pilot, lambda: isinstance(s(), ui.Dashboard), "dashboard")
        p = c.load_pairs()[0]; ok = lambda n: (lambda: c.read_state(p).get("last_ok", 0) > n and not c.is_running(p))
        await until(pilot, ok(0), "first sync"); assert (nas / "Sync" / "part-1.stl").exists() and (h / "Sync/Photos/a [1].jpg").exists()
        # local delete stays; conflict; review
        (h / "Sync/part-0.stl").unlink(); t = time.time()
        (nas / "Sync/part-2.stl").write_text("nas newer"); (h / "Sync/part-2.stl").write_text("local older, longer"); os.utime(h / "Sync/part-2.stl", (t - 60, t - 60))
        await pilot.press("s"); await until(pilot, ok(t), "second sync"); assert (nas / "Sync/part-0.stl").exists()
        st = c.read_state(p); assert st["kept"] == ["part-0.stl"], st
        t = time.time(); c.run(p)      # bring the conflict copy here
        await until(pilot, lambda: s().conflicts.get("workshop") == 1, "conflict count"); await pilot.pause(1.2); snap(app, tag + "6-dashboard")
        await pilot.press("r"); await until(pilot, lambda: s().query_one("#conflicts").items, "conflicts"); await pilot.pause(0.3); snap(app, tag + "7-conflicts")
        t = time.time(); await click(pilot, "#usecopy"); await until(pilot, ok(t), "settle"); assert (nas / "Sync/part-2.stl").read_text().startswith("local")
        s().query_one("#tabs", TabbedContent).active = "t-kept"; await pilot.pause(2); snap(app, tag + "8-kept")
        t = time.time(); await click(pilot, "#bring"); await until(pilot, ok(t), "bring"); assert (h / "Sync/part-0.stl").exists(); await pilot.pause(2)
        await pilot.press("escape"); await pilot.pause(0.3)
        # browse and delete everywhere, then recover
        await pilot.press("b"); await until(pilot, lambda: len(s().query_one("#files").items) == 7, "browse"); snap(app, tag + "9-browse")
        await pilot.press("enter"); await until(pilot, lambda: s().rel == "Photos" and len(s().query_one("#files").items) == 1, "open"); await pilot.press("backspace")
        await until(pilot, lambda: len(s().query_one("#files").items) == 7, "up"); await pilot.press("space", "space", "d"); await pilot.pause(0.3); snap(app, tag + "10-delete")
        t = time.time(); await click(pilot, "#yes"); await until(pilot, ok(t), "delete"); assert not (h / "Sync/Photos/a [1].jpg").exists() and not (h / "Sync/part-0.stl").exists()
        await pilot.press("escape"); await pilot.pause(0.3); await pilot.press("u"); await until(pilot, lambda: len(s().query_one("#trash").items) == 3, "trash"); snap(app, tag + "11-trash")
        t = time.time(); await pilot.press("tab"); [i for i in s().query_one("#trash").items]; await click(pilot, "#untrash"); await until(pilot, ok(t), "untrash")
        await pilot.press("escape"); await pilot.pause(0.3)
        # large delete
        for f in (nas / "Sync").glob("part-*"): f.unlink()
        await pilot.press("s"); await until(pilot, lambda: c.read_state(p)["status"] == "approval" and not c.is_running(p), "approval"); await pilot.pause(1.3); snap(app, tag + "12-approval")
        await pilot.press("r"); await until(pilot, lambda: s().query_one("#pending").items, "pending"); await pilot.pause(0.3); snap(app, tag + "13-large-delete")
        t = time.time(); await click(pilot, "#putback"); await until(pilot, ok(t), "putback"); assert len(list((nas / "Sync").glob("part-*"))) >= 5; await pilot.pause(2)
        await pilot.press("escape"); await pilot.pause(0.3)
        await pilot.press("l"); await pilot.pause(0.5); snap(app, tag + "14-activity"); await pilot.press("escape"); await pilot.pause(0.3)
        await pilot.press("h"); await until(pilot, lambda: "Writable" in str(s().query_one("#rows", Static).render()), "health"); snap(app, tag + "15-health"); await pilot.press("escape"); await pilot.pause(0.3)
        await pilot.press("e"); await pilot.pause(0.4); snap(app, tag + "16-settings"); s().query_one("#name", Input).value = "Shop"; await click(pilot, "#save")
        await until(pilot, lambda: isinstance(s(), ui.Dashboard) and c.load_pairs()[0].name == "Shop", "save")
        await pilot.press("p"); await until(pilot, lambda: c.load_pairs()[0].paused, "pause"); await pilot.press("a"); await until(pilot, lambda: mounted(s(), ui.Wizard), "add")
        await click(pilot, "#back"); await until(pilot, lambda: isinstance(s(), ui.Dashboard), "back"); await pilot.press("e"); await pilot.pause(0.3)
        await click(pilot, "#remove"); await click(pilot, "#yes"); await until(pilot, lambda: mounted(s(), ui.Wizard) and not c.load_pairs(), "removed"); assert (h / "Sync/part-1.stl").exists()
        await pilot.pause(0.3)          # let the new screen settle before the app closes


@pytest.mark.asyncio
async def test_approve_covers_only_what_was_shown(home):
    h, nas = home
    p = c.connect(c.Pair(id="docs", name="Docs", local=str(h / "Docs"), remote=str(nas / "Docs"), notify=False))
    c.save_pairs([p])
    for d in ("m", "n"):
        for i in range(30):
            f = h / "Docs" / d / f"{i}.txt"; f.parent.mkdir(parents=True, exist_ok=True); f.write_text(d)
    assert c.run(p)["status"] == "ok"
    shutil.rmtree(nas / "Docs" / "m"); shown = c.run(p); assert shown["status"] == "approval"
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        s = lambda: app.screen
        await until(pilot, lambda: isinstance(s(), ui.Dashboard), "dashboard")
        await pilot.press("r"); await until(pilot, lambda: s().query_one("#pending").items, "pending")
        assert s().pending_id == shown["pending_id"]
        # meanwhile the timer finds more deletions and stores a larger list
        shutil.rmtree(nas / "Docs" / "n"); later = c.run(p); assert later["pending_id"] != shown["pending_id"]
        await click(pilot, "#approve"); await click(pilot, "#yes")
        await until(pilot, lambda: c.read_state(p).get("finished", 0) > later["finished"] and not c.is_running(p), "run")
        assert c.read_state(p)["status"] == "approval"
        assert len(list((h / "Docs").rglob("*.txt"))) == 60       # nothing that wasn't shown was removed
        await pilot.press("escape"); await pilot.pause(0.3)
        await pilot.press("r"); await until(pilot, lambda: s().query_one("#pending").items, "pending again")
        assert s().pending_id == c.read_state(p)["pending_id"]
        await click(pilot, "#approve"); await click(pilot, "#yes")
        await until(pilot, lambda: c.read_state(p)["status"] == "ok" and not c.is_running(p), "approved run")
        assert not list((h / "Docs").rglob("*.txt"))


async def run_wizard(pilot, app, nas, name="Workshop"):
    s = lambda: app.screen
    await until(pilot, lambda: not s().query_one("#next").disabled, "checks"); await click(pilot, "#next")
    await until(pilot, lambda: s().mount_root == str(nas), "mounts"); await click(pilot, "#next")
    s().query_one("#name", Input).value = name; await pilot.pause(); await click(pilot, "#next")
    await click(pilot, "#next")
    await until(pilot, lambda: "Nothing is deleted" in str(s().query_one("#compare", Static).render()), "compare")
    await click(pilot, "#next")


@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["start_run", "apply_schedule"])
async def test_setup_failing_after_save_is_partly_done(home, monkeypatch, what):
    h, nas = home; (h / "Sync").mkdir()
    def boom(*a, **k): raise OSError(f"{what} broke")
    monkeypatch.setattr(c, what, boom)
    seen = []
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        monkeypatch.setattr(app, "notify", lambda text, **k: seen.append(text))
        await run_wizard(pilot, app, nas)
        await until(pilot, lambda: isinstance(app.screen, ui.Dashboard), "dashboard despite the failure")
        assert [p.name for p in c.load_pairs()] == ["Workshop"]
        assert any(f"{what} broke" in t for t in seen), seen


def one_pair(h, nas):
    p = c.connect(c.Pair(id="docs", name="Docs", local=str(h / "Docs"), remote=str(nas / "Docs"), notify=False))
    c.save_pairs([p]); return p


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


def test_copied_text_says_what_was_left_alone():
    assert ui.copied_text([{"copied": 2, "skipped": []}]) == "Copied 2 files to this computer."
    t = ui.copied_text([{"copied": 1, "skipped": ["d/x.txt"]}])
    assert "1 file" in t and "d/x.txt" in t and "left as it is" in t
    assert ui.copied_text([{"copied": 0, "skipped": ["a", "b", "c", "d"]}]).startswith("Nothing needed copying.")


@pytest.mark.asyncio
async def test_review_says_when_a_list_is_shortened(home):
    h, nas = home; p = one_pair(h, nas)
    c.write_state(p, status="ok", kept=[f"k{i}" for i in range(500)], kept_count=600,
                  failed=["f1"], failed_count=3, stuck=[], stuck_count=0)
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        await until(pilot, lambda: isinstance(app.screen, ui.Dashboard), "dashboard")
        await pilot.press("r"); await until(pilot, lambda: app.screen.query_one("#kept").items, "kept")
        assert "first 500 of 600" in str(app.screen.query_one("#kept-lead", Static).render())
        assert "first 1 of 3" in str(app.screen.query_one("#problems-lead", Static).render())


def cell(app, pid, col):
    return str(app.screen.query_one("#folders-table").get_cell(pid, col))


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
async def test_screens_follow_a_finished_sync_and_wait_for_a_running_one(home, monkeypatch):
    h, nas = home; p = one_pair(h, nas)
    running = {"on": False}
    monkeypatch.setattr(c, "is_running", lambda pair: running["on"])
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        await until(pilot, lambda: isinstance(app.screen, ui.Dashboard), "dashboard")
        await pilot.press("r"); await until(pilot, lambda: isinstance(app.screen, ui.Review), "review")
        assert not app.screen.query_one("#kept").items
        c.write_state(p, status="ok", kept=["gone.txt"], kept_count=1, finished=time.time() + 5)
        await until(pilot, lambda: app.screen.query_one("#kept").items, "refreshed after the sync")
        assert not app.screen.query_one("#bring", Button).disabled
        running["on"] = True
        await until(pilot, lambda: app.screen.query_one("#bring", Button).disabled, "held while syncing")
        assert "sync of this folder is running" in str(app.screen.query_one("#sub-note", Static).render())
        running["on"] = False
        await until(pilot, lambda: not app.screen.query_one("#bring", Button).disabled, "free again")
        await pilot.press("escape"); await pilot.press("u")
        await until(pilot, lambda: isinstance(app.screen, ui.Recover), "recover")
        put = nas / "Docs" / c.TRASH / "2026-12-28_201500_host" / "t.txt"; put.parent.mkdir(parents=True); put.write_text("t")
        c.write_state(p, status="ok", finished=time.time() + 10)
        await until(pilot, lambda: app.screen.query_one("#trash").items, "recover refreshed")
        running["on"] = True
        await until(pilot, lambda: app.screen.query_one("#untrash", Button).disabled, "recover held")
        running["on"] = False
        (nas / "Docs" / "x.txt").write_text("x")
        await pilot.press("escape"); await pilot.press("b")
        await until(pilot, lambda: isinstance(app.screen, ui.Browse) and app.screen.query_one("#files").items, "browse")
        running["on"] = True; await pilot.pause(1.5)
        seen = []; monkeypatch.setattr(app.screen, "notify", lambda text, **k: seen.append(text))
        await pilot.press("n"); await pilot.pause(0.2)
        assert not isinstance(app.screen, ui.AskText) and any("sync of this folder is running" in t for t in seen)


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


def slow(monkeypatch, name, when, secs=1.0):
    """Make core.<name> slow for calls where when(*args) is true."""
    real = getattr(c, name)

    def f(*a, **k):
        if when(*a):
            time.sleep(secs)
        return real(*a, **k)
    monkeypatch.setattr(c, name, f)


@pytest.mark.asyncio
async def test_browse_shows_the_folder_asked_for_last(home, monkeypatch):
    h, nas = home; p = one_pair(h, nas)
    for d in ("slow", "fast"): (nas / "Docs" / d).mkdir(); (nas / "Docs" / d / f"in-{d}.txt").write_text("x")
    slow(monkeypatch, "list_dir", lambda pair, rel: rel == "slow")
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        await until(pilot, lambda: isinstance(app.screen, ui.Dashboard), "dashboard")
        await pilot.press("b"); await until(pilot, lambda: isinstance(app.screen, ui.Browse) and app.screen.query_one("#files").items, "browse")
        b = app.screen; b.rel = "slow"; b.load(); await pilot.pause(0.1); b.rel = "fast"; b.load()
        await pilot.pause(1.6)
        assert b.rel == "fast" and [i["name"] for i in b.query_one("#files").items] == ["in-fast.txt"]


@pytest.mark.asyncio
async def test_leaving_a_screen_while_it_loads_is_fine(home, monkeypatch):
    h, nas = home; p = one_pair(h, nas)
    for name, key in (("health", "h"), ("list_trash", "u"), ("list_dir", "b")):
        slow(monkeypatch, name, lambda *a: True, 0.6)
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        await until(pilot, lambda: isinstance(app.screen, ui.Dashboard), "dashboard")
        for key in ("h", "u", "b"):
            await pilot.press(key); await pilot.pause(0.2); await pilot.press("escape")
            await until(pilot, lambda: isinstance(app.screen, ui.Dashboard), "back")
        await pilot.pause(1.0)
        assert app.is_running and isinstance(app.screen, ui.Dashboard)


@pytest.mark.asyncio
async def test_exports_belong_to_the_server_they_came_from(home, monkeypatch):
    h, nas = home
    monkeypatch.setattr(c, "list_exports", lambda s: (time.sleep(1.0), ["/slow-share"])[1] if s == "slow" else ["/fast-share"])
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        s = lambda: app.screen
        await until(pilot, lambda: not s().query_one("#next").disabled, "checks"); await click(pilot, "#next")
        s().query_one("#want-mount", Checkbox).value = True; await pilot.pause()
        s().query_one("#server", Input).value = "slow"; await click(pilot, "#exports-btn")
        s().query_one("#server", Input).value = "fast"; s()._look(); await pilot.pause(1.4)
        assert s().query_one("#export").value == "/fast-share"
        s().query_one("#server", Input).value = "other"; await pilot.pause()
        seen = []; monkeypatch.setattr(s(), "notify", lambda text, **k: seen.append(text))
        await click(pilot, "#mount-btn")
        assert not isinstance(app.screen, ui.Ask) and any("other" in t for t in seen), seen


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
async def test_wizard_back_is_ignored_while_saving(home, monkeypatch):
    h, nas = home; (h / "Sync").mkdir()
    slow(monkeypatch, "add_pair", lambda *a: True, 1.0)
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        await run_wizard(pilot, app, nas)
        await pilot.pause(0.1); await click(pilot, "#back")
        assert isinstance(app.screen, ui.Wizard) and app.screen.step == "review"
        await until(pilot, lambda: isinstance(app.screen, ui.Dashboard), "dashboard")
        assert [x.name for x in c.load_pairs()] == ["Workshop"]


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
async def test_browse_can_try_again_after_a_failure(home, monkeypatch):
    h, nas = home; p = one_pair(h, nas); (nas / "Docs" / "x.txt").write_text("x")
    real = c.list_dir; broken = {"on": True}
    monkeypatch.setattr(c, "list_dir", lambda *a: (_ for _ in ()).throw(c.SyncError("The NAS isn't reachable.")) if broken["on"] else real(*a))
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        await until(pilot, lambda: isinstance(app.screen, ui.Dashboard), "dashboard")
        await pilot.press("b"); await until(pilot, lambda: isinstance(app.screen, ui.Browse), "browse")
        crumb = lambda: str(app.screen.query_one("#crumb", Static).render())
        await until(pilot, lambda: "isn't reachable" in crumb() and "r to try again" in crumb(), "failure shown")
        broken["on"] = False; await pilot.press("r")
        await until(pilot, lambda: app.screen.query_one("#files").items, "loaded on retry")


@pytest.mark.asyncio
async def test_browse_shows_a_long_folder_in_pages(home, monkeypatch):
    h, nas = home; p = one_pair(h, nas)
    many = [{"name": f"f{i:05}", "path": f"f{i:05}", "dir": False, "size": 1, "mtime": 0, "here": True} for i in range(4500)]
    monkeypatch.setattr(c, "list_dir", lambda *a: many)
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        await until(pilot, lambda: isinstance(app.screen, ui.Dashboard), "dashboard")
        await pilot.press("b"); await until(pilot, lambda: isinstance(app.screen, ui.Browse) and app.screen.query_one("#files").items, "browse")
        crumb = lambda: str(app.screen.query_one("#crumb", Static).render())
        assert len(app.screen.query_one("#files").items) == 2000 and "first 2000 of 4500" in crumb()
        await pilot.press("m"); await until(pilot, lambda: len(app.screen.query_one("#files").items) == 4000, "more")
        await pilot.press("m"); await until(pilot, lambda: len(app.screen.query_one("#files").items) == 4500, "all")
        assert "4500 items" in crumb()


@pytest.mark.asyncio
async def test_restoring_many_shows_progress_and_x_stops_it(home, monkeypatch):
    h, nas = home; p = one_pair(h, nas)
    b = nas / "Docs" / c.TRASH / "2026-12-28_201500_host"; b.mkdir(parents=True)
    for i in range(30): (b / f"t{i:02}.txt").write_text("t")
    slow(monkeypatch, "restore_trash", lambda *a: True, 0.1)
    seen = []
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        await until(pilot, lambda: isinstance(app.screen, ui.Dashboard), "dashboard")
        await pilot.press("u"); await until(pilot, lambda: isinstance(app.screen, ui.Recover) and app.screen.query_one("#trash").items, "recover")
        monkeypatch.setattr(app.screen, "notify", lambda text, **k: seen.append(text))
        t = app.screen.query_one("#trash"); t.marked = set(range(30))
        await click(pilot, "#untrash")
        note = lambda: str(app.screen.query_one("#sub-note", Static).render())
        await until(pilot, lambda: "Working:" in note() and "of 30" in note(), "progress")
        await pilot.press("x")
        await until(pilot, lambda: any("Stopped after" in x for x in seen), "stopped")
        restored = len(list((nas / "Docs").glob("t*.txt")))
        assert 0 < restored < 30 and any(f"Restored {restored} items. Stopped after {restored} of 30." == x for x in seen), seen
