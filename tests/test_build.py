"""The single-file app: reproducible, needs Python 3.12+, and actually runs. Needs network to fetch the
locked dependencies, so it runs only with NAS_SYNC_BUILD_TESTS=1 (CI sets it)."""
import hashlib, os, subprocess, sys, zipfile
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(os.environ.get("NAS_SYNC_BUILD_TESTS") != "1", reason="set NAS_SYNC_BUILD_TESTS=1")


def build(out):
    subprocess.run(["bash", "--norc", "--noprofile", str(ROOT / "build.sh"), "--out", str(out)], check=True,
                   cwd=ROOT, stdin=subprocess.DEVNULL, env={**os.environ, "PATH": os.environ["PATH"]})
    return out / "nas-sync"


@pytest.fixture(scope="module")
def apps(tmp_path_factory):
    return build(tmp_path_factory.mktemp("b1")), build(tmp_path_factory.mktemp("b2"))


def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_same_commit_gives_the_same_bytes(apps):
    assert digest(apps[0]) == digest(apps[1])


def test_launcher_needs_python_3_12(apps):
    with zipfile.ZipFile(apps[0]) as z:
        launcher = z.read("__main__.py").decode()
        names = z.namelist()
    assert "(3, 12)" in launcher and "3.12 or newer" in launcher
    assert "nassync/core.py" in names and not any(n.endswith((".so", ".pyc")) for n in names)


def test_checksums_and_source_archive(apps):
    sums = (apps[0].parent / "SHA256SUMS").read_text().splitlines()
    assert any(l.endswith("  nas-sync") and l.startswith(digest(apps[0])) for l in sums)
    assert any("nas-sync-source-" in l for l in sums)


def test_runs_on_this_python(apps):
    r = subprocess.run([sys.executable, str(ROOT / "tools/smoke.py"), sys.executable, str(apps[0])],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.skipif(not os.environ.get("NAS_SYNC_OLDEST_PYTHON"), reason="set NAS_SYNC_OLDEST_PYTHON")
def test_runs_on_the_oldest_supported_python(apps):
    py = os.environ["NAS_SYNC_OLDEST_PYTHON"]
    r = subprocess.run([sys.executable, str(ROOT / "tools/smoke.py"), py, str(apps[0])],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert r.returncode == 0 and "3.12" in r.stdout, r.stdout + r.stderr
