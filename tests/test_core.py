"""End-to-end tests of the engine with real Unison: one NAS folder, several machines."""
import json, os, shutil, sys, time, signal, subprocess
from pathlib import Path
import pytest
sys.path.insert(0, str(Path(__file__).parents[1]))
from nassync import core as c


class World:
    def __init__(self, tmp, mp):
        self.tmp, self.mp = tmp, mp
        self.nas = tmp / "mnt" / "My Share" / "Sync"
        self.pairs = {}

    def use(self, m):
        self.mp.setenv("HOME", str(self.tmp / m))
        self.mp.setenv("XDG_CONFIG_HOME", str(self.tmp / m / ".config"))
        self.mp.setenv("XDG_DATA_HOME", str(self.tmp / m / ".data"))

    def add(self, m, **kw):
        self.use(m)
        p = c.Pair(id="docs", name="Docs", local=str(self.tmp / m / "My Docs"), remote=str(self.nas), notify=False, **kw)
        self.pairs[m] = c.connect(p)
        c.save_pairs([p])
        return Path(p.local)

    def sync(self, *ms, expect="ok", **kw):
        """Sync each machine in turn. Every one must end in `expect` (None: don't check).
        Returns the last state; all of them are in self.states."""
        self.states = {}
        for m in ms:
            self.use(m)
            st = self.states[m] = c.run(self.pairs[m], **kw)
            if expect is not None:
                assert st.get("status") == expect, f"{m}: {st.get('status')}: {st.get('message')}"
        return st

    def tree(self, root):
        return sorted(k for k in c.walk_files(str(root)))


@pytest.fixture
def w(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def put(p, text, dt=0):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    if dt:
        t = time.time() + dt
        os.utime(p, (t, t))


def three(w):
    a, b, d = w.add("a"), w.add("b"), w.add("c")
    put(a / "one.txt", "1", -100); put(a / "sub dir" / "två [x] {y}.txt", "2", -100); put(a / "three.txt", "3", -100)
    assert w.sync("a", "b", "c")["status"] == "ok"
    return a, b, d


def test_spread_edit_and_odd_names(w):
    a, b, d = three(w)
    assert w.tree(a) == w.tree(b) == w.tree(d) == w.tree(w.nas) and len(w.tree(a)) == 3
    put(d / "one.txt", "edited"); w.sync("c", "a")
    assert (a / "one.txt").read_text() == "edited"
    h = c.read_history(w.pairs["a"])
    assert h[0]["items"]["down"] == ["one.txt"]


def test_ignored(w):
    a, b, _ = three(w)
    put(a / ".DS_Store", "x"); put(a / "sub dir/Thumbs.db", "x"); put(a / "#recycle/f", "x"); w.sync("a")
    assert len(w.tree(w.nas)) == 3


def test_local_delete_stays_and_bring_back(w):
    a, b, _ = three(w)
    (a / "one.txt").unlink(); shutil.rmtree(a / "sub dir")
    st = w.sync("a"); assert st["status"] == "ok" and sorted(st["kept"]) == ["one.txt", "sub dir"]
    w.sync("b", "a")
    assert "one.txt" in w.tree(w.nas) and "one.txt" in w.tree(b) and "one.txt" not in w.tree(a)
    c.bring_back(w.pairs["a"], "one.txt"); c.bring_back(w.pairs["a"], "sub dir")
    st = w.sync("a"); assert st["kept"] == [] and w.tree(a) == w.tree(b)


def test_delete_everywhere_and_restore(w):
    a, b, d = three(w)
    w.use("a"); c.delete_everywhere(w.pairs["a"], ["one.txt", "sub dir"])
    w.sync("a", "b", "c")
    assert w.tree(a) == w.tree(b) == w.tree(d) == ["three.txt"]
    t = c.list_trash(w.pairs["b"]); assert len(t) == 2
    for x in t: c.restore_trash(w.pairs["b"], x["batch"], x["path"])
    w.sync("a", "b", "c"); assert len(w.tree(a)) == len(w.tree(d)) == 3
    assert c.list_trash(w.pairs["b"]) == []


def test_rename(w):
    a, b, _ = three(w); w.use("a")
    c.rename_everywhere(w.pairs["a"], "one.txt", "uno.txt"); w.sync("a", "b")
    assert "uno.txt" in w.tree(b) and "one.txt" not in w.tree(b)
    with pytest.raises(c.SyncError): c.rename_everywhere(w.pairs["a"], "uno.txt", "three.txt")
    with pytest.raises(c.SyncError): c.rename_everywhere(w.pairs["a"], "uno.txt", "../x")


@pytest.mark.parametrize("use_copy", [True, False])
def test_conflict(w, use_copy):
    a, b, d = three(w)
    put(a / "one.txt", "from a", -20); put(b / "one.txt", "from bb", -5)
    w.sync("a", "b", "a", "b")
    assert (a / "one.txt").read_text() == "from bb"
    con = c.list_conflicts(w.pairs["a"]); assert len(con) == 1 and con[0]["orig"] == "one.txt"
    assert (a / con[0]["path"]).read_text() == "from a"
    w.use("a"); c.settle_conflict(w.pairs["a"], con[0], use_copy)
    w.sync("a", "b", "c", "a")
    want = "from a" if use_copy else "from bb"
    for m in (a, b, d): assert (m / "one.txt").read_text() == want and len(w.tree(m)) == 3


def test_offline_wiped_and_wrong_folder(w):
    a, b, _ = three(w)
    w.nas.rename(w.nas.with_name("gone"))
    assert w.sync("a", expect="offline")["status"] == "offline" and len(w.tree(a)) == 3
    w.nas.mkdir(); assert w.sync("a", expect="offline")["status"] == "offline"
    c._write_marker(str(w.nas), "other"); assert w.sync("a", expect="error")["status"] == "error" and len(w.tree(a)) == 3


def test_big_delete_needs_approval(w):
    a, b, _ = three(w)
    for i in range(30): put(a / f"m/{i}.txt", str(i), -50)
    w.sync("a", "b"); shutil.rmtree(w.nas / "m")
    st = w.sync("b", expect="approval"); assert st["status"] == "approval" and st["pending_count"] == 30 and len(w.tree(b)) == 33
    assert st["pending_id"] and c.load_approval(w.pairs["b"], st["pending_id"]) >= {("local", "m"), ("local", "m/0.txt")}
    st = w.sync("b", approve=st["pending_id"]); assert st["status"] == "ok" and len(w.tree(b)) == 3 and not st["pending"]
    back = c.list_backups(w.pairs["b"]); assert sum(x["path"].startswith("m/") for x in back) == 30
    c.restore_backup(w.pairs["b"], back[0]["file"], back[0]["path"]); w.sync("b")
    # a still has the other 29: it must ask too, not follow b's approval
    assert w.sync("a", expect="approval")["pending_count"] == 29
    assert back[0]["path"] in w.tree(w.nas)


def test_wiped_small_share(w):
    a, b, _ = three(w)
    for i in range(4): put(a / f"{i}.txt", "x", -50)
    w.sync("a", "b")
    for p in w.tree(w.nas): (w.nas / p).unlink()
    assert w.sync("b", expect="approval")["status"] == "approval" and len(w.tree(b)) == 7
    shutil.rmtree(w.nas / "sub dir")
    assert w.sync("b", expect="approval")["pending_count"] == 7
    w.sync("b", approve=w.states["b"]["pending_id"]); assert w.tree(b) == []


def test_kept_items_plus_changes_together(w):
    a, b, _ = three(w)
    (a / "one.txt").unlink(); put(a / "new.txt", "n"); put(b / "bnew.txt", "n"); w.sync("b")
    st = w.sync("a"); assert st["status"] == "ok" and st["last"]["up"] == 1 and st["last"]["down"] == 1
    assert "bnew.txt" in w.tree(a) and "new.txt" in w.tree(w.nas) and st["kept"] == ["one.txt"]


def test_preview_changes_nothing(w):
    a, b, _ = three(w); put(a / "new.txt", "n")
    st = w.sync("a", preview=True); assert st["preview"]["up"] == ["new.txt"] and "new.txt" not in w.tree(w.nas)
    (a / "new.txt").unlink(); (a / "one.txt").unlink(); put(a / "z.txt", "n")
    st = w.sync("a", preview=True); assert st["preview"]["up"] == ["z.txt"] and st["preview"]["kept"] == ["one.txt"]


def test_mirror_mode_and_its_guard(w):
    a = w.add("a", protect=False); b = w.add("b", protect=False)
    for i in range(9): put(a / f"{i}.txt", "x", -50)
    w.sync("a", "b"); (a / "1.txt").unlink(); w.sync("a", "b"); assert "1.txt" not in w.tree(b)
    for i in range(2, 9): (a / f"{i}.txt").unlink()
    assert w.sync("a", expect="approval")["status"] == "approval" and len(w.tree(w.nas)) == 8


def test_same_size_quick_edit_found_by_full_check(w):
    a, b, _ = three(w)
    t = os.stat(a / "one.txt").st_mtime; (a / "one.txt").write_text("9"); os.utime(a / "one.txt", (t, t))
    w.sync("a", full=True); assert (w.nas / "one.txt").read_text() == "9"


def test_crash_lock_is_cleared(w):
    a, *_ = three(w); w.use("a")
    home = c.write_profile(w.pairs["a"]); (home / "lkdeadbeef").write_text("x")
    for f in home.glob("ar*"): (home / ("lk" + f.name[2:])).write_text("x")
    put(a / "n.txt", "n"); assert w.sync("a")["status"] == "ok"


def test_one_run_at_a_time(w):
    import fcntl
    three(w); w.use("a")
    with open(w.pairs["a"].dir / "lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX); assert c.is_running(w.pairs["a"]); assert c.run(w.pairs["a"]).get("busy")
    assert not c.is_running(w.pairs["a"])


def test_folder_checks(w):
    w.use("a"); h = str(w.tmp / "a"); os.makedirs(h)
    o = [c.Pair("x", "X", h + "/X", "/mnt/n/X")]
    for l, r in ((h, "/mnt/n/a"), (h + "/Y", h + "/Y/z"), (h + "/X/in", "/mnt/n/q"), (h + "/Y", "/mnt/n"), ("", "/a")):
        with pytest.raises(c.SyncError): c.check_folders(l, r, o)
    c.check_folders(h + "/Y", "/mnt/n/Y", o)


def test_mount_script(tmp_path):
    fstab = tmp_path / "fstab"; fstab.write_text("UUID=1 / btrfs defaults 0 0"); mp = tmp_path / "my nas"
    bind = tmp_path / "bin"; bind.mkdir(); calls = tmp_path / "calls"
    for n in ("systemctl", "mount"):
        (bind / n).write_text(f"#!/bin/sh\necho {n} \"$@\" >> '{calls}'\nexit 0\n"); (bind / n).chmod(0o755)
    s = c.mount_script("10.0.0.5", "/volume1/my data", str(mp), str(fstab))
    for _ in range(2):      # no rc files and no inherited stdin: ~/.bashrc must not reorder PATH
        subprocess.run(["bash", "--norc", "--noprofile", "-c", s], check=True, stdin=subprocess.DEVNULL,
                       env={"PATH": f"{bind}:{os.environ['PATH']}", "HOME": str(tmp_path)})
    assert calls.read_text().splitlines() == ["systemctl daemon-reload", f"mount {mp}"] * 2
    txt = fstab.read_text(); print(txt)
    assert txt.count("10.0.0.5:/volume1/my\\040data") == 1 and txt.startswith("UUID=1 / btrfs defaults 0 0\n")
    for bad in (("a;b", "/x", "/m"), ("h", "x", "/m"), ("h", "/x$(id)", "/m"), ("h", "/x", "/m'\n")):
        with pytest.raises(c.SyncError): c.mount_script(*bad)


def test_units(w, host_guard):
    w.add("a"); p = w.pairs["a"]; p.name = "50% off"; c.apply_schedule(p)
    s = (c.units_dir() / "nas-sync-docs.service").read_text(); assert "50%% off" in s and '"run" "docs" "--timer"' in s
    c.remove_schedule(p); assert not list(c.units_dir().glob("nas-sync-docs*"))
    assert host_guard.calls("systemctl") == [
        "systemctl --user show-environment", "systemctl --user daemon-reload",
        "systemctl --user enable nas-sync-docs.timer", "systemctl --user restart nas-sync-docs.timer",
        "systemctl --user is-active --quiet nas-sync-docs.timer", "systemctl --user show-environment",
        "systemctl --user disable --now nas-sync-docs.timer", "systemctl --user daemon-reload"]


def test_put_back_a_deleted_folder(w):
    a, b, _ = three(w)
    for i in range(30): put(a / f"m/{i}.txt", str(i), -50)
    w.sync("a", "b"); shutil.rmtree(w.nas / "m"); st = w.sync("b", expect="approval")
    w.use("b"); assert c.recover_pending(w.pairs["b"], st["pending_id"]) == 1     # one folder item
    assert w.sync("b")["status"] == "ok" and w.sync("a")["status"] == "ok" and len(w.tree(a)) == len(w.tree(b)) == 33


def test_empty_folders_first_sync(w):
    a, b = w.add("a"), w.add("b"); t = time.time()
    assert w.sync("a")["status"] == "ok" and time.time() - t < 10
    put(a / "x.txt", "1"); assert w.sync("a", "b")["status"] == "ok" and w.tree(b) == ["x.txt"]


def fake_unison(w, body):
    d = w.tmp / "fake"; d.mkdir(); f = d / "unison"
    f.write_text(f"#!/bin/sh\n[ \"$1\" = -version ] && {{ echo 'unison version 2.99.0'; exit; }}\n{body}\n"); f.chmod(0o755)
    w.mp.setenv("PATH", f"{d}:{os.environ['PATH']}")


def test_unknown_question_stops(w):
    w.add("a"); w.mp.setattr(c, "QUESTION_WAIT", 1)
    fake_unison(w, "printf 'Shall I launch it? [yes/no] '; exec sleep 60")
    t = time.time(); st = w.sync("a", expect="error")
    assert st["status"] == "error" and "Shall I launch it?" in st["message"] and time.time() - t < 12


def test_stop_a_stuck_sync(w):
    import threading
    w.add("a"); fake_unison(w, "echo hello; exec sleep 60")
    threading.Timer(1.5, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
    t = time.time(); assert w.sync("a", expect="stopped")["status"] == "stopped" and time.time() - t < 8


def test_sync_checks_every_machine(w):
    a, b, _ = three(w)
    (b).rename(b.with_name("moved"))          # b now fails; a is fine
    with pytest.raises(AssertionError, match="b: "):
        w.sync("b", "a")
    assert w.sync("b", expect="error")["status"] == "error"


@pytest.mark.parametrize("body,why", [
    ("echo 'Looking for changes'; exit 1", "skipped"),
    ("echo 'Looking for changes'; exit 2", "couldn't be synced"),
    ("echo 'Looking for changes'; exit 3", "code 3"),
    ("echo 'Looking for changes'; exit 7", "code 7"),
    ("echo 'Looking for changes'; kill -9 $$", "signal 9"),
    ("echo 'Looking for changes'; kill -TERM $$", "signal 15"),
])
def test_only_exit_0_is_ok(w, body, why):
    w.add("a"); w.use("a"); c.write_state(w.pairs["a"], last_ok=123.0)
    fake_unison(w, body)
    st = w.sync("a", expect="error")
    assert why in st["message"] and st["last_ok"] == 123.0


def test_exit_0_is_ok(w):
    w.add("a"); w.use("a"); fake_unison(w, "echo 'Nothing to do'; exit 0")
    assert w.sync("a")["last_ok"] > time.time() - 60


HEAD = "printf 'Looking for changes\\nReconciling changes\\n\\nMy Docs        Sync               \\n'"
GO = "read ans; case \"$ans\" in y|g) : > \"$GONE\";; esac"


def fake_plan(w, lines, tail="exit 0", ask="Proceed with propagating updates? [] "):
    """A fake Unison that prints a change list, asks, and records if it was told to go ahead."""
    gone = w.tmp / "propagated"; w.mp.setenv("GONE", str(gone))
    body = HEAD + "".join(f"; printf '%s\\n' {shlex_q(x)}" for x in lines) + f"; printf %s {shlex_q(ask)}; {GO}; {tail}"
    fake_unison(w, body)
    return gone


def shlex_q(s):
    import shlex
    return shlex.quote(s)


@pytest.mark.parametrize("lines", [
    ["         <---- deleted    x.txt  ", "something this app has never seen", "",
     "1 item will be synced, 0 skipped"],                                          # unknown line
    ["new file ---->            a.txt  ", "", "3 items will be synced, 0 skipped"],  # count mismatch
    ["", "0 items will be synced, 0 skipped"],                                     # asked to go with nothing
    ["new thing ---->            a.txt  ", "", "1 item will be synced, 0 skipped"],  # unknown status
])
def test_unreadable_plan_changes_nothing(w, lines):
    w.add("a"); gone = fake_plan(w, lines)
    st = w.sync("a", expect="error")
    assert not gone.exists() and "Nothing was changed" in st["message"], st["message"]


def test_readable_plan_goes_ahead(w):
    w.add("a"); gone = fake_plan(w, ["new file ---->            a b [c].txt  ",
                                     "         <---- changed    d.txt  ", "",
                                     "2 items will be synced, 0 skipped", "1 B to be synced from My Docs to Sync",
                                     "1 B to be synced from Sync to My Docs", ""])
    st = w.sync("a"); assert gone.exists() and st["last"]["up"] == 1 and st["last"]["down"] == 1


def test_question_while_copying_is_not_ok(w):
    w.add("a")
    fake_plan(w, ["new file ---->            a.txt  ", "", "1 item will be synced, 0 skipped"],
              tail="printf 'Overwrite the other file? [] '; read x; exit 0")
    st = w.sync("a", expect="error"); assert "Overwrite the other file?" in st["message"]


def test_locale_is_forced(w):
    w.add("a"); w.mp.setenv("LC_ALL", "de_DE.UTF-8"); w.mp.setenv("LANG", "de_DE.UTF-8")
    out = w.tmp / "locale"; fake_unison(w, f"echo \"$LC_ALL\" > {out}; exit 0")
    w.sync("a"); assert out.read_text().strip() == "C.UTF-8"


BIGDEL = ("printf 'Reconciling changes\\nThe root of one of the replicas has been completely emptied.\\n"
          "Unison may delete everything in the other replica.  (Set the \\n"
          "'\"'\"'confirmbigdel'\"'\"' preference to false to disable this check.)\\n\\n"
          "Do you really want to proceed? [] '; read ans; [ \"$ans\" = y ] || exit 3; ")


def test_emptied_replica_without_deletions_in_plan_stops(w):
    w.add("a"); gone = w.tmp / "propagated"; w.mp.setenv("GONE", str(gone))
    fake_unison(w, BIGDEL + "printf 'My Docs        Sync               \\nnew file ---->            a.txt  \\n\\n"
                "1 item will be synced, 0 skipped\\n\\nProceed with propagating updates? [] '; " + GO)
    st = w.sync("a", expect="error"); assert not gone.exists() and "emptied" in st["message"]



def test_emptied_here_but_all_kept_on_nas_goes_ahead(w):
    w.add("a"); gone = w.tmp / "propagated"; w.mp.setenv("GONE", str(gone))
    fake_unison(w, BIGDEL + "printf 'My Docs        Sync               \\ndeleted  <=?=>            a.txt  \\n\\n"
                "0 items will be synced, 1 skipped\\n\\nProceed with propagating updates? [] '; " + GO + "; exit 0")
    w.sync("a"); assert gone.exists()


NODEL = "would delete a file with nodeletion or nodeletionpartial set"
KEPT_PLAN = ["deleted  <=?=>            a (1).txt  ", "new file ---->            n.txt  ", "",
             "1 item will be synced, 1 skipped"]


def finish_lines(lines, rc):
    return "printf '\\nPropagating updates\\n'; printf '%s\\n' " + " ".join(shlex_q(x) for x in lines) + f"; exit {rc}"


@pytest.mark.parametrize("after,ok", [
    (["Synchronization complete at 12:00:00  (1 item transferred, 1 skipped, 0 failed)",
      f"  skipped: a (1).txt ({NODEL})"], True),
    (["Synchronization complete at 12:00:00  (1 item transferred, 2 skipped, 0 failed)",
      f"  skipped: a (1).txt ({NODEL})", f"  skipped: n.txt ({NODEL})"], False),          # one more
    (["Synchronization complete at 12:00:00  (1 item transferred, 1 skipped, 0 failed)",
      f"  skipped: other.txt ({NODEL})"], False),                                          # a different one
    (["Synchronization complete at 12:00:00  (1 item transferred, 1 skipped, 0 failed)",
      "  skipped: a (1).txt (the file changed during synchronization)"], False),           # another reason
    (["Synchronization complete at 12:00:00  (1 item transferred, 2 skipped, 0 failed)",
      f"  skipped: a (1).txt ({NODEL})"], False),                                          # count disagrees
    (["Synchronization complete at 12:00:00  (1 item transferred, 1 skipped, 0 failed)"], False),  # none named
])
def test_exit_1_ok_only_for_kept_deletions(w, after, ok):
    w.add("a"); w.use("a"); c.write_state(w.pairs["a"], last_ok=123.0)
    fake_plan(w, KEPT_PLAN, tail=finish_lines(after, 1))
    st = w.sync("a", expect="ok" if ok else "error")
    assert (st["last_ok"] > 123.0) == ok and st["kept"] == ["a (1).txt"]


def test_exit_1_without_kept_items_is_not_ok(w):
    w.add("a")
    fake_plan(w, ["new file ---->            n.txt  ", "", "1 item will be synced, 0 skipped"],
              tail=finish_lines(["Synchronization complete at 12:00:00  (1 item transferred, 0 skipped, 0 failed)"], 1))
    w.sync("a", expect="error")


def two_dirs(w):
    a, b, _ = three(w)
    for d in ("m", "n"):
        for i in range(30): put(a / f"{d}/{i}.txt", d + str(i), -50)
    w.sync("a", "b")
    return a, b


def test_approval_does_not_cover_other_files(w):
    a, b = two_dirs(w)
    shutil.rmtree(w.nas / "m"); aid = w.sync("b", expect="approval")["pending_id"]
    shutil.copytree(a / "m", w.nas / "m"); shutil.rmtree(w.nas / "n")      # m is back, n went instead
    st = w.sync("b", approve=aid, expect="approval")
    assert st["pending_id"] != aid and len(w.tree(b / "n")) == 30


def test_approval_covers_a_subset(w):
    a, b = two_dirs(w)
    shutil.rmtree(w.nas / "m"); shutil.rmtree(w.nas / "n"); aid = w.sync("b", expect="approval")["pending_id"]
    shutil.copytree(a / "n", w.nas / "n")                                  # n came back: only m goes
    w.sync("b", approve=aid); assert not (b / "m").exists() and len(w.tree(b / "n")) == 30


def test_approval_checks_files_inside_folders(w):
    w.add("a"); w.use("a"); p = w.pairs["a"]
    put(Path(p.local) / "m/1.txt", "1"); put(Path(p.local) / "m/2.txt", "2")
    aid = c.approve_paths(p, "local", ["m"])
    sets = {"del_local": ["m"], "del_remote": []}
    assert c.deletions_covered(p, sets, c.load_approval(p, aid))
    put(Path(p.local) / "m/3.txt", "3")                                    # not reviewed
    assert not c.deletions_covered(p, sets, c.load_approval(p, aid))


def test_approval_has_a_direction(w):
    w.add("a"); w.use("a"); p = w.pairs["a"]
    put(Path(p.local) / "x.txt", "1"); put(Path(p.remote) / "x.txt", "1")
    approved = c.load_approval(p, c.approve_paths(p, "local", ["x.txt"]))
    assert c.deletions_covered(p, {"del_local": ["x.txt"], "del_remote": []}, approved)
    assert not c.deletions_covered(p, {"del_local": [], "del_remote": ["x.txt"]}, approved)


@pytest.mark.parametrize("bad", ["30", "../../x", "0" * 16])
def test_unknown_approval_is_refused(w, bad):
    a, b, _ = three(w)
    for i in range(30): put(a / f"m/{i}.txt", str(i), -50)
    w.sync("a", "b"); shutil.rmtree(w.nas / "m")
    st = w.sync("b", approve=bad, expect=None); assert st["status"] in ("approval", "error") and len(w.tree(b)) == 33


def test_cli_approves_by_id(w, capsys):
    a, b, _ = three(w)
    for i in range(30): put(a / f"m/{i}.txt", str(i), -50)
    w.sync("a", "b"); shutil.rmtree(w.nas / "m"); aid = w.sync("b", expect="approval")["pending_id"]
    from nassync import __main__ as cli
    w.use("b"); w.mp.setattr(sys, "argv", ["nas-sync", "run", "docs", "--approve", "30"])
    assert cli.main() == 1 and len(w.tree(b)) == 33
    w.mp.setattr(sys, "argv", ["nas-sync", "run", "docs", "--approve", aid])
    assert cli.main() == 0 and len(w.tree(b)) == 3


def test_recover_520_nas_deletions(w):
    a, b, _ = three(w)
    for i in range(520): put(a / f"m/{i:03}.txt", str(i), -50)
    put(a / "m/stay.txt", "s", -50)
    w.sync("a", "b")
    for i in range(520): (w.nas / f"m/{i:03}.txt").unlink()          # one by one: 520 separate items
    st = w.sync("b", expect="approval"); assert st["pending_count"] == 520 and len(st["pending"]) == 500
    w.use("b"); assert c.recover_pending(w.pairs["b"], st["pending_id"]) == 520
    assert len(w.tree(w.nas / "m")) == 521
    w.sync("b", "a"); assert len(w.tree(a)) == len(w.tree(b)) == 524


def test_recover_local_deletions_in_mirror_mode(w):
    a = w.add("a", protect=False); w.add("b", protect=False)
    for i in range(30): put(a / f"{i}.txt", "x", -50)
    w.sync("a", "b")
    for i in range(25): (a / f"{i}.txt").unlink()                     # deleted here: would go from the NAS
    st = w.sync("a", expect="approval"); assert len(w.tree(w.nas)) == 30
    w.use("a"); assert c.recover_pending(w.pairs["a"], st["pending_id"]) == 25
    assert len(w.tree(a)) == 30 and len(w.tree(w.nas)) == 30
    w.sync("a"); assert len(w.tree(w.nas)) == 30


def test_ratio_counts_only_synced_files(w):
    ign = c.DEFAULT_IGNORE + ["*.cache"]
    a, b = w.add("a", ignore=ign), w.add("b", ignore=ign)
    for i in range(10): put(a / f"{i}.txt", "x", -50)
    w.sync("a", "b")
    for i in range(100): put(b / f"c/{i}.cache", "x")                 # ignored: never synced
    for i in range(7): (w.nas / f"{i}.txt").unlink()                    # 7 of the 10 synced files
    st = w.sync("b", expect="approval"); assert st["pending_count"] == 7 and len(w.tree(b)) == 110


def test_deleted_folder_counts_everything_it_removes(w):
    """Unison removes a folder deleted on the NAS together with the ignored files inside it here,
    which were never on the NAS. They count as deletions."""
    a, b = w.add("a"), w.add("b")
    for i in range(30): put(a / f"keep/{i}.txt", "x", -50)
    for i in range(3): put(a / f"m/{i}.txt", "x", -50)
    w.sync("a", "b")
    for i in range(40): put(b / f"m/#recycle/{i}", "x")                 # ignored: only on this machine
    shutil.rmtree(w.nas / "m")
    st = w.sync("b", expect="approval"); assert st["pending_count"] == 43 and len(list((b / "m").rglob("*"))) == 44


@pytest.mark.parametrize("rel,ignored", [
    ("x.tmp", True), ("deep/er/x.tmp", True), (".x.tmp", False), ("d.tmp/in.txt", True),
    ("a[1].txt", True), ("a1.txt", False), ("Thumbs.db", True), ("#recycle/f", True), ("keep.txt", False),
    (".nas-sync-id", True), (".nas-sync-trash/x", True), ("sub/.nas-sync-part-1a2b", True),
])
def test_ignore_rules_match_unison(rel, ignored):
    m = c.ignore_matcher(c.DEFAULT_IGNORE + ["*.tmp", "a[1].txt"])
    assert m(rel) == ignored


def test_unreadable_folder_is_not_guessed(tmp_path):
    (tmp_path / "locked").mkdir(); (tmp_path / "locked" / "f").write_text("x"); (tmp_path / "locked").chmod(0)
    try:
        with pytest.raises(c.SyncError):
            c.synced_files(str(tmp_path), c.ignore_matcher([]))
        with pytest.raises(c.SyncError):
            c.files_under(str(tmp_path), "locked")
    finally:
        (tmp_path / "locked").chmod(0o755)


def snapshot(*roots):
    out = {}
    for r in roots:
        for base, dirs, files in os.walk(r):
            for f in files:
                p = os.path.join(base, f); out[p] = Path(p).read_bytes()
            for d in dirs:
                out[os.path.join(base, d)] = None
    return out


def mutations(w):
    """Every public action that reads or writes the folders outside a sync, ready to call."""
    a, b, _ = three(w); w.use("a"); p = w.pairs["a"]
    c.delete_everywhere(p, ["three.txt"]); w.sync("a")
    trash = c.list_trash(p)[0]
    (a / "one.txt").unlink()
    put(a / "two (conflict_on_x).txt", "copy")
    put(Path(p.backups) / ".bak.1.one.txt", "old")
    aid = c.approve_paths(p, "local", ["sub dir"])
    return p, a, {
        "list_dir": lambda: c.list_dir(p, ""),
        "delete_everywhere": lambda: c.delete_everywhere(p, ["sub dir"]),
        "rename_everywhere": lambda: c.rename_everywhere(p, "sub dir", "renamed"),
        "bring_back": lambda: c.bring_back(p, "one.txt"),
        "recover_pending": lambda: c.recover_pending(p, aid),
        "list_trash": lambda: c.list_trash(p),
        "restore_trash": lambda: c.restore_trash(p, trash["batch"], trash["path"]),
        "empty_trash": lambda: c.empty_trash(p),
        "settle_conflict": lambda: c.settle_conflict(p, {"path": "two (conflict_on_x).txt", "orig": "two.txt"}, True),
        "restore_backup": lambda: c.restore_backup(p, ".bak.1.one.txt", "one.txt"),
    }


NAS_ONLY = {"restore_backup"}          # works on this machine only


@pytest.mark.parametrize("marker", ["other", "garbage"])
def test_wrong_nas_share_is_never_touched(w, marker):
    p, a, ops = mutations(w)
    m = w.nas / c.MARKER
    if marker == "garbage": m.write_text("{not json")
    else: c._write_marker(str(w.nas), "someone-else")
    before = snapshot(w.nas, a)
    for name, op in ops.items():
        if name in NAS_ONLY:
            continue
        with pytest.raises(c.SyncError, match="isn't the one"):
            op()
    assert snapshot(w.nas, a) == before


def test_replaced_local_folder_is_never_written(w):
    p, a, ops = mutations(w)
    c._write_marker(p.local, "someone-else")
    before = snapshot(w.nas, a)
    for name in ("bring_back", "recover_pending", "settle_conflict", "restore_backup", "delete_everywhere",
                 "rename_everywhere", "restore_trash"):
        with pytest.raises(c.SyncError, match="isn't the one"):
            ops[name]()
    assert snapshot(w.nas, a) == before


READS = {"list_dir", "list_trash"}


def test_changes_wait_for_a_running_sync(w):
    import fcntl
    p, a, ops = mutations(w)
    before = snapshot(w.nas, a)
    with open(p.dir / "lock", "a") as f:                  # what a running sync holds
        fcntl.flock(f, fcntl.LOCK_EX)
        for name, op in ops.items():
            if name in READS:
                op()                                        # reading is fine
                continue
            with pytest.raises(c.SyncError, match="busy"):
                op()
        with pytest.raises(c.SyncError, match="busy"):
            c.reset(p)
        assert snapshot(w.nas, a) == before and (Path(p.local) / c.MARKER).exists()


def test_a_sync_waits_for_a_change(w):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    with c.pair_lock(p):
        assert c.run(p).get("busy")
    assert w.sync("a")["status"] == "ok"


def test_lock_holds_across_threads(w):
    import threading
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    held, done = threading.Event(), threading.Event()

    def worker():
        with c.pair_lock(p):
            held.set(); done.wait(10)
    t = threading.Thread(target=worker); t.start(); held.wait(10)
    try:
        with pytest.raises(c.Busy):
            c.delete_everywhere(p, ["one.txt"])
        assert c.run(p).get("busy")
    finally:
        done.set(); t.join()
    assert "one.txt" in w.tree(w.nas)


def test_readding_a_folder_starts_fresh(w):
    """Stop syncing, change the NAS while unpaired, add the same folder again: the first sync only adds."""
    a = w.add("a")
    for i in range(10): put(a / f"{i}.txt", "x", -50)
    w.sync("a"); p = w.pairs["a"]
    c.remove_schedule(p); c.save_pairs([])                      # what "Stop syncing" does
    for i in range(3): (w.nas / f"{i}.txt").unlink()            # changed while not paired
    a = w.add("a"); assert w.pairs["a"].id == p.id               # same name, same id, same folders
    w.sync("a"); assert len(w.tree(a)) == 10 and len(w.tree(w.nas)) == 10


def test_each_pairing_has_its_own_history(w):
    w.add("a"); first = w.pairs["a"].generation
    w.add("a"); assert w.pairs["a"].generation and w.pairs["a"].generation != first


def test_reset_fails_loudly_and_keeps_the_marker(w):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    os.chmod(p.dir, 0o500)
    try:
        with pytest.raises(c.SyncError):
            c.reset(p)
    finally:
        os.chmod(p.dir, 0o755)
    assert (a / c.MARKER).exists() and c.read_marker(str(a)) == p.share_id


def test_reconnect_starts_fresh_and_keeps_the_old_history(w):
    a = w.add("a")
    for i in range(10): put(a / f"{i}.txt", "x", -50)
    w.sync("a"); w.use("a"); p = w.pairs["a"]; old = p.generation
    for i in range(3): (w.nas / f"{i}.txt").unlink()
    c.reset(p); c.connect(p); c.save_pairs([p])                 # what Reconnect does
    assert p.generation != old and (p.dir / "retired").is_dir()
    w.sync("a"); assert len(w.tree(a)) == 10 and len(w.tree(w.nas)) == 10


def test_folders_saved_before_generations_keep_their_history(w):
    a = w.add("a"); w.use("a"); p = w.pairs["a"]
    raw = json.loads((c.config_dir() / "config.json").read_text())
    for f in raw["folders"]: f.pop("generation", None)
    (c.config_dir() / "config.json").write_text(json.dumps(raw))
    p = w.pairs["a"] = c.load_pairs()[0]; assert p.generation == ""
    put(a / "x.txt", "x", -50); w.sync("a")
    assert (p.dir / "unison").is_dir()                          # the history it always used
    (a / "x.txt").unlink(); assert w.sync("a")["kept"] == ["x.txt"]


def mode(p):
    return os.stat(p, follow_symlinks=False).st_mode & 0o7777


MODES = [0o600, 0o640, 0o700, 0o755, 0o444]


@pytest.mark.parametrize("m", MODES)
def test_bring_back_keeps_file_permissions(w, m):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    os.chmod(w.nas / "one.txt", m); (a / "one.txt").unlink()
    c.bring_back(p, "one.txt"); assert mode(a / "one.txt") == m


def test_copies_keep_folder_permissions(w):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    d = w.nas / "private"; (d / "inner").mkdir(parents=True)
    put(d / "inner" / "s.txt", "s"); os.chmod(d / "inner" / "s.txt", 0o600)
    os.chmod(d / "inner", 0o500); os.chmod(d, 0o700)          # a read-only folder inside a private one
    try:
        c.bring_back(p, "private")
        assert (mode(a / "private"), mode(a / "private/inner"), mode(a / "private/inner/s.txt")) == (0o700, 0o500, 0o600)
    finally:
        for r in (w.nas / "private", a / "private"):
            for base, dirs, _ in os.walk(r):
                os.chmod(base, 0o755)
                for x in dirs: os.chmod(os.path.join(base, x), 0o755)


def test_put_back_on_nas_keeps_permissions(w):
    a, b, _ = three(w)
    for i in range(30): put(a / f"m/{i}.txt", str(i), -50)
    w.sync("a", "b"); os.chmod(b / "m/0.txt", 0o600); os.chmod(b / "m", 0o750)
    shutil.rmtree(w.nas / "m"); st = w.sync("b", expect="approval")
    w.use("b"); c.recover_pending(w.pairs["b"], st["pending_id"])
    assert mode(w.nas / "m/0.txt") == 0o600 and mode(w.nas / "m") == 0o750


def test_restore_backup_keeps_permissions(w):
    w.add("a"); w.use("a"); p = w.pairs["a"]
    put(Path(p.backups) / ".bak.1.s.txt", "old"); os.chmod(Path(p.backups) / ".bak.1.s.txt", 0o600)
    rel = c.restore_backup(p, ".bak.1.s.txt", "s.txt"); assert mode(Path(p.local) / rel) == 0o600


@pytest.mark.parametrize("use_copy", [True, False])
def test_settling_a_conflict_keeps_permissions(w, use_copy):
    a, b, d = three(w)
    put(a / "one.txt", "from a", -20); put(b / "one.txt", "from bb", -5)
    w.sync("a", "b", "a", "b")
    con = c.list_conflicts(w.pairs["a"])[0]
    os.chmod(a / "one.txt", 0o600); os.chmod(a / con["path"], 0o640)
    w.use("a"); c.settle_conflict(w.pairs["a"], con, use_copy)
    assert mode(a / "one.txt") == 0o600                          # the file keeps its own permissions
    if use_copy:
        import re as _re      # the version set aside by settling (Unison's own older backups are named .bak.1. etc.)
        kept = [x for x in c.list_backups(w.pairs["a"]) if _re.search(r"\.bak\.\d{10}\.one\.txt$", x["file"])]
        assert len(kept) == 1 and mode(Path(w.pairs["a"].backups) / kept[0]["file"]) == 0o600


def test_restore_from_nas_trash_keeps_permissions(w):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    os.chmod(w.nas / "one.txt", 0o600); c.delete_everywhere(p, ["one.txt"])
    t = c.list_trash(p)[0]; c.restore_trash(p, t["batch"], t["path"]); assert mode(w.nas / "one.txt") == 0o600


def test_removing_unsynced_files_always_needs_approval(w):
    a, b = w.add("a"), w.add("b")
    for i in range(30): put(a / f"keep/{i}.txt", "x", -50)
    put(a / "m/1.txt", "x", -50); w.sync("a", "b")
    put(b / "m/#recycle/only-here", "precious")               # ignored: never synced, only on b
    shutil.rmtree(w.nas / "m")                                  # 1 synced file: far below every threshold
    st = w.sync("b", expect="approval")
    assert "never synced" in st["message"] and (b / "m/#recycle/only-here").exists()
    w.sync("b", approve=st["pending_id"]); assert not (b / "m").exists()


def test_removing_unsynced_files_from_the_nas_needs_approval(w):
    a = w.add("a", protect=False); w.add("b", protect=False)
    for i in range(30): put(a / f"keep/{i}.txt", "x", -50)
    put(a / "m/1.txt", "x", -50); w.sync("a")
    put(w.nas / "m/@eaDir/thumb", "nas only")                   # made by the NAS, ignored by sync
    shutil.rmtree(a / "m")
    st = w.sync("a", expect="approval"); assert (w.nas / "m/@eaDir/thumb").exists()


def test_small_delete_without_unsynced_files_needs_no_approval(w):
    a, b = w.add("a"), w.add("b")
    for i in range(30): put(a / f"keep/{i}.txt", "x", -50)
    put(a / "m/1.txt", "x", -50); w.sync("a", "b")
    shutil.rmtree(w.nas / "m"); w.sync("b"); assert not (b / "m").exists()


@pytest.mark.parametrize("use_copy", [True, False])
def test_settling_checks_everything_before_changing_anything(w, use_copy):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    put(a / "one (conflict_on_x).txt", "copy")                  # not on the NAS yet
    before = snapshot(w.nas, a, p.backups) if Path(p.backups).exists() else snapshot(w.nas, a)
    with pytest.raises(c.SyncError, match="hasn't reached the NAS"):
        c.settle_conflict(p, {"path": "one (conflict_on_x).txt", "orig": "one.txt"}, use_copy)
    after = snapshot(w.nas, a, p.backups) if Path(p.backups).exists() else snapshot(w.nas, a)
    assert after == before and (a / "one.txt").read_text() == "1"


def test_settling_a_vanished_copy_changes_nothing(w):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    with pytest.raises(c.SyncError):
        c.settle_conflict(p, {"path": "one (conflict_on_x).txt", "orig": "one.txt"}, True)
    assert (a / "one.txt").read_text() == "1"


def test_unwritable_data_folder_gives_an_error_state(w):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    os.chmod(p.dir, 0o500)                      # state.json can't be rewritten
    try:
        st = c.run(p)
    finally:
        os.chmod(p.dir, 0o755)
    assert st["status"] == "error" and str(p.dir) in st["message"]


def test_cli_reports_os_errors_without_a_traceback(w, capsys):
    w.add("a"); w.use("a")
    blocker = w.tmp / "not-a-folder"; blocker.write_text("x")
    w.mp.setenv("XDG_DATA_HOME", str(blocker))  # the data folder can't even be created
    from nassync import __main__ as cli
    w.mp.setattr(sys, "argv", ["nas-sync", "run", "docs"])
    assert cli.main() == 1
    out = capsys.readouterr()
    assert "data folder" in out.out + out.err and "Traceback" not in out.out + out.err


def test_trash_shows_and_restores_empty_folders_and_links(w):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    (w.nas / "empty").mkdir(); os.symlink("sub dir", w.nas / "dirlink")
    c.delete_everywhere(p, ["empty", "dirlink"])
    items = {x["path"]: x for x in c.list_trash(p)}
    assert {"empty", "dirlink"} <= set(items)
    for x in items.values():
        if x["path"] in ("empty", "dirlink"):
            c.restore_trash(p, x["batch"], x["path"])
    assert (w.nas / "empty").is_dir() and os.readlink(w.nas / "dirlink") == "sub dir"


class FixedClock(c.datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 28, 20, 15, 0)


def test_two_deletes_in_one_second_keep_both_versions(w):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    w.mp.setattr(c, "datetime", FixedClock)
    c.delete_everywhere(p, ["one.txt"])
    put(w.nas / "one.txt", "second version"); c.delete_everywhere(p, ["one.txt"])
    got = sorted((x["batch"], x["path"]) for x in c.list_trash(p) if x["path"] == "one.txt")
    assert len(got) == 2 and got[0][0] != got[1][0]
    texts = sorted((w.nas / c.TRASH / b / r).read_text() for b, r in got)
    assert texts == ["1", "second version"]
    assert all(x["when"] == "2026-12-28 201500" for x in c.list_trash(p))


def test_restoring_an_old_version_twice_never_skips(w):
    w.add("a"); w.use("a"); p = w.pairs["a"]
    w.mp.setattr(c, "datetime", FixedClock)
    put(Path(p.local) / "s.txt", "current"); put(Path(p.backups) / ".bak.1.s.txt", "old")
    r1 = c.restore_backup(p, ".bak.1.s.txt", "s.txt"); r2 = c.restore_backup(p, ".bak.1.s.txt", "s.txt")
    assert r1 != r2 and (Path(p.local) / r1).read_text() == (Path(p.local) / r2).read_text() == "old"
    assert (Path(p.local) / "s.txt").read_text() == "current"


def test_bring_back_says_what_it_left_alone(w):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    put(w.nas / "d/x.txt", "nas x"); put(w.nas / "d/y.txt", "nas y"); put(a / "d/x.txt", "mine")
    res = c.bring_back(p, "d")
    assert res == {"copied": 1, "skipped": ["d/x.txt"]} and (a / "d/x.txt").read_text() == "mine"


def test_settling_never_replaces_without_a_backup(w):
    a, b, d = three(w)
    put(a / "one.txt", "from a", -20); put(b / "one.txt", "from bb", -5)
    w.sync("a", "b", "a", "b")
    con = c.list_conflicts(w.pairs["a"])[0]; p = w.pairs["a"]
    w.use("a"); w.mp.setattr(c.time, "time", lambda: 1798500000.0)
    put(Path(p.backups) / ".bak.1798500000.one.txt", "an older backup")       # the name it would use
    c.settle_conflict(p, con, True)
    assert (Path(p.backups) / ".bak.1798500000.one.txt").read_text() == "an older backup"
    assert (Path(p.backups) / ".bak.1798500001.one.txt").read_text() == "from bb"


def test_state_keeps_short_lists_with_full_counts(w):
    a = w.add("a")
    for i in range(600): put(a / f"k/{i:03}.txt", "x", -50)
    w.sync("a")
    for i in range(600): (a / f"k/{i:03}.txt").unlink()              # kept on the NAS: 600 items
    st = w.sync("a")
    assert len(st["kept"]) == 500 and st["kept_count"] == 600 and c.count_of(st, "kept") == 600
    assert (w.pairs["a"].dir / "state.json").stat().st_size < 60_000


def test_failed_list_is_short_with_full_count(w):
    w.add("a")
    lines = [f"  failed: f{i}.txt (could not open)" for i in range(700)]
    fake_plan(w, ["new file ---->            n.txt  ", "", "1 item will be synced, 0 skipped"],
              tail=finish_lines(lines, 2))
    st = w.sync("a", expect="error")
    assert len(st["failed"]) == 500 and st["failed_count"] == 700 and "700 item(s)" in st["message"]


def test_old_state_without_counts_still_counts():
    assert c.count_of({"kept": ["a", "b"]}, "kept") == 2 and c.count_of({}, "kept") == 0


def test_paths_through_links_never_leave_the_folder(w):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    out = w.tmp / "outside"; put(out / "f.txt", "outside file"); put(out / "s.txt", "outside s")
    put(out / "one (conflict_on_x).txt", "x")
    os.symlink(out, a / "lnk"); os.symlink(out, w.nas / "lnk")          # links inside both folders
    put(Path(p.backups) / "lnk/.bak.1.s.txt", "old")
    aid = c.approve_paths(p, "local", ["lnk/f.txt"])
    before = snapshot(out)
    ops = {
        "bring_back": lambda: c.bring_back(p, "lnk/new.txt"),
        "delete_everywhere": lambda: c.delete_everywhere(p, ["lnk/f.txt"]),
        "rename_everywhere": lambda: c.rename_everywhere(p, "lnk/f.txt", "g.txt"),
        "recover_pending": lambda: c.recover_pending(p, aid),
        "restore_backup": lambda: c.restore_backup(p, "lnk/.bak.1.s.txt", "lnk/s.txt"),
        "settle_conflict": lambda: c.settle_conflict(p, {"path": "lnk/one (conflict_on_x).txt", "orig": "lnk/one.txt"}, True),
        "list_dir": lambda: c.list_dir(p, "lnk"),
    }
    for name, op in ops.items():
        with pytest.raises(c.SyncError, match="link"):
            op()
    assert snapshot(out) == before


def test_a_link_itself_can_still_be_handled(w):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    os.symlink("one.txt", w.nas / "alias")
    assert c.delete_everywhere(p, ["alias"]) == 1 and (w.nas / "one.txt").exists()


def test_unwritable_data_folder_after_a_new_pairing_gives_an_error_state(w):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    p.generation = "0123456789abcdef"            # Reconnect: the first write of this run is the reset
    os.chmod(p.dir, 0o500)
    try:
        st = c.run(p)
    finally:
        os.chmod(p.dir, 0o755)
    assert st["status"] == "error" and str(p.dir) in st["message"]


def test_a_new_pairing_forgets_the_old_counts(w):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    c.write_state(p, kept=["x"] * 500, kept_count=800, stuck=["y"], stuck_count=9, failed=["z"], failed_count=7)
    p.generation = "0123456789abcdef"
    shutil.rmtree(w.nas); st = c.run(p)          # ends offline: no new lists are written
    assert st["status"] == "offline"
    assert [c.count_of(st, k) for k in ("kept", "stuck", "failed")] == [0, 0, 0]


def test_a_count_without_its_list_means_nothing():
    assert c.count_of({"kept": [], "kept_count": 800}, "kept") == 0


def test_a_linked_trash_folder_is_never_used(w):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    out = w.tmp / "other-share"; put(out / "private.txt", "private")
    os.symlink(out, w.nas / c.TRASH)
    before = snapshot(out)
    for op in (lambda: c.delete_everywhere(p, ["one.txt"]), lambda: c.list_trash(p)):
        with pytest.raises(c.SyncError, match="link"):
            op()
    assert snapshot(out) == before and (w.nas / "one.txt").exists()


def test_a_linked_trash_batch_is_never_used(w):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    out = w.tmp / "private"; put(out / "secret.txt", "s")
    (w.nas / c.TRASH).mkdir(); os.symlink(out, w.nas / c.TRASH / "2026-01-01_000000_host")
    assert c.list_trash(p) == []
    with pytest.raises(c.SyncError, match="link"):
        c.restore_trash(p, "2026-01-01_000000_host", "secret.txt")
    assert (out / "secret.txt").exists() and not (w.nas / "secret.txt").exists()


def test_a_timed_out_probe_is_reaped_in_the_background(w, monkeypatch):
    import subprocess as sp
    calls = []

    class Stuck:
        def __init__(self, *a, **k): pass
        def wait(self, timeout=None):
            calls.append(timeout)
            if timeout is not None:
                raise sp.TimeoutExpired("ls", timeout)
        def kill(self): calls.append("kill")
    monkeypatch.setattr(c.subprocess, "Popen", Stuck)
    assert c.probe("/nowhere", timeout=0.1) is False
    end = time.time() + 5
    while None not in calls and time.time() < end:
        time.sleep(0.05)
    assert calls[:2] == [0.1, "kill"] and None in calls          # waited for, so no zombie is left


def test_a_batch_checks_the_nas_once(w, monkeypatch):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    for i in range(5): put(w.nas / f"n{i}.txt", "x")
    n = {"probes": 0}; real = c.probe
    monkeypatch.setattr(c, "probe", lambda *a, **k: (n.__setitem__("probes", n["probes"] + 1), real(*a, **k))[1])
    res = c.batch(p, lambda r: c.bring_back(p, r), [f"n{i}.txt" for i in range(5)])
    assert n["probes"] == 1 and [x["copied"] for x in res.results] == [1] * 5 and not res.cancelled
    c.bring_back(p, "n0.txt"); assert n["probes"] == 2                        # outside a batch: checked again


def test_a_batch_reports_progress_and_can_be_cancelled(w):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    seen, stop = [], {"now": False}

    def step(i):
        if i == 2:
            stop["now"] = True
        return i
    res = c.batch(p, step, list(range(10)), progress=lambda done, total: seen.append((done, total)),
                  cancelled=lambda: stop["now"])
    assert res.results == [0, 1, 2] and res.cancelled and seen[-1] == (3, 10)


def test_a_batch_stops_when_the_nas_goes_away_midway(w):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    for i in range(5): put(w.nas / f"n{i}.txt", "x")
    def step(r):
        if r == "n2.txt":
            (w.nas / c.MARKER).unlink()                   # the share is unmounted: the bare mount point remains
        return c.bring_back(p, r)
    with pytest.raises(c.SyncError):
        c.batch(p, step, [f"n{i}.txt" for i in range(5)])
    assert sorted(x.name for x in a.glob("n*.txt")) == ["n0.txt", "n1.txt"]


def test_stopping_twice_still_records_the_stop(w):
    import threading
    w.add("a"); fake_unison(w, "echo hello; exec sleep 60")
    def outside(*_): pass               # a signal landing after the run must not end the test process
    before = signal.signal(signal.SIGTERM, outside)
    try:
        timers = [threading.Timer(d, lambda: os.kill(os.getpid(), signal.SIGTERM)) for d in (1.5, 1.52, 1.54)]
        for t in timers: t.start()      # Stop pressed again while the first stop is being handled
        st = w.sync("a", expect="stopped")
        for t in timers: t.join()
        assert st["status"] == "stopped" and c.read_state(w.pairs["a"])["status"] == "stopped"
        assert signal.getsignal(signal.SIGTERM) is outside                   # the run put it back
    finally:
        signal.signal(signal.SIGTERM, before)


def test_stop_works_when_the_data_folder_is_read_only(w):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    os.chmod(p.dir, 0o500)
    try:
        c.stop_run(p)                    # must not raise
    finally:
        os.chmod(p.dir, 0o755)


def test_stop_signals_the_sync_even_if_its_folder_cant_be_tidied(w, monkeypatch):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    c.write_state(p, pid=424242)
    (p.dir / "waiting").mkdir(); (p.dir / "waiting" / "1").touch()
    killed = []
    monkeypatch.setattr(c, "is_running", lambda pair: True)
    monkeypatch.setattr(c.os, "kill", lambda pid, sig: killed.append(pid))
    os.chmod(p.dir / "waiting", 0o500); os.chmod(p.dir, 0o500)
    try:
        c.stop_run(p)                    # nothing in the folder can be changed: must not raise
    finally:
        os.chmod(p.dir, 0o755); os.chmod(p.dir / "waiting", 0o755)
    assert killed[:1] == [424242]


def test_stop_notes_the_stop_before_signalling(w, monkeypatch):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    c.write_state(p, pid=424242)
    seen = []
    monkeypatch.setattr(c, "is_running", lambda pair: True)
    monkeypatch.setattr(c.os, "kill", lambda pid, sig: seen.append(c.stop_count(p) == 1))
    c.stop_run(p)
    assert seen == [True]               # a waiting run that gets the lock next already sees the stop


def test_trashing_reports_each_item_as_it_moves(w, monkeypatch):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    put(w.nas / "x.txt", "x"); put(w.nas / "y.txt", "y")
    real, calls, moved = os.rename, [], []

    def rename(s, d):
        calls.append(s)
        if len(calls) == 2:
            raise OSError(28, "No space left on device")
        return real(s, d)
    monkeypatch.setattr(c.os, "rename", rename)
    with pytest.raises(OSError):
        c.delete_everywhere(p, ["x.txt", "y.txt"], moved=moved.append)
    assert moved == ["x.txt"]


def test_trashing_counts_items_already_gone_as_handled(w):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    put(w.nas / "d/in.txt", "x"); put(w.nas / "x.txt", "x")
    moved = []
    assert c.delete_everywhere(p, ["d", "d/in.txt", "gone.txt", "x.txt"], moved=moved.append) == 2
    assert sorted(moved) == ["d", "d/in.txt", "gone.txt", "x.txt"]
    moved.clear(); assert c.delete_everywhere(p, ["gone.txt"], moved=moved.append) == 0 and moved == ["gone.txt"]


def test_stop_leaves_requests_made_after_it_alone(w, monkeypatch):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]

    class Proc:
        def __init__(self): self.pid, self.stopped = 99999, False
        def poll(self): return None
        def terminate(self): self.stopped = True
    before, after = Proc(), Proc()
    c._requests["old"] = (p, before, p.dir / "starts" / "old.log")
    real = c.write_stop

    def stop_and_a_new_request_arrives(pair):
        c._requests["new"] = (p, after, p.dir / "starts" / "new.log")
        real(pair)
    monkeypatch.setattr(c, "write_stop", stop_and_a_new_request_arrives)
    c.stop_run(p)
    assert before.stopped and not after.stopped and "new" in c._requests and "old" not in c._requests


def test_an_item_that_cant_be_checked_is_not_counted_as_trashed(w, monkeypatch):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    put(w.nas / "x.txt", "x"); put(w.nas / "y.txt", "y")
    real = c.os.lstat
    monkeypatch.setattr(c.os, "lstat", lambda path, *a, **k: (_ for _ in ()).throw(OSError(116, "Stale file handle"))
                        if str(path).endswith("y.txt") else real(path, *a, **k))
    moved = []
    with pytest.raises(OSError):
        c.delete_everywhere(p, ["x.txt", "y.txt"], moved=moved.append)
    assert "y.txt" not in moved and (w.nas / "y.txt").exists()


def test_stop_spares_a_request_waiting_since_after_it(w, monkeypatch):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    (p.dir / "waiting").mkdir()
    f = p.dir / "waiting" / str(os.getpid())
    real = c.write_stop

    def a_request_starts_waiting_right_after(pair):
        n = real(pair)
        f.write_text(f"{c.stop_count(pair)}\n")         # asked under the new count: after this Stop
        return n
    monkeypatch.setattr(c, "write_stop", a_request_starts_waiting_right_after)
    killed, real_kill = [], os.kill
    monkeypatch.setattr(c.os, "kill", lambda pid, sig: killed.append(pid))
    c.stop_run(p)
    assert os.getpid() not in killed and f.exists()
    f.write_text("0\n")                                  # one asked before the next Stop is cancelled
    monkeypatch.setattr(c, "write_stop", real)
    import subprocess as sp
    proc = sp.Popen([sys.executable, "-c", "import time; time.sleep(30)", "run", "docs"])
    try:
        g = p.dir / "waiting" / str(proc.pid); g.write_text("0\n")
        c.stop_run(p)
        assert proc.pid in killed and not g.exists()
    finally:
        monkeypatch.setattr(c.os, "kill", real_kill)     # os.kill is global: put it back before cleaning up
        proc.kill(); proc.wait()


def test_an_item_under_a_folder_that_became_a_file_counts_as_gone(w):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    put(w.nas / "a", "now a file"); put(w.nas / "c.txt", "c")
    moved = []
    assert c.delete_everywhere(p, ["a/b", "c.txt"], moved=moved.append) == 1
    assert sorted(moved) == ["a/b", "c.txt"]


def test_two_stops_at_once_count_twice(w):
    import threading
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    ts = [threading.Thread(target=c.write_stop, args=(p,)) for _ in range(20)]
    for t in ts: t.start()
    for t in ts: t.join()
    assert c.stop_count(p) == 20


def test_an_unreadable_stop_count_is_never_a_reset(w, monkeypatch):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    (p.dir / "waiting").mkdir(); (p.dir / "waiting" / "777").write_text("41\n")   # a run asked under 41
    (p.dir / "stopped").write_text("")   # cut short by a crash
    with pytest.raises(ValueError):
        c.stop_count(p)
    assert c.write_stop(p) == 42         # above every waiting run: they are cancelled, not spared by a reset
    assert c.stop_count(p) == 42 and c.write_stop(p) == 43           # and it works again from there
    (p.dir / "stopped").write_text("garbled")
    assert c.checked_stop_count(p) == 42                    # a run starting repairs it the same way


def test_stop_without_a_note_still_spares_newer_waiters(w, monkeypatch):
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    (p.dir / "stopped").write_text("4\n")
    (p.dir / "waiting").mkdir()
    newer = p.dir / "waiting" / str(os.getpid()); newer.write_text("5\n")      # asked after this Stop's count
    half = p.dir / "waiting" / "12345"; half.write_text("")                    # being written
    monkeypatch.setattr(c, "write_stop", lambda pair: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    killed, real_kill = [], os.kill
    monkeypatch.setattr(c.os, "kill", lambda pid, sig: killed.append(pid))
    try:
        c.stop_run(p)
    finally:
        monkeypatch.setattr(c.os, "kill", real_kill)
    assert killed == [] and newer.exists() and half.exists()


def test_a_busy_check_at_the_same_moment_doesnt_turn_a_sync_away(w):
    import fcntl, threading
    a, *_ = three(w); w.use("a"); p = w.pairs["a"]
    p.dir.mkdir(parents=True, exist_ok=True)
    probe = open(p.dir / "lock", "a"); fcntl.flock(probe, fcntl.LOCK_EX)   # what is_running holds for an instant
    threading.Timer(0.05, lambda: (fcntl.flock(probe, fcntl.LOCK_UN), probe.close())).start()
    with c.pair_lock(p, reentrant=False):       # no wait asked for: still not refused over a check
        pass
