# nas-sync

Keeps folders on your Linux computers in step with a folder on a NAS. Unison does the copying; systemd starts it.

## Install
1. Install Unison (`sudo dnf install unison`).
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
`./build.sh` makes the single file. `python3 -m pytest tests` runs the tests (needs `textual`, `pytest`, `pytest-asyncio` and Unison).
