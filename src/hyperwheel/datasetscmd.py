"""``hyperwheel datasets``: the data managers' commands for this Pi's GRIP datasets.

- ``list``: each dataset, its scanner logins, and whether its key works.
- ``add``: a new dataset. It asks for the client ID (the dataset's name on this
  Pi, which GRIP gives with the key), the scanner logins, an optional name for
  the Upload Monitor, and the secret.
- ``change``: a dataset's logins, a new key for it, or the name the Upload
  Monitor shows for it.
- ``remove``: takes a dataset and its key off this Pi. Scans from its logins
  are then deleted on the Pi, never uploaded. Files still waiting to upload to
  it are deleted too, but only once the person removing it has confirmed that.

All four run as root. A data manager types just ``hyperwheel datasets add``:
Hyperwheel runs itself again through sudo (see ``cli``), and the sudo rule
(``/etc/sudoers.d/hyperwheel``, written by the installer) lets the data-manager
account run ``list`` without a password and the other three with its own.

A scanner login belongs to at most one dataset. GRIP's address is the site's
(``[grip]`` in ``site.toml``, from the site file), so it's never asked for. Every key is checked with GRIP **before**
anything is saved: a key GRIP refuses, or one that can't be checked because
GRIP can't be reached, is never saved. The routing file is checked, then
replaced in one step. After a change, Hyperwheel and the Upload Monitor restart
so they use it (the upload service keeps its own copy of the keys, made when it
starts).

The secret is read hidden, and is never printed, logged or put in a process
argument. ``list`` shows only the last characters of a client ID it didn't name
the dataset after.
"""

from __future__ import annotations

import fcntl
import getpass
import json
import os
import re
import shutil
import signal
import subprocess
import time
import tomllib
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import requests

from .config import (CLIENT_ID, ConfigError, Project, Routing, SiteConfig, display_name_problem, load_routing,
                     name_clash, names_path, read_names)
from .grip.errors import GripError, KeyRejected
from .grip.http import TokenManager
from .ids import is_login, is_project_name, is_uid, login_from_operators_name
from .keys import Credentials, KeyMissing, KeyProblem, KeyStore
from . import rawpull
from .state import DONE_FILE_STATES, Store

try:
    import readline  # line editing for input(): Backspace and the arrow keys work as people expect
    # No answer ever goes into readline's history, not even a password typed back to check it, so Up never shows
    # one. Nothing writes a history file either: only Python's interactive prompt does that.
    readline.set_auto_history(False)
except ImportError:  # pragma: no cover
    pass

SERVICE = "hyperwheel.service"
DASHBOARD = "hyperwheel-dashboard.service"
QC_PAGE = "hyperwheel-qc.service"
ROUTING = Path("/etc/hyperwheel/routing.toml")
UPDATE_LOCK = Path("/var/lib/hyperwheel-update/.installing")  # held by the updater while it installs
CHECK_LOCK = Path("/var/lib/hyperwheel-update/.lock")  # held by the updater for its whole check
CURRENT = Path("/opt/hyperwheel/current")
# An update check still running this soon after the release switched may be checking it, and may roll back.
SETTLING_S = 30 * 60
STUCK_S = 3600  # as the organiser's
# Session states whose newest images may be in Orthanc but not staged on the Pi yet.
_MAY_HAVE_UNSTAGED = ("receiving", "stable", "checking", "held")
STATUS_TEXT = {
    "working": "working",
    "rejected": "refused by GRIP (wrong, revoked or disabled). Uploads for this dataset are paused",
    "missing": "no key stored. Uploads for this dataset are paused",
    "unreadable": "the key file can't be read. Uploads for this dataset are paused",
}
_SECRET = re.compile(r"[\x21-\x7e]{1,4096}")


def erased(text: str) -> str:
    """What was typed, with each Backspace taking back the character before it. Some connections send ^H (or DEL)
    where the Pi's terminal expects the other, so the terminal passes it on as a character: "Sandbox d", Backspace,
    "*dev-only*" would otherwise be saved as "Sandbox d*dev-only*" once control characters are stripped."""
    kept: list[str] = []
    for ch in text:
        if ch in "\b\x7f":
            if kept:
                kept.pop()
        else:
            kept.append(ch)
    return "".join(kept)


def _ask(prompt: str) -> str:
    return erased(input(prompt))


def _ask_hidden(prompt: str) -> str:
    return erased(getpass.getpass(prompt))


@dataclass
class Console:
    """Every prompt of datasets, scanner password and setup goes through here."""
    ask: Callable[[str], str] = _ask
    ask_hidden: Callable[[str], str] = _ask_hidden
    say: Callable[[str], None] = print


class Cancelled(Exception):
    pass


class Stop(Exception):
    """Stops the command with this message. Nothing has been changed."""


def check_with_grip(project: Project, creds: Credentials, timeout_s: float) -> None:
    """Ask GRIP for a token with this key. Raises KeyRejected if GRIP refuses it, GripError if it can't tell."""
    with requests.Session() as session:
        try:
            TokenManager(project.token_url, lambda: creds, session, timeout_s=timeout_s).get()
        except requests.RequestException as e:
            raise GripError(f"no answer ({type(e).__name__})") from None


def _active(unit: str) -> bool:
    return subprocess.run(["systemctl", "is-active", "--quiet", unit], capture_output=True).returncode == 0


def _running_or_starting(unit: str) -> bool:
    """Running, or about to (starting, or waiting to restart after a fault)."""
    state = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True).stdout.strip()
    return state in ("active", "activating", "reloading")


def restart_service(what: str = "key") -> str:
    """Restart the upload service if it's running. Returns what happened, in plain words."""
    if not _active(SERVICE):
        return f"Hyperwheel isn't running just now. It will use the new {what} when it starts."
    done = subprocess.run(["systemctl", "restart", SERVICE], capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError(f"systemctl restart ended with exit {done.returncode}")
    return "Hyperwheel was restarted to use it. Uploads carry on where they stopped."


def restart_both() -> str:
    """Restart Hyperwheel and the Upload Monitor, those that are running, so both use the new datasets."""
    if not _active(SERVICE):
        subprocess.run(["systemctl", "try-restart", DASHBOARD], capture_output=True)
        return "Hyperwheel isn't running just now. It will use the change when it starts."
    done = subprocess.run(["systemctl", "restart", SERVICE], capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError(f"systemctl restart ended with exit {done.returncode}")
    subprocess.run(["systemctl", "try-restart", DASHBOARD], capture_output=True)
    return "Hyperwheel was restarted to use it. Uploads carry on where they stopped."


def _is_root() -> bool:
    return os.geteuid() == 0


def _ending(client_id: str) -> str:
    return f"client ID ending {client_id[-4:]}" if len(client_id) > 8 else "client ID set"


def safe_name(client_id: str, taken: set[str]) -> str:
    """The dataset's name on this Pi (its folder and key file) from its client ID: the client ID itself when it
    can be one, else one made from it. Never one already taken (compared ignoring case)."""
    taken = {t.lower() for t in taken}
    if is_project_name(client_id) and client_id.lower() not in taken:
        return client_id
    base = re.sub(r"[^A-Za-z0-9_-]+", "-", client_id).strip("-_")[:56].rstrip("-_") or "dataset"
    if not base[0].isalnum():
        base = "d" + base
    name, n = base, 2
    while name.lower() in taken:
        name, n = f"{base}-{n}", n + 1
    return name


@dataclass
class Datasets:
    """One run of a ``hyperwheel datasets`` command, with everything it touches passed in (tests use fakes)."""

    site: SiteConfig
    routing_path: Path = ROUTING
    console: Console = field(default_factory=Console)
    keys: KeyStore | None = None
    check: Callable[[Project, Credentials, float], None] = check_with_grip
    restart: Callable[[], str] = restart_both
    is_root: Callable[[], bool] = _is_root
    service_active: Callable[[], bool] = lambda: _running_or_starting(SERVICE)
    service_stop: Callable[[], None] = lambda: subprocess.run(["systemctl", "stop", SERVICE], check=True,
                                                               capture_output=True)
    service_start: Callable[[], None] = lambda: subprocess.run(["systemctl", "start", SERVICE], check=True,
                                                                capture_output=True)
    restart_dashboard: Callable[[], None] = lambda: subprocess.run(["systemctl", "try-restart", DASHBOARD],
                                                                    capture_output=True)
    restart_qc_page: Callable[[], None] = lambda: subprocess.run(["systemctl", "try-restart", QC_PAGE],
                                                                  capture_output=True)
    qc_settings: Path = Path("/etc/hyperwheel/qc.toml")
    qc_passwords: Path = Path("/etc/hyperwheel/qc-passwords.json")
    update_lock: Path = UPDATE_LOCK
    clock: Callable[[], float] = time.time
    check_lock: Path = CHECK_LOCK
    current: Path = CURRENT

    def __post_init__(self):
        self.keys = self.keys or KeyStore(self.site.keys_dir)
        self.c = self.console

    # ---- the routing file ----

    def routing(self) -> Routing:
        try:
            return load_routing(self.routing_path, test_mode=self.site.test_mode, grip=self.site.grip)
        except ConfigError as e:
            why = str(e).replace(f"{self.routing_path} ", "").replace(str(self.routing_path), "the dataset settings")
            raise Stop(f"This Pi's dataset settings can't be read ({why}). Ask your Hyperwheel admin.") from None

    def _raw(self) -> dict:
        with open(self.routing_path, "rb") as f:
            data = tomllib.load(f)
        return dict(data.get("projects", {}))

    def _write(self, projects: dict, *, check_only: bool = False) -> None:
        """Replace the routing file with these datasets: checked first, then swapped in one step, flushed to disk.
        A dataset's own GRIP address that is the site's anyway is left out, so it follows the site's from then on.
        With ``check_only``, only the check: the file stays as it is."""
        from .sitesetup import render_routing_toml

        grip = (self.site.grip.api_base_url, self.site.grip.token_url)
        projects = {name: {k: v for k, v in entry.items()
                           if (entry.get("api_base_url"), entry.get("token_url")) != grip
                           or k not in ("api_base_url", "token_url")}
                    for name, entry in projects.items()}
        self._replace(self.routing_path, render_routing_toml(projects),
                      lambda tmp: load_routing(tmp, test_mode=self.site.test_mode, grip=self.site.grip),
                      check_only=check_only)

    def _write_name(self, name: str, display: str | None) -> None:
        """Set (or with None, clear) dataset ``name``'s display name in the names file, in one step."""
        names = read_names(self.routing_path)
        if display is None:
            names.pop(name, None)
        else:
            names[name] = display
        text = "# Names the Upload Monitor shows for this Pi's GRIP datasets. Set with: hyperwheel datasets change\n"
        text += "[names]\n" + "".join(f"{json.dumps(k, ensure_ascii=False)} = {json.dumps(v, ensure_ascii=False)}\n"
                                     for k, v in sorted(names.items()))
        self._replace(names_path(self.routing_path), text, lambda tmp: tomllib.loads(tmp.read_text()))

    def _replace(self, path: Path, text: str, check: Callable[[Path], object], *, check_only: bool = False) -> None:
        """Replace a settings file: written beside it, checked, then swapped in one step, flushed to disk."""
        tmp = path.with_name(f".{path.name}.new")
        tmp.unlink(missing_ok=True)
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
            with os.fdopen(fd, "w") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o644)
            check(tmp)
            if check_only:
                tmp.unlink()
                return
            os.replace(tmp, path)
            folder = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(folder)
            finally:
                os.close(folder)
        except (ConfigError, OSError, ValueError) as e:
            tmp.unlink(missing_ok=True)
            why = e.strerror if isinstance(e, OSError) and e.strerror else \
                str(e).replace(f"{tmp} ", "").replace(str(tmp), "the new settings")
            raise Stop(f"The dataset settings couldn't be saved ({why}). They are as they were.") from None

    @contextmanager
    def _no_update(self):
        """No release installs or rolls back while datasets change. This release's updater holds the install lock
        while it does. An earlier release's updater (the one installing this release) knows no install lock: an
        update check still running within half an hour of the switch counts as installing too."""
        with _no_update(self.update_lock):
            if _held(self.check_lock) and self._switched_recently():
                raise Stop(_UPDATING)
            yield

    def _switched_recently(self) -> bool:
        try:
            return time.time() - os.lstat(self.current).st_mtime < SETTLING_S
        except OSError:
            return False

    # ---- what's known ----

    def _client_ids(self, routing: Routing) -> dict[str, str]:
        """Every client ID on this Pi and the dataset that has it: from the routing file, and from the key files
        (datasets from before client IDs were stored there have theirs only in their key)."""
        out = {}
        for name, project in routing.projects.items():
            if project.client_id:
                out[project.client_id] = name
            try:
                out.setdefault(self.keys.read(name).client_id, name)
            except KeyProblem:
                pass
        return out

    def _names_in_use(self, routing: Routing) -> set[str]:
        """Dataset names on this Pi: in the routing file, and still on sessions or folders of removed ones."""
        names = set(routing.projects)
        store = self._store()
        if store is not None:
            try:
                names |= {s.project for s in store.studies() if s.project}
            finally:
                store.close()
        if self.site.staging_dir.is_dir():
            names |= {p.name for p in self.site.staging_dir.iterdir()}
        if self.keys.directory.is_dir():
            names |= {p.stem for p in self.keys.directory.glob("*.json")}
        return names

    def _store(self, readonly: bool = True) -> Store | None:
        if not self.site.state_db.exists():
            return None
        try:
            return Store(self.site.state_db, readonly=readonly)
        except Exception:  # noqa: BLE001 - only the status is missing then
            if not readonly:
                raise
            return None

    def describe(self, routing: Routing) -> dict[str, str]:
        """What is known about each dataset's key. Never shows a secret."""
        store = self._store()
        out = {}
        try:
            for name, project in routing.projects.items():
                try:
                    creds = self.keys.read(name)
                except KeyMissing:
                    out[name] = "no key stored. Uploads for this dataset are paused"
                    continue
                except KeyProblem as e:
                    out[name] = f"the key file can't be used ({e})"
                    continue
                status = store.key_status(name) if store is not None else None
                text = "not checked yet" if status is None else STATUS_TEXT.get(status[0], status[0])
                if creds.client_id != (project.client_id or project.name):
                    text += f" ({_ending(creds.client_id)})"
                out[name] = text
        finally:
            if store is not None:
                store.close()
        return out

    # ---- asking ----

    def _pick(self, routing: Routing, verb: str) -> Project:
        names = list(routing.projects)
        self.c.say("GRIP datasets on this Pi:")
        for i, name in enumerate(names, 1):
            self.c.say(f"  {i}. {routing.projects[name].label}")
        for _ in range(3):
            answer = self.c.ask(f"Which dataset do you want to {verb}? Type its number (or press Enter to stop): ")
            answer = answer.strip()
            if not answer:
                raise Cancelled()
            for project in routing.projects.values():
                if answer in (project.label, project.short):
                    return project
            if answer.isdigit() and 1 <= int(answer) <= len(names):
                return routing.projects[names[int(answer) - 1]]
            for project in routing.projects.values():
                if answer == project.name:
                    return project
            self.c.say(f"  There's no dataset {answer!r}. Type a number from 1 to {len(names)}.")
        raise Cancelled()

    def _ask_client_id(self) -> str:
        for _ in range(3):
            value = self.c.ask("Client ID: ").strip()
            if not value:
                raise Cancelled()
            if CLIENT_ID.fullmatch(value):
                return value
            self.c.say("  That doesn't look like a client ID (it has a space or an unusual character, or is too "
                       "long). Paste only the client ID.")
        raise Cancelled()

    def _ask_display_name(self, routing: Routing, name: str, client_id: str) -> str | None:
        """The name the Upload Monitor shows for the dataset, or None to show its client ID."""
        for _ in range(3):
            value = self.c.ask(f"Name to show on the Upload Monitor, such as the study's name. Press Enter to show "
                               f"the client ID ({client_id}): ").strip()
            if not value or value == client_id:
                problem = name_clash(client_id, name, routing.projects)
                if problem is None:
                    return None
                self.c.say(f"  {problem[0].upper()}{problem[1:]}. Type a name for this one.")
                continue
            problem = display_name_problem(value, name, routing.projects)
            if problem is None:
                return value
            self.c.say(f"  That name can't be used: {problem}.")
        raise Cancelled()

    def _ask_secret(self) -> str:
        for _ in range(3):
            value = self.c.ask_hidden("Client secret (it stays hidden as you type or paste it): ").strip()
            if not value:
                raise Cancelled()
            if _SECRET.fullmatch(value):
                return value
            self.c.say("  That doesn't look like a secret (it has a space, a line break or an unusual character, "
                       "or is too long). Paste only the secret.")
        raise Cancelled()

    def _login(self, text: str, routing: Routing, own: str | None) -> str:
        """A typed login, checked: lower case, the part after the last '/', and not another dataset's."""
        typed = text.strip()
        login = login_from_operators_name(typed) if "/" in typed else typed.lower()
        if not login or not is_login(login):
            raise Stop(f"{typed!r} can't be a scanner login. A login uses lower case letters, digits, '.', "
                       "'-' and '_'. Nothing was changed.")
        other = routing.project_for_login(login)
        if other is not None and other.name != own:
            raise Stop(f"The login {login} is already used by the dataset {other.label}. A login can belong to "
                       "only one dataset. Nothing was changed.")
        return login

    def _ask_logins(self, routing: Routing, own: str | None = None) -> list[str]:
        self.c.say("The scanner login is the part of the operator name after the last /, such as study_one in "
                   "site_a/study_one.")
        first = self.c.ask("Scanner login: ").strip()
        if not first:
            raise Cancelled()
        logins = [self._login(first, routing, own)]
        while True:
            more = self.c.ask("Another login for this dataset? Type it, or press Enter if there are no more: ")
            if not more.strip():
                return logins
            login = self._login(more, routing, own)
            if login not in logins:
                logins.append(login)

    def _check(self, project: Project, creds: Credentials, kept: str) -> None:
        self.c.say("Checking the key with GRIP ...")
        try:
            self.check(project, creds, self.site.upload.timeout_s)
        except KeyRejected as e:
            raise Stop(f"GRIP refused this key (HTTP {e.status}). Nothing was saved. {kept}\nCheck that the client "
                       "ID and secret were copied in full, then try again.") from None
        except (GripError, KeyProblem) as e:
            raise Stop(f"GRIP couldn't be reached to check the key ({e}). Nothing was saved. {kept}\nCheck the "
                       "Pi's connection with: hyperwheel doctor\nThen try again.") from None
        self.c.say("GRIP accepted the key.")

    def _restarted(self) -> int:
        try:
            with _uninterrupted():
                said = self.restart()
            self.c.say(said)
        except Exception as e:  # noqa: BLE001 - the change is saved, say so plainly
            self.c.say(f"Hyperwheel couldn't be restarted ({e}), so it uses the change only when it next starts. "
                       "Ask your Hyperwheel admin.")
            return 1
        return 0

    # ---- the commands ----

    def list(self) -> int:
        routing = self.routing()
        if not routing.projects:
            self.c.say("There are no GRIP datasets on this Pi yet. To add one, type: hyperwheel datasets add")
            return 0
        known = self.describe(routing)
        from . import qc
        with_qc = qc.load_settings()
        self.c.say("GRIP datasets on this Pi:")
        for name, project in routing.projects.items():
            self.c.say(f"  {project.label}")
            self.c.say(f"    Scanner login{'s' if len(project.logins) != 1 else ''}: {', '.join(project.logins)}")
            self.c.say(f"    Key: {known[name]}")
            d = with_qc.get(name)
            self.c.say(f"    QC: on, form {d.form}, one per {d.level}" if d else "    QC: off")
        self.c.say("Scans from any other login are deleted on this Pi, never uploaded.")
        return 0

    def add(self) -> int:
        routing = self.routing()
        self.c.say("Add a GRIP dataset. You need its client ID and secret from GRIP, and the scanner login whose "
                   "scans go to it.")
        client_id = self._ask_client_id()
        owner = self._client_ids(routing).get(client_id)
        if owner is not None or client_id in {p.client_id or p.name for p in routing.projects.values()}:
            raise Stop(f"{client_id} is already a dataset on this Pi. To change its logins or key, type: "
                       "hyperwheel datasets change")
        logins = self._ask_logins(routing)
        display = self._ask_display_name(routing, safe_name(client_id, self._names_in_use(routing)), client_id)
        creds = Credentials(client_id, self._ask_secret())
        name = safe_name(client_id, self._names_in_use(routing))
        project = Project(name, tuple(logins), self.site.grip.api_base_url, self.site.grip.token_url,
                          client_id=client_id)
        self._check(project, creds, "The dataset wasn't added.")
        with self._no_update(), _uninterrupted():
            projects = self._raw()
            name = safe_name(client_id, self._names_in_use(self.routing()))  # again: another add may have run
            projects[name] = {"client_id": client_id, "logins": logins}
            try:
                self.keys.write(name, creds)
            except OSError as e:
                raise Stop(f"The key works, but it couldn't be saved ({e.strerror}). The dataset wasn't "
                           "added.") from None
            try:
                self._write(projects)
            except Stop:
                self.keys.path(name).unlink(missing_ok=True)
                raise
            named = self._name_saved(name, display)  # written even with no name: one left by a removed dataset goes
            code = self._restarted()  # saved and restarted with nothing able to come between
        added = Project(name, tuple(logins), "", "", client_id=client_id, display_name=display if named else None)
        self.c.say(f"Added {added.label}, for scans from {', '.join(logins)}.")
        self.c.say("In a minute, check its key shows as working with: hyperwheel datasets list")
        return code

    def change(self) -> int:
        routing = self.routing()
        if not routing.projects:
            raise Stop("There are no GRIP datasets on this Pi yet. To add one, type: hyperwheel datasets add")
        project = self._pick(routing, "change")
        self.c.say(f"Dataset: {project.label}. Scanner logins now: {', '.join(project.logins)}")
        self.c.say("  1. Change its scanner logins")
        self.c.say("  2. Replace its key")
        self.c.say(f"  3. Change the name the Upload Monitor shows (now {project.short})")
        answer = self.c.ask("Type 1, 2 or 3 (or press Enter to stop): ").strip()
        if answer == "1":
            return self._change_logins(routing, project)
        if answer == "2":
            return self._replace_key(project)
        if answer == "3":
            return self._change_name(routing, project)
        raise Cancelled()

    def _change_logins(self, routing: Routing, project: Project) -> int:
        self.c.say("Type all of its logins, the ones it keeps and any new ones. Logins you leave out stop going "
                   "to it, and their scans are then deleted on this Pi, never uploaded.")
        logins = self._ask_logins(routing, own=project.name)
        if logins == list(project.logins):
            self.c.say("Those are its logins already. Nothing was changed.")
            return 0
        dropped = [x for x in project.logins if x not in logins]
        store = self._open_for_change()
        try:
            if dropped and self._arriving(store, project, only=tuple(dropped)):
                raise Stop(f"Images are still arriving from the scanner for {', '.join(dropped)}. Nothing was "
                           "changed. Try again once the Upload Monitor no longer says it's receiving images.")
        finally:
            self._close(store)
        with self._no_update(), _uninterrupted():
            projects = self._raw()
            if project.name not in projects:
                raise Stop(f"{project.label} was changed meanwhile. Nothing was saved. Try again.")
            projects[project.name] = {**projects[project.name], "logins": logins}
            self._write(projects)
            code = self._restarted()  # saved and restarted with nothing able to come between
        self.c.say(f"{project.label} now takes scans from {', '.join(logins)}. Sessions already on this Pi stay "
                   "with the dataset they went to."
                   + (f" New scans from {', '.join(dropped)} are deleted on this Pi, not uploaded." if dropped else ""))
        return code

    def _name_saved(self, name: str, display: str | None) -> bool:
        """Save a display name. A failure only means the client ID is shown, so it's said, not raised."""
        try:
            self._write_name(name, display)
            return True
        except Stop:
            self.c.say("The name couldn't be saved, so the Upload Monitor shows the client ID. To try again, type: "
                       "hyperwheel datasets change")
            return False

    def _change_name(self, routing: Routing, project: Project) -> int:
        ident = project.client_id or project.name
        display = self._ask_display_name(routing, project.name, ident)
        with _uninterrupted():
            fresh = self.routing()
            if project.name not in fresh.projects:
                raise Stop(f"{project.label} was changed meanwhile. Nothing was saved. Try again.")
            clash = name_clash(display or ident, project.name, fresh.projects)
            if clash:
                raise Stop(f"That name can't be used: {clash}. Nothing was saved.")
            self._write_name(project.name, display)
            self.restart_dashboard()  # the Upload Monitor reads the names when it starts
        renamed = Project(project.name, (), "", "", client_id=project.client_id, display_name=display)
        self.c.say(f"The Upload Monitor now shows {renamed.short} for this dataset. Messages about its key show "
                   f"{renamed.label}.")
        return 0

    def _replace_key(self, project: Project) -> int:
        self.c.say(f"Replace the key for {project.label}. You need its client ID and secret from GRIP.")
        client_id = self._ask_client_id()
        try:
            stored = self.keys.read(project.name).client_id
        except KeyProblem:
            stored = None
        routing = self.routing()
        owner = self._client_ids(routing).get(client_id)
        if owner is not None and owner != project.name:
            raise Stop(f"That client ID is the dataset {routing.label(owner)}'s. Each client ID is its own dataset. "
                       "Nothing was changed.")
        before = project.client_id or stored
        if before and client_id != before:
            # A new key from GRIP with another client ID for the same dataset: the dataset takes it as its name, and
            # its waiting files stay and go up with the new key.
            self.c.say(f"This key has another client ID. The dataset's client ID changes from {before} to "
                       f"{client_id}. Its files waiting on this Pi stay, and go up with the new key.")
            if self.c.ask(f"To use {client_id} for this dataset, type yes: ").strip().lower() != "yes":
                raise Cancelled()
        projects = None
        if client_id != project.client_id:  # the dataset's name follows its client ID
            projects = self._raw()
            projects[project.name] = {**projects[project.name], "client_id": client_id}
            self._write(projects, check_only=True)  # before the key is saved, so both change or neither
        creds = Credentials(client_id, self._ask_secret())
        try:
            old = self.keys.read(project.name)
        except KeyProblem:
            old = None
        kept = "The key already stored is unchanged." if old is not None else "It still has no key."
        self._check(project, creds, kept)
        if old == creds and project.client_id:
            self.c.say("It's the key already stored, so nothing needed to change.")
            return 0
        with self._no_update(), _uninterrupted():
            if project.name not in self._raw():
                raise Stop(f"{project.label} was changed meanwhile. Nothing was saved. Try again.")
            if projects is not None:  # read again: another command may have changed it meanwhile
                projects = self._raw()
                if project.name not in projects:
                    raise Stop(f"{project.label} was changed meanwhile. Nothing was saved. Try again.")
                projects[project.name] = {**projects[project.name], "client_id": client_id}
                self._write(projects, check_only=True)
            try:
                self.keys.write(project.name, creds)
            except OSError as e:
                raise Stop(f"The key works, but it couldn't be saved ({e.strerror}). {kept}") from None
            if projects is not None:
                try:
                    self._write(projects)
                except Stop:
                    if old is not None:
                        self.keys.write(project.name, old)
                    else:
                        self.keys.path(project.name).unlink(missing_ok=True)
                    raise
            code = self._restarted()  # saved and restarted with nothing able to come between
        self.c.say(f"Saved the new key for {client_id}.")
        self.c.say("In a minute, check it shows as working with: hyperwheel datasets list")
        return code

    def remove(self) -> int:
        routing = self.routing()
        if not routing.projects:
            raise Stop("There are no GRIP datasets on this Pi, so there's none to remove.")
        project = self._pick(routing, "remove")
        label, logins = project.label, ", ".join(project.logins)
        if not self.service_active():
            raise Stop("Hyperwheel isn't running, so this Pi may have scans it hasn't looked at yet. Nothing was "
                       "changed. Ask your Hyperwheel admin.")
        # Counted with the upload service running, so nothing pauses while the questions wait for an answer.
        arriving, drop, archive, not_on_grip, on_scanner = self._look(project)
        unchecked = self._raw_unknown(project, drop, archive)
        if arriving:
            raise Stop(f"Images are still arriving from the scanner for {label}. Nothing was changed. Try again "
                       "once the Upload Monitor no longer says it's receiving images.")
        self.c.say(f"Removing {label} deletes its GRIP key from this Pi. Scans from {logins} will then be deleted "
                   "on this Pi, not uploaded, and RRDF of its sessions not fetched yet stays on the scanner. "
                   "What's already on GRIP stays there.")
        if self.c.ask(f"To remove it, type its name ({project.short}): ").strip() not in (project.short, label):
            raise Cancelled()
        # Only a session on its way up with all its files on GRIP is cleared without asking. Any other may have
        # images in Orthanc that were never staged (held, or back to receiving).
        asked = [(s, m) for s, m in drop if m or s.state in _MAY_HAVE_UNSTAGED]
        if asked:
            k, n = len(asked), len(not_on_grip)
            self.c.say(f"{k} session{'s' if k != 1 else ''} of {label} {'are' if k != 1 else 'is'} not all on GRIP "
                       f"yet ({n} file{'s' if n != 1 else ''} on this Pi not uploaded"
                       + (", and some held or still receiving, whose images may not all be counted" if
                          any(s.state in _MAY_HAVE_UNSTAGED for s, _ in asked) else "")
                       + f"). If you go on, {'they are' if k != 1 else 'it is'} deleted on this Pi and in Orthanc, "
                       "and what isn't uploaded never reaches GRIP.")
            if self.c.ask("To delete them, type delete them: ").strip().lower() != "delete them":
                raise Cancelled()
        if unchecked and not on_scanner:
            self.c.say(f"The Pi hasn't been able to check the scanner for RRDF of {unchecked} of its "
                       f"sessions yet. If you go on, any RRDF still on the "
                       "scanner for them is never fetched or uploaded. The scanner keeps it.")
            if self.c.ask("To go on without it, type go on: ").strip().lower() != "go on":
                raise Cancelled()
        if on_scanner:
            self.c.say(f"{on_scanner} RRDF file{'s' if on_scanner != 1 else ''} of its sessions "
                       f"{'are' if on_scanner != 1 else 'is'} still on the scanner, not fetched yet. If you go on, "
                       f"{'they are' if on_scanner != 1 else 'it is'} never fetched or uploaded. The scanner keeps "
                       f"{'them' if on_scanner != 1 else 'it'}.")
            if self.c.ask("To go on without it, type go on: ").strip().lower() != "go on":
                raise Cancelled()

        # From here nothing waits for a person: stop the upload service, count again, then clear. A hang-up
        # (a closed terminal) can't cut it short and leave the service stopped.
        with self._no_update():
            return self._clear(project, (frozenset(s.id for s, _ in drop), not_on_grip, on_scanner))

    def _clear(self, project: Project, agreed: tuple[frozenset, frozenset, int]) -> int:
        old_handlers = _ignore_interruptions()
        was_running = self.service_active()
        try:
            try:
                try:
                    self.service_stop()
                except Exception:  # noqa: BLE001
                    raise Stop("Hyperwheel couldn't be stopped to clear the dataset, so nothing was changed. Ask "
                               "your Hyperwheel admin.") from None
                return self._remove(project, agreed)
            finally:
                self._start_again(was_running)
        finally:
            for s, handler in old_handlers.items():
                signal.signal(s, handler)

    def _start_again(self, was_running: bool) -> None:
        problems = []
        if was_running:
            try:
                self.service_start()
            except Exception:  # noqa: BLE001
                problems.append("Hyperwheel")
        try:
            self.restart_dashboard()
        except Exception:  # noqa: BLE001
            problems.append("the Upload Monitor")
        if problems:
            self.c.say(f"{' and '.join(problems)} couldn't be started again. Restart the Pi, or ask your Hyperwheel "
                       "admin.")

    def _look(self, project: Project, store: Store | None = None):
        """What removing this dataset would touch: whether images are still arriving for it, the sessions to drop
        (with how many of their files aren't on GRIP), the sessions to stop watching, and the files not on GRIP."""
        own = store is None
        store = store or self._open_for_change()
        try:
            arriving = self._arriving(store, project)
            drop, archive, not_on_grip, on_scanner = self._sessions(store, project.name)
            return arriving, drop, archive, not_on_grip, on_scanner
        finally:
            if own:
                self._close(store)

    def _arriving(self, store: Store | None, project: Project, only: tuple[str, ...] | None = None) -> bool:
        """A session of this dataset still receiving images, or not yet routed but from one of its logins. With
        ``only``, just sessions from those logins."""
        if store is None:
            return False
        now = self.clock()
        for study in store.studies(states=("receiving", "stable", "unrouted")):
            if study.state == "unrouted" and study.stable_at is not None:
                continue  # waiting to be deleted, not arriving
            if now - study.updated_at > STUCK_S:
                continue  # nothing new for an hour: not arriving any more, whatever Orthanc forgot to say
            login = login_from_operators_name(study.operators_name)
            if only is not None and login not in only:
                continue
            if study.project == project.name:
                return True
            if study.project is None and login in project.logins:
                return True
        return False

    def _remove(self, project: Project, agreed: tuple[frozenset, frozenset, int]) -> int:
        """Clear the dataset with the upload service stopped. Its sessions go first, then its routing entry, then
        its key: stopped part-way (a fault, a power cut), the dataset is still there and remove can be run again
        to finish."""
        label = project.label
        store = self._open_for_change()
        try:
            arriving, drop, archive, not_on_grip, on_scanner = self._look(project, store)
            sessions = frozenset(s.id for s, _ in drop)
            if arriving or not sessions <= agreed[0] or not not_on_grip <= agreed[1] or on_scanner > agreed[2]:
                raise Stop(f"More arrived for {label} while you answered. Nothing was changed. Run "
                           "hyperwheel datasets remove again.")
            try:
                for study, _ in drop:
                    self._drop_one(store, study, project.name)
                for study in archive:  # after the drops: stopped part-way, these are still watched
                    # No dataset any more: sent again, it goes wherever its login goes then (if anywhere).
                    store.move_study(study.id, "archived", project=None, patient_id=None, patient_name=None,
                                     patient_sex=None, patient_birth_date=None)
                for study in store.studies(states=("archived", "purged", "unrouted")):
                    if study.project == project.name:  # sent again, it goes wherever its login goes then
                        # Its Patient ID, kept for "hyperwheel uploads report", goes with its dataset.
                        store.update_study(study.id, project=None, patient_id=None)
                store.forget_project(project.name)
            except Exception as e:  # noqa: BLE001 - say exactly what was and wasn't done
                raise Stop(f"Removing {label} stopped part-way ({type(e).__name__}). The dataset is still on this "
                           "Pi, and the files not cleared are kept. To finish, type: hyperwheel datasets remove") \
                    from None
            projects = self._raw()
            projects.pop(project.name, None)
            self._forget_qc(project)  # before the dataset goes: stopped here, remove can still be run again to finish
            try:
                self._write(projects)
            except Stop:
                raise Stop(f"{label}'s sessions were cleared, but the dataset couldn't be taken off this Pi. To "
                           "finish, type: hyperwheel datasets remove") from None
            self.keys.path(project.name).unlink(missing_ok=True)
        finally:
            self._close(store)
        folder = self.site.staging_dir / project.name
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()
        self.c.say(f"Removed {label}." + (f" {len(drop)} session{'s were' if len(drop) != 1 else ' was'} deleted "
                                          "on this Pi." if drop else ""))
        self.c.say("To see the datasets left, type: hyperwheel datasets list")
        return 0

    def _forget_qc(self, project: Project) -> None:
        """Its QC password and settings go with it. The QC page restarts, so nobody stays signed in to it."""
        from . import qc
        try:
            if qc.forget_dataset(project.name, self.qc_settings, self.qc_passwords):
                self.restart_qc_page()
        except OSError as e:
            raise Stop(f"{project.label}'s sessions were cleared, but its QC settings couldn't be ({e.strerror or e}). "
                       "The dataset is still on this Pi. To finish, type: hyperwheel datasets remove") from None

    def _raw_unknown(self, project: Project, drop: list, archive: list) -> int:
        """How many of its sessions the Pi hasn't checked the scanner for raw data yet: none checked, or the
        raw-data fetch failing just now (so even a checked session may have more to come)."""
        if not self.site.rrdf.enabled:
            return 0
        sessions = [s for s, _ in drop] + list(archive)
        store = self._store()
        failing = False
        if store is not None:
            try:
                failing = any(f.code in ("RAW_PULL_FAILING", "RAW_LOGIN_REFUSED") for f in store.open_flags())
            finally:
                store.close()
        return len(sessions) if failing else len([s for s in sessions if rawpull.listing_due(s)])

    def _open_for_change(self) -> Store | None:
        """The state store, to change. A store that exists but can't be opened stops the command: what's waiting
        can't be known then, so nothing may be removed."""
        if not self.site.state_db.exists():
            return None
        self._db_owner = self.site.state_db.stat()
        try:
            return Store(self.site.state_db)
        except Exception as e:  # noqa: BLE001
            raise Stop(f"This Pi's record of its sessions can't be read ({type(e).__name__}), so it can't tell "
                       "what's still waiting to upload. Nothing was changed. Ask your Hyperwheel admin.") from None

    def _close(self, store: Store | None) -> None:
        if store is None:
            return
        store.close()
        # The state store belongs to the upload service's account: anything sqlite left beside it must too.
        for extra in (self.site.state_db.with_name(self.site.state_db.name + s) for s in ("-wal", "-shm")):
            if extra.exists() and os.geteuid() == 0:
                os.chown(extra, self._db_owner.st_uid, self._db_owner.st_gid)

    @staticmethod
    def _sessions(store: Store | None, name: str) -> tuple[list, list, frozenset, int]:
        """The dataset's sessions: those to drop (with how many of their files aren't on GRIP), those to stop
        watching (all their files on GRIP), how many files on the Pi aren't on GRIP, and how many raw files are
        still on the scanner (listed, not fetched yet)."""
        if store is None:
            return [], [], frozenset(), 0
        drop, archive, total, on_scanner = [], [], set(), 0
        listed = store.files(kind="rrdf", states=("seen",))  # on the scanner: no session until fetched
        for study in store.studies():
            if study.project != name or study.state in ("unrouted", "purged", "archived"):
                continue
            folder = f"rrdf_{study.study_date}_{(study.study_time or '')[:6]}"
            files = store.files(study.id)
            on_scanner += len([f for f in listed if f.scanner_folder == folder or f.study_id == study.id])
            not_done = {f.id for f in files if f.state not in (*DONE_FILE_STATES, "seen")}
            missing = len(not_done)
            if study.state == "uploaded" and not missing:
                archive.append(study)
            else:
                drop.append((study, missing))
                total |= not_done
        return drop, archive, frozenset(total), on_scanner

    def _drop_one(self, store: Store, study, name: str) -> None:
        """Delete a dropped session on this Pi: its records first, then its local copies, and only copies inside
        the dataset's own staging folder (a path in the state store is never trusted further than that)."""
        base = self.site.staging_dir / name
        paths = store.drop_study(study.id)
        if base.is_symlink() or not base.is_dir():
            return  # nothing of ours to delete there, and never through a link
        own = base.resolve()
        for path in paths:
            target = Path(path)
            if not target.is_symlink() and target.resolve().is_relative_to(own):
                target.unlink(missing_ok=True)
        if is_uid(study.study_uid) and not (base / study.study_uid).is_symlink():
            shutil.rmtree(base / study.study_uid, ignore_errors=True)


_UPDATING = ("An update is being installed just now, or another hyperwheel datasets command is saving. Nothing "
             "was changed. Try again in a few minutes.")


def _held(lock: Path) -> bool:
    """Whether someone holds this lock just now (it isn't taken)."""
    try:
        with open(lock, "r") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(f, fcntl.LOCK_UN)
            return False
    except OSError:
        return False


_INTERRUPTIONS = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM, signal.SIGTSTP)


def _ignore_interruptions() -> dict:
    """A closed terminal, Ctrl-C, a stop signal or Ctrl-Z can't cut a change short. Returns what to put back."""
    return {s: signal.signal(s, signal.SIG_IGN) for s in _INTERRUPTIONS}


@contextmanager
def _uninterrupted():
    old = _ignore_interruptions()
    try:
        yield
    finally:
        for s, handler in old.items():
            signal.signal(s, handler)


@contextmanager
def _no_update(lock: Path):
    """Hold the updater's install lock for the moment datasets change, so no release installs or rolls back
    meanwhile. The updater holds it only while it installs and checks a release (minutes), not while it waits
    for the Pi to be idle, and this holds it only after every question is answered."""
    if not lock.parent.is_dir():
        yield
        return
    with open(lock, "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Stop(_UPDATING) from None
        yield


USAGE = "Usage: hyperwheel datasets list | add | change | remove"


def main(site: SiteConfig, args: list[str], routing_path: Path = ROUTING, **kw) -> int:
    action = args[0] if len(args) == 1 else None
    run = Datasets(site, routing_path, **kw)
    if action not in ("list", "add", "change", "remove"):
        run.c.say(USAGE)
        return 2
    if not run.is_root():
        run.c.say(f"'hyperwheel datasets {action}' needs administrator rights. Run it as root.")
        return 2
    try:
        return getattr(run, action)()
    except Stop as e:
        for line in str(e).splitlines():
            run.c.say(line)
        return 1
    except (Cancelled, EOFError, KeyboardInterrupt):
        run.c.say("")
        run.c.say("Stopped. Nothing was changed.")
        return 1


__all__ = ["Console", "Datasets", "check_with_grip", "main", "restart_service", "safe_name"]
