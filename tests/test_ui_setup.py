"""The setup wizard, and one walk through every screen."""
import time
import pytest
from textual.widgets import Button, Checkbox, Input, Static, TabbedContent
from uitools import *          # noqa: F401,F403  helpers and the home fixture
from uitools import c, ui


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
async def test_wizard_back_is_ignored_while_saving(home, monkeypatch):
    h, nas = home; (h / "Sync").mkdir()
    slow(monkeypatch, "add_pair", lambda *a: True, 1.0)
    app = ui.NasSync()
    async with app.run_test(size=(110, 36)) as pilot:
        await run_wizard(pilot, app, nas)
        await pilot.pause(0.1)
        assert app.screen.query_one("#back", Button).disabled
        app.screen.action_back(); await pilot.pause()                # Back by key or code: still ignored
        assert isinstance(app.screen, ui.Wizard) and app.screen.step == "review"
        await until(pilot, lambda: isinstance(app.screen, ui.Dashboard), "dashboard")
        assert [x.name for x in c.load_pairs()] == ["Workshop"]
