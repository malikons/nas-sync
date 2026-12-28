"""Timers: every systemctl step is checked, and a paused folder never syncs from its timer."""
import os, subprocess, sys, time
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


SRC = str(Path(__file__).resolve().parents[1])


def fake_installed():
    f = c.install_path(); f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("#!/bin/sh\necho OLD INSTALLED COPY\n"); f.chmod(0o755)


def test_source_tree_runs_its_own_code_even_when_installed():
    fake_installed()
    assert c.self_command() == [sys.executable, "-m", "nassync"]


def test_background_run_from_source_imports_this_tree(p, monkeypatch):
    fake_installed(); got = {}
    monkeypatch.setattr(c.subprocess, "Popen", lambda cmd, **kw: got.update(cmd=cmd, env=kw["env"]))
    c.start_run(p)
    assert got["cmd"][:3] == [sys.executable, "-m", "nassync"] and got["env"]["PYTHONPATH"].split(os.pathsep)[0] == SRC


def unit_command(p):
    """ExecStart and Environment of the service, read the way systemd reads them."""
    import shlex
    text = (c.units_dir() / f"nas-sync-{p.id}.service").read_text()
    env = {}
    for line in text.splitlines():
        if line.startswith("Environment="):
            k, _, v = shlex.split(line[len("Environment="):].replace("%%", "%"))[0].partition("=")
            env[k] = v
    cmd = next(shlex.split(l[len("ExecStart="):].replace("%%", "%").replace("$$", "$"))
               for l in text.splitlines() if l.startswith("ExecStart="))
    return cmd, env


def test_timer_from_source_starts_this_tree(p, tmp_path):
    fake_installed(); c.apply_schedule(p)
    cmd, env = unit_command(p)
    assert cmd[-3:] == ["run", "docs", "--timer"]
    r = subprocess.run([*cmd[:-3], "--version"], cwd="/", capture_output=True, text=True,
                       env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), **env})
    assert r.returncode == 0 and r.stdout.startswith("nas-sync "), r.stdout + r.stderr


def test_installed_app_runs_the_installed_copy(monkeypatch, tmp_path):
    arch = tmp_path / "nas-sync"; arch.write_text("x")
    monkeypatch.setattr(c, "running_archive", lambda: arch)
    fake_installed(); assert c.self_command() == [str(c.install_path())]
    c.install_path().unlink(); assert c.self_command() == [sys.executable, str(arch)]
    assert c.run_env() == {}


def test_awkward_source_path_survives_the_unit_file(p, monkeypatch):
    odd = Path('/tmp/my "src" 100% $HOME\\x')
    monkeypatch.setattr(c, "source_dir", lambda: odd); monkeypatch.delenv("PYTHONPATH", raising=False)
    c.apply_schedule(p)
    assert unit_command(p)[1] == {"PYTHONPATH": str(odd)}


def test_next_syncs_come_from_systemd(monkeypatch):
    a, b, c_ = (c.Pair(id=i, name=i, local=f"/l/{i}", remote=f"/r/{i}") for i in ("a", "b", "c"))
    c.systemctl("start", "nas-sync-a.timer"); c.systemctl("start", "nas-sync-b.timer")
    monkeypatch.setenv("FAKE_TIMER_REALTIME", "@1798500000")
    got = c.next_syncs([a, b, c_])
    assert got == {"a": 1798500000.0, "b": 1798500000.0, "c": None}         # c's timer isn't running
    monkeypatch.setenv("FAKE_TIMER_REALTIME", "")
    monkeypatch.setenv("FAKE_TIMER_MONOTONIC", "0")
    assert c.next_syncs([a]) == {"a": 0.0}            # running, no time yet: during its own sync
    mono = time.monotonic() + 3 * 3600 + 25 * 60 + 1.5
    h, rest = divmod(mono, 3600); m, s = divmod(rest, 60)
    monkeypatch.setenv("FAKE_TIMER_MONOTONIC", f"{int(h // 24)}d {int(h % 24)}h {int(m)}min {s:.6f}s")
    assert abs(c.next_syncs([a])["a"] - (time.time() + 3 * 3600 + 25 * 60 + 1.5)) < 2
    monkeypatch.setenv("FAKE_SYSTEMCTL_FAIL", "show")
    assert c.next_syncs([a]) is None                                     # systemd can't tell: unknown


@pytest.mark.parametrize("text, secs", [("0", None), ("infinity", None), ("", None), ("5min", 300.0),
                                        ("1w 2d 3h", 788400.0), ("250ms", 0.25), ("1y 1month", 34187400.0)])
def test_timespans(text, secs):
    assert c._timespan(text) == secs


def test_removing_without_user_systemd_is_quiet(p, monkeypatch):
    monkeypatch.setattr(c, "scheduler_ok", lambda: False)
    c.apply_schedule(p)                                 # writes nothing without a user systemd
    monkeypatch.setenv("FAKE_SYSTEMCTL_FAIL", "disable daemon-reload")     # what a missing bus looks like
    assert c.remove_schedule(p) is None
    assert not (c.units_dir() / "nas-sync-docs.timer").exists()
    assert c.uninstall() == []


def test_removing_a_timer_that_was_never_set_up_is_quiet(p, monkeypatch):
    monkeypatch.setenv("FAKE_SYSTEMCTL_FAIL", "disable")                    # "unit file does not exist"
    assert c.remove_schedule(p) is None


def test_removing_a_set_up_timer_still_reports_failures(p, monkeypatch):
    c.apply_schedule(p)
    monkeypatch.setenv("FAKE_SYSTEMCTL_FAIL", "disable")
    assert "wasn't removed cleanly" in c.remove_schedule(p)


def wait_for(cond, t=20):
    end = time.time() + t
    while time.time() < end:
        got = cond()
        if got:
            return got
        time.sleep(0.1)
    raise AssertionError("timed out")


def test_a_request_that_never_starts_is_reported(p):
    ghost = c.Pair(id="ghost", name="Ghost", local=p.local, remote=p.remote)       # not in the settings
    req = c.start_run(ghost)
    assert req
    got = wait_for(c.failed_requests)
    assert [(x.id, "isn't set up" in why or "No folder" in why or "ghost" in why) for x, why in got] == [("ghost", True)], got
    assert c.failed_requests() == []                                                # reported once


def test_a_request_that_ran_is_not_reported(p):
    Path(p.local).mkdir(); Path(p.remote).mkdir(); c.connect(p); c.save_pairs([p])
    req = c.start_run(p)
    wait_for(lambda: c._requests[req][1].poll() is not None)
    assert req in c.read_state(p).get("requests", [])
    assert c.failed_requests() == []


def test_a_manual_run_waits_for_the_running_one(p):
    import threading
    Path(p.local).mkdir(); Path(p.remote).mkdir(); c.connect(p); c.save_pairs([p])
    held = threading.Event()

    def other():
        with c.pair_lock(p):
            held.set(); time.sleep(1.5)
    t = threading.Thread(target=other); t.start(); held.wait()
    st = c.run(p, manual=True, wait=10, request="abc")
    t.join()
    assert not st.get("busy") and st["status"] == "ok" and "abc" in st["requests"]


def _hold(p, secs):
    import threading
    held = threading.Event()

    def other():
        with c.pair_lock(p):
            held.set(); time.sleep(secs)
    t = threading.Thread(target=other); t.start(); held.wait()
    return t


def test_a_waiting_run_skips_a_folder_removed_meanwhile(p):
    Path(p.local).mkdir(); Path(p.remote).mkdir(); c.connect(p); c.save_pairs([p])
    t = _hold(p, 1.0)
    c.save_pairs([])                                    # "Stop syncing" while the request waits
    st = c.run(p, manual=True, wait=10, request="r1"); t.join()
    assert st["status"] == "skipped" and "no longer" in st["message"]


def test_a_waiting_run_skips_a_folder_reconnected_meanwhile(p):
    Path(p.local).mkdir(); Path(p.remote).mkdir(); c.connect(p); c.save_pairs([p])
    t = _hold(p, 1.0)
    fresh = c.Pair(**{**p.__dict__, "generation": "fffffffffff0"}); c.save_pairs([fresh])
    st = c.run(p, manual=True, wait=10, request="r2"); t.join()
    assert st["status"] == "skipped" and "reconnected" in st["message"]


def test_a_waiting_run_uses_the_settings_as_they_are_now(p, monkeypatch):
    Path(p.local).mkdir(); Path(p.remote).mkdir(); c.connect(p); c.save_pairs([p])
    t = _hold(p, 1.0)
    newer = c.Pair(**{**p.__dict__, "max_delete": 3}); c.save_pairs([newer])
    used = []
    real = c._run
    monkeypatch.setattr(c, "_run", lambda pair, *a, **k: (used.append(pair.max_delete), real(pair, *a, **k))[1])
    c.run(p, manual=True, wait=10); t.join()
    assert used == [3]


def test_stop_cancels_requests_still_waiting(p):
    import fcntl
    Path(p.local).mkdir(); Path(p.remote).mkdir(); c.connect(p); c.save_pairs([p])
    p.dir.mkdir(parents=True, exist_ok=True)
    with open(p.dir / "lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)                   # "a sync is running" in another process
        req = c.start_run(p)
        wait_for(lambda: list((p.dir / "waiting").glob("*")) if (p.dir / "waiting").exists() else [])
        c.stop_run(p)
        proc = c._requests.get(req, (None, None))[1]
        assert proc is None or wait_for(lambda: proc.poll() is not None)
    assert c.failed_requests() == []                    # stopped on purpose: nothing to report


def test_without_user_systemd_no_unit_files_are_written(p, monkeypatch):
    monkeypatch.setattr(c, "scheduler_ok", lambda: False)
    assert "systemd" in c.apply_schedule(p)
    assert not (c.units_dir() / "nas-sync-docs.timer").exists()


def test_a_timer_that_cant_be_reached_is_reported_when_removed(p, monkeypatch):
    c.apply_schedule(p)                                 # installed while systemd answered
    monkeypatch.setattr(c, "scheduler_ok", lambda: False)  # now unreachable (ssh without a session bus)
    warn = c.remove_schedule(p)
    assert warn and "couldn't be stopped" in warn and not (c.units_dir() / "nas-sync-docs.timer").exists()


def test_stop_also_stops_a_request_that_is_still_starting(p):
    import fcntl
    Path(p.local).mkdir(); Path(p.remote).mkdir(); c.connect(p); c.save_pairs([p])
    p.dir.mkdir(parents=True, exist_ok=True)
    with open(p.dir / "lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        req = c.start_run(p)
        proc = c._requests[req][1]
        c.stop_run(p)                                   # at once: it hasn't reached the lock yet
        wait_for(lambda: proc.poll() is not None)
    assert req not in c.read_state(p).get("requests", [])


def test_a_run_waiting_when_stop_was_pressed_does_not_go_ahead(p):
    import threading
    Path(p.local).mkdir(); Path(p.remote).mkdir(); c.connect(p); c.save_pairs([p])
    t = _hold(p, 1.5)
    out = {}
    w = threading.Thread(target=lambda: out.update(c.run(p, manual=True, wait=10, request="r9")))
    w.start(); time.sleep(0.3)
    c.write_stop(p)                                     # what stop_run leaves for runs it can't reach
    t.join(); w.join()
    assert out["status"] == "skipped" and "stopped" in out["message"]


def test_an_installed_timer_is_still_updated_when_systemd_cant_be_reached(p, monkeypatch):
    c.apply_schedule(p)
    monkeypatch.setattr(c, "scheduler_ok", lambda: False)
    p.interval = 60
    assert c.apply_schedule(p)                          # a warning: it can't be loaded now
    assert "OnUnitInactiveSec=60min" in (c.units_dir() / "nas-sync-docs.timer").read_text()


def test_unpausing_without_reachable_systemd_still_enables_the_timer(p, monkeypatch):
    c.apply_schedule(p)
    wants = c.units_dir() / "timers.target.wants" / "nas-sync-docs.timer"
    monkeypatch.setattr(c, "scheduler_ok", lambda: False)
    p.paused = True; c.apply_schedule(p); assert not wants.exists()
    p.paused = False; c.apply_schedule(p)
    assert wants.is_symlink() and wants.resolve() == (c.units_dir() / "nas-sync-docs.timer").resolve()


def test_a_requested_sync_that_gave_up_waiting_says_why(p, monkeypatch, capsys):
    from nassync import __main__ as m
    monkeypatch.setattr(c, "run", lambda *a, **k: {"busy": True})
    monkeypatch.setattr(sys, "argv", ["nas-sync", "run", "docs", "--manual"])
    assert m.main() == 0
    assert "already running" in capsys.readouterr().err      # the window reports the last stderr line
