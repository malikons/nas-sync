#!/usr/bin/env python3
"""Smoke-test a built dist/nas-sync with a given Python, in a throwaway home folder.

    python3 tools/smoke.py PYTHON [APP]

Checks that the app starts, refuses Pythons older than it supports with a clear message, and runs one
real sync with Unison: a file goes from the local folder to the "NAS" folder. Never touches the real
home folder, systemd or a real NAS.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MIN_PYTHON = (3, 12)


def run(cmd, env, check=True):
    r = subprocess.run(cmd, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=300)
    if check and r.returncode:
        sys.exit(f"smoke test failed: {cmd} exited {r.returncode}\n{r.stdout}{r.stderr}")
    return r


def main() -> int:
    py = sys.argv[1]
    app = Path(sys.argv[2] if len(sys.argv) > 2 else ROOT / "dist" / "nas-sync").resolve()
    ver = tuple(int(x) for x in run([py, "-c", "import sys; print(*sys.version_info[:2])"], os.environ).stdout.split())
    with tempfile.TemporaryDirectory() as d:
        home = Path(d) / "home"
        home.mkdir()
        env = {"PATH": os.environ["PATH"], "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
               "XDG_DATA_HOME": str(home / ".local/share"), "LANG": "C.UTF-8"}
        r = run([py, str(app), "--version"], env, check=False)
        if ver < MIN_PYTHON:
            want = f"needs Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} or newer"
            if r.returncode == 0 or want not in r.stderr:
                sys.exit(f"smoke test failed: Python {ver} should be refused clearly, got:\n{r.stdout}{r.stderr}")
            print(f"ok: Python {ver[0]}.{ver[1]} is refused with a clear message")
            return 0
        if r.returncode or not r.stdout.startswith("nas-sync "):
            sys.exit(f"smoke test failed: --version gave\n{r.stdout}{r.stderr}")
        # One real sync, set up through the app's own code from inside the built file
        local, nas = Path(d) / "My Docs", Path(d) / "nas" / "Docs"
        local.mkdir(parents=True)
        nas.mkdir(parents=True)
        (local / "hello.txt").write_text("hello\n")
        setup = (f"import sys; sys.path.insert(0, {str(app)!r}); from nassync import core; "
                 f"p = core.connect(core.Pair(id='docs', name='Docs', local={str(local)!r}, remote={str(nas)!r}, "
                 f"notify=False)); core.save_pairs([p])")
        run([py, "-c", setup], env)
        r = run([py, str(app), "run", "docs"], env)
        if not r.stdout.startswith("ok") or (nas / "hello.txt").read_text() != "hello\n":
            sys.exit(f"smoke test failed: the sync didn't copy the file\n{r.stdout}{r.stderr}")
        r = run([py, str(app), "status"], env)
        if "Docs: ok" not in r.stdout:
            sys.exit(f"smoke test failed: status gave\n{r.stdout}{r.stderr}")
        cfg = json.loads((home / ".config/nas-sync/config.json").read_text())
        assert cfg["folders"][0]["generation"], cfg
        print(f"ok: Python {ver[0]}.{ver[1]} runs {app.name}: version, one real sync, status")
    return 0


if __name__ == "__main__":
    sys.exit(main())
