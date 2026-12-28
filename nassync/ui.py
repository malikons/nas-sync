"""The terminal app: setup wizard, dashboard and day-to-day screens."""
from __future__ import annotations

import os
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.css.query import NoMatches
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.theme import Theme
from textual.widgets import (Button, Checkbox, ContentSwitcher, DataTable, Footer, Input, Label, OptionList,
                             ProgressBar, RichLog, Select, Static, TabbedContent, TabPane)
from textual.widgets.option_list import Option

from . import __version__, core
from .core import Pair, SyncError, size_text

THEME = Theme(name="harbour", primary="#6CB6D9", secondary="#8FA8B8", accent="#F2B84B", success="#7FC29B",
              warning="#F2B84B", error="#EE7F6D", foreground="#DCE5EA", background="#10191F", surface="#16232B",
              panel="#1E2F39", dark=True)
OK, WARN, BAD, DIM, HI = "#7FC29B", "#F2B84B", "#EE7F6D", "#8FA8B8", "#6CB6D9"
INTERVALS = [("Every minute", 1), ("Every 5 minutes", 5), ("Every 10 minutes", 10), ("Every 30 minutes", 30),
             ("Every hour", 60), ("Every 6 hours", 360), ("Once a day", 1440)]


def ago(t: float | None) -> str:
    if not t:
        return "never"
    s = max(0, time.time() - t)
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{int(s // 60)} min ago"
    if s < 86400:
        return f"{int(s // 3600)} h ago"
    return datetime.fromtimestamp(t).strftime("%d %b %H:%M")


def when(t: float) -> str:
    return datetime.fromtimestamp(t).strftime("%d %b %Y %H:%M")


def error_text(e: Exception) -> str:
    """A SyncError's message, or an OS error's reason and the file it concerns."""
    if isinstance(e, SyncError) or not isinstance(e, OSError):
        return str(e)
    return f"{e.strerror or e}" + (f" ({e.filename})" if e.filename else "")


def plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else many or one + 's'}"


def show(path: str) -> str:
    home = str(Path.home())
    text = "~" + path[len(home):] if path == home or path.startswith(home + "/") else path
    return text.encode("utf-8", "replace").decode()


# ------------------------------------------------------------------ dialogs
class Fresh:
    """For screens with background work: a result is used only if it is still the latest one asked for
    and the screen is still open, and widgets are touched only on the UI thread."""

    def ticket(self, group: str) -> int:
        self._tickets = getattr(self, "_tickets", {})
        self._tickets[group] = self._tickets.get(group, 0) + 1
        return self._tickets[group]

    def later(self, group: str, n: int, fn, *args) -> None:
        """From a worker thread: run fn(*args) on the UI thread, unless something newer was asked for."""
        def run() -> None:
            # In the stack, not just mounted: Textual keeps is_mounted True on a screen that was closed
            if self in self.app.screen_stack and getattr(self, "_tickets", {}).get(group) == n:
                try:
                    fn(*args)
                except NoMatches:       # the screen is closing and its widgets are already gone
                    pass
        self.app.call_from_thread(run)


class Ask(ModalScreen[bool]):
    BINDINGS = [Binding("escape", "no", "Cancel")]

    def __init__(self, title: str, body: str, yes: str, danger: bool = False) -> None:
        super().__init__()
        self._t, self._b, self._y, self._d = title, body, yes, danger

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self._t, classes="h1", markup=False)
            with VerticalScroll(classes="dialog-body"):
                yield Static(self._b, markup=False)
            with Horizontal(classes="buttons"):
                yield Button(self._y, id="yes", variant="error" if self._d else "primary")
                yield Button("Cancel", id="no")

    def on_mount(self) -> None:
        self.query_one("#no" if self._d else "#yes").focus()

    @on(Button.Pressed)
    def _done(self, e: Button.Pressed) -> None:
        self.dismiss(e.button.id == "yes")

    def action_no(self) -> None:
        self.dismiss(False)


class AskText(ModalScreen[str]):
    BINDINGS = [Binding("escape", "no", "Cancel")]

    def __init__(self, title: str, value: str, yes: str) -> None:
        super().__init__()
        self._t, self._v, self._y = title, value, yes

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self._t, classes="h1", markup=False)
            yield Input(self._v, id="text")
            with Horizontal(classes="buttons"):
                yield Button(self._y, id="yes", variant="primary")
                yield Button("Cancel", id="no")

    @on(Input.Submitted)
    def _enter(self) -> None:
        self.dismiss(self.query_one("#text", Input).value)

    @on(Button.Pressed)
    def _done(self, e: Button.Pressed) -> None:
        self.dismiss(self.query_one("#text", Input).value if e.button.id == "yes" else "")

    def action_no(self) -> None:
        self.dismiss("")


class PickTable(DataTable):
    """A table where Space marks several rows."""
    BINDINGS = [Binding("space", "mark", "Mark")]

    def __init__(self, **kw) -> None:
        super().__init__(cursor_type="row", cursor_foreground_priority="renderable", **kw)
        self.items: list[dict] = []
        self.marked: set[int] = set()

    @staticmethod
    def key(item: dict) -> tuple:
        return item.get("batch"), item.get("file"), item.get("path"), item.get("orig")

    def fill(self, columns: list[str], items: list[dict], row) -> None:
        """Show items. Marks and the cursor stay on the same items when the list is refilled (a reload after a
        sync), so an action never lands on an item that merely moved into the marked or current row."""
        marked = {self.key(self.items[i]) for i in self.marked if i < len(self.items)}
        cur = self.key(self.items[self.cursor_row]) if self.items and 0 <= self.cursor_row < len(self.items) else None
        self.clear(columns=True)
        self.marked.clear()
        self.items = items
        self.add_column(" ", width=1, key="mark")
        for col in columns:
            self.add_column(col, key=col)
        at = None
        for i, it in enumerate(items):
            k = self.key(it)
            on = k in marked
            if on:
                self.marked.add(i)
            if k == cur:
                at = i
            self.add_row(Text("●", HI) if on else "", *row(it), key=str(i))
        if at is not None:
            self.move_cursor(row=at)

    def action_mark(self) -> None:
        if not self.items or self.cursor_row >= len(self.items):
            return
        i = self.cursor_row
        self.marked ^= {i}
        self.update_cell(str(i), "mark", Text("●", HI) if i in self.marked else "")
        self.action_cursor_down()

    def marked_keys(self, items: list[dict]) -> set:
        """Keys of those items that are marked: the marks an action on them uses up."""
        on = {self.key(self.items[i]) for i in self.marked if i < len(self.items)}
        return {k for k in map(self.key, items) if k in on}

    def forget(self, keys: set) -> None:
        """Unmark these items, and show it."""
        for i in sorted(self.marked):
            if i < len(self.items) and self.key(self.items[i]) in keys:
                self.marked.discard(i)
                self.update_cell(str(i), "mark", "")

    def chosen(self) -> list[dict]:
        if self.marked:
            return [self.items[i] for i in sorted(self.marked)]
        return [self.items[self.cursor_row]] if self.items and 0 <= self.cursor_row < len(self.items) else []


class Used:
    """Marked items an action took from a table, and which of them it has handled so far."""

    def __init__(self, table: "PickTable", keys: set) -> None:
        self.table, self.keys, self.handled = table, keys, set()

    def done(self, *items: dict) -> None:
        self.handled |= {k for k in map(PickTable.key, items) if k in self.keys}


class Sub(Fresh, Screen):
    """Shared behaviour of the screens that open from the dashboard."""
    BINDINGS = [Binding("escape", "back", "Back"), Binding("x", "cancel", "Stop", show=False)]
    cancel_asked = False
    heading = ""
    # Screens that change the folder: they reload when a sync finishes, and hold these buttons while a
    # sync of the folder runs or one of their own changes is under way.
    WATCH: tuple[str, ...] = ()
    BUSY_NOTE = "A sync of this folder is running. Changes wait until it has finished."

    def __init__(self, pair: Pair | None = None) -> None:
        super().__init__()
        self.pair = pair
        self.syncing = False
        self.acting = False
        self._finished = None

    def top(self, extra: str = "") -> ComposeResult:
        t = Text(self.heading, "bold")
        if self.pair:
            t.append(f"  {self.pair.name}", DIM)
        yield Static(t, classes="titlebar")
        if self.WATCH:
            yield Static(id="sub-note", classes="note")

    def on_mount(self) -> None:
        if self.WATCH and self.pair:
            self._finished = core.read_state(self.pair).get("finished", 0)
            self.syncing = core.is_running(self.pair)
            self.gate()
            self.set_interval(1, self._watch)

    def _watch(self) -> None:
        if self.app.screen is not self:         # a question is open: change nothing under it
            return
        busy = core.is_running(self.pair)
        if busy != self.syncing:
            self.syncing = busy
            if busy:
                self.gate()
            else:
                self.load()                     # recomputes which buttons apply, then gates
        finished = core.read_state(self.pair).get("finished", 0)
        if finished != self._finished:
            self._finished = finished
            self.load()

    def held(self) -> bool:
        """True, after saying why, if a change must wait."""
        if self.syncing or core.is_running(self.pair):
            self.notify(self.BUSY_NOTE, markup=False)
            return True
        if self.acting:
            self.notify("The last change is still under way.", markup=False)
            return True
        return False

    def gate(self) -> None:
        """Hold the WATCH buttons while a sync runs or a change of ours is under way. Call after each load."""
        hold = self.syncing or self.acting
        for b in self.WATCH:
            if hold:
                self.query_one(b, Button).disabled = True
        note = self.query_one("#sub-note", Static)
        note.display = self.syncing
        note.update(Text(self.BUSY_NOTE, WARN))

    def load(self) -> None:
        pass

    def used(self, sel: str, items: list[dict]) -> "Used":
        """The marked items an action takes from a table. The action records each one it has handled
        (Used.done), and afterwards exactly those are unmarked (used_up)."""
        t = self.query_one(sel, PickTable)
        return Used(t, t.marked_keys(items))

    def used_up(self, used: "Used | None") -> None:
        """After an action, whatever its outcome: unmark the items it handled, so the next action can't repeat
        them by accident. Items it didn't get to (stopped, failed) and marks elsewhere stay."""
        if used and used.table.is_mounted:
            used.table.forget(used.handled)

    def run_batch(self, fn, items: list, used: "Used | None" = None) -> core.Batch:
        """From a worker: fn(item) for each item, NAS checked once, with progress shown and x to stop."""
        self.cancel_asked = False
        if used:
            inner = fn

            def fn(item):
                out = inner(item)
                used.done(item)
                return out

        def progress(done: int, total: int) -> None:
            if total >= 10:
                self.app.call_from_thread(self._progress, done, total)
        try:
            return core.batch(self.pair, fn, items, progress, lambda: self.cancel_asked)
        finally:
            self.app.call_from_thread(self._progress, None, None)

    def _progress(self, done: int | None, total: int | None) -> None:
        if not self.is_mounted or not self.query("#sub-note"):
            return
        note = self.query_one("#sub-note", Static)
        if done is None:
            note.display = self.syncing
            note.update(Text(self.BUSY_NOTE, WARN))
        else:
            note.display = True
            note.update(Text(f"Working: {done} of {total} done. Press x to stop after the current one.", HI))

    def action_cancel(self) -> None:
        self.cancel_asked = True

    @staticmethod
    def stopped(res: core.Batch, total: int) -> str:
        return f" Stopped after {len(res.results)} of {total}." if res.cancelled else ""

    def action_back(self) -> None:
        self.app.pop_screen()

    def fail(self, e: Exception) -> None:
        self.app.call_from_thread(self.notify, error_text(e), severity="error", timeout=10, markup=False)

    def say(self, text: str) -> None:
        self.app.call_from_thread(self.notify, text, timeout=6, markup=False)


def copied_text(results: list[dict]) -> str:
    """What bring_back() did, in a sentence: what was copied and what was left alone."""
    n = sum(r["copied"] for r in results)
    skipped = [x for r in results for x in r["skipped"]]
    text = f"Copied {plural(n, 'file')} to this computer." if n else "Nothing needed copying."
    if skipped:
        text += (f" {plural(len(skipped), 'item')} already here {'was' if len(skipped) == 1 else 'were'} left as "
                 f"{'it is' if len(skipped) == 1 else 'they are'}: " + ", ".join(skipped[:3]) +
                 ("…" if len(skipped) > 3 else "") + ".")
    return text


# ------------------------------------------------------------------ setup wizard
class Wizard(Fresh, Screen):
    BINDINGS = [Binding("escape", "back", "Back")]
    STEPS = ["check", "nas", "folders", "rules", "review"]
    TITLES = {"check": "Check this computer", "nas": "Find your NAS", "folders": "Choose the folders",
              "rules": "Set the rules", "review": "Review and start"}

    def __init__(self, first: bool) -> None:
        super().__init__()
        self.first = first
        self.steps = self.STEPS if first else self.STEPS[1:]
        self.at = 0
        self.ready = False
        self.mount_root = ""
        self.draft: Pair | None = None
        self.saving = False
        self.exports_from: str | None = None

    def compose(self) -> ComposeResult:
        yield Static(id="wizbar", classes="titlebar")
        with Horizontal(id="wizmain"):
            yield Static(id="rail")
            with ContentSwitcher(initial=self.steps[0], id="switch"):
                with VerticalScroll(id="check"):
                    yield Label("Welcome to NAS Sync", classes="h1")
                    yield Static("It keeps folders on this computer in step with a folder on your NAS, and through it "
                                 "with your other computers. First, a quick check.", classes="lead")
                    yield Static("Checking…", id="checks")
                    yield Button("Check again", id="recheck")
                with VerticalScroll(id="nas"):
                    yield Label("Where is your NAS on this computer?", classes="h1")
                    yield Static("These network folders are already set up:", id="nas-lead", classes="lead")
                    yield OptionList(id="mounts")
                    yield Static(id="nas-picked", classes="hint")
                    yield Checkbox("My NAS isn't connected yet: help me connect an NFS share", id="want-mount")
                    with Vertical(id="mountbox"):
                        yield Label("NAS address")
                        yield Input(placeholder="192.168.1.20 or nas.example.com", id="server")
                        yield Button("Look for shares", id="exports-btn")
                        yield Label("Share on the NAS")
                        yield Select([], prompt="Type an address and look for shares first", id="export")
                        yield Label("Connect it to this folder here")
                        yield Input(value="/mnt/nas", id="mountpoint")
                        yield Button("Connect…", id="mount-btn", variant="primary")
                with VerticalScroll(id="folders"):
                    yield Label("Which folders should stay in step?", classes="h1")
                    yield Label("Name")
                    yield Input(value="Sync", id="name")
                    yield Label("Folder on this computer")
                    yield Input(value="~/Sync", id="local")
                    yield Label("Folder on the NAS")
                    yield Input(id="remote")
                    yield Static("Folders that don't exist yet are created. To share files between computers, "
                                 "use the same NAS folder on each one.", classes="hint")
                    yield Checkbox("Use it even though it isn't on a network drive", id="notnet")
                    yield Static(id="folder-err", classes="err")
                with VerticalScroll(id="rules"):
                    yield Label("How should it behave?", classes="h1")
                    yield Label("Sync")
                    yield Select(INTERVALS, value=10, allow_blank=False, id="interval")
                    yield Checkbox("Deleting a file here removes it from this computer only", value=True, id="protect")
                    yield Static(id="protect-hint", classes="hint")
                    yield Label("Ask first before a sync removes more than this many files")
                    yield Input(value="20", type="integer", id="max_delete")
                    yield Label("Old versions of each file to keep on this computer (0 for none)")
                    yield Input(value="5", type="integer", id="versions")
                    yield Label("Skip files and folders with these names (separate with commas)")
                    yield Input(value=", ".join(core.DEFAULT_IGNORE), id="ignore")
                    yield Checkbox("Show a desktop notification when something needs attention", value=True, id="notify")
                    yield Static(id="rule-err", classes="err")
                with VerticalScroll(id="review"):
                    yield Label("Ready to start?", classes="h1")
                    yield Static(id="summary")
                    yield Static("Comparing the two folders…", id="compare")
                    yield Static(id="review-err", classes="err")
        with Horizontal(classes="buttons", id="wizbuttons"):
            yield Button("Back", id="back")
            yield Button("Next", id="next", variant="primary")
        yield Footer(compact=True, show_command_palette=False)

    def on_mount(self) -> None:
        self.query_one("#mountbox").display = False
        self.query_one("#notnet").display = False
        self._show_protect(True)
        self.go(0)

    @property
    def step(self) -> str:
        return self.steps[self.at]

    def go(self, at: int) -> None:
        self.at = at
        self.query_one("#switch", ContentSwitcher).current = self.step
        self.query_one("#wizbar", Static).update(Text.assemble(
            ("NAS Sync", "bold"), (f"  {'Setup' if self.first else 'Add a folder'}, step {at + 1} of {len(self.steps)}", DIM)))
        rail = Text()
        for i, s in enumerate(self.steps):
            mark, style = ("✓", OK) if i < at else ("●", f"bold {HI}") if i == at else ("○", DIM)
            rail.append(f"{mark} {self.TITLES[s]}\n\n", style)
        self.query_one("#rail", Static).update(rail)
        self.query_one("#back", Button).label = "Quit" if at == 0 and self.first else "Cancel" if at == 0 else "Back"
        nxt = self.query_one("#next", Button)
        nxt.label = "Start syncing" if self.step == "review" else "Next"
        nxt.disabled = False
        if self.step == "check":
            nxt.disabled = not self.ready
            self.check()
        elif self.step == "nas":
            self.list_mounts()
        elif self.step == "folders":
            self.query_one("#name").focus()
        elif self.step == "rules":
            self.query_one("#interval").focus()
        elif self.step == "review":
            self.start_compare()

    # step 1
    @on(Button.Pressed, "#recheck")
    def check(self) -> None:
        self.query_one("#checks", Static).update("Checking…")
        self._check(self.ticket("check"))

    @work(thread=True, exclusive=True, group="check")
    def _check(self, n: int) -> None:
        v, sched = core.unison_version(), core.scheduler_ok()
        t = Text()

        def line(ok: str, title: str, detail: str) -> None:
            t.append({"ok": "✓ ", "warn": "! ", "bad": "✗ "}[ok], {"ok": OK, "warn": WARN, "bad": BAD}[ok])
            t.append(title + "\n", "bold")
            t.append(f"  {detail}\n\n", DIM)

        ready = core.version_ok(v)
        if ready:
            line("ok", "Unison is installed", f"Version {v}. It does the copying.")
        else:
            line("bad", "Unison is needed" if not v else f"Unison {v} is too old",
                 f"Open another terminal and run:  {core.install_hint()}\n  Then press “Check again”.")
        if sched:
            line("ok", "Automatic syncing works", "systemd starts each sync in the background.")
        else:
            line("warn", "No systemd user session", "You can continue, but folders sync only when you ask.")
        if core.old_script_present():
            line("ok", "Earlier sync script found", "Its timer is turned off when you finish, so the two don't clash.")

        def done() -> None:
            self.ready = ready
            self.query_one("#checks", Static).update(t)
            if self.step == "check":
                self.query_one("#next", Button).disabled = not ready
                if ready:
                    self.query_one("#next").focus()
        self.later("check", n, done)

    # step 2
    def list_mounts(self) -> None:
        box = self.query_one("#mounts", OptionList)
        box.clear_options()
        self._mounts = core.network_mounts()
        for mp, src, fs in self._mounts:
            box.add_option(Option(Text.assemble((mp, "bold"), (f"   {src} ({fs})", DIM))))
        box.display = bool(self._mounts)
        self.query_one("#nas-lead", Static).update(
            "Choose the network folder to use, or press Next to type a path yourself." if self._mounts else
            "No network folders are connected yet. Connect one below, or press Next to type a path yourself.")
        if self._mounts:
            keep = next((i for i, m in enumerate(self._mounts) if m[0] == self.mount_root), 0)
            box.highlighted = keep
            box.focus()
        else:
            self.query_one("#want-mount", Checkbox).value = True

    @on(OptionList.OptionHighlighted, "#mounts")
    def _pick(self, e: OptionList.OptionHighlighted) -> None:
        self.mount_root = self._mounts[e.option_index][0]
        self.query_one("#nas-picked", Static).update(f"Using {self.mount_root}")

    @on(OptionList.OptionSelected, "#mounts")
    def _pick_enter(self) -> None:
        self.next()

    @on(Checkbox.Changed, "#want-mount")
    def _want(self, e: Checkbox.Changed) -> None:
        self.query_one("#mountbox").display = e.value
        if e.value:
            self.query_one("#server").focus()

    @on(Button.Pressed, "#exports-btn")
    @on(Input.Submitted, "#server")
    def _look(self) -> None:
        self.query_one("#exports-btn", Button).disabled = True
        self._exports(self.query_one("#server", Input).value.strip(), self.ticket("exports"))

    @work(thread=True, exclusive=True, group="exports")
    def _exports(self, server: str, n: int) -> None:
        found, err = [], ""
        try:
            found = core.list_exports(server)
            err = "" if found else f"{server} answered, but shares nothing over NFS. Turn NFS on for a folder there."
        except (SyncError, OSError) as e:
            err = str(e)

        def done() -> None:
            self.query_one("#exports-btn", Button).disabled = False
            self.exports_from = server if found else None       # the shares listed belong to this server
            sel = self.query_one("#export", Select)
            sel.set_options([(x, x) for x in found])
            if found:
                sel.value = found[0]
                self.notify(f"Found {plural(len(found), 'share')}.")
            else:
                self.notify(err, severity="error", timeout=12, markup=False)
        self.later("exports", n, done)

    @on(Button.Pressed, "#mount-btn")
    def _mount(self) -> None:
        sel = self.query_one("#export", Select).value
        server = self.query_one("#server", Input).value.strip()
        try:
            if not isinstance(sel, str):
                raise SyncError("Look for shares first, then choose one.")
            if server != self.exports_from:
                raise SyncError(f"The shares listed are from {self.exports_from}. Look for shares on {server} first.")
            mp = core.clean_path(self.query_one("#mountpoint", Input).value)
            script = core.mount_script(server, sel, mp)
        except SyncError as e:
            self.notify(str(e), severity="error", markup=False)
            return

        def go(yes: bool | None) -> None:
            if yes:
                self._run_mount(script, mp)
        self.app.push_screen(Ask("Connect with these commands?",
                                 "They run with sudo, so you may be asked for your password. A copy of /etc/fstab is kept "
                                 "as /etc/fstab.nas-sync.bak.\n\n" + script, "Run them"), go)

    def _run_mount(self, script: str, mp: str) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as f:
            f.write(script)
        try:
            with self.app.suspend():
                print("Connecting your NAS…\n")
                rc = subprocess.run(["sudo", "bash", f.name]).returncode
                if rc:
                    input("\nThat didn't work. Read the message above, then press Enter to go back.")
        except (OSError, EOFError) as e:
            self.notify(str(e), severity="error", markup=False)
            return
        finally:
            os.unlink(f.name)
        if rc:
            self.notify("The NAS isn't connected. If access was denied, allow this computer's IP in the NAS's NFS settings.",
                        severity="error", timeout=15)
        else:
            self.notify("Connected.")
            self.mount_root = mp
            self.query_one("#want-mount", Checkbox).value = False
        self.list_mounts()

    # steps 3 to 5
    @on(Checkbox.Changed, "#protect")
    def _protect(self, e: Checkbox.Changed) -> None:
        self._show_protect(e.value)

    def _show_protect(self, on_: bool) -> None:
        self.query_one("#protect-hint", Static).update(
            "The NAS and your other computers keep it. To delete a file everywhere, use Browse in this app or "
            "delete it from the NAS folder." if on_ else
            "Deleting a file here also deletes it on the NAS and on your other computers.")

    def read_folders(self) -> bool:
        name = self.query_one("#name", Input).value.strip()
        local = core.clean_path(self.query_one("#local", Input).value)
        remote = core.clean_path(self.query_one("#remote", Input).value)
        err = self.query_one("#folder-err", Static)
        try:
            pairs = core.load_pairs()
            if not name:
                raise SyncError("Give this folder a name.")
            if any(p.name == name for p in pairs):
                raise SyncError("Another synced folder already has this name.")
            core.check_folders(local, remote, pairs)
            box = self.query_one("#notnet", Checkbox)
            if not core.is_network_path(remote) and not box.value:
                box.display = True
                raise SyncError(f"{remote} is on this computer's own disk. Is the NAS connected? "
                                "Tick the box above if this is what you want.")
        except SyncError as e:
            err.update(Text(str(e)))
            return False
        err.update("")
        self.draft = Pair(core.new_id(name, {p.id for p in pairs}), name, local, remote)
        return True

    def read_rules(self) -> bool:
        d = self.draft
        try:
            read_rules(self, d)
        except SyncError as e:
            self.query_one("#rule-err", Static).update(Text(str(e)))
            return False
        self.query_one("#rule-err", Static).update("")
        return True

    def start_compare(self) -> None:
        d = self.draft
        t = Text()
        for k, v in (("This computer", show(d.local)), ("NAS", show(d.remote)),
                     ("Sync", next((a.lower() for a, b in INTERVALS if b == d.interval), f"every {d.interval} min")),
                     ("Deleting here", "removes the file from this computer only" if d.protect else "removes the file everywhere"),
                     ("Both changed", "the newest wins and the other is kept as a conflict copy")):
            t.append(f"{k:<16}", DIM)
            t.append(v + "\n")
        self.query_one("#summary", Static).update(t)
        self.query_one("#compare", Static).update(Text("Comparing the two folders. This can take a while over a slow link…", DIM))
        self.query_one("#review-err", Static).update("")
        self.query_one("#next").focus()
        self._compare(d, self.ticket("compare"))

    @work(thread=True, exclusive=True, group="compare")
    def _compare(self, d: Pair, n: int) -> None:
        show_ = lambda t: self.later("compare", n, lambda: self.query_one("#compare", Static).update(t))
        try:
            c = core.compare(d.local, d.remote, d.ignore)
        except OSError as e:
            show_(Text(f"Couldn't compare: {e.strerror}", WARN))
            return
        t = Text("The first sync will:\n", "bold")
        t.append(f"  ↑ copy {plural(c['up'], 'file')} to the NAS ({size_text(c['up_bytes'])})\n")
        t.append(f"  ↓ copy {plural(c['down'], 'file')} to this computer ({size_text(c['down_bytes'])})\n")
        if c["differ"]:
            t.append(f"  ! keep both versions of {plural(c['differ'], 'file')} that differ\n", WARN)
        if c["same"]:
            t.append(f"  ✓ leave {plural(c['same'], 'matching file')} as they are\n", OK)
        t.append("  Nothing is deleted.", DIM)
        show_(t)

    @on(Button.Pressed, "#next")
    def next(self) -> None:
        s = self.step
        if s == "nas":
            box = self.query_one("#remote", Input)
            if self.mount_root and not box.value.startswith(self.mount_root + "/"):
                box.value = os.path.join(self.mount_root, "Sync")
        if s == "folders" and not self.read_folders():
            return
        if s == "rules" and not self.read_rules():
            return
        if s == "review":
            if self.saving:
                return
            self.saving = True
            self.query_one("#next", Button).disabled = True
            self.query_one("#back", Button).disabled = True
            self._finish(self.draft)
            return
        self.go(self.at + 1)

    @work(thread=True, exclusive=True, group="finish")
    def _finish(self, draft: Pair) -> None:
        d = Pair(**{**draft.__dict__, "ignore": list(draft.ignore)})     # never change the form's own copy
        try:
            core.install_self()
            if core.old_script_present():
                core.retire_old_script()
            d = core.add_pair(d)        # safe to press again after a failure: it resumes, never duplicates
        except (SyncError, OSError) as e:
            def bad() -> None:
                self.saving = False
                self.query_one("#review-err", Static).update(Text(error_text(e)))
                self.query_one("#next", Button).disabled = False
                self.query_one("#back", Button).disabled = False
            self.app.call_from_thread(bad)
            return
        # From here the folder is saved: problems are warnings with a way to fix them, not a failed setup
        warn = None
        try:
            warn = core.apply_schedule(d)
        except (SyncError, OSError) as e:
            warn = f"The automatic sync couldn't be set up ({e}). Open Settings and save to try again."
        try:
            core.start_run(d)
        except (SyncError, OSError) as e:
            warn = (warn + " " if warn else "") + f"The first sync didn't start ({e}). Press s to start it."

        def done() -> None:
            self.app.switch_screen(Dashboard(select=d.id))
            self.app.notify(warn or f"“{d.name}” is set up. The first sync has started.",
                            severity="warning" if warn else "information", timeout=10, markup=False)
        self.app.call_from_thread(done)

    @on(Button.Pressed, "#back")
    def action_back(self) -> None:
        if self.saving:         # the folder is being saved: going back now would leave it half set up
            self.notify("Setting up. One moment…")
            return
        if self.at:
            self.go(self.at - 1)
        elif self.first:
            self.app.exit()
        else:
            self.app.switch_screen(Dashboard())


def read_rules(screen: Screen, p: Pair) -> None:
    def number(id_: str, what: str, lo: int, hi: int) -> int:
        try:
            n = int(screen.query_one(id_, Input).value)
        except ValueError:
            n = -1
        if not lo <= n <= hi:
            raise SyncError(f"{what} must be a number from {lo} to {hi}.")
        return n
    p.max_delete = number("#max_delete", "The number of files to ask about", 1, 1_000_000)
    p.versions = number("#versions", "The number of old versions", 0, 100)
    p.interval = screen.query_one("#interval", Select).value
    p.protect = screen.query_one("#protect", Checkbox).value
    p.notify = screen.query_one("#notify", Checkbox).value
    p.ignore = [x.strip() for x in screen.query_one("#ignore", Input).value.split(",") if x.strip()]
    if any("/" in x for x in p.ignore):
        raise SyncError("Skip names can't contain slashes. Use the file or folder name only.")


# ------------------------------------------------------------------ dashboard
class Dashboard(Fresh, Screen):
    BINDINGS = [Binding("s", "sync", "Sync"), Binding("b", "browse", "Browse"), Binding("r", "review", "Review"),
                Binding("u", "recover", "Recover"), Binding("l", "activity", "Log"),
                Binding("e", "settings", "Edit"), Binding("p", "pause", "Pause"), Binding("a", "add", "Add"),
                Binding("h", "health", "Health"), Binding("q", "app.quit", "Quit"),
                Binding("x", "stop", "Stop sync", show=False)]

    def __init__(self, select: str | None = None) -> None:
        super().__init__()
        self.pairs: list[Pair] = []
        self.want = select
        self.conflicts: dict[str, int] = {}
        self.seen: dict[str, float] = {}
        self.next_at: dict[str, float | None] | None = None      # from systemd; None: it can't tell

    def compose(self) -> ComposeResult:
        yield Static(id="bar", classes="titlebar")
        yield DataTable(id="folders-table", cursor_type="row", cursor_foreground_priority="renderable")
        with VerticalScroll(id="detail"):
            yield Static(id="detail-text")
            yield ProgressBar(id="progress", total=100, show_eta=False)
        yield Footer(compact=True, show_command_palette=False)

    def on_mount(self) -> None:
        t = self.query_one("#folders-table", DataTable)
        for col in ("Folder", "Status", "Last good sync", "Next sync", "To review"):
            t.add_column(col, key=col)
        self.reload()
        self.set_interval(1, self.refresh_rows)
        self.set_interval(30, self.check_timers)
        t.focus()

    def on_screen_resume(self) -> None:
        if self.is_mounted and self.query("#folders-table"):
            self.reload()

    def reload(self) -> None:
        try:
            self.pairs = core.load_pairs()
        except SyncError as e:
            self.notify(str(e), severity="error", timeout=30, markup=False)
            return
        if not self.pairs:
            self.app.switch_screen(Wizard(first=True))
            return
        t = self.query_one("#folders-table", DataTable)
        keep = self.want or (self.current.id if self.current else None)
        self.want = None
        t.clear()
        for p in self.pairs:
            t.add_row(*[""] * 5, key=p.id)
        i = next((i for i, p in enumerate(self.pairs) if p.id == keep), 0)
        t.move_cursor(row=i)
        self.seen.clear()
        self.check_timers()
        self.refresh_rows()

    @property
    def current(self) -> Pair | None:
        t = self.query_one("#folders-table", DataTable)
        return self.pairs[t.cursor_row] if self.pairs and 0 <= t.cursor_row < len(self.pairs) else None

    def refresh_rows(self) -> None:
        if self.app.screen is not self:
            return
        t = self.query_one("#folders-table", DataTable)
        states = {}
        for p in self.pairs:
            st = core.read_state(p)
            states[p.id] = st = {**st, "running": core.is_running(p)}
            if self.seen.get(p.id) != st.get("finished", 0):
                fresh = p.id not in self.seen
                self.seen[p.id] = st.get("finished", 0)
                self.count_conflicts(p)
                if not fresh:
                    self.check_timers()         # the timer counts again from the end of a sync
            todo = self.todo(p, st)
            vals = (Text(p.name, "bold"), self.status(p, st), ago(st.get("last_ok")), self.next_time(p, st),
                    Text(str(todo), f"bold {WARN}") if todo else Text("nothing", DIM))
            for col, v in zip(("Folder", "Status", "Last good sync", "Next sync", "To review"), vals):
                t.update_cell(p.id, col, v, update_width=True)
        busy = sum(s["running"] for s in states.values())
        todo = sum(self.todo(p, states[p.id]) for p in self.pairs)
        bits = [plural(len(self.pairs), "folder")]
        if busy:
            bits.append(f"{busy} syncing")
        bits.append(plural(todo, "thing") + " to review" if todo else "nothing to review")
        self.query_one("#bar", Static).update(Text.assemble(("NAS Sync", "bold"), ("  " + ", ".join(bits), DIM)))
        if self.current:
            self.draw_detail(self.current, states[self.current.id])

    def check_timers(self) -> None:
        self._read_timers(list(self.pairs), self.ticket("timers"))

    @work(thread=True, exclusive=True, group="timers")
    def _read_timers(self, pairs: list[Pair], n: int) -> None:
        got = core.next_syncs(pairs)

        def done() -> None:
            self.next_at = got
            self.refresh_rows()
        self.later("timers", n, done)

    @work(thread=True, group="conflicts")
    def count_conflicts(self, p: Pair) -> None:
        n = len(core.list_conflicts(p))
        self.conflicts[p.id] = n

    def todo(self, p: Pair, st: dict) -> int:
        return (1 if st.get("status") == "approval" else 0) + self.conflicts.get(p.id, 0) \
            + core.count_of(st, "failed") + core.count_of(st, "stuck")

    @staticmethod
    def status(p: Pair, st: dict) -> Text:
        if st["running"]:
            pr = st.get("progress")
            return Text(f"↻ {st.get('phase') or 'Syncing'}" + (f" {pr[0]}%" if pr else "")
                        + (f", {int((time.time() - st['started']) // 60)} min" if time.time() - st.get("started", time.time()) >= 60 else ""), HI)
        if p.paused:
            return Text("‖ Paused", DIM)
        return {"ok": Text("✓ Up to date", OK), "error": Text("✗ Problem", BAD), "approval": Text("! Needs approval", WARN),
                "offline": Text("○ NAS offline", WARN), "stopped": Text("■ Stopped", DIM)}.get(
                    st.get("status"), Text("○ Not synced yet", DIM))

    def next_time(self, p: Pair, st: dict) -> str | Text:
        if p.paused:
            return "paused"
        if st["running"]:
            return "now"
        if self.next_at is not None and p.id in self.next_at:      # what systemd will actually do
            at = self.next_at[p.id]
            if at is None:
                return Text("not scheduled", WARN)
            left = at - time.time()
            return f"in {int(left // 60) + 1} min" if left > 0 and at else "soon"
        left = (st.get("finished") or 0) + p.interval * 60 - time.time()       # systemd can't tell: estimate
        return f"about in {int(left // 60) + 1} min" if left > 0 else "soon"

    def draw_detail(self, p: Pair, st: dict) -> None:
        t = Text()
        t.append(f"{show(p.local)}", "bold")
        t.append("  ⇄  ", HI)
        t.append(f"{show(p.remote)}\n", "bold")
        if st.get("message") and not st["running"]:
            t.append(f"\n{st['message']}\n", BAD if st.get("status") == "error" else WARN)
        if st.get("status") == "approval":
            t.append("Press r to review.\n", WARN)
        last = core.read_history(p, 1)
        if last:
            e = last[0]
            t.append(f"\nLast changes, {ago(e['time'])}: ", DIM)
            parts = [f"{e['up']} sent" if e["up"] else "", f"{e['down']} received" if e["down"] else "",
                     f"{e['del_local']} removed here" if e["del_local"] else "",
                     f"{e['del_remote']} removed on the NAS" if e["del_remote"] else "",
                     f"{e.get('conflicts', 0)} changed on both sides" if e.get("conflicts") else "",
                     f"{e.get('n_failed', len(e['failed']))} failed" if e["failed"] else ""]
            t.append(", ".join(x for x in parts if x) or "none")
            t.append(f" in {e['seconds']:.0f} s\n")
        if st.get("kept"):
            t.append(f"{plural(core.count_of(st, 'kept'), 'item')} deleted here but kept on the NAS (press r)\n", DIM)
        n = self.conflicts.get(p.id, 0)
        if n:
            t.append(f"{plural(n, 'conflict copy', 'conflict copies')} to settle (press r)\n", WARN)
        t.append(f"\nDeleting here {'removes a file from this computer only' if p.protect else 'removes a file everywhere'}. "
                 f"Syncs {next((a.lower() for a, b in INTERVALS if b == p.interval), f'every {p.interval} min')}.", DIM)
        self.query_one("#detail-text", Static).update(t)
        bar = self.query_one("#progress", ProgressBar)
        bar.display = bool(st["running"] and st.get("progress"))
        if bar.display:
            bar.update(progress=st["progress"][0])

    @on(DataTable.RowHighlighted, "#folders-table")
    def _moved(self) -> None:
        if self.current:
            self.draw_detail(self.current, {**core.read_state(self.current), "running": core.is_running(self.current)})

    def action_sync(self) -> None:
        p = self.current
        if p and core.is_running(p):
            self.notify("This folder is already syncing. Press x to stop it.")
        elif p:
            try:
                core.start_run(p)
            except (SyncError, OSError) as e:
                self.notify(f"The sync didn't start: {error_text(e)}", severity="error", markup=False)
                return
            self.notify(f"Syncing “{p.name}”. You can close this window; it carries on.", markup=False)

    def action_stop(self) -> None:
        if self.current:
            try:
                core.stop_run(self.current)
            except OSError as e:
                self.notify(f"Couldn't stop it: {error_text(e)}", severity="error", markup=False)

    def action_pause(self) -> None:
        if self.current:                # read the table here, on the UI thread
            self._pause(self.current.id)

    @work(thread=True, exclusive=True, group="pause")
    def _pause(self, pair_id: str) -> None:
        def flip(p: Pair, _all) -> None:
            p.paused = not p.paused
        try:
            p = core.change_pair(pair_id, flip)
        except (SyncError, OSError) as e:
            self.app.call_from_thread(self.notify, error_text(e), severity="error", markup=False)
            return
        try:
            warn = core.apply_schedule(p)
        except OSError as e:
            warn = f"The timer couldn't be updated ({error_text(e)}). Open Settings and save to try again."
        self.app.call_from_thread(self.reload)
        if warn:
            self.app.call_from_thread(self.notify, warn, severity="warning", timeout=12, markup=False)
        else:
            self.app.call_from_thread(self.notify, "Paused. “Sync now” still works." if p.paused else "Resumed.")

    def action_browse(self) -> None:
        self.current and self.app.push_screen(Browse(self.current))

    def action_review(self) -> None:
        self.current and self.app.push_screen(Review(self.current))

    def action_recover(self) -> None:
        self.current and self.app.push_screen(Recover(self.current))

    def action_activity(self) -> None:
        self.current and self.app.push_screen(Activity(self.current))

    def action_settings(self) -> None:
        self.current and self.app.push_screen(Settings(self.current))

    def action_health(self) -> None:
        self.app.push_screen(Health())

    def action_add(self) -> None:
        self.app.switch_screen(Wizard(first=False))


# ------------------------------------------------------------------ browse the NAS
class Browse(Sub):
    heading = "Browse NAS"
    WATCH = ("",)       # no buttons; its keys check held()
    BINDINGS = [Binding("enter", "open", "Open folder", show=True), Binding("backspace", "up", "Up"),
                Binding("d", "delete", "Delete everywhere"), Binding("n", "rename", "Rename everywhere"),
                Binding("c", "copy", "Copy here"), Binding("r", "retry", "Reload"),
                Binding("m", "more", "Show more", show=False)]
    PAGE = 2000         # rows shown at a time: a huge folder would make the table slow

    def __init__(self, pair: Pair) -> None:
        super().__init__(pair)
        self.rel = ""
        self.items: list[dict] = []
        self.shown = self.PAGE

    def compose(self) -> ComposeResult:
        yield from self.top()
        yield Static(id="crumb", classes="crumb")
        yield PickTable(id="files")
        yield Footer(compact=True, show_command_palette=False)

    def on_mount(self) -> None:
        self.load()

    def gate(self) -> None:
        note = self.query_one("#sub-note", Static)
        note.display = self.syncing
        note.update(Text(self.BUSY_NOTE, WARN))

    def load(self) -> None:
        self.query_one("#crumb", Static).update(Text(f"{show(self.pair.remote)}/{self.rel}   loading…", DIM))
        self._load(self.rel, self.ticket("load"))

    @work(thread=True, exclusive=True, group="load")
    def _load(self, rel: str, n: int) -> None:
        try:
            items = core.list_dir(self.pair, rel)
        except (SyncError, OSError) as e:
            why = error_text(e)
            self.later("load", n, lambda: self.query_one("#crumb", Static).update(Text.assemble(
                (f"{show(self.pair.remote)}/{rel}   ", DIM), (why, BAD), ("  Press r to try again.", DIM))))
            return

        def done() -> None:
            if rel != getattr(self, "_shown_rel", None):
                self.shown = self.PAGE          # a new folder starts at its first page
            self._shown_rel, self.rel, self.items = rel, rel, items
            self.show_page()
            self.gate()
            self.query_one("#files", PickTable).focus()
        self.later("load", n, done)

    def show_page(self) -> None:
        items, rel = self.items, self.rel
        page = items[:self.shown]
        self.query_one("#files", PickTable).fill(["Name", "Size", "Changed", "On this computer"], page, lambda i: (
            Text(("▸ " if i["dir"] else "  ") + show(i["name"]), "bold" if i["dir"] else ""),
            "" if i["dir"] else size_text(i["size"]), when(i["mtime"]),
            Text("yes", OK) if i["here"] else Text("NAS only", WARN)))
        more = (f" Showing the first {len(page)} of {len(items)}; m shows more." if len(items) > len(page) else "")
        self.query_one("#crumb", Static).update(Text(
            f"{show(self.pair.remote)}/{rel}   {plural(len(items), 'item')}" + ("" if items else ". Nothing here yet.")
            + "." + more + "  Enter opens a folder, Space marks several.", DIM))

    def action_more(self) -> None:
        if len(self.items) > self.shown:
            self.shown += self.PAGE
            self.show_page()

    def action_retry(self) -> None:
        self.load()

    @on(DataTable.RowSelected)
    def action_open(self) -> None:
        t = self.query_one(PickTable)
        if t.items and t.items[t.cursor_row]["dir"]:
            self.rel = t.items[t.cursor_row]["path"]
            self.load()

    def action_up(self) -> None:
        if self.rel:
            self.rel = os.path.dirname(self.rel)
            self.load()

    def action_delete(self) -> None:
        got = self.query_one(PickTable).chosen()
        if not got or self.held():
            return
        names = "\n".join("• " + show(g["path"]) + ("/" if g["dir"] else "") for g in got[:12])
        more = f"\n…and {len(got) - 12} more" if len(got) > 12 else ""

        def go(yes: bool | None) -> None:
            if yes:
                took = self.used("#files", got)
                self._delete(got, took)
        self.app.push_screen(Ask(f"Delete {plural(len(got), 'item')} everywhere?",
                                 f"{names}{more}\n\nThey move to the NAS trash, and each computer removes its copy at its next "
                                 "sync. You can restore them under Recover until you empty the trash.",
                                 "Delete everywhere", danger=True), go)

    @work(thread=True, group="act")
    def _delete(self, items: list[dict], used: Used) -> None:
        rels = [g["path"] for g in items]
        try:
            aid = core.approve_paths(self.pair, "local", rels)      # what this machine has now, nothing more
            by_path = {g["path"]: g for g in items}
            n = core.delete_everywhere(self.pair, rels, moved=lambda r: used.done(by_path[r]))
            core.start_run(self.pair, "--approve", aid)
        except (SyncError, OSError) as e:
            self.fail(e)
        else:
            self.say(f"Moved {plural(n, 'item')} to the NAS trash.")
        self.app.call_from_thread(lambda: (self.used_up(used), self.load()))

    def action_rename(self) -> None:
        t = self.query_one(PickTable)
        if not t.items or self.held():
            return
        it = t.items[t.cursor_row]

        def go(name: str | None) -> None:
            if name and name != it["name"]:
                self._rename(it["path"], name)
        self.app.push_screen(AskText("Rename everywhere", it["name"], "Rename"), go)

    @work(thread=True, group="act")
    def _rename(self, rel: str, name: str) -> None:
        try:
            aid = core.approve_paths(self.pair, "local", [rel])
            core.rename_everywhere(self.pair, rel, name)
            core.start_run(self.pair, "--approve", aid)
        except (SyncError, OSError) as e:
            self.fail(e)
        else:
            self.say("Renamed. Each computer follows at its next sync.")
        self.app.call_from_thread(self.load)

    def action_copy(self) -> None:
        chosen = self.query_one(PickTable).chosen()
        got = [g for g in chosen if not g["here"] or g["dir"]]
        if got and self.held():
            return
        took = self.used("#files", chosen)
        took.done(*[g for g in chosen if g not in got])         # already here: nothing to do, so handled
        if got:
            self._copy(got, took)
        else:
            self.used_up(took)
            self.notify("That's already on this computer.")

    @work(thread=True, group="act")
    def _copy(self, items: list[dict], used: Used) -> None:
        self.say("Copying…")
        try:
            res = self.run_batch(lambda g: core.bring_back(self.pair, g["path"]), items, used)
            text = copied_text(res.results) + self.stopped(res, len(items))
        except (SyncError, OSError) as e:
            self.fail(e)
        else:
            self.say(text)
        self.app.call_from_thread(lambda: (self.used_up(used), self.load()))


# ------------------------------------------------------------------ review
class Review(Sub):
    heading = "Review"
    WATCH = ("#putback", "#approve", "#keepcur", "#usecopy", "#bring", "#everywhere")

    def compose(self) -> ComposeResult:
        yield from self.top()
        with TabbedContent(id="tabs"):
            with TabPane("Large delete", id="t-delete"):
                yield Static(id="delete-lead", classes="lead")
                yield PickTable(id="pending")
                with Horizontal(classes="buttons"):
                    yield Button("Put them back on the NAS", id="putback", variant="primary")
                    yield Button("Remove them here too", id="approve", variant="error")
            with TabPane("Conflicts", id="t-conflicts"):
                yield Static("Two computers changed the same file. The newest version kept the name, and the other was saved "
                             "as a copy. Choose which to keep, or leave both.", classes="lead")
                yield PickTable(id="conflicts")
                with Horizontal(classes="buttons"):
                    yield Button("Keep the current version", id="keepcur", variant="primary")
                    yield Button("Use the saved copy", id="usecopy")
            with TabPane("Only on the NAS", id="t-kept"):
                yield Static(id="kept-lead", classes="lead")
                yield PickTable(id="kept")
                with Horizontal(classes="buttons"):
                    yield Button("Copy back here", id="bring", variant="primary")
                    yield Button("Delete everywhere", id="everywhere", variant="error")
            with TabPane("Problems", id="t-problems"):
                yield Static(id="problems-lead", classes="lead")
                yield PickTable(id="problems")
        yield Footer(compact=True, show_command_palette=False)

    def on_mount(self) -> None:
        self.load(first=True)

    def load(self, first: bool = False) -> None:
        st = core.read_state(self.pair)
        self.n_delete = st.get("pending_count", 0) if st.get("status") == "approval" else 0
        was = getattr(self, "pending_id", None)
        self.pending_id = st.get("pending_id") if self.n_delete else None     # exactly the list shown here
        if was and self.pending_id and self.pending_id != was:
            self.notify("A newer sync changed the list of files waiting for approval. Check it again before approving.",
                        severity="warning", timeout=12, markup=False)
        pend = st.get("pending", []) if self.n_delete else []
        sides = st.get("pending_sides") or ["local"] * len(pend)
        self.sides = set(sides[:len(pend)])
        path = lambda i: (show(i["path"]),)
        n = plural(self.n_delete, "file")
        lead = ("No large deletes are waiting." if not self.n_delete else
                f"{n} disappeared from the NAS. This computer still has them, and nothing was changed."
                if self.sides == {"local"} else
                f"{n} were deleted on this computer and would be removed from the NAS too. The NAS still has them, "
                "and nothing was changed." if self.sides == {"nas"} else
                f"{n} were deleted on one side and would be removed from the other too. Nothing was changed.")
        if self.n_delete > len(pend):
            lead += f" The first {len(pend)} are listed; putting them back or approving covers all {self.n_delete}."
        self.query_one("#delete-lead", Static).update(lead)
        where = {"local": "This computer", "nas": "The NAS"}
        self.query_one("#pending", PickTable).fill(["Would be removed", "From"],
                                                   [{"path": p, "side": sd} for p, sd in zip(pend, sides)],
                                                   lambda i: (show(i["path"]), where.get(i["side"], "")))
        self.query_one("#putback", Button).label = ("Put them back on the NAS" if self.sides == {"local"} else
                                                    "Copy them back here" if self.sides == {"nas"} else "Put them all back")
        self.query_one("#approve", Button).label = ("Remove them here too" if self.sides == {"local"} else
                                                    "Remove them from the NAS too" if self.sides == {"nas"} else
                                                    "Remove them on both sides")
        n_kept, n_bad = core.count_of(st, "kept"), core.count_of(st, "failed") + core.count_of(st, "stuck")
        shown_bad = len(st.get("failed", [])) + len(st.get("stuck", []))
        self.query_one("#kept-lead", Static).update(
            "You deleted these on this computer. The NAS and your other computers still have them." +
            (f" The first {len(st.get('kept', []))} of {n_kept} are listed." if n_kept > len(st.get("kept", [])) else ""))
        self.query_one("#problems-lead", Static).update(
            "These couldn't be synced. The reason is in the log." +
            (f" The first {shown_bad} of {n_bad} are listed." if n_bad > shown_bad else ""))
        self.query_one("#kept", PickTable).fill(["File or folder"], [{"path": p} for p in st.get("kept", [])], path)
        self.query_one("#problems", PickTable).fill(
            ["File or folder"], [{"path": p} for p in [*st.get("failed", []), *st.get("stuck", [])]], path)
        for b in ("#putback", "#approve"):
            self.query_one(b, Button).disabled = not (pend and self.pending_id)
        for b in ("#bring", "#everywhere"):
            self.query_one(b, Button).disabled = not st.get("kept")
        self.gate()
        self._conflicts(first, bool(pend), bool(st.get("kept")), self.ticket("conflicts"))

    @work(thread=True, exclusive=True, group="load")
    def _conflicts(self, first: bool, pend: bool, kept: bool, n: int) -> None:
        items = core.list_conflicts(self.pair)

        def done() -> None:
            self.query_one("#conflicts", PickTable).fill(["File", "Current version", "Saved copy"], items, lambda i: (
                show(i["orig"]),
                f"{when(i['cur_mtime'])}, {size_text(i['cur_size'])}" if i["cur_mtime"] else "deleted",
                f"{when(i['mtime'])}, {size_text(i['size'])}"))
            for b in ("#keepcur", "#usecopy"):
                self.query_one(b, Button).disabled = not items
            self.gate()
            if first:
                tab = "t-delete" if pend else "t-conflicts" if items else "t-kept" if kept else "t-conflicts"
                self.query_one("#tabs", TabbedContent).active = tab
        self.later("conflicts", n, done)

    def act(self, text: str, fn, sync: tuple | None = (), used: Used | None = None) -> None:
        if self.held():
            return
        self.acting = True
        self.gate()
        self._act(text, fn, sync, used)

    @work(thread=True, group="act")
    def _act(self, text: str, fn, sync: tuple | None, used: Used | None) -> None:
        ok = False
        try:
            more = fn()
            flags: tuple = ()
            if isinstance(more, str):       # fn says what actually happened
                text = more
            elif isinstance(more, tuple):   # flags for the sync that follows
                flags = more
            elif isinstance(more, dict):    # both
                text, flags = more.get("text", text), more.get("flags", ())
            if sync is not None:
                core.start_run(self.pair, *sync, *flags)
            ok = True
        except (SyncError, OSError) as e:
            self.fail(e)
        else:
            self.say(text)
            time.sleep(1.5)
        self.app.call_from_thread(self.done_acting, ok, used)

    def done_acting(self, ok: bool = False, used: Used | None = None) -> None:
        self.acting = False
        self.used_up(used)
        self.load()

    @on(Button.Pressed)
    def pressed(self, e: Button.Pressed) -> None:
        b, p = e.button.id, self.pair
        pick = lambda id_: self.query_one(id_, PickTable).chosen()
        if b == "putback":
            aid = self.pending_id       # the whole stored list, each item back where it disappeared
            self.act("Putting the files back.", lambda: core.recover_pending(p, aid))
        elif b == "approve":
            aid = self.pending_id       # the list on screen: deletions that weren't shown here stay blocked

            def go(yes: bool | None) -> None:
                if yes:
                    self.act("Approved. Removing them here.", lambda: None, ("--approve", aid))
            keeps = (f"This computer keeps the last {p.versions} versions of each one it removes, under Recover."
                     if p.versions else "This folder keeps no old versions, so you can't undo this.")
            if self.sides == {"local"}:
                title, body = f"Remove {plural(self.n_delete, 'file')} from this computer?", "They're already gone from the NAS. "
            else:
                title = f"Remove {plural(self.n_delete, 'file')} on both sides?" if self.sides != {"nas"} else \
                    f"Remove {plural(self.n_delete, 'file')} from the NAS?"
                body = "Files removed from the NAS go from your other computers too. "
            self.app.push_screen(Ask(title, body + keeps, "Remove them", danger=True), go)
        elif b in ("keepcur", "usecopy") and pick("#conflicts"):
            got = pick("#conflicts")

            took = self.used("#conflicts", got)

            def settle() -> dict:
                aid = core.approve_paths(p, "local", [i["path"] for i in got])
                res = self.run_batch(lambda i: core.settle_conflict(p, i, b == "usecopy"), got, took)
                return {"text": f"Settled {plural(len(res.results), 'conflict')}." + self.stopped(res, len(got)),
                        "flags": ("--approve", aid)}
            self.act(f"Settled {plural(len(got), 'conflict')}.", settle, used=took)
        elif b == "bring" and pick("#kept"):
            got = pick("#kept")
            took = self.used("#kept", got)

            def bring() -> str:
                res = self.run_batch(lambda i: core.bring_back(p, i["path"]), got, took)
                return copied_text(res.results) + self.stopped(res, len(got))
            self.act("Copied back to this computer.", bring, used=took)
        elif b == "everywhere" and pick("#kept"):
            items = pick("#kept")
            took = self.used("#kept", items)
            got = [i["path"] for i in items]

            def trash() -> None:
                by_path = {i["path"]: i for i in items}
                core.delete_everywhere(p, got, moved=lambda r: took.done(by_path[r]))

            def go2(yes: bool | None) -> None:
                if yes:
                    self.act("Moved to the NAS trash.", trash, used=took)
            self.app.push_screen(Ask(f"Delete {plural(len(got), 'item')} everywhere?", "\n".join("• " + show(x) for x in got[:12])
                                     + "\n\nThey move to the NAS trash, and your other computers remove them at their next sync.",
                                     "Delete everywhere", danger=True), go2)


# ------------------------------------------------------------------ recover
class Recover(Sub):
    heading = "Recover"
    WATCH = ("#untrash", "#empty", "#unold")

    def compose(self) -> ComposeResult:
        yield from self.top()
        with TabbedContent(id="tabs"):
            with TabPane("NAS trash", id="t-trash"):
                yield Static("Files you deleted everywhere with this app. Restoring one brings it back on every computer.", classes="lead")
                yield PickTable(id="trash")
                with Horizontal(classes="buttons"):
                    yield Button("Restore everywhere", id="untrash", variant="primary")
                    yield Button("Empty trash", id="empty", variant="error")
            with TabPane("Old versions on this computer", id="t-old"):
                yield Static("Versions that a sync replaced or removed. A restored file never overwrites the current one.", classes="lead")
                yield PickTable(id="old")
                with Horizontal(classes="buttons"):
                    yield Button("Restore", id="unold", variant="primary")
        yield Footer(compact=True, show_command_palette=False)

    def on_mount(self) -> None:
        self.load()

    def load(self) -> None:
        self._load(self.ticket("load"))

    @work(thread=True, exclusive=True, group="load")
    def _load(self, n: int) -> None:
        old = core.list_backups(self.pair)
        try:
            trash = core.list_trash(self.pair)
        except (SyncError, OSError) as e:
            trash = []
            self.fail(e)

        def done() -> None:
            self.query_one("#trash", PickTable).fill(["File", "Size", "Deleted", "From"], trash, lambda i: (
                show(i["path"]), size_text(i["size"]), f"{i['when'][:13]}:{i['when'][13:15]}", i["host"]))
            self.query_one("#old", PickTable).fill(["File", "Size", "Version from", "Now"], old, lambda i: (
                show(i["path"]), size_text(i["size"]), when(i["mtime"]),
                Text("still here", DIM) if i["exists"] else Text("deleted", WARN)))
            for b in ("#untrash", "#empty"):
                self.query_one(b, Button).disabled = not trash
            self.query_one("#unold", Button).disabled = not old
            self.gate()
        self.later("load", n, done)

    def act(self, text: str, fn, sync: bool = True, used: Used | None = None) -> None:
        if self.held():
            return
        self.acting = True
        self.gate()
        self._act(text, fn, sync, used)

    @work(thread=True, group="act")
    def _act(self, text: str, fn, sync: bool, used: Used | None) -> None:
        ok = False
        try:
            more = fn()
            if isinstance(more, str):       # fn says what actually happened
                text = more
            if sync:
                core.start_run(self.pair)
            ok = True
        except (SyncError, OSError) as e:
            self.fail(e)
        else:
            self.say(text)
        self.app.call_from_thread(self.done_acting, ok, used)

    def done_acting(self, ok: bool = False, used: Used | None = None) -> None:
        self.acting = False
        self.used_up(used)
        self.load()

    @on(Button.Pressed)
    def pressed(self, e: Button.Pressed) -> None:
        p = self.pair
        if e.button.id == "untrash":
            got = self.query_one("#trash", PickTable).chosen()
            took = self.used("#trash", got)

            def untrash() -> str:
                res = self.run_batch(lambda i: core.restore_trash(p, i["batch"], i["path"]), got, took)
                return f"Restored {plural(len(res.results), 'item')}." + self.stopped(res, len(got))
            self.act("Restored.", untrash, used=took)
        elif e.button.id == "unold":
            got = self.query_one("#old", PickTable).chosen()
            took = self.used("#old", got)

            def unold() -> None:
                for i in got:               # local only: no NAS check; each one counts as soon as it is done
                    core.restore_backup(p, i["file"], i["path"])
                    took.done(i)
            self.act(f"Restored {plural(len(got), 'version')}.", unold, used=took)
        elif e.button.id == "empty":
            n = len(self.query_one("#trash", PickTable).items)

            def go(yes: bool | None) -> None:
                if yes:
                    self.act("The trash is empty.", lambda: core.empty_trash(p), sync=False)
            self.app.push_screen(Ask("Empty the NAS trash?", f"This permanently deletes {plural(n, 'file')} from the NAS. "
                                     "You can't undo it.", "Delete permanently", danger=True), go)


# ------------------------------------------------------------------ activity
class Activity(Sub):
    heading = "Log"

    def compose(self) -> ComposeResult:
        yield from self.top()
        with TabbedContent():
            with TabPane("Changes", id="t-changes"):
                yield DataTable(id="hist", cursor_type="row")
                with VerticalScroll(id="hist-detail"):
                    yield Static(id="hist-text")
            with TabPane("Details", id="t-log"):
                yield RichLog(id="log", wrap=True, highlight=False, markup=False)
        yield Footer(compact=True, show_command_palette=False)

    def on_mount(self) -> None:
        t = self.query_one("#hist", DataTable)
        t.add_columns("When", "Sent", "Received", "Removed here", "Removed on NAS", "Conflicts", "Failed", "Took")
        self.hist = core.read_history(self.pair)
        for e in self.hist:
            n = lambda v: str(v) if v else Text("–", DIM)
            t.add_row(when(e["time"]), n(e["up"]), n(e["down"]), n(e["del_local"]), n(e["del_remote"]), n(e["conflicts"]),
                      Text(str(e.get("n_failed", len(e["failed"]))), BAD) if e["failed"] else Text("–", DIM), f"{e['seconds']:.0f} s")
        if not self.hist:
            self.query_one("#hist-text", Static).update("No changes synced yet.")
        t.focus()
        log = self.query_one("#log", RichLog)
        try:
            with open(self.pair.log, encoding="utf-8", errors="replace") as f:
                log.write("".join(f.readlines()[-1000:]))
        except OSError:
            log.write("The log is empty.")

    @on(DataTable.RowHighlighted, "#hist")
    def _row(self, e: DataTable.RowHighlighted) -> None:
        if not self.hist:
            return
        x = self.hist[e.cursor_row]
        t = Text()
        for key, title, sign in (("up", "Sent to the NAS", "↑"), ("down", "Received", "↓"), ("del_local", "Removed here", "−"),
                                 ("del_remote", "Removed on the NAS", "−"), ("conflicts", "Changed on both sides", "!")):
            if x["items"].get(key):
                t.append(title + "\n", f"bold {HI}")
                for p in x["items"][key]:
                    t.append(f"  {sign} {show(p)}\n")
                if x.get(key, 0) > len(x["items"][key]):          # only the first ones are kept
                    t.append(f"  …and {x[key] - len(x['items'][key])} more\n", DIM)
        if x["failed"]:
            t.append("Failed\n", f"bold {BAD}")
            for p in x["failed"]:
                t.append(f"  ✗ {show(p)}\n")
            if x.get("n_failed", 0) > len(x["failed"]):
                t.append(f"  …and {x['n_failed'] - len(x['failed'])} more\n", DIM)
        self.query_one("#hist-text", Static).update(t)


# ------------------------------------------------------------------ settings
class Settings(Sub):
    heading = "Settings"
    BINDINGS = [Binding("ctrl+s", "save", "Save")]
    saving = False

    def compose(self) -> ComposeResult:
        p = self.pair
        yield from self.top()
        with VerticalScroll(classes="form"):
            yield Static(Text.assemble((show(p.local), "bold"), ("  ⇄  ", HI), (show(p.remote), "bold")), classes="lead")
            yield Label("Name")
            yield Input(p.name, id="name")
            yield Label("Sync")
            opts = INTERVALS if any(b == p.interval for _, b in INTERVALS) else [*INTERVALS, (f"Every {p.interval} minutes", p.interval)]
            yield Select(opts, value=p.interval, allow_blank=False, id="interval")
            yield Checkbox("Deleting a file here removes it from this computer only", p.protect, id="protect")
            yield Label("Ask first before a sync removes more than this many files")
            yield Input(str(p.max_delete), type="integer", id="max_delete")
            yield Label("Old versions of each file to keep on this computer (0 for none)")
            yield Input(str(p.versions), type="integer", id="versions")
            yield Label("Skip files and folders with these names (separate with commas)")
            yield Input(", ".join(p.ignore), id="ignore")
            yield Checkbox("Show a desktop notification when something needs attention", p.notify, id="notify")
            yield Static(id="rule-err", classes="err")
            with Horizontal(classes="buttons"):
                yield Button("Save", id="save", variant="primary")
                yield Button("Full check", id="full")
                yield Button("Reconnect folders", id="reconnect")
                yield Button("Stop syncing this folder", id="remove", variant="error")
        yield Footer(compact=True, show_command_palette=False)

    @on(Button.Pressed, "#save")
    def action_save(self) -> None:
        if self.saving:         # saving the first press would be lost on the timer: refuse, don't drop
            self.notify("The settings are still being saved. Try again in a moment.", markup=False)
            return
        pairs = core.load_pairs()
        p = next(x for x in pairs if x.id == self.pair.id)
        was = p.protect
        try:
            name = self.query_one("#name", Input).value.strip()
            if not name or any(o.name == name and o.id != p.id for o in pairs):
                raise SyncError("Choose a name that isn't empty or already in use.")
            read_rules(self, p)
        except SyncError as e:
            self.query_one("#rule-err", Static).update(Text(str(e)))
            return
        p.name = name
        kept = core.count_of(core.read_state(p), "kept")

        def save(yes: bool | None = True) -> None:
            if not yes:
                return

            def edit(cur: Pair, everyone: list[Pair]) -> None:     # onto the settings as they are now
                if any(o.name == p.name and o.id != cur.id for o in everyone):
                    raise SyncError("Choose a name that isn't empty or already in use.")
                for k in ("name", "max_delete", "versions", "interval", "protect", "notify", "ignore"):
                    setattr(cur, k, getattr(p, k))
            try:
                saved = core.change_pair(p.id, edit)
            except (SyncError, OSError) as e:
                self.query_one("#rule-err", Static).update(Text(error_text(e)))
                return
            self._apply(saved)
        if was and not p.protect and kept:
            self.app.push_screen(Ask("Turn off delete protection?", f"You've deleted {plural(kept, 'item')} here that the NAS still "
                                     "has. The next sync would delete them on the NAS and your other computers too, without using "
                                     "the NAS trash. Copy them back first (Review) if you want to keep them.",
                                     "Turn it off", danger=True), save)
        else:
            save()

    def _apply(self, p: Pair) -> None:
        if self.saving:
            return
        self.saving = True
        self._apply_worker(p)

    @work(thread=True)
    def _apply_worker(self, p: Pair) -> None:
        try:
            warn = core.apply_schedule(p)
        except OSError as e:
            warn = f"Saved, but the timer couldn't be updated ({error_text(e)}). Save again to retry."
        self.say(warn or "Saved.")

        def done() -> None:
            self.saving = False
            if self.app.screen is self:     # the person may have left already
                self.app.pop_screen()
        self.app.call_from_thread(done)

    @on(Button.Pressed, "#full")
    def _full(self) -> None:
        def go(yes: bool | None) -> None:
            if not yes:
                return
            try:
                core.start_run(self.pair, "--full")
            except (SyncError, OSError) as e:
                self.notify(f"The full check didn't start: {error_text(e)}", severity="error", markup=False)
            else:
                self.notify("The full check has started. Follow it on the main screen.")
        self.app.push_screen(Ask("Run a full check?", "It reads every file on both sides to find differences that size and date don't "
                                 "show. Over a slow link this downloads the whole folder, so it can take hours.", "Run it"), go)

    @on(Button.Pressed, "#reconnect")
    def _reconnect(self) -> None:
        def go(yes: bool | None) -> None:
            if yes:
                self._do_reconnect()
        self.app.push_screen(Ask("Reconnect these folders?", "Use this only if you moved or replaced a folder on purpose. The next sync "
                                 "treats both sides as new: files on either side are copied to the other, nothing is deleted, and "
                                 "files that differ are kept as conflict copies.", "Reconnect"), go)

    @work(thread=True)
    def _do_reconnect(self) -> None:
        try:
            p = next(x for x in core.load_pairs() if x.id == self.pair.id)
            core.reset(p)
            core.connect(p)

            def fresh(cur: Pair, _all) -> None:
                cur.share_id, cur.generation = p.share_id, p.generation
            p = core.change_pair(p.id, fresh)
            core.start_run(p)
        except (SyncError, OSError) as e:
            self.fail(e)
        else:
            self.say("Reconnected. Syncing now.")

    @on(Button.Pressed, "#remove")
    def _remove(self) -> None:
        def go(yes: bool | None) -> None:
            if yes:
                self.query_one("#remove", Button).disabled = True
                self._do_remove()
        self.app.push_screen(Ask(f"Stop syncing “{self.pair.name}”?", "Both folders and all their files stay where they are. They just no "
                                 "longer follow each other.", "Stop syncing", danger=True), go)


    @work(thread=True, exclusive=True, group="remove")
    def _do_remove(self) -> None:
        # The settings first: if they can't be saved, nothing else changes and the folder keeps syncing
        def drop(pairs: list[Pair]) -> None:
            pairs[:] = [x for x in pairs if x.id != self.pair.id]
        try:
            core.update_pairs(drop)
        except (SyncError, OSError) as e:
            self.fail(e)
            self.app.call_from_thread(lambda: setattr(self.query_one("#remove", Button), "disabled", False))
            return
        warn = None
        try:
            core.stop_run(self.pair)
            warn = core.remove_schedule(self.pair)
        except OSError as e:
            warn = f"The timer wasn't removed cleanly ({error_text(e)}). It can't sync this folder any more."

        def done() -> None:
            if warn:
                self.app.notify(warn, severity="warning", timeout=12, markup=False)
            if self.app.screen is self:
                self.app.pop_screen()
        self.app.call_from_thread(done)


# ------------------------------------------------------------------ health
class Health(Sub):
    heading = "Health check"
    BINDINGS = [Binding("c", "check", "Check again")]

    def compose(self) -> ComposeResult:
        yield from self.top()
        with VerticalScroll(classes="form"):
            yield Static("Checking…", id="rows")
        yield Footer(compact=True, show_command_palette=False)

    def on_mount(self) -> None:
        self.action_check()

    def action_check(self) -> None:
        self.query_one("#rows", Static).update("Checking…")
        self._check(self.ticket("check"))

    @work(thread=True, exclusive=True)
    def _check(self, n: int) -> None:
        t = Text()
        for level, title, detail in core.health(core.load_pairs()):
            t.append({"ok": "✓ ", "warn": "! ", "bad": "✗ "}[level], {"ok": OK, "warn": WARN, "bad": BAD}[level])
            t.append(title + "\n", "bold")
            t.append(f"  {show(detail)}\n\n", DIM)
        self.later("check", n, lambda: self.query_one("#rows", Static).update(t))


class NasSync(App):
    TITLE = "NAS Sync"
    ENABLE_COMMAND_PALETTE = False
    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (96, "-wide")]
    CSS = """
    Screen { background: $background; color: $foreground; }
    .titlebar { height: 3; padding: 1 2; background: $surface; }
    .h1 { text-style: bold; color: $foreground; margin-bottom: 1; }
    .lead { margin-bottom: 1; color: $foreground; }
    .hint { color: $secondary; margin-bottom: 1; }
    .err { color: $error; margin-top: 1; }
    .crumb { height: 2; padding: 0 2; margin-top: 1; }
    .note { height: auto; padding: 0 2; }
    .buttons { height: 3; margin-top: 1; }
    .buttons Button { margin-right: 2; }
    .form { padding: 1 2; }
    Label { color: $secondary; width: 100%; height: auto; }
    Input, Select { margin-bottom: 1; max-width: 84; }
    Checkbox { background: transparent; border: none; padding: 0; margin-bottom: 1; width: 100%; height: auto; }
    DataTable { background: $background; padding: 0 1; }
    DataTable > .datatable--header { background: $background; color: $secondary; text-style: none; }
    DataTable > .datatable--cursor { background: $panel; color: $foreground; text-style: none; }
    #wizmain { height: 1fr; }
    .-narrow #rail { display: none; }
    #rail { width: 28; padding: 2 2; }
    #switch { width: 1fr; padding: 1 3; }
    #switch > VerticalScroll { height: 1fr; }
    #wizbuttons { padding: 0 2 0 31; margin: 0 0 1 0; }
    .-narrow #wizbuttons { padding: 0 3; }
    #mounts { height: auto; max-height: 8; max-width: 84; background: $surface; border: none; padding: 1; margin-bottom: 1; }
    #mountbox { height: auto; margin-top: 1; }
    #mountbox Button { margin-bottom: 1; }
    #summary { margin-bottom: 1; }
    #folders-table { height: auto; max-height: 50%; margin: 1 1; }
    #detail { height: 1fr; padding: 1 3; background: $surface; margin: 0 2 1 2; }
    #progress { margin-top: 1; }
    PickTable { height: 1fr; }
    TabbedContent { height: 1fr; }
    TabPane { padding: 1 2; }
    #hist { height: 1fr; }
    #hist-detail { height: 1fr; background: $surface; padding: 1 2; margin-top: 1; }
    #log { background: $background; }
    Ask, AskText { align: center middle; background: $background 70%; }
    .dialog { width: 76; height: auto; max-height: 90%; padding: 1 3; background: $panel; }
    .dialog-body { height: auto; max-height: 20; }
    """

    def on_mount(self) -> None:
        self.register_theme(THEME)
        self.theme = "harbour"
        try:
            pairs = core.load_pairs()
        except SyncError as e:
            self.exit(return_code=1, message=f"Error: {e}")
            return
        if pairs:
            core.install_self()
        self.push_screen(Dashboard() if pairs else Wizard(first=True))
        self.set_interval(2, self.check_requests)

    def check_requests(self) -> None:
        """Say so when a sync this window started ended without starting, whatever screen is shown."""
        for _pair, why in core.failed_requests():
            self.notify(why, severity="error", timeout=15, markup=False)
