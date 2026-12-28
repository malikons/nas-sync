"""Keeps every test away from the real machine.

- systemctl, notify-send, sudo, loginctl, mount and showmount are replaced by fakes that only
  log their arguments to $NAS_SYNC_TEST_HOSTLOG, so the real systemd user manager is never reached.
- The session bus is hidden and HOME / XDG folders point into the test's temporary folder.
- An audit hook refuses, while a test runs, any write inside the real home folder (except Python
  caches in this source tree), any access to a real NAS (anything under /mnt, /media or /run/media, and any
  network or FUSE mount this machine has), and any subprocess that would run a real
  host tool or name one of those places. A refusal raises PermissionError where it happens and
  also fails the test, so a refusal swallowed in a worker thread is still reported.
"""
import os, pwd, re, shutil, stat, sys
from pathlib import Path
import pytest

REAL_HOME = pwd.getpwuid(os.getuid()).pw_dir.rstrip("/")
SOURCE = str(Path(__file__).resolve().parents[1])
NETWORK_FS = ("nfs", "nfs4", "cifs", "smb3", "smbfs", "9p", "afs", "ceph", "glusterfs")


def _real_mounts() -> tuple[str, ...]:
    """Where a real NAS can be: the usual mount folders, and every network or FUSE mount right now."""
    out = ["/mnt", "/media", "/run/media"]
    try:
        for line in open("/proc/self/mounts"):
            _, where, fstype, *_ = line.split()
            if fstype in NETWORK_FS or fstype.startswith("fuse.") and fstype != "fuse.portal":
                out.append(where.replace("\\040", " "))
    except OSError:
        pass
    return tuple(dict.fromkeys(out))


FORBIDDEN = _real_mounts()
_FORBIDDEN_IN_TEXT = re.compile("|".join(rf"(?:^|[\s=:'\"]){re.escape(f)}(?:/|$|[\s'\"])" for f in FORBIDDEN))
HOST_TOOLS = ("systemctl", "notify-send", "sudo", "loginctl", "mount", "umount", "showmount")
SHELLS = ("bash", "sh", "dash", "zsh", "ksh")
# event: ((index of a path argument, index of its dir_fd argument or None), ...)
WRITE_EVENTS = {"os.rename": ((0, 2), (1, 3)), "os.remove": ((0, 1),), "os.rmdir": ((0, 1),),
                "os.mkdir": ((0, 2),), "shutil.rmtree": ((0, 1),), "os.utime": ((0, 3),),
                "os.chmod": ((0, 2),), "os.chown": ((0, 3),), "os.symlink": ((1, 2),), "os.link": ((1, 3),),
                "os.truncate": ((0, None),), "shutil.copyfile": ((1, None),), "shutil.copytree": ((1, None),),
                "shutil.move": ((0, None), (1, None))}
READ_EVENTS = {"os.listdir": ((0, None),), "os.scandir": ((0, None),)}
WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


class Guard:
    active = False
    fake_bin = ""
    basetemp = ""       # host tools may only run from inside the test run's temporary folders
    violations: list = []


def _fd_path(fd) -> str | None:
    try:
        return os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        return None


def _norm(p, dir_fd=None) -> str | None:
    if p is None:
        return None
    if isinstance(p, int):
        return _fd_path(p)
    try:
        p = os.fsdecode(os.fspath(p))
    except TypeError:
        return None
    if not os.path.isabs(p) and isinstance(dir_fd, int) and dir_fd >= 0:
        base = _fd_path(dir_fd)
        return os.path.normpath(os.path.join(base, p)) if base else None
    return os.path.abspath(p)


def _inside(p: str, root: str) -> bool:
    return p == root or p.startswith(root + "/")


def _forbidden(p: str | None, write: bool) -> bool:
    if p is None:
        return False
    if any(_inside(p, f) for f in FORBIDDEN):
        return True
    if write and _inside(p, REAL_HOME):
        allowed = _inside(p, SOURCE) and ("/__pycache__" in p or "/.pytest_cache" in p)
        return not allowed
    return False


def _refuse(event, args):
    Guard.violations.append((event, args))
    raise PermissionError(f"test guard: {event} {args!r} would touch the real system")


def _hook(event, args):
    if not Guard.active:
        return
    if event == "open":
        path, mode, flags = (list(args) + [None, None, None])[:3]
        write = (isinstance(mode, str) and any(ch in mode for ch in "wax+")) or \
                (isinstance(flags, int) and bool(flags & WRITE_FLAGS))
        if _forbidden(_norm(path), write):
            _refuse(event, args)
    elif event in WRITE_EVENTS or event in READ_EVENTS:
        spec = WRITE_EVENTS.get(event) or READ_EVENTS[event]
        write = event in WRITE_EVENTS
        at = lambda i: args[i] if i is not None and i < len(args) else None
        if any(_forbidden(_norm(at(i), at(d)), write) for i, d in spec):
            _refuse(event, args)
    elif event == "subprocess.Popen":
        executable, argv, cwd, env = (list(args) + [None] * 4)[:4]
        argv = [argv] if isinstance(argv, (str, bytes)) else list(argv or [])
        texts = [os.fsdecode(a) for a in argv if isinstance(a, (str, bytes, os.PathLike))]
        if any(_FORBIDDEN_IN_TEXT.search(t) for t in texts):
            _refuse(event, args)
        if cwd and _forbidden(_norm(cwd), False):
            _refuse(event, args)
        if texts:
            path = (env or os.environ).get("PATH", "")
            name = os.path.basename(texts[0])
            tools = []
            if name in HOST_TOOLS:
                tools.append(texts[0])
            elif name == "env":         # env [-opts] [VAR=x ...] tool ...
                rest = [t for t in texts[1:] if not t.startswith("-") and "=" not in t]
                tools += rest[:1]
            elif name in SHELLS:
                # bash reads ~/.bashrc when it thinks a remote shell started it (stdin on a socket),
                # and that can put real tool folders first on PATH: allow only bash without rc files
                if name == "bash" and not {"--norc", "--noprofile"} <= set(texts[1:]):
                    _refuse(event, args)
                words = set(re.findall(r"[\w.-]+", " ".join(texts[1:])))
                tools += [t for t in HOST_TOOLS if t in words]
            for tool in tools:
                found = shutil.which(tool, path=path) if "/" not in tool else tool
                if not found or not _inside(os.path.realpath(found), Guard.basetemp):
                    _refuse(event, args)


sys.addaudithook(_hook)


FAKE = """#!/bin/sh
printf '%s\\n' "$(basename "$0") $*" >> "$NAS_SYNC_TEST_HOSTLOG"
exit 0
"""

# systemctl also remembers which units run, and fails the commands named in $FAKE_SYSTEMCTL_FAIL
FAKE_SYSTEMCTL = """#!/bin/sh
printf '%s\\n' "systemctl $*" >> "$NAS_SYNC_TEST_HOSTLOG"
[ "$1" = --user ] && shift
cmd=$1; shift
for f in $FAKE_SYSTEMCTL_FAIL; do
  [ "$f" = "$cmd" ] && { echo "Failed to $cmd: fake failure" >&2; exit 1; }
done
state="$NAS_SYNC_TEST_HOSTLOG.active"; touch "$state"
[ "$1" = --now ] && { now=1; shift; }
[ "$1" = --quiet ] && shift
case $cmd in
  start|restart) for u; do echo "$u" >> "$state"; done ;;
  stop) for u; do grep -vx "$u" "$state" > "$state.t"; mv "$state.t" "$state"; done ;;
  disable) [ -n "$now" ] && for u; do grep -vx "$u" "$state" > "$state.t"; mv "$state.t" "$state"; done ;;
  is-active) grep -qx "$1" "$state" || exit 3 ;;
  show) for u; do
          case $u in *.timer|*.service) ;; *) continue ;; esac
          echo "Id=$u"
          if grep -qx "$u" "$state"; then echo "ActiveState=active"; else echo "ActiveState=inactive"; fi
          echo "NextElapseUSecRealtime=$FAKE_TIMER_REALTIME"
          echo "NextElapseUSecMonotonic=${FAKE_TIMER_MONOTONIC:-0}"
          echo
        done ;;
esac
exit 0
"""


class Host:
    def __init__(self, log: Path):
        self.log, self.violations = log, Guard.violations

    def calls(self, tool: str = "") -> list[str]:
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        return [x for x in lines if x.startswith(tool)]


@pytest.fixture(autouse=True)
def host_guard(tmp_path_factory, monkeypatch):
    base = tmp_path_factory.mktemp("host")
    fake = base / "bin"
    fake.mkdir()
    for tool in HOST_TOOLS:
        (fake / tool).write_text(FAKE_SYSTEMCTL if tool == "systemctl" else FAKE)
        (fake / tool).chmod(0o755)
    log = base / "host.log"
    monkeypatch.setenv("NAS_SYNC_TEST_HOSTLOG", str(log))
    monkeypatch.setenv("PATH", f"{fake}:{os.environ.get('PATH', '')}")
    for var in ("FAKE_SYSTEMCTL_FAIL", "FAKE_TIMER_REALTIME", "FAKE_TIMER_MONOTONIC"):
        monkeypatch.delenv(var, raising=False)
    for var in ("DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "DISPLAY", "WAYLAND_DISPLAY"):
        monkeypatch.delenv(var, raising=False)
    home = base / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local/share"))
    Guard.fake_bin, Guard.active = str(fake), True
    Guard.basetemp = os.path.realpath(tmp_path_factory.getbasetemp())
    Guard.violations.clear()
    host = Host(log)
    try:
        yield host
    finally:
        Guard.active = False
        core = sys.modules.get("nassync.core")
        if core is not None:
            core._requests.clear()       # syncs one test started are not another test's business
    assert not Guard.violations, f"touched the real system: {Guard.violations}"
