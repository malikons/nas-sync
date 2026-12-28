import argparse
import sys
import time

from . import __version__, core


def main() -> int:
    ap = argparse.ArgumentParser(prog="nas-sync", description="Keep folders in step with a NAS. "
                                 "Run without a command to open the app.")
    ap.add_argument("--version", action="version", version=f"nas-sync {__version__}")
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("run", help="sync one folder now (the timer uses this)")
    r.add_argument("folder")
    r.add_argument("--approve", metavar="ID", help="allow the deletions in the reviewed list ID (shown when a sync "
                   "stops for approval)")
    r.add_argument("--preview", action="store_true", help="work out the changes without making them")
    r.add_argument("--full", action="store_true", help="compare file contents, not just dates (slow)")
    r.add_argument("--manual", action="store_true", help=argparse.SUPPRESS)
    r.add_argument("--timer", action="store_true", help=argparse.SUPPRESS)
    r.add_argument("--request", help=argparse.SUPPRESS)
    sub.add_parser("status", help="show every folder's state")
    sub.add_parser("doctor", help="check that everything works")
    sub.add_parser("uninstall", help="remove the timers and the app, and keep all files")
    a = ap.parse_args()
    try:
        if a.cmd == "run":
            pair = core.find_pair(a.folder)
            if a.timer and pair.paused:
                print("paused: automatic syncs of this folder are off")
                return 0
            # Asked for by a person: wait for a sync that is running rather than drop the request
            st = core.run(pair, a.approve, a.preview, a.full, a.manual,
                          wait=core.MANUAL_WAIT if a.manual else 0, request=a.request)
            if st.get("busy"):      # on stderr, so a window that asked for this sync can say why it didn't start
                print("another sync of this folder was already running" +
                      (" for longer than nas-sync waits" if a.manual else "") + ".", file=sys.stderr)
                return 0
            if st.get("status") == "skipped":       # on stderr too, so the window that asked can say why
                print(st["message"], file=sys.stderr)
                return 0
            print(st.get("status"), st.get("message", ""))
            if st.get("status") == "approval" and st.get("pending_id"):
                print(f"To remove exactly these: nas-sync run {a.folder} --approve {st['pending_id']}")
            return 1 if st.get("status") in ("error", "approval") else 0
        if a.cmd == "status":
            for p in core.load_pairs():
                st = core.read_state(p)
                last = time.strftime("%Y-%m-%d %H:%M", time.localtime(st["last_ok"])) if st.get("last_ok") else "never"
                state = "running" if core.is_running(p) else "paused" if p.paused else st.get("status", "never synced")
                print(f"{p.name}: {state}, last good sync {last}. {st.get('message', '')}".rstrip())
            return 0
        if a.cmd == "doctor":
            rows = core.health(core.load_pairs())
            for level, title, detail in rows:
                print({"ok": " ok ", "warn": "WARN", "bad": "FAIL"}[level], f"{title}: {detail}")
            return int(any(x[0] == "bad" for x in rows))
        if a.cmd == "uninstall":
            problems = core.uninstall()
            print(f"Removed. Your files, plus the settings in {core.config_dir()} and backups in {core.data_dir()}, are still there.")
            for x in problems:
                print("Warning:", x)
            return 1 if problems else 0
        from .ui import NasSync
        NasSync().run()
        return 0
    except core.SyncError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except OSError as e:
        where = f": {e.filename}" if e.filename else ""
        print(f"Error: {e.strerror or e}{where}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
