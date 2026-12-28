"""The settings file: checked before use, changed under a lock, setup safe to retry."""
import json, os, sys, threading, time
from pathlib import Path
import pytest
sys.path.insert(0, str(Path(__file__).parents[1]))
from nassync import core as c


def good(**kw):
    p = {"id": "docs", "name": "Docs", "local": "/home/u/Docs", "remote": "/mnt/nas/Docs", "share_id": "ab12",
         "interval": 10, "paused": False, "protect": True, "max_delete": 20, "versions": 5, "notify": True,
         "ignore": [".DS_Store"], "generation": "0123456789ab"}
    p.update(kw)
    return p


def write(raw):
    path = c.config_dir() / "config.json"; path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(raw if isinstance(raw, str) else json.dumps(raw))


def test_good_file_and_older_files_load():
    write({"version": 1, "folders": [good()]}); assert c.load_pairs()[0].generation == "0123456789ab"
    old = good(); del old["generation"]; old["future_setting"] = 1          # older and newer extra keys
    write({"version": 1, "folders": [old]}); assert c.load_pairs()[0].generation == ""


@pytest.mark.parametrize("raw,why", [
    ("{not json", "JSON"),
    ([], "folders"),
    ({"folders": [good()]}, "version"),
    ({"version": 2, "folders": [good()]}, "newer"),
    ({"version": 1, "folders": {}}, "folders"),
    ({"version": 1, "folders": ["x"]}, "folder 1"),
    ({"version": 1, "folders": [good(id="../x")]}, "id"),
    ({"version": 1, "folders": [good(), good(name="Two")]}, "twice"),
    ({"version": 1, "folders": [good(name="")]}, "name"),
    ({"version": 1, "folders": [good(local="relative/path")]}, "local"),
    ({"version": 1, "folders": [good(remote=5)]}, "remote"),
    ({"version": 1, "folders": [good(interval="10")]}, "interval"),
    ({"version": 1, "folders": [good(interval=0)]}, "interval"),
    ({"version": 1, "folders": [good(interval=True)]}, "interval"),
    ({"version": 1, "folders": [good(max_delete=-1)]}, "max_delete"),
    ({"version": 1, "folders": [good(versions=101)]}, "versions"),
    ({"version": 1, "folders": [good(protect="yes")]}, "protect"),
    ({"version": 1, "folders": [good(ignore="*.tmp")]}, "ignore"),
    ({"version": 1, "folders": [good(ignore=["a/b"])]}, "ignore"),
    ({"version": 1, "folders": [good(generation="../../x")]}, "generation"),
    ({"version": 1, "folders": [good(share_id=None)]}, "share_id"),
])
def test_bad_file_is_refused_with_the_reason(raw, why):
    write(raw)
    with pytest.raises(c.SyncError, match=why) as e:
        c.load_pairs()
    assert "config.json" in str(e.value)


def pair(i):
    return c.Pair(id=f"f{i}", name=f"F{i}", local=f"/home/u/F{i}", remote=f"/mnt/nas/F{i}")


def test_overlapping_changes_are_not_lost():
    c.save_pairs([])
    started = threading.Event()

    def slow(ps):
        started.set(); time.sleep(0.4); ps.append(pair(1))
    t = threading.Thread(target=c.update_pairs, args=(slow,)); t.start(); started.wait(5)
    c.update_pairs(lambda ps: ps.append(pair(2)))          # while the slow change is half-way
    t.join()
    assert sorted(p.id for p in c.load_pairs()) == ["f1", "f2"]


def test_change_that_fails_saves_nothing():
    c.save_pairs([pair(1)])

    def boom(ps):
        ps.append(pair(2)); raise c.SyncError("no")
    with pytest.raises(c.SyncError):
        c.update_pairs(boom)
    assert [p.id for p in c.load_pairs()] == ["f1"]


def test_settings_lock_gives_up_with_a_clear_message(monkeypatch):
    import fcntl
    monkeypatch.setattr(c, "CONFIG_LOCK_WAIT", 0.3)
    c.config_dir().mkdir(parents=True, exist_ok=True)
    with open(c.config_dir() / ".lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        with pytest.raises(c.SyncError, match="settings"):
            c.update_pairs(lambda ps: None)


def real_pair(root, i):
    return c.Pair(id=f"f{i}", name=f"F{i}", local=str(root / f"home/F{i}"), remote=str(root / f"nas/F{i}"))


def test_adding_the_same_folder_again_resumes_it(tmp_path):
    d = real_pair(tmp_path, 1); assert c.add_pair(d).id == "f1"
    first_gen = d.generation
    d.name = "Renamed"; assert c.add_pair(d).id == "f1"             # a retried setup
    got = c.load_pairs()
    assert [(p.id, p.name, p.share_id) for p in got] == [("f1", "Renamed", c.read_marker(d.remote))]
    assert got[0].generation != first_gen                             # retried: a fresh history


def test_id_taken_meanwhile_by_another_folder_gets_a_new_id(tmp_path):
    c.add_pair(real_pair(tmp_path, 1))
    other = c.Pair(id="f1", name="F1", local=str(tmp_path / "home/Other"), remote=str(tmp_path / "nas/Other"))
    assert c.add_pair(other).id == "f1-2"
    assert sorted(p.id for p in c.load_pairs()) == ["f1", "f1-2"]


def test_overlap_added_meanwhile_is_refused(tmp_path):
    c.add_pair(real_pair(tmp_path, 1))
    inside = c.Pair(id="x", name="X", local=str(tmp_path / "home/F1/sub"), remote=str(tmp_path / "nas/X"))
    with pytest.raises(c.SyncError, match="overlaps"):
        c.add_pair(inside)
    assert [p.id for p in c.load_pairs()] == ["f1"]


@pytest.mark.parametrize("local,remote", [
    ("/mnt/nas/F1/sub", "/mnt/nas/New"),        # new local folder inside another pair's NAS folder
    ("/home/u/New", "/home/u/F1/inner"),         # new NAS folder inside another pair's local folder
    ("/mnt/nas", "/mnt/other/New"),              # new local folder contains another pair's NAS folder
    ("/home/u/New", "/"),                        # the whole machine as the NAS folder
])
def test_cross_overlap_is_refused(local, remote):
    with pytest.raises(c.SyncError):
        c.check_folders(local, remote, [pair(1)])


def test_app_folders_are_refused():
    for bad in (c.data_dir() / "x", c.config_dir(), c.data_dir().parent):
        with pytest.raises(c.SyncError, match="nas-sync"):
            c.check_folders(str(bad), "/mnt/nas/New", [])
        with pytest.raises(c.SyncError, match="nas-sync"):
            c.check_folders("/home/u/New", str(bad), [])


def test_separate_folders_are_fine():
    c.check_folders("/home/u/New", "/mnt/nas/New", [pair(1)])


def test_refused_setup_leaves_the_other_folders_marker_alone(tmp_path):
    a = c.connect(c.Pair(id="a", name="A", local=str(tmp_path / "docs"), remote=str(tmp_path / "nas1")))
    c.save_pairs([a])
    mark = c.read_marker(a.local)
    b = c.Pair(id="b", name="B", local=str(tmp_path / "docs"), remote=str(tmp_path / "nas2"))
    with pytest.raises(c.SyncError):
        c.add_pair(b)                                # the same local folder: refused
    assert c.read_marker(a.local) == mark and not (tmp_path / "nas2").exists()


def test_add_pair_connects_the_folders(tmp_path):
    b = c.add_pair(c.Pair(id="b", name="B", local=str(tmp_path / "l"), remote=str(tmp_path / "r")))
    assert b.share_id and b.generation and c.read_marker(b.local) == c.read_marker(b.remote) == b.share_id
    assert c.load_pairs()[0].share_id == b.share_id
