"""Shared by the UI tests: the app is driven through a real Textual pilot, in a throwaway home."""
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
    """Wait until ok() is true. On a timeout, say what ok() last raised, if it raised."""
    end, last = time.time() + t, None
    while time.time() < end:
        await pilot.pause(0.05)
        try:
            if ok(): return
            last = None
        except Exception as e:
            last = e
    raise AssertionError("timed out: " + what + (f" (last error: {last!r})" if last else "")) from last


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
    """A real mouse click on the button, scrolled into view first."""
    b = pilot.app.screen.query_one(sel, Button)
    b.scroll_visible(animate=False); await pilot.pause()
    assert not b.disabled, f"{sel} is disabled"
    assert await pilot.click(b), f"{sel} couldn't be clicked"
    await pilot.pause(0.1)


async def run_wizard(pilot, app, nas, name="Workshop"):
    s = lambda: app.screen
    await until(pilot, lambda: not s().query_one("#next").disabled, "checks"); await click(pilot, "#next")
    await until(pilot, lambda: s().mount_root == str(nas), "mounts"); await click(pilot, "#next")
    s().query_one("#name", Input).value = name; await pilot.pause(); await click(pilot, "#next")
    await click(pilot, "#next")
    await until(pilot, lambda: "Nothing is deleted" in str(s().query_one("#compare", Static).render()), "compare")
    await click(pilot, "#next")


def one_pair(h, nas):
    p = c.connect(c.Pair(id="docs", name="Docs", local=str(h / "Docs"), remote=str(nas / "Docs"), notify=False))
    c.save_pairs([p]); return p


def cell(app, pid, col):
    return str(app.screen.query_one("#folders-table").get_cell(pid, col))


def slow(monkeypatch, name, when, secs=1.0):
    """Make core.<name> slow for calls where when(*args) is true."""
    real = getattr(c, name)

    def f(*a, **k):
        if when(*a):
            time.sleep(secs)
        return real(*a, **k)
    monkeypatch.setattr(c, name, f)
