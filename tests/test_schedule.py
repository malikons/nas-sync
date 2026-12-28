"""Timers: every systemctl step is checked, and a paused folder never syncs from its timer."""
import os, sys
from pathlib import Path
import pytest
sys.path.insert(0, str(Path(__file__).parents[1]))
from nassync import core as c


@pytest.fixture
def p(tmp_path):
    p = c.Pair(id="docs", name="Docs", local=str(tmp_path / "l"), remote=str(tmp_path / "r"), notify=False)
    c.save_pairs([p])
    return p


def active(unit):
    return c.systemctl("is-active", "--quiet", unit).returncode == 0


def test_all_good(p):
    assert c.apply_schedule(p) is None and active("nas-sync-docs.timer")
    p.paused = True; assert c.apply_schedule(p) is None and not active("nas-sync-docs.timer")
    assert c.remove_schedule(p) is None


@pytest.mark.parametrize("fail", ["daemon-reload", "enable", "restart"])
def test_failed_start_is_reported(p, monkeypatch, fail):
    monkeypatch.setenv("FAKE_SYSTEMCTL_FAIL", fail)
    warn = c.apply_schedule(p); assert warn and "fake failure" in warn


def test_failed_pause_is_reported_and_timer_runs_do_nothing(p, monkeypatch, capsys):
    c.apply_schedule(p)
    monkeypatch.setenv("FAKE_SYSTEMCTL_FAIL", "disable")
    p.paused = True; c.save_pairs([p])
    warn = c.apply_schedule(p); assert warn and "paus" in warn and active("nas-sync-docs.timer")
    unit = (c.units_dir() / "nas-sync-docs.service").read_text(); assert '"--timer"' in unit
    from nassync import __main__ as cli
    monkeypatch.setattr(sys, "argv", ["nas-sync", "run", "docs", "--timer"])
    assert cli.main() == 0 and "paused" in capsys.readouterr().out
    assert not (p.dir / "state.json").exists()                 # it didn't even start a sync


def test_failed_removal_is_reported(p, monkeypatch):
    c.apply_schedule(p)
    monkeypatch.setenv("FAKE_SYSTEMCTL_FAIL", "disable")
    warn = c.remove_schedule(p); assert warn and "fake failure" in warn
    assert not list(c.units_dir().glob("nas-sync-docs*"))     # the files are gone anyway


def test_uninstall_reports_problems(p, monkeypatch, capsys):
    c.apply_schedule(p)
    monkeypatch.setenv("FAKE_SYSTEMCTL_FAIL", "disable")
    from nassync import __main__ as cli
    monkeypatch.setattr(sys, "argv", ["nas-sync", "uninstall"])
    assert cli.main() == 1 and "fake failure" in capsys.readouterr().out
