"""Browse, Review, Recover and the log."""
import time
import pytest
from textual.widgets import Button, Checkbox, Input, Static, TabbedContent
from uitools import *          # noqa: F401,F403  helpers and the home fixture
from uitools import c, ui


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
        await until(pilot, lambda: mounted(s(), ui.Dashboard), "dashboard")
        await pilot.press("r"); await until(pilot, lambda: s().query_one("#pending").items, "pending")
        assert s().pending_id == shown["pending_id"]
        # meanwhile the timer finds more deletions and stores a larger list: the screen follows and says so
        seen = []; s().notify = lambda text, **k: seen.append(text)
        shutil.rmtree(nas / "Docs" / "n"); later = c.run(p); assert later["pending_id"] != shown["pending_id"]
        await until(pilot, lambda: s().pending_id == later["pending_id"], "list followed")
        assert any("changed" in t for t in seen), seen
        assert [i["path"] for i in s().query_one("#pending").items] == ["m", "n"] and later["pending_count"] == 60
        await click(pilot, "#approve"); await click(pilot, "#yes")   # approves exactly the list now shown
        await until(pilot, lambda: c.read_state(p)["status"] == "ok" and not c.is_running(p), "approved run")
        assert not list((h / "Docs").rglob("*.txt"))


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
        await until(pilot, lambda: mounted(app.screen, ui.Dashboard), "dashboard")
        await pilot.press("r"); await until(pilot, lambda: app.screen.query_one("#kept").items, "kept")
        assert "first 500 of 600" in str(app.screen.query_one("#kept-lead", Static).render())
        assert "first 1 of 3" in str(app.screen.query_one("#problems-lead", Static).render())


@pytest.mark.asyncio
async def test_screens_follow_a_finished_sync_and_wait_for_a_running_one(home, monkeypatch):
    h, nas = home; p = one_pair(h, nas)
    running = {"on": False}
    monkeypatch.setattr(c, "is_running", lambda pair: running["on"])
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        await until(pilot, lambda: mounted(app.screen, ui.Dashboard), "dashboard")
        await pilot.press("r"); await until(pilot, lambda: mounted(app.screen, ui.Review), "review")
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
        await until(pilot, lambda: mounted(app.screen, ui.Recover), "recover")
        put = nas / "Docs" / c.TRASH / "2026-12-28_201500_host" / "t.txt"; put.parent.mkdir(parents=True); put.write_text("t")
        c.write_state(p, status="ok", finished=time.time() + 10)
        await until(pilot, lambda: app.screen.query_one("#trash").items, "recover refreshed")
        running["on"] = True
        await until(pilot, lambda: app.screen.query_one("#untrash", Button).disabled, "recover held")
        running["on"] = False
        (nas / "Docs" / "x.txt").write_text("x")
        await pilot.press("escape"); await pilot.press("b")
        await until(pilot, lambda: mounted(app.screen, ui.Browse) and app.screen.query_one("#files").items, "browse")
        running["on"] = True; await pilot.pause(1.5)
        seen = []; monkeypatch.setattr(app.screen, "notify", lambda text, **k: seen.append(text))
        await pilot.press("n"); await pilot.pause(0.2)
        assert not isinstance(app.screen, ui.AskText) and any("sync of this folder is running" in t for t in seen)


@pytest.mark.asyncio
async def test_browse_shows_the_folder_asked_for_last(home, monkeypatch):
    h, nas = home; p = one_pair(h, nas)
    for d in ("slow", "fast"): (nas / "Docs" / d).mkdir(); (nas / "Docs" / d / f"in-{d}.txt").write_text("x")
    slow(monkeypatch, "list_dir", lambda pair, rel: rel == "slow")
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        await until(pilot, lambda: mounted(app.screen, ui.Dashboard), "dashboard")
        await pilot.press("b"); await until(pilot, lambda: mounted(app.screen, ui.Browse) and app.screen.query_one("#files").items, "browse")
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
        await until(pilot, lambda: mounted(app.screen, ui.Dashboard), "dashboard")
        for key in ("h", "u", "b"):
            await pilot.press(key); await pilot.pause(0.2); await pilot.press("escape")
            await until(pilot, lambda: mounted(app.screen, ui.Dashboard), "back")
        await pilot.pause(1.0)
        assert app.is_running and isinstance(app.screen, ui.Dashboard)


@pytest.mark.asyncio
async def test_browse_can_try_again_after_a_failure(home, monkeypatch):
    h, nas = home; p = one_pair(h, nas); (nas / "Docs" / "x.txt").write_text("x")
    real = c.list_dir; broken = {"on": True}
    monkeypatch.setattr(c, "list_dir", lambda *a: (_ for _ in ()).throw(c.SyncError("The NAS isn't reachable.")) if broken["on"] else real(*a))
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        await until(pilot, lambda: mounted(app.screen, ui.Dashboard), "dashboard")
        await pilot.press("b"); await until(pilot, lambda: mounted(app.screen, ui.Browse), "browse")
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
        await until(pilot, lambda: mounted(app.screen, ui.Dashboard), "dashboard")
        await pilot.press("b"); await until(pilot, lambda: mounted(app.screen, ui.Browse) and app.screen.query_one("#files").items, "browse")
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
        await until(pilot, lambda: mounted(app.screen, ui.Dashboard), "dashboard")
        await pilot.press("u"); await until(pilot, lambda: mounted(app.screen, ui.Recover) and app.screen.query_one("#trash").items, "recover")
        monkeypatch.setattr(app.screen, "notify", lambda text, **k: seen.append(text))
        t = app.screen.query_one("#trash"); t.marked = set(range(30))
        await click(pilot, "#untrash")
        note = lambda: str(app.screen.query_one("#sub-note", Static).render())
        await until(pilot, lambda: "Working:" in note() and "of 30" in note(), "progress")
        await pilot.press("x")
        await until(pilot, lambda: any("Stopped after" in x for x in seen), "stopped")
        restored = len(list((nas / "Docs").glob("t*.txt")))
        assert 0 < restored < 30 and any(f"Restored {restored} items. Stopped after {restored} of 30." == x for x in seen), seen
        await until(pilot, lambda: len(app.screen.query_one("#trash").items) == 30 - restored, "reloaded")
        assert len(app.screen.query_one("#trash").chosen()) == 30 - restored    # the ones not reached stay marked


@pytest.mark.asyncio
async def test_browse_note_clears_when_the_sync_ends(home, monkeypatch):
    h, nas = home; p = one_pair(h, nas); (nas / "Docs" / "x.txt").write_text("x")
    running = {"on": True}; monkeypatch.setattr(c, "is_running", lambda pair: running["on"])
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        await until(pilot, lambda: mounted(app.screen, ui.Dashboard), "dashboard")
        await pilot.press("b"); await until(pilot, lambda: mounted(app.screen, ui.Browse) and app.screen.query_one("#files").items, "browse")
        await until(pilot, lambda: app.screen.query_one("#sub-note").display, "note shown")
        running["on"] = False
        await until(pilot, lambda: not app.screen.query_one("#sub-note").display, "note cleared")


@pytest.mark.asyncio
async def test_marks_survive_a_reload_after_a_sync(home, monkeypatch):
    h, nas = home; p = one_pair(h, nas)
    b = nas / "Docs" / c.TRASH / "2026-12-28_201500_host"; b.mkdir(parents=True)
    for i in range(6): (b / f"t{i}.txt").write_text("t")
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        await until(pilot, lambda: mounted(app.screen, ui.Dashboard), "dashboard")
        await pilot.press("u"); await until(pilot, lambda: mounted(app.screen, ui.Recover) and app.screen.query_one("#trash").items, "recover")
        t = app.screen.query_one("#trash"); t.focus(); t.move_cursor(row=2)
        await pilot.press("space"); await pilot.press("space")          # marks t2 and t3, cursor on t4
        before = [i["path"] for i in t.chosen()]; cur = t.items[t.cursor_row]["path"]
        (b / "t0.txt").unlink()                                          # the list changes too
        c.write_state(p, status="ok", finished=time.time() + 5)
        await until(pilot, lambda: len(app.screen.query_one("#trash").items) == 5, "reloaded")
        t = app.screen.query_one("#trash")
        assert [i["path"] for i in t.chosen()] == before == ["t2.txt", "t3.txt"]
        assert t.items[t.cursor_row]["path"] == cur


@pytest.mark.asyncio
async def test_marks_are_cleared_after_the_action_that_used_them(home, monkeypatch):
    h, nas = home; p = one_pair(h, nas)
    for n in ("a", "b"):
        f = p.backups / f".bak.1.{n}.txt"; f.parent.mkdir(parents=True, exist_ok=True); f.write_text("old " + n)
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        await until(pilot, lambda: mounted(app.screen, ui.Dashboard), "dashboard")
        await pilot.press("u"); await until(pilot, lambda: mounted(app.screen, ui.Recover) and app.screen.query_one("#old").items, "recover")
        app.screen.query_one("#tabs", TabbedContent).active = "t-old"; await pilot.pause()
        t = app.screen.query_one("#old"); t.marked = {0, 1}
        await click(pilot, "#unold")
        await until(pilot, lambda: (h / "Docs" / "a.txt").exists() and not app.screen.acting, "restored")
        await pilot.pause(0.3)
        assert app.screen.query_one("#old").marked == set()


@pytest.mark.asyncio
async def test_a_failed_action_keeps_its_marks_and_other_tables_keep_theirs(home, monkeypatch):
    h, nas = home; p = one_pair(h, nas)
    b = nas / "Docs" / c.TRASH / "2026-12-28_201500_host"; b.mkdir(parents=True)
    for i in range(3): (b / f"t{i}.txt").write_text("t")
    for n in ("a", "b"):
        f = p.backups / f".bak.1.{n}.txt"; f.parent.mkdir(parents=True, exist_ok=True); f.write_text("old " + n)
    real_restore = c.restore_trash
    monkeypatch.setattr(c, "restore_trash", lambda *a: (_ for _ in ()).throw(c.SyncError("The NAS folder can't be reached right now.")))
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        await until(pilot, lambda: mounted(app.screen, ui.Dashboard), "dashboard")
        await pilot.press("u"); await until(pilot, lambda: mounted(app.screen, ui.Recover) and app.screen.query_one("#trash").items, "recover")
        t = app.screen.query_one("#trash"); t.focus(); t.move_cursor(row=0)
        await pilot.press("space"); await pilot.press("space")                # t0 and t1 marked
        await click(pilot, "#untrash")
        await until(pilot, lambda: not app.screen.acting, "failed")
        await pilot.pause(0.5)
        t = app.screen.query_one("#trash")
        assert [i["path"] for i in t.chosen()] == ["t0.txt", "t1.txt"]        # still marked, and shown as marked
        assert str(t.get_cell("0", "mark")) == "●"
        app.screen.query_one("#tabs", TabbedContent).active = "t-old"; await pilot.pause()
        app.screen.query_one("#old").marked = {0}
        app.screen.query_one("#old").update_cell("0", "mark", "●")
        monkeypatch.setattr(c, "restore_trash", real_restore)     # never undo(): that also undoes the throwaway HOME
        await click(pilot, "#unold"); await until(pilot, lambda: not app.screen.acting, "restored"); await pilot.pause(0.5)
        assert app.screen.query_one("#old").marked == set()
        assert [i["path"] for i in app.screen.query_one("#trash").chosen()] == ["t0.txt", "t1.txt"]


@pytest.mark.asyncio
async def test_a_partial_failure_unmarks_only_what_was_done(home, monkeypatch):
    h, nas = home; p = one_pair(h, nas)
    for n in ("a", "b", "c"):
        f = p.backups / f".bak.1.{n}.txt"; f.parent.mkdir(parents=True, exist_ok=True); f.write_text("old " + n)
    real = c.restore_backup
    monkeypatch.setattr(c, "restore_backup", lambda pair, file, path: (_ for _ in ()).throw(OSError(28, "No space left on device"))
                        if path == "c.txt" else real(pair, file, path))
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        await until(pilot, lambda: mounted(app.screen, ui.Dashboard), "dashboard")
        await pilot.press("u"); await until(pilot, lambda: mounted(app.screen, ui.Recover) and app.screen.query_one("#old").items, "recover")
        app.screen.query_one("#tabs", TabbedContent).active = "t-old"; await pilot.pause()
        t = app.screen.query_one("#old"); t.marked = {0, 1, 2}
        await click(pilot, "#unold")
        await until(pilot, lambda: not app.screen.acting, "done"); await pilot.pause(0.5)
        assert [i["path"] for i in app.screen.query_one("#old").chosen()] == ["c.txt"]


@pytest.mark.asyncio
async def test_copy_unmarks_files_that_were_already_here(home, monkeypatch):
    h, nas = home; p = one_pair(h, nas)
    for n in ("a", "b", "c"): (nas / "Docs" / f"{n}.txt").write_text(n)
    (h / "Docs" / "a.txt").write_text("mine")
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        await until(pilot, lambda: mounted(app.screen, ui.Dashboard), "dashboard")
        await pilot.press("b"); await until(pilot, lambda: mounted(app.screen, ui.Browse) and app.screen.query_one("#files").items, "browse")
        t = app.screen.query_one("#files"); t.marked = {0, 1, 2}
        await pilot.press("c")
        await until(pilot, lambda: (h / "Docs" / "c.txt").exists(), "copied"); await pilot.pause(0.5)
        assert app.screen.query_one("#files").marked == set() and (h / "Docs" / "a.txt").read_text() == "mine"


@pytest.mark.asyncio
async def test_a_closed_screen_never_acts_on_a_late_result(home):
    import contextvars, threading
    h, nas = home; p = one_pair(h, nas)
    app = ui.NasSync(); ran = []
    async with app.run_test(size=(110, 36)) as pilot:
        await until(pilot, lambda: mounted(app.screen, ui.Dashboard), "dashboard")
        await pilot.press("u"); await until(pilot, lambda: mounted(app.screen, ui.Recover), "recover")
        scr = app.screen; n = scr.ticket("probe")
        await pilot.press("escape"); await until(pilot, lambda: mounted(app.screen, ui.Dashboard), "back")
        ctx = contextvars.copy_context()                            # as a Textual worker runs: the app is known
        t = threading.Thread(target=ctx.run, args=(scr.later, "probe", n, lambda: ran.append(1))); t.start()
        await until(pilot, lambda: not t.is_alive(), "delivered")   # the event loop must keep running meanwhile
        live = app.screen; m = live.ticket("probe")
        t = threading.Thread(target=live.later, args=("probe", m, lambda: ran.append(2))); t.start()
        await until(pilot, lambda: not t.is_alive(), "delivered")
        assert ran == [2]          # the open screen gets its result; nothing runs for one that is gone
