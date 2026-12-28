"""The test run must never reach the real systemd user manager, the real home folder or the NAS.

These checks use sys.audit(), which only notifies the guard and never performs the operation,
so they are safe to run even when the guard is missing.
"""
import os, pwd, shutil, sys
from pathlib import Path
import pytest
sys.path.insert(0, str(Path(__file__).parents[1]))
from nassync import core as c

REAL_HOME = pwd.getpwuid(os.getuid()).pw_dir


@pytest.mark.parametrize("tool", ["systemctl", "notify-send", "sudo", "loginctl", "mount", "showmount"])
def test_host_tools_are_fakes(tool):
    found = shutil.which(tool)
    assert found and not found.startswith(("/usr/", "/bin/", "/sbin/")), found


def test_systemctl_goes_to_the_fake():
    assert not shutil.which("systemctl").startswith("/usr/")   # never call the real one, even here
    c.systemctl("daemon-reload")
    log = Path(os.environ["NAS_SYNC_TEST_HOSTLOG"]).read_text()
    assert "systemctl --user daemon-reload" in log


def test_no_session_bus():
    assert "DBUS_SESSION_BUS_ADDRESS" not in os.environ and "XDG_RUNTIME_DIR" not in os.environ


def test_home_is_temporary():
    assert not str(Path.home().resolve()).startswith(REAL_HOME + "/") and str(Path.home()) != REAL_HOME


@pytest.mark.parametrize("event,args", [
    ("open", (REAL_HOME + "/Sync/x.txt", "w", 0)),
    ("os.rename", (REAL_HOME + "/a", REAL_HOME + "/b", None, None)),
    ("os.remove", (REAL_HOME + "/Sync/x.txt", None)),
    ("shutil.rmtree", (REAL_HOME + "/Sync", None)),
    ("os.mkdir", (REAL_HOME + "/.config/systemd/user", 0o777, None)),
    ("open", ("/mnt/nas/Sync/x.txt", "r", 0)),
    ("open", ("/media/u/disk/x.txt", "r", 0)),
    ("os.scandir", ("/mnt",)),
    ("subprocess.Popen", ("/usr/bin/systemctl", ["/usr/bin/systemctl", "--user", "stop", "x"], None, None)),
    ("subprocess.Popen", ("unison", ["unison", "-root", "/mnt/nas/Sync"], None, None)),
])
def test_guard_blocks(event, args, host_guard):
    with pytest.raises(PermissionError):
        sys.audit(event, *args)
    host_guard.violations.clear()     # expected here; any other violation fails the test that caused it


def test_guard_allows_temp_and_reads(tmp_path):
    sys.audit("open", str(tmp_path / "x"), "w", 0)
    sys.audit("open", REAL_HOME + "/.bashrc", "r", 0)


@pytest.mark.parametrize("argv,env", [
    (["bash", "-c", "systemctl daemon-reload"], None),         # bash may read ~/.bashrc, which can reorder PATH
    (["/usr/bin/bash", "--norc", "-c", "true"], None),
    (["sh", "-c", "systemctl daemon-reload"], {"PATH": "/usr/bin"}),
    (["bash", "--norc", "--noprofile", "-c", "mount /x"], {"PATH": "/usr/bin"}),
    (["env", "systemctl", "stop", "x"], {"PATH": "/usr/bin"}),
])
def test_guard_blocks_shells_that_could_reach_host_tools(argv, env, host_guard):
    with pytest.raises(PermissionError):
        sys.audit("subprocess.Popen", argv[0], argv, None, env)
    host_guard.violations.clear()


def test_guard_allows_shell_with_fake_tools(host_guard):
    sys.audit("subprocess.Popen", "sh", ["sh", "-c", "systemctl daemon-reload"], None, None)


def test_guard_allows_clean_bash(host_guard):
    sys.audit("subprocess.Popen", "bash", ["bash", "--norc", "--noprofile", "-c", "true"], None, {"PATH": "/x", "HOME": "/tmp/h"})
