#!/usr/bin/env python3
"""Build dist/nas-sync, the single-file app, and dist/nas-sync-source-<version>.tar.gz.

Reproducible: dependencies come from requirements.lock with their hashes, every zip entry has the same
fixed time and order, so the same commit always gives the same bytes. The build fails if a dependency
doesn't support MIN_PYTHON or contains compiled code.

    python3 tools/build.py [--out DIR]
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

MIN_PYTHON = (3, 12)
ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = f'''import sys
if sys.version_info < {MIN_PYTHON!r}:
    sys.exit("nas-sync needs Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} or newer; this is Python %d.%d." % sys.version_info[:2])
from nassync.__main__ import main
sys.exit(main())
'''


def fail(msg: str) -> None:
    sys.exit(f"build failed: {msg}")


def epoch() -> int:
    """SOURCE_DATE_EPOCH, else the last commit's time: the same for every build of a commit."""
    if os.environ.get("SOURCE_DATE_EPOCH"):
        return int(os.environ["SOURCE_DATE_EPOCH"])
    r = subprocess.run(["git", "-C", str(ROOT), "log", "-1", "--format=%ct"], capture_output=True, text=True)
    return int(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else 315532800   # 1980-01-01


def install_deps(target: Path) -> None:
    subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--no-compile", "--disable-pip-version-check",
                    "--require-hashes", "--no-deps", "--only-binary=:all:", "--target", str(target),
                    "-r", str(ROOT / "requirements.lock")], check=True)


def check_deps(target: Path) -> None:
    from pip._vendor.packaging.specifiers import SpecifierSet
    from email.parser import Parser
    lowest = ".".join(map(str, MIN_PYTHON))
    for meta in sorted(target.glob("*.dist-info/METADATA")):
        m = Parser().parsestr(meta.read_text(encoding="utf-8"))
        need = m.get("Requires-Python")
        if need and not SpecifierSet(need).contains(lowest + ".0", prereleases=True):
            fail(f"{m['Name']} {m['Version']} requires Python {need}, but the app supports {lowest}")
    compiled = [p for p in target.rglob("*") if p.suffix in (".so", ".pyd", ".dylib")]
    if compiled:
        fail(f"a dependency has compiled parts, so the single file wouldn't be portable: {compiled[0]}")


def files(tree: Path):
    for p in sorted(tree.rglob("*")):
        rel = p.relative_to(tree).as_posix()
        if p.is_file() and "__pycache__" not in rel and not rel.endswith((".pyc", "/RECORD", "/INSTALLER")) \
                and not rel.startswith(("bin/", "tests/")) and "/tests/" not in rel:
            yield rel, p


def write_app(tree: Path, out: Path, when: int) -> None:
    stamp = max(when, 315532800)
    import time
    dt = time.gmtime(stamp)[:6]
    tmp = out.with_suffix(".tmp")
    with open(tmp, "wb") as f:
        f.write(b"#!/usr/bin/env python3\n")
        with zipfile.ZipFile(f, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
            for rel, p in files(tree):
                info = zipfile.ZipInfo(rel, dt)
                info.external_attr = 0o644 << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(info, p.read_bytes(), compresslevel=9)
    tmp.chmod(0o755)
    os.replace(tmp, out)


def write_source(out: Path, version: str) -> Path:
    """The committed source, from git, so it matches the app exactly."""
    dst = out / f"nas-sync-source-{version}.tar.gz"
    r = subprocess.run(["git", "-C", str(ROOT), "archive", "--format=tar.gz", f"--prefix=nas-sync-source-{version}/",
                        "-o", str(dst), "HEAD"], capture_output=True, text=True)
    if r.returncode:
        fail(f"git archive: {r.stderr.strip()}")
    return dst


def sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=str(ROOT / "dist"))
    ap.add_argument("--no-source", action="store_true", help="skip the source archive (outside a git checkout)")
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(ROOT))
    from nassync import __version__
    with tempfile.TemporaryDirectory() as d:
        tree = Path(d)
        install_deps(tree)
        check_deps(tree)
        shutil.copytree(ROOT / "nassync", tree / "nassync", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        (tree / "__main__.py").write_text(LAUNCHER)
        app = out / "nas-sync"
        write_app(tree, app, epoch())
    made = [app] if a.no_source else [app, write_source(out, __version__)]
    sums = "".join(f"{sha256(p)}  {p.name}\n" for p in made)
    (out / "SHA256SUMS").write_text(sums)
    print(sums, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
