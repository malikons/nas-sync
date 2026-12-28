"""Sync engine: settings, safety checks, Unison runs, scheduling, trash and backups."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields
from functools import wraps
from datetime import datetime
from pathlib import Path

from . import __version__

APP = "nas-sync"
MARKER = ".nas-sync-id"
TRASH = ".nas-sync-trash"
QUESTION_WAIT = 20   # seconds of silence after an unfamiliar question
NETWORK_FS = {"nfs", "nfs4", "cifs", "smb3", "smbfs", "fuse.sshfs", "fuse.rclone", "9p", "ceph"}
DEFAULT_IGNORE = [".DS_Store", "Thumbs.db", "#recycle", "@eaDir", ".~lock.*", ".Trash-*"]
CONFLICT_RE = re.compile(r" ?\(conflict_on_[^)]*\)")


class SyncError(Exception):
    """A problem the person can act on; the message is shown as it is."""


class Busy(SyncError):
    """Another sync or change of the same pair is running."""


_held: dict[str, list] = {}        # pair folder -> [thread id, depth] for locks this process holds
_held_guard = threading.Lock()


LOCK_GRACE = 0.3        # seconds a lock is retried before "busy", even when no wait is asked for


@contextmanager
def pair_lock(pair: Pair, reentrant: bool = True, wait: float = 0):
    """One sync or change of a pair at a time, across processes and threads. The thread that holds it
    may take it again if reentrant. Raises Busy if anything else still holds it after `wait` seconds."""
    key, me = str(pair.dir), threading.get_ident()
    with _held_guard:
        mine = _held.get(key)
        if mine and mine[0] == me:
            if not reentrant:
                raise Busy("This folder is busy: a change is running. Try again when it has finished.")
            mine[1] += 1
    if mine and mine[0] == me:
        try:
            yield
        finally:
            with _held_guard:
                mine[1] -= 1
        return
    pair.dir.mkdir(parents=True, exist_ok=True)
    f = open(pair.dir / "lock", "a")
    # Always allow a moment: is_running takes this lock for an instant to look, and must not turn a sync away
    end = time.monotonic() + max(wait, LOCK_GRACE)
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if time.monotonic() >= end:
                f.close()
                raise Busy("This folder is busy: a sync or another change is running. Try again when it has finished.")
            time.sleep(0.5 if wait > LOCK_GRACE else 0.02)
    with _held_guard:
        _held[key] = [me, 1]
    try:
        yield
    finally:
        with _held_guard:
            _held.pop(key, None)
        f.close()


def locked(fn):
    """Run a function that changes a pair's folders only while holding that pair's lock."""
    @wraps(fn)
    def inner(pair: Pair, *a, **kw):
        with pair_lock(pair):
            return fn(pair, *a, **kw)
    return inner


# ---------------------------------------------------------------- locations
def config_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / APP


def data_dir() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / APP


def units_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd/user"


def install_path() -> Path:
    return Path.home() / ".local/bin" / APP


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------- settings
@dataclass
class Pair:
    id: str
    name: str
    local: str
    remote: str
    share_id: str = ""
    interval: int = 10
    paused: bool = False
    protect: bool = True        # local deletions stay on this machine
    max_delete: int = 20        # ask before removing more local files than this
    versions: int = 5           # old versions kept on this machine (0 = none)
    notify: bool = True
    ignore: list = field(default_factory=lambda: list(DEFAULT_IGNORE))
    generation: str = ""        # new for every pairing; "" for folders set up before generations existed

    @property
    def dir(self) -> Path:
        return data_dir() / "folders" / self.id

    @property
    def engine_dir(self) -> Path:
        """Unison's history for this pairing only. A new pairing never sees an older one's history."""
        return self.dir / (f"unison-{self.generation}" if self.generation else "unison")

    @property
    def backups(self) -> Path:
        return self.dir / "backups"

    @property
    def log(self) -> Path:
        return self.dir / "sync.log"


CONFIG_VERSION = 1
PAIR_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
GENERATION = re.compile(r"^([0-9a-f]{12})?$")


def _check_pair(n: int, raw) -> Pair:
    """A Pair from one entry of the settings file, or SyncError naming the field that is wrong."""
    if not isinstance(raw, dict):
        raise ValueError(f"folder {n} isn't a set of settings")
    known = {f.name: f for f in fields(Pair)}
    vals = {k: v for k, v in raw.items() if k in known}      # unknown keys: from a newer version, ignored
    for k in ("id", "name", "local", "remote"):
        if k not in vals:
            raise ValueError(f"folder {n} has no {k}")

    def bad(k: str, what: str) -> ValueError:
        return ValueError(f"folder {n}: {k} must be {what}, not {vals[k]!r}")

    def is_int(v) -> bool:
        return isinstance(v, int) and not isinstance(v, bool)
    checks = {
        "id": (lambda v: isinstance(v, str) and PAIR_ID.match(v), "lowercase letters, digits and dashes"),
        "name": (lambda v: isinstance(v, str) and v.strip() and "\n" not in v, "a non-empty name"),
        "local": (lambda v: isinstance(v, str) and os.path.isabs(v) and "\n" not in v, "a full path"),
        "remote": (lambda v: isinstance(v, str) and os.path.isabs(v) and "\n" not in v, "a full path"),
        "share_id": (lambda v: isinstance(v, str), "text"),
        "interval": (lambda v: is_int(v) and 1 <= v <= 1440, "a number of minutes from 1 to 1440"),
        "max_delete": (lambda v: is_int(v) and 0 <= v <= 1_000_000, "a number from 0 to 1000000"),
        "versions": (lambda v: is_int(v) and 0 <= v <= 100, "a number from 0 to 100"),
        "paused": (lambda v: isinstance(v, bool), "true or false"),
        "protect": (lambda v: isinstance(v, bool), "true or false"),
        "notify": (lambda v: isinstance(v, bool), "true or false"),
        "ignore": (lambda v: isinstance(v, list) and all(isinstance(x, str) and "/" not in x for x in v),
                   "a list of names without slashes"),
        "generation": (lambda v: isinstance(v, str) and GENERATION.match(v), "12 hex digits"),
    }
    for k, (ok, what) in checks.items():
        if k in vals and not ok(vals[k]):
            raise bad(k, what)
    return Pair(**vals)


def load_pairs() -> list[Pair]:
    """The synced folders. A settings file that is damaged, from a newer version, or holds a value this
    version can't use is refused with the reason, never half-read."""
    path = config_dir() / "config.json"
    if not path.exists():
        return []
    try:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as e:
            raise ValueError(f"it isn't valid JSON: {e}")
        if not isinstance(raw, dict) or not isinstance(raw.get("folders"), list):
            raise ValueError("it has no list of folders")
        v = raw.get("version")
        if not isinstance(v, int) or isinstance(v, bool) or v < 1:
            raise ValueError("it has no valid version number")
        if v > CONFIG_VERSION:
            raise ValueError(f"it was written by a newer version of nas-sync (settings version {v})")
        pairs = [_check_pair(i, p) for i, p in enumerate(raw["folders"], 1)]
        ids = [p.id for p in pairs]
        if dup := next((x for x in ids if ids.count(x) > 1), None):
            raise ValueError(f"the folder id {dup!r} appears twice")
        return pairs
    except (ValueError, OSError) as e:
        raise SyncError(f"The settings file {path} can't be used: {e}. Fix or move it, then start again.")


CONFIG_LOCK_WAIT = 30.0     # seconds to wait for another change of the settings to finish


@contextmanager
def config_lock():
    """Only one change of the settings file at a time, across every copy of the app."""
    config_dir().mkdir(parents=True, exist_ok=True)
    f = open(config_dir() / ".lock", "a")
    end = time.monotonic() + CONFIG_LOCK_WAIT
    try:
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > end:
                    raise SyncError("The settings are being changed somewhere else (another nas-sync window?). "
                                    "Try again in a moment.")
                time.sleep(0.05)
        yield
    finally:
        f.close()


def _write_pairs(pairs: list[Pair]) -> None:
    write_atomic(config_dir() / "config.json",
                 json.dumps({"version": CONFIG_VERSION, "folders": [asdict(p) for p in pairs]}, indent=2) + "\n")


def save_pairs(pairs: list[Pair]) -> None:
    """Replace every folder's settings. To change some of them, use update_pairs()."""
    with config_lock():
        _write_pairs(pairs)


def update_pairs(change) -> list[Pair]:
    """Read the settings, let change(pairs) edit the list in place, and write it back, all under the lock,
    so that changes made elsewhere in the meantime are never lost. If change raises, nothing is written."""
    with config_lock():
        pairs = load_pairs()
        change(pairs)
        _write_pairs(pairs)
        return pairs


def change_pair(pair_id: str, change) -> Pair:
    """update_pairs() for one folder: change(pair, all_pairs) edits it. Returns the folder as saved."""
    out: list[Pair] = []

    def one(pairs: list[Pair]) -> None:
        p = next((x for x in pairs if x.id == pair_id), None)
        if p is None:
            raise SyncError("This folder was removed in the meantime. Nothing was saved.")
        change(p, pairs)
        out.append(p)
    update_pairs(one)
    return out[0]


def add_pair(new: Pair) -> Pair:
    """Save a newly set-up folder. Safe to repeat: an entry with the same id and the same two folders is
    the same setup being retried and is replaced. If another folder took the id meanwhile, this one gets a
    new id. Overlap with folders added meanwhile is refused. The folders are marked as belonging together
    (connect) only after that check, under the settings lock, so a refused setup never re-marks a folder
    another entry uses. Returns the folder as saved."""
    def add(pairs: list[Pair]) -> None:
        same = lambda o: (os.path.realpath(o.local), os.path.realpath(o.remote)) == \
            (os.path.realpath(new.local), os.path.realpath(new.remote))
        resumed = next((o for o in pairs if o.id == new.id and same(o)), None)
        others = [o for o in pairs if o is not resumed]
        check_folders(new.local, new.remote, others)
        connect(new)
        if resumed:
            pairs[pairs.index(resumed)] = new
            return
        if any(o.id == new.id for o in pairs):
            new.id = new_id(new.name, {o.id for o in pairs})
        pairs.append(new)
    update_pairs(add)
    return new


def find_pair(key: str) -> Pair:
    for p in load_pairs():
        if key in (p.id, p.name):
            return p
    raise SyncError(f"There is no synced folder called {key!r}.")


def new_id(name: str, taken: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:30] or "folder"
    out, n = base, 2
    while out in taken:
        out, n = f"{base}-{n}", n + 1
    return out


def clean_path(text: str) -> str:
    text = text.strip()
    if not text:
        return ""
    return os.path.abspath(os.path.expanduser(text))


def check_folders(local: str, remote: str, others: list[Pair]) -> None:
    """Raise SyncError when the two folders can't be paired safely."""
    if not local or not remote:
        raise SyncError("Fill in both folders.")
    for p in (local, remote):
        if "\n" in p:
            raise SyncError("Folder names can't contain line breaks.")
    lo, re_ = os.path.realpath(local), os.path.realpath(remote)
    if lo in ("/", os.path.realpath(Path.home())):
        raise SyncError("Choose a folder inside your home folder, not the whole of it.")

    def inside(a: str, b: str) -> bool:
        return a == b or a.startswith(b.rstrip("/") + "/")

    def overlap(a: str, b: str) -> bool:
        return inside(a, b) or inside(b, a)

    if re_ == "/":
        raise SyncError("Choose a folder on the NAS, not the whole computer.")
    if overlap(lo, re_):
        raise SyncError("One of these folders is inside the other. Choose two separate folders.")
    for label, mine in (("local", lo), ("NAS", re_)):
        for d in (config_dir(), data_dir()):
            if overlap(mine, os.path.realpath(d)):
                raise SyncError(f"The {label} folder overlaps with {d}, where nas-sync keeps its own settings and "
                                "data. Choose another folder.")
    for o in others:
        # Every folder of every pair counts: a local folder inside another pair's NAS folder would sync
        # the NAS into itself, and the other way round.
        for theirs, which in ((o.local, "local folder"), (o.remote, "NAS folder")):
            t = os.path.realpath(theirs)
            for label, mine in (("local", lo), ("NAS", re_)):
                if overlap(mine, t):
                    raise SyncError(f"The {label} folder overlaps with the {which} of “{o.name}” ({theirs}).")


# ---------------------------------------------------------------- mounts
def unescape_mount(s: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)


def network_mounts(table: str = "/proc/self/mounts") -> list[tuple[str, str, str]]:
    """(mount point, source, type) of each network mount, automounts included."""
    out: dict[str, tuple[str, str, str]] = {}
    try:
        lines = Path(table).read_text().splitlines()
    except OSError:
        lines = []
    for line in lines:
        parts = line.split()
        if len(parts) >= 3 and parts[2] in NETWORK_FS:
            mp = unescape_mount(parts[1])
            out[mp] = (mp, unescape_mount(parts[0]), parts[2])
    # Automounts that are idle show up only in fstab
    try:
        for line in Path("/etc/fstab").read_text().splitlines():
            parts = line.split()
            if len(parts) >= 4 and not line.lstrip().startswith("#") and parts[2] in NETWORK_FS:
                mp = unescape_mount(parts[1])
                out.setdefault(mp, (mp, unescape_mount(parts[0]), parts[2]))
    except OSError:
        pass
    return sorted(out.values())


def is_network_path(path: str) -> bool:
    best = ("", "")
    try:
        for line in Path("/proc/self/mounts").read_text().splitlines():
            parts = line.split()
            mp = unescape_mount(parts[1])
            if (path == mp or path.startswith(mp.rstrip("/") + "/")) and len(mp) >= len(best[0]):
                best = (mp, parts[2])
    except (OSError, IndexError):
        return False
    return best[1] in NETWORK_FS or best[1] == "autofs"


def probe(path: str, timeout: float = 25) -> bool:
    """True if the path answers in time. A dead NFS mount would otherwise hang us."""
    p = subprocess.Popen(["ls", "-d", "--", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        return p.wait(timeout) == 0
    except subprocess.TimeoutExpired:
        p.kill()
        # A process stuck on a dead mount may die only when the mount answers: reap it then, without waiting
        threading.Thread(target=p.wait, daemon=True, name="reap probe").start()
        return False


HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-:]*$")


def list_exports(server: str) -> list[str]:
    if not HOST_RE.match(server):
        raise SyncError("Enter the NAS address as a name or an IP address, such as 192.168.1.20.")
    if not shutil.which("showmount"):
        raise SyncError("The showmount tool is missing. Install the NFS tools: " + install_hint("nfs"))
    try:
        r = subprocess.run(["showmount", "-e", "--no-headers", server], capture_output=True, text=True, timeout=20)
    except subprocess.TimeoutExpired:
        raise SyncError(f"{server} didn't answer within 20 seconds. Check the address and your VPN or Tailscale connection.")
    if r.returncode:
        raise SyncError(f"Couldn't list the shares on {server}: {r.stderr.strip() or 'no answer'}")
    return [m.group(1) for m in (re.match(r"^(/.*?)\s+\S+$", x.rstrip()) for x in r.stdout.splitlines()) if m]


def mount_script(server: str, export: str, mountpoint: str, fstab: str = "/etc/fstab") -> str:
    """The commands that mount an NFS share now and after every restart."""
    if not HOST_RE.match(server):
        raise SyncError("Enter the NAS address as a name or an IP address, such as 192.168.1.20.")
    for label, p in (("share", export), ("mount folder", mountpoint)):
        if not re.match(r"^/[^\s\\#'\"`$][^\\\n\t'\"`$]*$", p):
            raise SyncError(f"The {label} must be a full path starting with / and without quotes or special characters.")
    host = f"[{server}]" if ":" in server else server
    esc = lambda s: s.replace(" ", "\\040")
    line = (f"{esc(host + ':' + export)}  {esc(mountpoint)}  nfs  vers=3,proto=tcp,nconnect=8,rsize=1048576,"
            f"wsize=1048576,noatime,_netdev,x-systemd.automount,nofail  0  0")
    q = shlex.quote
    return f"""set -e
mkdir -p {q(mountpoint)}
if awk -v m={q(esc(mountpoint).replace(chr(92), chr(92) * 2))} '$1 !~ /^#/ && $2 == m {{f=1}} END {{exit !f}}' {q(fstab)}; then
  echo "{fstab} already has an entry for this folder, so it was left as it is."
else
  cp {q(fstab)} {q(fstab + '.nas-sync.bak')}
  printf '\\n# Added by nas-sync\\n%s\\n' {q(line)} >> {q(fstab)}
fi
systemctl daemon-reload
mount {q(mountpoint)}
"""


# ---------------------------------------------------------------- system
def install_hint(what: str = "unison") -> str:
    pk = {"unison": ("unison", "unison", "unison"), "nfs": ("nfs-utils", "nfs-utils", "nfs-common")}[what]
    if shutil.which("dnf"):
        return f"sudo dnf install {pk[0]}"
    if shutil.which("pacman"):
        return f"sudo pacman -S {pk[1]}"
    if shutil.which("apt"):
        return f"sudo apt install {pk[2]}"
    return f"install the “{pk[0]}” package"


def unison_version() -> str | None:
    exe = shutil.which("unison")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "-version"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"version (\d+\.\d+(?:\.\d+)?)", out)
    return m.group(1) if m else None


def version_ok(v: str | None) -> bool:
    return bool(v) and tuple(int(x) for x in v.split(".")[:2]) >= (2, 52)


def systemctl(*args: str, timeout: float = 20) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(args, 1, "", str(e))


def scheduler_ok() -> bool:
    return systemctl("show-environment").returncode == 0


def lingering() -> bool:
    return Path("/var/lib/systemd/linger", os.environ.get("USER") or Path.home().name).exists()


def source_dir() -> Path | None:
    """The source tree this app runs from, or None when it runs as the single-file app."""
    return None if running_archive() else Path(__file__).resolve().parents[1]


def self_command() -> list[str]:
    """How a timer or a background run starts this app: always the same code that is running now.
    From a source tree that is this tree (an installed copy may be older); as the single-file app it is
    the installed copy, which install_self() keeps equal to the newest one run."""
    if source_dir():
        return [sys.executable, "-m", "nassync"]
    if install_path().exists():
        return [str(install_path())]
    return [sys.executable, str(running_archive())]


def run_env() -> dict[str, str]:
    """Environment that self_command() needs: the import path of a source tree."""
    src = source_dir()
    if not src:
        return {}
    rest = os.environ.get("PYTHONPATH")
    return {"PYTHONPATH": os.pathsep.join([str(src), rest]) if rest else str(src)}


def running_archive() -> Path | None:
    p = Path(__file__).resolve().parents[1]
    return p if p.is_file() else None


def install_self() -> str:
    """Copy the single-file app to ~/.local/bin. Returns where it is."""
    src, dst = running_archive(), install_path()
    if src and src != dst.resolve():
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".new")
        shutil.copyfile(src, tmp)
        tmp.chmod(0o755)
        os.replace(tmp, dst)
    return str(dst)


def _sd_quote(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'


def unit(pair: Pair) -> str:
    return f"{APP}-{pair.id}"


def _sd(*args: str) -> str | None:
    """Run systemctl --user; None if it worked, else what went wrong."""
    r = systemctl(*args)
    return None if r.returncode == 0 else (r.stderr.strip() or r.stdout.strip() or f"exit code {r.returncode}")


def _timer_active(pair: Pair) -> bool:
    return systemctl("is-active", "--quiet", f"{unit(pair)}.timer").returncode == 0


_SPAN_UNITS = {"y": 31557600, "month": 2629800, "w": 604800, "d": 86400, "h": 3600, "min": 60, "s": 1,
               "ms": 1e-3, "us": 1e-6, "μs": 1e-6}


def _timespan(text: str) -> float | None:
    """Seconds in a systemd time span such as "1d 7h 27min 59.425861s"; None for 0, infinity or nonsense."""
    parts = re.findall(r"(\d+(?:\.\d+)?)\s*([a-zμ]+)", text.strip())
    if not parts or "".join(n + u for n, u in parts) != re.sub(r"\s+", "", text.strip()) \
            or any(u not in _SPAN_UNITS for _, u in parts):
        return None
    secs = sum(float(n) * _SPAN_UNITS[u] for n, u in parts)
    return secs or None


def next_syncs(pairs: list[Pair]) -> dict[str, float | None] | None:
    """When systemd will next start each folder's timer, as a time; 0.0 if the timer runs but has no time
    yet (while its sync runs); None for a folder whose timer isn't running. None in place of the whole
    answer if systemd can't tell (no user systemd, too old)."""
    if not pairs:
        return {}
    r = systemctl("show", *[f"{unit(p)}.timer" for p in pairs], "-p", "Id", "-p", "ActiveState",
                  "-p", "NextElapseUSecRealtime", "-p", "NextElapseUSecMonotonic", "--timestamp=unix", timeout=10)
    if r.returncode:
        return None
    blocks: dict[str, dict] = {}
    for chunk in r.stdout.split("\n\n"):
        props = dict(line.split("=", 1) for line in chunk.splitlines() if "=" in line)
        if props.get("Id"):
            blocks[props["Id"]] = props
    out: dict[str, float | None] = {}
    for p in pairs:
        b = blocks.get(f"{unit(p)}.timer", {})
        when = []
        if b.get("ActiveState") == "active":
            real = b.get("NextElapseUSecRealtime", "")
            if re.fullmatch(r"@\d+", real) and int(real[1:]) > 0:
                when.append(float(real[1:]))
            mono = _timespan(b.get("NextElapseUSecMonotonic", ""))
            if mono:
                when.append(time.time() + mono - time.monotonic())
        out[p.id] = min(when) if when else 0.0 if b.get("ActiveState") == "active" else None
    return out


def apply_schedule(pair: Pair) -> str | None:
    """Create or update the timer and check that systemd did what was asked.
    Returns a warning saying what didn't work, or None if all is well."""
    d = units_dir()
    no_sd = "This system has no systemd user session, so folders sync only when you press “Sync now”."
    reachable = scheduler_ok()
    if not reachable and not (d / f"{unit(pair)}.timer").exists():
        return no_sd            # nothing could load the units: don't leave files that look like a timer
    # --timer: a run started by the timer does nothing while the folder is paused, even if pausing failed
    cmd = " ".join(_sd_quote(c) for c in [*self_command(), "run", pair.id, "--timer"])
    name = pair.name.replace("%", "%%").replace("\n", " ")
    envs = "".join('Environment="' + f"{k}={v}".replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"\n'
                   for k, v in run_env().items())
    write_atomic(d / f"{unit(pair)}.service",
                 f"[Unit]\nDescription=NAS sync: {name}\n\n[Service]\nType=oneshot\n{envs}ExecStart={cmd}\n"
                 f"TimeoutStartSec=12h\nNice=10\n# 1 = needs attention; the app shows why\nSuccessExitStatus=1\n")
    write_atomic(d / f"{unit(pair)}.timer",
                 f"[Unit]\nDescription=NAS sync timer: {name}\n\n[Timer]\nOnActiveSec=1min\nOnStartupSec=2min\n"
                 f"OnUnitInactiveSec={pair.interval}min\nRandomizedDelaySec=20\n\n[Install]\nWantedBy=timers.target\n")
    if not reachable:           # installed earlier: updated above, but systemd can't load it from here
        # What enable/disable would do, by hand, so the next login starts the timer only if it isn't paused
        wants = d / "timers.target.wants" / f"{unit(pair)}.timer"
        if pair.paused:
            wants.unlink(missing_ok=True)
        elif not wants.is_symlink():
            wants.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(d / f"{unit(pair)}.timer", wants)
        return ("The timer was updated, but the user systemd can't be reached from here, so the change takes "
                "effect at your next login.")
    if err := _sd("daemon-reload"):
        return f"systemd didn't load the new timer settings ({err})."
    t = f"{unit(pair)}.timer"
    if pair.paused:
        err = _sd("disable", "--now", t)
        if err or _timer_active(pair):
            return (f"The timer couldn't be paused ({err or 'systemd still reports it running'}). "
                    "Automatic syncs of this folder are skipped anyway while it is paused.")
        return None
    for step in (("enable", t), ("restart", t)):
        if err := _sd(*step):
            return f"The timer didn't start ({step[0]}: {err})."
    if not _timer_active(pair):
        return "The timer didn't start: systemd reports it isn't running."
    return None


def remove_schedule(pair: Pair) -> str | None:
    """Stop and remove the timer. The unit files are removed even if systemd fails.
    Returns a warning saying what didn't work, or None."""
    problems = []
    files = [units_dir() / f"{unit(pair)}.{ext}" for ext in ("service", "timer")]
    installed = any(f.exists() for f in files)
    reachable = scheduler_ok()
    # A timer never set up needs no stopping. One that was, with systemd out of reach (ssh without a
    # session bus), may still be loaded: say so rather than report success
    sd = reachable and (installed or _timer_active(pair))
    if installed and not reachable:
        problems.append("it couldn't be stopped, because the user systemd can't be reached from here; "
                        "it stops at your next login")
    if sd and (err := _sd("disable", "--now", f"{unit(pair)}.timer")):
        problems.append(f"stopping the timer failed ({err})")
    for f in files:
        try:
            f.unlink(missing_ok=True)
        except OSError as e:
            problems.append(f"{e.filename} couldn't be removed ({e.strerror})")
    if sd and (err := _sd("daemon-reload")):
        problems.append(f"systemd didn't reload ({err})")
    if not problems:
        return None
    return ("The timer wasn't removed cleanly: " + "; ".join(problems) +
            ". It can't sync this folder any more, because the folder is no longer set up.")


def old_script_present() -> bool:
    return (units_dir() / "nas-sync.timer").exists()


def retire_old_script() -> None:
    systemctl("disable", "--now", "nas-sync.timer")
    for ext in ("service", "timer"):
        p = units_dir() / f"nas-sync.{ext}"
        if p.exists():
            p.rename(p.with_name(p.name + ".old"))
    systemctl("daemon-reload")


def notify(title: str, body: str) -> None:
    if shutil.which("notify-send"):
        try:
            subprocess.run(["notify-send", "-a", "NAS Sync", title, body], timeout=5,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            pass


# ---------------------------------------------------------------- pairing
def read_marker(folder: str) -> str | None:
    try:
        return json.loads(Path(folder, MARKER).read_text()).get("share")
    except (OSError, ValueError, AttributeError):
        return None


def _write_marker(folder: str, share: str) -> None:
    Path(folder, MARKER).write_text(json.dumps({
        "share": share, "note": "Used by nas-sync to recognise this folder. Please keep it."}) + "\n")


def connect(pair: Pair) -> Pair:
    """Create both folders if needed and mark them as belonging together."""
    try:
        Path(pair.local).mkdir(parents=True, exist_ok=True)
        Path(pair.remote).mkdir(parents=True, exist_ok=True)
        share = read_marker(pair.remote)
        if not share:
            share = uuid.uuid4().hex
            _write_marker(pair.remote, share)
        _write_marker(pair.local, share)
    except OSError as e:
        raise SyncError(f"Can't write to {e.filename or 'the folder'}: {e.strerror}. "
                        "Check that the NAS is mounted and that you may write there.")
    pair.share_id = share
    pair.generation = uuid.uuid4().hex[:12]     # a fresh history: the first sync only adds
    return pair


@locked
def reset(pair: Pair) -> None:
    """Forget the sync history, so the next sync only adds and never deletes. The old history is set
    aside under retired/, not deleted; if that fails nothing changes and SyncError says why."""
    old = pair.engine_dir
    if old.exists():
        dst = pair.dir / "retired" / f"{old.name}-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:4]}"
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.rename(old, dst)
        except OSError as e:
            raise SyncError(f"Couldn't set aside the old sync history in {pair.dir} ({e.strerror}). "
                            "Nothing was changed.")
    pair.generation = uuid.uuid4().hex[:12]


def walk_files(root: str, skip: tuple = (TRASH,)) -> dict[str, tuple[int, int]]:
    out = {}
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in skip]
        for f in files:
            if f == MARKER:
                continue
            p = os.path.join(base, f)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            out[os.path.relpath(p, root)] = (st.st_size, int(st.st_mtime))
    return out


def _name_re(pat: str) -> re.Pattern:
    """A Unison "Name" pattern as profiles get it from write_profile(): * and ? are the only wildcards,
    and a * at the start doesn't match a leading dot."""
    out = []
    for i, ch in enumerate(pat):
        out.append(("(?!\\.)[^/]*" if i == 0 else "[^/]*") if ch == "*" else "[^/]" if ch == "?" else re.escape(ch))
    return re.compile("".join(out) + r"\Z")


def ignore_matcher(patterns: list[str]):
    """rel -> True if Unison ignores it (or something it is inside), with the rules write_profile() sets."""
    names = [_name_re(p.strip()) for p in [*patterns, f".{APP}-part-*", f".{APP}-test-*"] if p.strip()]

    def ignored(rel: str) -> bool:
        parts = rel.split("/")
        if parts[0] in (MARKER, TRASH):
            return True
        return any(r.match(part) for part in parts for r in names)
    return ignored


def synced_files(root: str, ignored, rel: str = "") -> list[str]:
    """Files and links under root/rel that Unison syncs. Raises SyncError if any folder can't be read,
    so that a count is never a guess."""
    start = os.path.join(root, rel) if rel else root
    if rel and ignored(rel):
        return []
    if rel and (os.path.islink(start) or not os.path.isdir(start)):
        return [rel] if os.path.lexists(start) else []

    def fail(e: OSError) -> None:
        raise SyncError(f"Couldn't read {e.filename} to count its files ({e.strerror}). Nothing was changed.")
    out = []
    for base, dirs, files in os.walk(start, onerror=fail):
        here = os.path.relpath(base, root)
        here = "" if here == "." else here
        keep = []
        for d in dirs:
            r = os.path.join(here, d) if here else d
            if ignored(r):
                continue
            if os.path.islink(os.path.join(base, d)):
                out.append(r)
            else:
                keep.append(d)
        dirs[:] = keep
        out += [r for f in files if not ignored(r := (os.path.join(here, f) if here else f))]
    return out


def compare(local: str, remote: str, ignore: list[str]) -> dict:
    """What a first sync would move. Compares size and date only."""
    ign = ignore_matcher(ignore)

    def keep(p: str) -> bool:
        return not ign(p)

    a = {k: v for k, v in walk_files(local).items() if keep(k)} if os.path.isdir(local) else {}
    b = {k: v for k, v in walk_files(remote).items() if keep(k)} if os.path.isdir(remote) else {}
    up, down = a.keys() - b.keys(), b.keys() - a.keys()
    differ = [k for k in a.keys() & b.keys() if a[k][0] != b[k][0] or abs(a[k][1] - b[k][1]) > 2]
    return {"up": len(up), "up_bytes": sum(a[k][0] for k in up), "down": len(down),
            "down_bytes": sum(b[k][0] for k in down), "differ": len(differ),
            "same": len(a.keys() & b.keys()) - len(differ)}


# ---------------------------------------------------------------- state
def read_state(pair: Pair) -> dict:
    try:
        return json.loads((pair.dir / "state.json").read_text(encoding="utf-8", errors="surrogateescape"))
    except (OSError, ValueError):
        return {}


def write_state(pair: Pair, **changes) -> dict:
    st = read_state(pair)
    st.update(changes)
    write_atomic(pair.dir / "state.json", json.dumps(st))
    return st


def is_running(pair: Pair) -> bool:
    path = pair.dir / "lock"
    if not path.exists():
        return False
    with open(path) as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except OSError:
            return True


def read_history(pair: Pair, limit: int = 200) -> list[dict]:
    try:
        lines = (pair.dir / "history.jsonl").read_text(encoding="utf-8", errors="surrogateescape").splitlines()
    except OSError:
        return []
    out = []
    for line in reversed(lines[-limit:]):
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def _add_history(pair: Pair, entry: dict) -> None:
    path = pair.dir / "history.jsonl"
    lines = []
    if path.exists():
        lines = path.read_text(encoding="utf-8", errors="surrogateescape").splitlines()[-499:]
    write_atomic(path, "\n".join([*lines, json.dumps(entry)]) + "\n")


def _log(pair: Pair, text: str) -> None:
    pair.dir.mkdir(parents=True, exist_ok=True)
    if pair.log.exists() and pair.log.stat().st_size > 2_000_000:
        os.replace(pair.log, pair.log.with_suffix(".log.1"))
    with open(pair.log, "a", encoding="utf-8", errors="surrogateescape") as f:
        f.write(text)


# ---------------------------------------------------------------- Unison
def write_profile(pair: Pair) -> Path:
    home = pair.engine_dir
    lines = [f"root = {pair.local}", f"root = {pair.remote}", "auto = true", "prefer = newer",
             "copyonconflict = true", "confirmbigdel = true", f"mountpoint = {MARKER}",
             "times = true", "perms = 0", "dontchmod = true", "ignorelocks = false",
             f"ignore = Path {MARKER}", f"ignore = Path {TRASH}",
             f"ignore = Name .{APP}-part-*", f"ignore = Name .{APP}-test-*"]
    if pair.protect:
        lines.append(f"nodeletion = {pair.remote}")
    if pair.versions:
        lines += ["backup = Name *", "backuploc = central", f"backupdir = {pair.backups}",
                  f"maxbackups = {pair.versions}"]
    for pat in pair.ignore:
        pat = pat.strip()
        if pat:
            lines.append("ignore = Name " + re.sub(r"([{},\[\]])", r"\\\1", pat))
    write_atomic(home / "sync.prf", "\n".join(lines) + "\n")
    return home


ACTIONS = ("<=?=>", "<-?->", "<-M->", "====>", "<====", "---->", "<----")
ACTION_RE = re.compile("|".join(re.escape(a) for a in ACTIONS))


STATUSES = {"", "new file", "file", "changed", "props", "deleted", "new dir", "dir", "new link", "link", "error"}
BIGDEL_Q = "Do you really want to proceed? [] "
PROCEED_Q = "Proceed with propagating updates? [] "
SUMMARY_RE = re.compile(r"^(\d+) items? will be synced, (\d+) skipped$")
BYTES_RE = re.compile(r"^\S+ \S*B to be synced from .+ to .+$")


NODELETE_REASON = "would delete a file with nodeletion or nodeletionpartial set"
DONE_RE = re.compile(r"^Synchronization complete at .*\((\d+) items? transferred, (\d+) skipped, (\d+) failed\)\s*$",
                     re.M)


def only_kept_skipped(output: str, kept: list[str]) -> bool:
    """True if Unison skipped exactly the local deletions that are kept on the NAS, and nothing else."""
    done = DONE_RE.findall(output)
    lines = re.findall(r"^\s*skipped: (.*)$", output, re.M)
    suffix = f" ({NODELETE_REASON})"
    if not kept or len(done) != 1 or int(done[0][2]) or int(done[0][1]) != len(lines):
        return False
    if not all(x.endswith(suffix) for x in lines):
        return False
    named = [x[:-len(suffix)] for x in lines]
    return len(named) == len(set(named)) and set(named) == set(kept)


class PlanError(SyncError):
    def __init__(self, why: str):
        super().__init__(f"Unison's list of changes couldn't be read ({why}). Nothing was changed.")


def _plan_item(seg: str, ends_line: bool) -> dict | None:
    m = ACTION_RE.search(seg)
    if not m or m.start() > 14:
        return None
    local, rest = seg[:m.start()].strip(), seg[m.end():]
    if len(rest) < 13 or rest[0] != " " or rest[9:12] != "   ":
        return None
    remote, path = rest[1:9].strip(), rest[12:]
    if ends_line and path.endswith("  "):
        path = path[:-2]
    if local not in STATUSES or remote not in STATUSES or not path.strip():
        return None
    return {"path": path, "action": m.group(), "local": local, "remote": remote}


def parse_plan(text: str) -> list[dict]:
    """Read the change list that Unison prints before it changes anything.

    Fails closed: any line that isn't a known part of the list raises PlanError, and so does a list
    whose length differs from Unison's own count."""
    start = max(text.rfind("Reconciling changes"), text.rfind(BIGDEL_Q))
    if start < 0:
        raise PlanError("it has no start")
    nl = text.find("\n", start)
    body = text[nl + 1:] if nl >= 0 else ""
    items: dict[str, dict] = {}
    header, summary = False, None
    for raw in body.split("\n"):
        line = raw.split("\r")[-1]
        if not line.strip() or line == PROCEED_Q:
            continue
        segs = line.split("  [] ")
        found = []
        for i, seg in enumerate(segs):
            if i:                       # after a question: the command we typed is echoed first
                seg = re.sub(r"^L(?= )", "", seg)
            if not seg.strip():
                continue
            it = _plan_item(seg, i == len(segs) - 1)
            if it is None:
                break
            found.append(it)
        else:
            if found:
                for it in found:
                    items[it["path"]] = it
                continue
        if s := SUMMARY_RE.match(line.strip()):
            summary = int(s.group(1)) + int(s.group(2))
        elif BYTES_RE.match(line.strip()):
            pass
        elif not header and not items and len(segs) == 1 and not ACTION_RE.search(line):
            header = True               # the two folder names
        else:
            raise PlanError(f"“{line.strip()[:120]}”")
    if summary is not None and summary != len(items):
        raise PlanError(f"Unison counts {summary} items, but {len(items)} were listed")
    return list(items.values())


def sort_plan(items: list[dict]) -> dict:
    out = {"up": [], "down": [], "del_local": [], "del_remote": [], "kept": [], "conflicts": [], "stuck": []}
    for it in items:
        a, path = it["action"], it["path"]
        if a in ("====>", "<===="):
            if it["local"] and it["remote"]:
                out["conflicts"].append(path)
        if a in ("---->", "====>"):
            out["del_remote" if it["local"] == "deleted" else "up"].append(path)
        elif a in ("<----", "<===="):
            out["del_local" if it["remote"] == "deleted" else "down"].append(path)
        elif it["local"] == "deleted" and not it["remote"]:
            out["kept"].append(path)
        else:
            out["stuck"].append(path)
    return out


LIST_LIMIT = 500        # entries of a list kept in the state file; the full count is kept beside it


def count_of(st: dict, key: str) -> int:
    """How many items a state list really has: its saved count, or its length in older state files."""
    items = st.get(key) or []
    n = st.get(f"{key}_count")
    return n if isinstance(n, int) and items else len(items)       # a count without its list is stale


# ---------------------------------------------------------------- approvals
SIDES = ("local", "nas")
APPROVAL_ID = re.compile(r"^[0-9a-f]{16}$")


def _side_root(pair: Pair, side: str) -> str:
    return {"local": pair.local, "nas": pair.remote}[side]


def files_under(root: str, rel: str) -> list[str]:
    """rel itself if it is a file or link, else every file and link inside it (links are not followed)."""
    p = os.path.join(root, rel)
    if not os.path.isdir(p) or os.path.islink(p):
        return [rel] if os.path.lexists(p) else []
    def fail(e: OSError) -> None:
        raise SyncError(f"Couldn't read {e.filename} to check what is in it ({e.strerror}). Nothing was changed.")
    out = []
    for base, dirs, files in os.walk(p, onerror=fail):
        out += [os.path.relpath(os.path.join(base, f), root) for f in files]
        out += [os.path.relpath(os.path.join(base, d), root) for d in dirs if os.path.islink(os.path.join(base, d))]
    return sorted(out)


def deletion_manifest(pair: Pair, sets: dict) -> list[dict]:
    """Every deletion in a plan, with its side and, for a folder, the files inside it now."""
    items = [{"side": "local", "path": x} for x in sets.get("del_local", [])]
    items += [{"side": "nas", "path": x} for x in sets.get("del_remote", [])]
    for it in items:
        it["files"] = files_under(_side_root(pair, it["side"]), it["path"])
    return items


def save_approval(pair: Pair, items: list[dict]) -> str:
    """Store a list of deletions under an id. Storing it approves nothing; passing the id to run() does."""
    text = json.dumps({"items": items}, sort_keys=True, ensure_ascii=False)
    aid = hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()[:16]
    folder = pair.dir / "approvals"
    write_atomic(folder / f"{aid}.json", text)
    old = sorted(folder.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True)[50:]
    for f in old:
        f.unlink(missing_ok=True)
    return aid


def approve_paths(pair: Pair, side: str, rels: list[str]) -> str:
    """An approval for removing exactly these paths, and what is inside them now, from one side."""
    root = _side_root(pair, side)
    return save_approval(pair, [{"side": side, "path": r, "files": files_under(root, r)} for r in rels])


def load_manifest(pair: Pair, aid: str) -> list[dict]:
    if not APPROVAL_ID.match(aid or ""):
        raise SyncError("That list of deletions isn't valid. Review the deletions again.")
    try:
        items = json.loads((pair.dir / "approvals" / f"{aid}.json").read_text(encoding="utf-8",
                                                                             errors="surrogateescape"))["items"]
        if not isinstance(items, list):
            raise TypeError
    except (OSError, ValueError, KeyError, TypeError):
        raise SyncError("That list of deletions can't be found. Review the deletions again.")
    return [it for it in items if isinstance(it, dict) and it.get("side") in SIDES and isinstance(it.get("path"), str)]


def load_approval(pair: Pair, aid: str) -> set[tuple[str, str]]:
    out = set()
    for it in load_manifest(pair, aid):
        if it.get("side") in SIDES:
            out.add((it["side"], it["path"]))
            out.update((it["side"], f) for f in it.get("files", []))
    return out


def deletions_covered(pair: Pair, sets: dict, approved: set[tuple[str, str]]) -> bool:
    """True if every deletion in the plan, and everything inside it now, was approved for that side."""
    for it in deletion_manifest(pair, sets):
        if (it["side"], it["path"]) not in approved:
            return False
        if any((it["side"], f) not in approved for f in it["files"]):
            return False
    return True


class _Stopped(Exception):
    pass


def run(pair: Pair, approve: str | None = None, preview: bool = False, full: bool = False,
        manual: bool = False, wait: float = 0, request: str | None = None) -> dict:
    """One sync. Never raises for expected problems: the outcome is in the returned state.

    approve: the id of a stored list of deletions (see save_approval). Deletions that need approval
    go ahead only if every one of them is in that list.
    wait: how long to wait for a sync or change that is running, instead of returning "busy".
    request: the id start_run gave this run; it is recorded in the state once the sync really starts."""
    waited = False
    try:
        asked = checked_stop_count(pair)  # a Stop after this point cancels this run, if it has to wait
    except (OSError, ValueError):
        asked = None                # can't tell: if it has to wait, it doesn't go ahead afterwards
    try:
        lock = pair_lock(pair, reentrant=False)     # never sync in the middle of a change
        try:
            lock.__enter__()
        except Busy:
            if not wait:
                return {**read_state(pair), "busy": True}
            waited = True
            lock = _wait_for_lock(pair, wait, asked)
    except Busy:
        return {**read_state(pair), "busy": True}
    except OSError as e:
        return {**read_state(pair), "status": "error",
                "message": f"nas-sync can't use its data folder {pair.dir} ({e.strerror}). Nothing was changed."}
    try:
        if waited:
            try:
                stopped = asked is None or stop_count(pair) > asked
            except (OSError, ValueError):
                stopped = True      # can't tell whether a Stop came: the safe answer is not to sync
            if stopped:
                return {"status": "skipped",
                        "message": f"Skipped: syncs of “{pair.name}” were stopped while this one waited."}
        if waited:
            # Hours may have passed: sync the folder as it is set up now, or not at all
            try:
                now = next((x for x in load_pairs() if x.id == pair.id), None)
            except SyncError as e:
                return {"status": "skipped", "message": f"Skipped: {e}"}
            if now is None:
                return {"status": "skipped", "message": f"Skipped: “{pair.name}” is no longer set up."}
            if (now.share_id, now.generation) != (pair.share_id, pair.generation):
                return {"status": "skipped", "message": f"Skipped: “{pair.name}” was reconnected while this sync "
                                                        "waited. What it was asked to do belongs to the old pairing."}
            pair = now
        return _run(pair, approve, preview, full, manual, request)
    finally:
        lock.__exit__(None, None, None)


def _wait_for_lock(pair: Pair, wait: float, asked: int | None):
    """Wait for the sync or change that holds the pair, listed under waiting/ with the stop count it was
    asked under, so that a later Stop cancels it and an earlier one doesn't."""
    d = pair.dir / "waiting"
    d.mkdir(parents=True, exist_ok=True)
    me = d / str(os.getpid())
    write_atomic(me, f"{-1 if asked is None else asked}\n")    # whole or not there: never half written
    try:
        lock = pair_lock(pair, reentrant=False, wait=wait)
        lock.__enter__()
        return lock
    finally:
        me.unlink(missing_ok=True)


def _run(pair: Pair, approve: str | None, preview: bool, full: bool, manual: bool, request: str | None = None) -> dict:
    before = read_state(pair)
    new_pairing = before.get("generation", "") != pair.generation
    started = time.time()
    child: list[subprocess.Popen] = []
    buf = ""

    def on_term(*_):
        # Once is enough: a second stop must not interrupt the cleanup that records the first
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise _Stopped

    old = signal.signal(signal.SIGTERM, on_term)

    def finish(status: str, message: str = "", **extra) -> dict:
        fields_ = dict(status=status, message=message, phase=None, progress=None, pid=None, finished=time.time(), **extra)
        try:
            st = write_state(pair, **fields_)
        except OSError as e:     # report what happened even if it can't be saved
            note = f"Its result couldn't be saved in {pair.dir} ({e.strerror})."
            st = {**before, **fields_, "status": "error",
                  "message": f"{message} {note}".strip() if status == "error" else f"The sync finished. {note}"}
        if status not in ("offline", "preview", "stopped"):
            if status != before.get("status") and pair.notify and not manual and status in ("error", "approval"):
                notify(f"{pair.name}: needs your attention", message)
        return st

    try:
        if new_pairing:
            # Lists, counts and approvals from an earlier pairing say nothing about this one
            before = write_state(pair, generation=pair.generation, pending=[], pending_sides=[], pending_count=0,
                                 pending_id=None, preview=None, kept=[], kept_count=0, stuck=[], stuck_count=0,
                                 failed=[], failed_count=0)
        seen = [*before.get("requests", []), request][-20:] if request else before.get("requests", [])
        before = write_state(pair, phase="Checking the NAS", progress=None, pid=os.getpid(), started=started,
                             requests=seen)
        approved = load_approval(pair, approve) if approve else set()
        if not version_ok(unison_version()):
            return finish("error", "Unison 2.52 or newer is missing. Install it with: " + install_hint())
        if not os.path.isdir(pair.local) or read_marker(pair.local) != pair.share_id:
            return finish("error", f"The local folder {pair.local} is missing or was replaced. Nothing was changed. "
                                   "Restore it, or reconnect it under Settings.")
        if not probe(os.path.join(pair.remote, MARKER)):
            return finish("offline", "The NAS folder can't be reached. Nothing was changed; the next sync tries again.")
        if read_marker(pair.remote) != pair.share_id:
            return finish("error", f"{pair.remote} is not the folder this was set up with. Nothing was changed.")

        home = write_profile(pair)
        for lk in home.glob("lk*"):   # left by a crash; our own lock proves no other run is active
            lk.unlink(missing_ok=True)
        env = {**os.environ, "UNISON": str(home), "NO_COLOR": "1",
               # Unison files its history under the host name; pin it so that renaming the computer loses nothing
               "UNISONLOCALHOSTNAME": "nas-sync",
               # The output is parsed: never let the person's locale change it
               "LC_ALL": "C.UTF-8", "LANG": "C.UTF-8", "LANGUAGE": ""}
        cmd = ["unison", "sync", "-ui", "text", "-dumbtty", "-color", "false", "-contactquietly"]
        if full:
            cmd += ["-fastcheck", "false"]
        write_state(pair, phase="Looking for changes")
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                env=env, cwd=str(home), start_new_session=True)
        child.append(proc)


        emptied: list = []      # Unison said one side was completely emptied
        interrupted: list = []  # the question Unison asked while copying

        def read_until_prompt() -> bool:
            """True at a question, False when Unison has ended."""
            nonlocal buf
            while True:
                # Text that ends like a question, followed by silence, is one we don't know: stop, don't wait forever
                odd = re.search(r"([^\n]*\[[^\[\]\n]*\] ?)$", buf[-400:])
                if odd and not select.select([proc.stdout], [], [], QUESTION_WAIT)[0]:
                    raise SyncError(f"Unison asked something this app doesn't know: “{odd.group(1).strip()}”. "
                                    "Nothing was changed.")
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    return False
                buf += chunk.decode("utf-8", "surrogateescape")
                # First run only. The key hint differs between versions: [<spc>], [<ret>]
                if re.search(r"Press return to continue\.?\s*\[[^\]\n]*\] ?$", buf[-200:]):
                    say("\n")
                    buf += "\n"
                elif buf.endswith(BIGDEL_Q):
                    # Unison's own check: one side was emptied. Saying yes only shows the list of changes;
                    # nothing is copied until we answer that, and below every deletion then needs approval.
                    if emptied:
                        raise SyncError("Unison asked twice whether to go on after one side was emptied. "
                                        "Nothing was changed.")
                    emptied.append(True)
                    say("y\n")
                elif "Unrecognized command" in buf[-300:]:
                    raise SyncError("Unison didn't understand this app's answer. Nothing was changed.")
                elif buf.endswith("[] "):
                    return True

        def say(text: str) -> None:
            proc.stdin.write(text.encode())
            proc.stdin.flush()

        plan: list[dict] = []
        asked = read_until_prompt()
        if asked:
            if not buf.endswith(PROCEED_Q):
                say("L\n")         # a question about one item: list the rest first
                asked = read_until_prompt()
                if not asked:
                    raise SyncError("Unison ended while listing its changes. Nothing was changed.")
            plan = parse_plan(buf)
            if not plan:
                raise PlanError("Unison asked to go ahead, but listed nothing")
        elif emptied:
            raise SyncError("Unison ended after saying one side was emptied. Nothing was changed.")
        sets = sort_plan(plan)
        if emptied and not (sets["del_local"] or sets["del_remote"] or sets["kept"]):
            raise SyncError("Unison says one side was completely emptied, but its list of changes has no "
                            "deletions. Nothing was changed.")

        # Only the first LIST_LIMIT of each list go into the state file, which is rewritten often
        stats = {"kept": sets["kept"][:LIST_LIMIT], "kept_count": len(sets["kept"]),
                 "stuck": sets["stuck"][:LIST_LIMIT], "stuck_count": len(sets["stuck"])}
        if asked:
            # Per side that loses files. The total is what Unison syncs there. The deletions are everything
            # that would disappear: Unison removes a deleted folder with the ignored files inside it too.
            ign = ignore_matcher(pair.ignore)
            per_side = {side: sum(len(files_under(_side_root(pair, side), x)) for x in sets[key])
                        for side, key in (("local", "del_local"), ("nas", "del_remote"))}
            n_del = sum(per_side.values())
            # Files that Unison ignores but would remove with a deleted folder: they were never synced, so
            # the other side never had them. Removing even one of them always needs approval.
            unsynced = sum(len(set(files_under(_side_root(pair, side), x)) -
                               set(synced_files(_side_root(pair, side), ign, x)))
                           for side, key in (("local", "del_local"), ("nas", "del_remote")) for x in sets[key])
            if preview:
                say("q\n")
                proc.wait(30)
                return finish(before.get("status") or "never", before.get("message", ""),
                              preview={**{k: v[:LIST_LIMIT] for k, v in sets.items()},
                                       **{f"{k}_count": len(v) for k, v in sets.items()},
                                       "n_delete": n_del, "time": time.time()},
                              **stats)
            share = any(n >= 5 and n * 2 >= len(synced_files(_side_root(pair, side), ign))
                        for side, n in per_side.items() if n)
            risky = n_del > pair.max_delete or share or (emptied and n_del > 0) or unsynced > 0
            if risky and not (approved and deletions_covered(pair, sets, approved)):
                manifest = deletion_manifest(pair, sets)
                say("q\n")
                proc.wait(30)
                pid_ = save_approval(pair, manifest)
                _log(pair, f"\n=== {datetime.now():%Y-%m-%d %H:%M:%S} stopped: {n_del} deletions need approval "
                           f"(list {pid_})\n")
                where = ("deleted on the NAS and would be removed from this machine too" if not sets["del_remote"]
                         else "deleted on one side and would be removed from the other too")
                again = " Some of them weren't in what you approved." if approved else ""
                never = (f" {unsynced} of them were never synced because they match the ignore list, so the other "
                         "side has no copy of them." if unsynced else "")
                return finish("approval", f"{n_del} files were {where}.{never} Nothing was changed.{again} "
                                          "Review and approve first.",
                              pending=[x["path"] for x in manifest][:LIST_LIMIT],
                              pending_sides=[x["side"] for x in manifest][:LIST_LIMIT],
                              pending_count=n_del, pending_id=pid_, **stats)
            say("y\n" if buf.endswith(PROCEED_Q) else "g\n")
            write_state(pair, phase="Copying changes")
            shown = 0.0
            while True:
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    break
                buf += chunk.decode("utf-8", "surrogateescape")
                if buf.endswith("[] ") and not interrupted:    # an unexpected question: never guess, stop
                    interrupted.append(buf[-300:].rsplit("\n", 1)[-1].strip())
                    say("q\n")
                m = re.findall(r"(\d+)%\s+(\d+)/(\d+)", buf[-2000:])
                if m and time.time() - shown > 1:
                    shown = time.time()
                    write_state(pair, progress=[int(x) for x in m[-1]])
        elif preview and proc.wait() in (0, 1):
            return finish(before.get("status") or "never", before.get("message", ""),
                          preview={**{k: v[:LIST_LIMIT] for k, v in sets.items()},
                                   **{f"{k}_count": len(v) for k, v in sets.items()},
                                   "n_delete": 0, "time": time.time()}, **stats)
        rc = proc.wait()
        interrupted_msg = interrupted[0] if interrupted else None

        tidy = re.sub(r"(?:Starting\.\.\.)?\s*\d*%?\s*(?:\d+/\d+)?\s*\([^)]*B of [^)]*\)\s+\S+ ETA\s*", "", buf)
        tidy = re.sub(r"\r", "\n", re.sub(r"[ \t]{8,}\n", "\n", tidy))
        _log(pair, f"\n=== {datetime.now():%Y-%m-%d %H:%M:%S} exit {rc}\n{tidy.strip()}\n")

        failed = re.findall(r"^\s*failed: (.*)$", buf, re.M)
        skipped = re.findall(r"^\s*skipped: (.*)$", buf, re.M)
        fatal = re.search(r"Fatal error:? ?(.*(?:\n(?!\s*$).*){0,3})", buf)
        # Only exit 0 is a good sync. Output text only adds detail to a failure, it never excuses one.
        if interrupted_msg is not None:
            return finish("error", f"Unison asked something unexpected while copying: “{interrupted_msg}”. "
                                   "It was stopped; some changes may not have been copied yet. "
                                   "The next sync carries on.", **stats)
        if rc < 0:
            return finish("error", f"Unison was stopped by signal {-rc}. The sync may be incomplete; "
                                   "the next one carries on.", **stats)
        if rc >= 3 or rc not in (0, 1, 2):
            why = " ".join(fatal.group(1).split()) if fatal else ""
            return finish("error", f"Unison stopped with code {rc}. {why}".strip(), **stats)
        done = {k: len(sets[k]) for k in ("up", "down", "del_local", "del_remote", "conflicts")}
        if plan and (any(done.values()) or failed):
            _add_history(pair, {"time": started, "seconds": round(time.time() - started, 1), **done,
                                "failed": failed[:100], "n_failed": len(failed),
                                "items": {k: sets[k][:200] for k in done}})
        # Exit 1 is normal when local deletions are kept on the NAS: accept it only if that is all it skipped
        good = not failed and not fatal and (rc == 0 or (rc == 1 and only_kept_skipped(buf, sets["kept"])))
        extra = dict(failed=failed[:LIST_LIMIT], failed_count=len(failed),
                     last_ok=time.time() if good else before.get("last_ok"),
                     pending=[], pending_sides=[], pending_count=0, pending_id=None, last=done, preview=None, **stats)
        if good:
            return finish("ok", "", **extra)
        if rc == 2 or failed:
            n = f"{len(failed)} item(s)" if failed else "Some items"
            return finish("error", f"{n} couldn't be synced. They're tried again next time; "
                                   "see the log for the reasons.", **extra)
        if rc == 1:
            n = f"{len(skipped)} item(s)" if skipped else "Some items"
            return finish("error", f"Unison skipped {n}. They're tried again next time; "
                                   "see the log for the reasons.", **extra)
        return finish("error", " ".join(fatal.group(1).split()) if fatal else "Unison reported a problem.", **extra)
    except _Stopped:
        return finish("stopped", "You stopped this sync. The next one carries on.")
    except SyncError as e:
        try:
            _log(pair, f"\n=== {datetime.now():%Y-%m-%d %H:%M:%S} {e}\n{buf[-3000:]}\n")
        except OSError:
            pass
        return finish("error", str(e))
    except OSError as e:
        where = f" ({e.filename})" if e.filename else ""
        return finish("error", f"The sync stopped: {e.strerror or e}{where}.")
    except subprocess.SubprocessError as e:
        return finish("error", f"The sync stopped: {e}")
    finally:
        signal.signal(signal.SIGTERM, old)
        for p in child:
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGTERM)
                    p.wait(10)
                except (OSError, subprocess.TimeoutExpired):
                    p.kill()


MANUAL_WAIT = 12 * 3600       # a requested sync waits this long for one that is running, like the timer's limit
_requests: dict[str, tuple[Pair, subprocess.Popen, Path]] = {}
_requests_guard = threading.Lock()


def start_run(pair: Pair, *flags: str) -> str:
    """Start a sync that carries on if the window is closed. It waits for a sync that is running instead of
    being dropped. Returns its request id; failed_requests() reports it if it ends without starting."""
    req = uuid.uuid4().hex[:12]
    logs = pair.dir / "starts"
    logs.mkdir(parents=True, exist_ok=True)
    for old in logs.glob("*.log"):              # left by a window closed before its syncs ended
        try:
            if time.time() - old.stat().st_mtime > 86400:
                old.unlink()
        except OSError:
            pass
    log = logs / f"{req}.log"
    env = {**os.environ, **run_env()}
    with open(log, "w") as err:
        proc = subprocess.Popen([*self_command(), "run", pair.id, "--manual", "--request", req, *flags],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
                                start_new_session=True, env=env)
    with _requests_guard:
        _requests[req] = (pair, proc, log)
    return req


def failed_requests() -> list[tuple[Pair, str]]:
    """Syncs started here whose process ended without the sync starting, each with the reason, once."""
    out = []
    with _requests_guard:
        done = [(req, *v) for req, v in _requests.items() if v[1].poll() is not None]
        for req, *_ in done:
            del _requests[req]
    for req, pair, proc, log in done:
        try:
            lines = [x.strip() for x in log.read_text(errors="replace").splitlines() if x.strip()]
            log.unlink()
        except OSError:
            lines = []
        if req in read_state(pair).get("requests", []):
            continue        # it ran: its outcome is in the state
        why = lines[-1] if lines else f"it ended with exit code {proc.returncode}"
        out.append((pair, f"The sync of “{pair.name}” didn't start: {why}"))
    return out


def stop_count(pair: Pair) -> int:
    """How many times syncs of this folder were stopped. A count, not a time: clocks can't misorder it.
    0 only if no stop was ever counted; a file that can't be read or makes no sense raises (OSError or
    ValueError), so it is never mistaken for a reset."""
    try:
        return int((pair.dir / "stopped").read_text())
    except FileNotFoundError:
        return 0


def _waiting_counts(pair: Pair) -> list[int]:
    out = []
    try:
        for f in (pair.dir / "waiting").iterdir():
            try:
                out.append(int(f.read_text()))
            except (OSError, ValueError):
                pass
    except OSError:
        pass
    return out


def write_stop(pair: Pair) -> int:
    """Count a stop, so a requested sync asked for before it, and only getting the folder later, doesn't go
    ahead. Under a lock, so two stops at once count twice. Returns the new count."""
    return _stop_count(pair, bump=True)


def checked_stop_count(pair: Pair) -> int:
    """The stop count, repaired first if it makes no sense."""
    return _stop_count(pair, bump=False)


def _stop_count(pair: Pair, bump: bool) -> int:
    """A count file that makes no sense (cut short by a crash) is replaced by one above every waiting run's
    count: that cancels those runs, the safe side, and the count works again from there."""
    pair.dir.mkdir(parents=True, exist_ok=True)
    with open(pair.dir / "stopped.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            n = stop_count(pair)
            if not bump:
                return n
            n += 1
        except ValueError:
            n = max([0, *_waiting_counts(pair)]) + 1
        write_atomic(pair.dir / "stopped", f"{n}\n")
        return n


def stop_run(pair: Pair) -> None:
    """Stop the running sync, and every requested one still waiting for it or still starting. Each step is
    best effort, so no file problem keeps a sync going."""
    signalled = set()
    with _requests_guard:       # the requests made before Stop was pressed are the ones it stops
        mine = [r for r, v in _requests.items() if v[0].id == pair.id]
    try:
        target = checked_stop_count(pair) + 1     # waiters asked under an older count are ours
    except (OSError, ValueError):
        target = None                   # can't tell: cancel every waiter (Stop means stop)
    try:
        # Then the note: a run waiting for the folder checks it when it gets the lock, which can be as soon
        # as the running sync below is signalled and lets go. A request made after the list above but
        # before this note skips itself when its turn comes, and says why.
        target = write_stop(pair)
    except (OSError, ValueError):
        pass                    # can't be noted (full disk): still stop what can be reached
    try:
        pid = int(read_state(pair).get("pid") or 0)
        if pid and is_running(pair):
            os.kill(pid, signal.SIGTERM)
            signalled.add(pid)
    except (OSError, ValueError):
        pass
    with _requests_guard:       # stopped on purpose: not something to report as a failed start
        ours = {r: _requests.pop(r) for r in mine if r in _requests}
    for _p, proc, log in ours.values():
        if proc.poll() is None and proc.pid not in signalled:     # one signal per process is enough
            try:
                proc.terminate()     # started here: stop it even before it has reached the lock
                signalled.add(proc.pid)
            except OSError:
                pass
        try:
            log.unlink(missing_ok=True)
        except OSError:
            pass
    try:
        waiting = list((pair.dir / "waiting").iterdir())
    except OSError:
        waiting = []
    for f in waiting:
        try:
            pid, asked = int(f.name), int(f.read_text())
        except (OSError, ValueError):
            continue            # a temporary file, or one being written: left alone
        if target is not None and asked >= target:
            continue            # asked for after this Stop: not its business
        try:
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
            if pid not in signalled and b"run" in cmd and pair.id.encode() in cmd:  # ours, not a reused pid
                os.kill(pid, signal.SIGTERM)
        except OSError:
            pass                # gone already
        try:
            f.unlink(missing_ok=True)
        except OSError:
            pass


# ---------------------------------------------------------------- files on the NAS
def _safe(root: str, rel: str) -> Path:
    """root/rel, if it stays inside root: no absolute path, no "..", and no folder on the way that is a
    link (a link could lead anywhere). The last part may be a link: it is then handled as the link itself."""
    p = Path(root, rel)
    if rel in ("", ".") or os.path.isabs(rel) or ".." in Path(rel).parts:
        raise SyncError("That path isn't inside the synced folder.")
    cur = root
    for part in Path(rel).parts[:-1]:
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            raise SyncError(f"“{rel}” goes through a link ({os.path.relpath(cur, root)}), which could lead outside "
                            "the synced folder. Nothing was changed.")
    return p


_checked = threading.local()
BATCH_RECHECK = 5.0     # seconds between full NAS checks during a batch


@dataclass
class Batch:
    results: list
    cancelled: bool = False


def batch(pair: Pair, fn, items: list, progress=None, cancelled=None) -> Batch:
    """fn(item) for each item, checking the NAS once for the whole batch rather than once per item.
    progress(done, total) is called after each item; cancelled() is asked before each one, and stops the
    batch when true. An error stops it too, after the items before it are done."""
    need_nas(pair)
    key = (pair.remote, pair.share_id)
    outer = getattr(_checked, "key", None)
    _checked.key, _checked.at = key, time.monotonic()
    try:
        out = Batch([])
        for item in items:
            if cancelled and cancelled():
                out.cancelled = True
                break
            out.results.append(fn(item))
            if progress:
                progress(len(out.results), len(items))
        return out
    finally:
        _checked.key = outer


def need_nas(pair: Pair) -> None:
    """The NAS folder answers and is the one this pair was set up with."""
    if getattr(_checked, "key", None) == (pair.remote, pair.share_id):
        # In a batch: a full check every few seconds, and before each item at least the marker, so an
        # unmounted share (an empty mount point) stops the batch before anything is written into it
        if time.monotonic() - _checked.at < BATCH_RECHECK:
            if read_marker(pair.remote) != pair.share_id:
                raise SyncError("The NAS folder went away partway through. The rest was left as it was.")
            return
        _checked.at = time.monotonic()
    if not probe(os.path.join(pair.remote, MARKER)):
        raise SyncError("The NAS folder can't be reached right now.")
    if not pair.share_id or read_marker(pair.remote) != pair.share_id:
        raise SyncError(f"The NAS folder {pair.remote} isn't the one this was set up with. Nothing was changed.")


def need_local(pair: Pair) -> None:
    """The local folder is the one this pair was set up with."""
    if not pair.share_id or read_marker(pair.local) != pair.share_id:
        raise SyncError(f"The local folder {pair.local} isn't the one this was set up with. Nothing was changed. "
                        "Restore it, or reconnect it under Settings.")


def need_both(pair: Pair) -> None:
    need_nas(pair)
    need_local(pair)


def list_dir(pair: Pair, rel: str) -> list[dict]:
    need_nas(pair)
    base = _safe(pair.remote, rel) if rel else Path(pair.remote)
    if rel and base.is_symlink():
        raise SyncError(f"“{rel}” is a link, which could lead outside the synced folder, so it isn't opened.")
    out = []
    with os.scandir(base) as it:
        for e in it:
            if not rel and e.name in (MARKER, TRASH):
                continue
            st = e.stat(follow_symlinks=False)
            r = os.path.join(rel, e.name) if rel else e.name
            out.append({"name": e.name, "path": r, "dir": e.is_dir(follow_symlinks=False), "size": st.st_size,
                        "mtime": st.st_mtime, "here": os.path.lexists(os.path.join(pair.local, r))})
    return sorted(out, key=lambda x: (not x["dir"], x["name"].lower()))


def _gone(path: Path) -> bool:
    """True only if path doesn't exist. Any other error (a dropped mount, no permission) is raised: an item
    that can't be checked is not one that is gone."""
    try:
        os.lstat(path)
        return False
    except (FileNotFoundError, NotADirectoryError):     # not there, or a folder on its way is now a file
        return True


@locked
def delete_everywhere(pair: Pair, rels: list[str], moved=None) -> int:
    """Move items to the NAS trash. The next sync removes them from every machine."""
    need_both(pair)
    host = re.sub(r"[^A-Za-z0-9-]", "", socket.gethostname()) or "machine"
    when = f"{datetime.now():%Y-%m-%d_%H%M%S}"
    srcs = [(rel, _safe(pair.remote, rel)) for rel in rels]
    if all(_gone(x) for _, x in srcs):
        for rel in rels:        # already gone: nothing left to do for them
            if moved:
                moved(rel)
        return 0
    trash = trash_root(pair)
    trash.mkdir(exist_ok=True)
    for k in range(1, 1000):        # a batch of its own, even for two deletes in the same second
        batch = trash / (f"{when}_{host}" if k == 1 else f"{when}-{k}_{host}")
        try:
            batch.mkdir()
            break
        except FileExistsError:
            continue
    else:
        raise SyncError("The NAS trash has too many batches from this second. Try again.")
    n = 0
    for rel, src in srcs:
        if _gone(src):          # already gone (or inside a folder moved just before): handled
            if moved:
                moved(rel)
            continue
        dst = batch / rel
        if os.path.lexists(dst):
            raise SyncError(f"“{rel}” is already in this trash batch. Nothing more was moved.")
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.rename(src, dst)
        n += 1
        if moved:
            moved(rel)          # in the trash now, even if a later item fails
    return n


@locked
def rename_everywhere(pair: Pair, rel: str, new_name: str) -> str:
    need_both(pair)
    new_name = new_name.strip()
    if not new_name or "/" in new_name or new_name in (".", "..", MARKER, TRASH):
        raise SyncError("Enter a plain name, without slashes.")
    src = _safe(pair.remote, rel)
    dst = src.with_name(new_name)
    if os.path.lexists(dst):
        raise SyncError(f"“{new_name}” already exists there.")
    os.rename(src, dst)
    return os.path.relpath(dst, pair.remote)


def _mode(p: Path) -> int:
    """Permission bits to give a copy of p: exactly its own, never more (set-id bits are dropped)."""
    return os.stat(p, follow_symlinks=False).st_mode & 0o777


def _private_tmp(near: Path) -> Path:
    """A new empty file beside `near` that only the owner can read while it is being filled."""
    tmp = near.with_name(f".{APP}-part-{uuid.uuid4().hex[:8]}")
    os.close(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    return tmp


def _place(tmp: Path, dst: Path) -> bool:
    """Move a finished temporary file or link to dst only if nothing is there; never overwrites.
    False if dst already exists."""
    try:
        os.link(tmp, dst, follow_symlinks=False)        # fails if dst exists, even if it appears just now
    except FileExistsError:
        return False
    except OSError:                                     # a file system without hard links
        if os.path.lexists(dst):
            return False
        os.rename(tmp, dst)
        return True
    os.unlink(tmp)
    return True


def _copy(src: Path, dst: Path, done: dict | None = None) -> dict:
    """Copy a file, link or folder, keeping permissions and times. Never overwrites: anything already at
    the destination is left as it is and listed under "skipped". A folder is created private and gets its
    own permissions only once its contents are in. Returns {"copied": n, "skipped": [paths]}."""
    done = done if done is not None else {"copied": 0, "skipped": []}
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir() and not src.is_symlink():
        made = not os.path.lexists(dst)
        if made:
            os.mkdir(dst, 0o700)
        elif dst.is_symlink() or not dst.is_dir():
            done["skipped"].append(str(dst))
            return done
        for item in src.iterdir():
            _copy(item, dst / item.name, done)
        if made:
            shutil.copystat(src, dst)
            os.chmod(dst, _mode(src))
        return done
    if os.path.lexists(dst):
        done["skipped"].append(str(dst))
        return done
    if src.is_symlink():
        tmp = dst.with_name(f".{APP}-part-{uuid.uuid4().hex[:8]}")
        os.symlink(os.readlink(src), tmp)
    else:
        tmp = _private_tmp(dst)
    try:
        if not src.is_symlink():
            shutil.copyfile(src, tmp)
            shutil.copystat(src, tmp)
            os.chmod(tmp, _mode(src))
        if _place(tmp, dst):
            done["copied"] += 1
        else:
            done["skipped"].append(str(dst))
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)
    return done


@locked
def bring_back(pair: Pair, rel: str) -> dict:
    """Copy something from the NAS back to this machine. Anything already here is left as it is.
    Returns {"copied": n, "skipped": [paths here that were left alone]}."""
    need_both(pair)
    src = _safe(pair.remote, rel)
    if not os.path.lexists(src):
        raise SyncError("It's no longer on the NAS.")
    res = _copy(src, _safe(pair.local, rel))
    return {"copied": res["copied"], "skipped": [os.path.relpath(x, pair.local) for x in res["skipped"]]}


@locked
def recover_pending(pair: Pair, aid: str) -> int:
    """Undo every deletion in a stored list, each in its own direction: what vanished from the NAS is
    copied back there from this machine, what vanished here is copied back here from the NAS.
    Uses the whole list, never the shortened one shown on screen. Returns how many items were put back."""
    need_both(pair)
    n = 0
    for it in load_manifest(pair, aid):
        rel = it["path"]
        src, dst = ((pair.local, pair.remote) if it["side"] == "local" else (pair.remote, pair.local))
        s_, d_ = _safe(src, rel), _safe(dst, rel)
        if os.path.lexists(s_):
            _copy(s_, d_)
            n += 1
    return n


def _trash_items(batch: Path) -> list[tuple[str, int, bool]]:
    """(path, size, is an empty folder) for every file, link and empty folder in a trash batch."""
    out = []
    for base, dirs, files in os.walk(batch):
        here = os.path.relpath(base, batch)
        rel = lambda n: n if here == "." else os.path.join(here, n)
        for d in dirs:
            if os.path.islink(os.path.join(base, d)):
                out.append((rel(d), os.lstat(os.path.join(base, d)).st_size, False))
        for f in files:
            out.append((rel(f), os.lstat(os.path.join(base, f)).st_size, False))
        if here != "." and not dirs and not files:
            out.append((here, 0, True))
    return sorted(out)


def trash_root(pair: Pair) -> Path:
    """The NAS trash folder. Refuses one that is a link: it could lead outside the synced folder."""
    root = Path(pair.remote, TRASH)
    if root.is_symlink():
        raise SyncError("The NAS trash is a link, which could lead outside the synced folder. Nothing was changed.")
    return root


def list_trash(pair: Pair) -> list[dict]:
    need_nas(pair)
    root = trash_root(pair)
    out = []
    if root.is_dir():
        for batch in sorted(root.iterdir(), reverse=True):
            if batch.is_symlink() or not batch.is_dir():      # a link isn't one of our batches
                continue
            when, _, host = batch.name.rpartition("_")
            when = re.sub(r"-\d+$", "", when).replace("_", " ")
            for p, size, is_dir in _trash_items(batch):
                out.append({"batch": batch.name, "path": p, "size": size, "when": when, "host": host, "dir": is_dir})
    return out


def _prune(path: Path, stop: Path) -> None:
    while path != stop and stop in path.parents:
        try:
            path.rmdir()
        except OSError:
            return
        path = path.parent


@locked
def restore_trash(pair: Pair, batch: str, rel: str) -> None:
    need_both(pair)
    root = trash_root(pair)
    if _safe(str(root), batch).is_symlink():
        raise SyncError("That trash batch is a link, which could lead outside the synced folder. Nothing was changed.")
    src = _safe(str(_safe(str(root), batch)), rel)
    dst = _safe(pair.remote, rel)
    if os.path.lexists(dst):
        raise SyncError(f"“{rel}” already exists on the NAS, so it wasn't restored.")
    dst.parent.mkdir(parents=True, exist_ok=True)
    os.rename(src, dst)
    os.utime(dst, follow_symlinks=False)
    _prune(src.parent, root)


@locked
def empty_trash(pair: Pair) -> None:
    need_nas(pair)
    root = Path(pair.remote, TRASH)
    if root.is_dir() and not root.is_symlink():
        shutil.rmtree(root)


def list_backups(pair: Pair) -> list[dict]:
    """Old versions on this machine, newest first."""
    out = []
    if pair.backups.is_dir():
        for p, (size, mtime) in walk_files(str(pair.backups), skip=()).items():
            head, name = os.path.split(p)
            m = re.match(r"^\.bak\.(\d+)\.(.*)$", name)
            orig = os.path.join(head, m.group(2) if m else name)
            out.append({"file": p, "path": orig, "size": size, "mtime": mtime,
                        "exists": os.path.lexists(os.path.join(pair.local, orig))})
    return sorted(out, key=lambda x: (x["path"].lower(), -x["mtime"]))


@locked
def restore_backup(pair: Pair, file: str, orig: str) -> str:
    """Put an old version back. Never overwrites: a file in the way gets a new name beside it."""
    need_local(pair)
    src = _safe(str(pair.backups), file)
    first = _safe(pair.local, orig)
    if not src.is_file():
        raise SyncError("That old version is no longer there.")
    stamp = f"{datetime.now():%Y-%m-%d %H%M%S}"
    names = [first] + [first.with_name(f"{first.stem} (restored {stamp}{'' if k == 1 else f' {k}'}){first.suffix}")
                       for k in range(1, 1000)]
    for dst in names:
        if _copy(src, dst)["copied"]:
            os.utime(dst)
            return os.path.relpath(dst, pair.local)
    raise SyncError("Couldn't find a free name to restore it under.")


def list_conflicts(pair: Pair) -> list[dict]:
    out = []
    for p, (size, mtime) in walk_files(pair.local).items():
        if CONFLICT_RE.search(os.path.basename(p)):
            head, name = os.path.split(p)
            orig = os.path.join(head, CONFLICT_RE.sub("", name))
            cur = os.path.join(pair.local, orig)
            st = os.stat(cur) if os.path.isfile(cur) else None
            out.append({"path": p, "orig": orig, "size": size, "mtime": mtime,
                        "cur_size": st.st_size if st else None, "cur_mtime": st.st_mtime if st else None})
    return sorted(out, key=lambda x: x["path"])


@locked
def settle_conflict(pair: Pair, item: dict, use_copy: bool) -> None:
    """Keep one of the two versions. The other goes to the NAS trash or the local backups."""
    need_both(pair)
    copy, orig = _safe(pair.local, item["path"]), _safe(pair.local, item["orig"])
    # Every check first: nothing is changed unless all of them pass
    head, name = os.path.split(item["path"])
    if not CONFLICT_RE.search(name) or os.path.join(head, CONFLICT_RE.sub("", name)) != item["orig"]:
        raise SyncError("That isn't a saved conflict copy of this file. Nothing was changed.")
    if not copy.is_file() or copy.is_symlink():
        raise SyncError("The saved copy is no longer there. Nothing was changed.")
    if not os.path.lexists(_safe(pair.remote, item["path"])):
        raise SyncError("This copy hasn't reached the NAS yet. Sync first, then try again. Nothing was changed.")
    if use_copy and os.path.lexists(orig) and (orig.is_symlink() or not orig.is_file()):
        raise SyncError(f"“{item['orig']}” isn't a plain file any more. Nothing was changed.")
    if use_copy:
        if orig.exists():
            base = pair.backups / f"{item['orig']}"
            for k in range(1000):       # never replace the file without its backup in place
                kept = base.with_name(f".bak.{int(time.time()) + k}.{base.name}")
                if _copy(orig, kept)["copied"]:
                    break
            else:
                raise SyncError("Couldn't save the current version first. Nothing was changed.")
        keep_mode = _mode(orig if orig.exists() else copy)      # the file keeps its own permissions
        tmp = _private_tmp(orig)
        try:
            shutil.copyfile(copy, tmp)
            os.chmod(tmp, keep_mode)
            os.replace(tmp, orig)
        finally:
            if os.path.lexists(tmp):
                os.unlink(tmp)
    delete_everywhere(pair, [item["path"]])
    copy.unlink(missing_ok=True)


# ---------------------------------------------------------------- health
def health(pairs: list[Pair]) -> list[tuple[str, str, str]]:
    """(ok | warn | bad, title, detail)"""
    out = []
    v = unison_version()
    if version_ok(v):
        out.append(("ok", "Unison", f"Version {v}"))
    else:
        out.append(("bad", "Unison", (f"Version {v} is too old. " if v else "Not installed. ") + install_hint()))
    if scheduler_ok():
        out.append(("ok", "Automatic sync", "systemd user timers work"))
        if lingering():
            out.append(("ok", "Sync while logged out", "On"))
        else:
            out.append(("warn", "Sync while logged out", "Off: folders sync only while you're logged in. "
                        "To change that: loginctl enable-linger"))
    else:
        out.append(("warn", "Automatic sync", "No systemd user session. Folders sync only when you press “Sync now”"))
    if install_path().exists():
        out.append(("ok", "App", f"nas-sync {__version__} at {install_path()}"))
    for p in pairs:
        t0 = time.time()
        if read_marker(p.local) != p.share_id:
            out.append(("bad", f"{p.name}: local folder", f"{p.local} is missing or was replaced"))
        else:
            free = shutil.disk_usage(p.local).free
            out.append(("warn" if free < 2e9 else "ok", f"{p.name}: local folder", f"{p.local}, {size_text(free)} free"))
        if not probe(os.path.join(p.remote, MARKER)):
            out.append(("bad", f"{p.name}: NAS folder", f"{p.remote} can't be reached"))
            continue
        ms = (time.time() - t0) * 1000
        if read_marker(p.remote) != p.share_id:
            out.append(("bad", f"{p.name}: NAS folder", "Not the folder this was set up with"))
            continue
        test = Path(p.remote, f".nas-sync-test-{uuid.uuid4().hex[:8]}")
        try:
            test.write_text("x")
            skew = os.stat(test).st_mtime - time.time()
            test.unlink()
            free = shutil.disk_usage(p.remote).free
            out.append(("ok", f"{p.name}: NAS folder", f"Writable, {size_text(free)} free, answered in {ms:.0f} ms"))
            if abs(skew) > 60:
                out.append(("warn", f"{p.name}: clock", f"The NAS clock differs by {abs(skew):.0f} seconds. "
                            "“Newest wins” needs correct clocks on every device"))
        except OSError as e:
            out.append(("bad", f"{p.name}: NAS folder", f"You can't write there: {e.strerror}"))
        if not p.paused and scheduler_ok() and systemctl("is-active", f"{unit(p)}.timer").returncode:
            out.append(("warn", f"{p.name}: timer", "Not running. Open Settings and save to repair it"))
    return out


def size_text(n: float) -> str:
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or u == "TB":
            return f"{n:.0f} {u}" if u == "B" or n >= 100 else f"{n:.1f} {u}"
        n /= 1000
    return ""


def uninstall() -> list[str]:
    """Remove timers and the app. Settings, history and every synced file stay. Returns any problems."""
    problems = [f"{p.name}: {w}" for p in load_pairs() if (w := remove_schedule(p))]
    install_path().unlink(missing_ok=True)
    return problems
