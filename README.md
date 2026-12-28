# nas-sync

Keeps folders on your Linux computers in step with a folder on a NAS. Unison does the copying; systemd starts it.

## Install
1. You need Python 3.12 or newer and Unison 2.52 or newer (`sudo dnf install unison`).
2. `chmod +x nas-sync && ./nas-sync`

The setup wizard does the rest and copies the app to `~/.local/bin/nas-sync`. Repeat on each computer and choose the
same NAS folder. To update, close the app and run the newer file once.

## Commands
| Command | What it does |
|---|---|
| `nas-sync` | Open the app |
| `nas-sync status` | One line for each folder |
| `nas-sync doctor` | Health check |
| `nas-sync run NAME` | Sync one folder now |
| `nas-sync uninstall` | Remove the app and timers, keep all files |

## Where things are
- Settings: `~/.config/nas-sync/config.json`
- History, logs and old versions: `~/.local/share/nas-sync/`
- NAS trash: `.nas-sync-trash` inside the synced NAS folder

## Work on it
`./build.sh` makes the single file in `dist/`, with the source archive and `SHA256SUMS`. The build is reproducible:
dependencies come from `requirements.lock` with hashes, and the same commit always gives the same bytes. To change a
dependency, edit `requirements.in` and lock it again with the command at the top of that file.

`python3 -m pytest tests` runs the tests (needs Python 3.12+, `textual`, `pytest`, `pytest-asyncio` and Unison). They
never touch your real systemd, home folder or NAS. `NAS_SYNC_BUILD_TESTS=1` adds the build tests (network needed), and
`NAS_SYNC_OLDEST_PYTHON=/path/to/python3.12` also smoke-tests the built app on the oldest supported Python.

GitHub Actions runs the tests on Python 3.12 to 3.15 against Unison 2.52, 2.53 and 2.54, and checks that two builds
are identical and that the built file runs a real sync on Python 3.12 and 3.14 (`.github/workflows/ci.yml`).
