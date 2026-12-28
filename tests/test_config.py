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
