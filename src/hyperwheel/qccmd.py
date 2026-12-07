"""``hyperwheel qc setup``: turn visual QC on or off for a dataset, pick its form, and set its QC password.

Runs as root (data managers type it without sudo, see ``cli``). The form is one of the files in
``/etc/hyperwheel/qc-forms/``, with one form per session or one per series. The password is typed twice, hidden,
and stored only as a hash (``qc.PASSWORDS``, root-only). It must differ from every other dataset's, because the QC
page's sign-in asks only for the password. Nothing typed goes into a history. After a change, Hyperwheel and the QC
page restart to use it.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import passwords, qc
from .config import Routing, SiteConfig, load_routing
from .datasetscmd import ROUTING, Cancelled, Console, restart_service
from .installer import write_durably
from .viewer import SystemHashes

MIN_PASSWORD = 10
MAX_PASSWORD = 128
QC_PAGE = "hyperwheel-qc.service"


def restart_all() -> str:
    said = restart_service("QC settings")
    subprocess.run(["systemctl", "try-restart", QC_PAGE], capture_output=True)
    return said + " The QC page restarted too, so reviewers sign in again."


@dataclass
class QcSetup:
    site: SiteConfig
    routing_path: Path = ROUTING
    settings_path: Path = qc.SETTINGS
    passwords_path: Path = qc.PASSWORDS
    forms_dir: Path = qc.FORMS
    console: Console = field(default_factory=Console)
    restart: Callable[[], str] = restart_all
    is_root: Callable[[], bool] = lambda: os.geteuid() == 0

    def routing(self) -> Routing:
        return load_routing(self.routing_path, grip=self.site.grip, test_mode=self.site.test_mode)

    def _choose(self, question: str, options: list[str]) -> int:
        c = self.console
        for n, text in enumerate(options, 1):
            c.say(f"  {n}. {text}")
        for _ in range(3):
            answer = c.ask(f"{question} (1 to {len(options)}, or Enter to stop): ").strip()
            if not answer:
                raise Cancelled()
            if answer.isdigit() and 1 <= int(answer) <= len(options):
                return int(answer) - 1
            c.say(f"  Type a number from 1 to {len(options)}.")
        raise Cancelled()

    def _password(self, others: dict[str, str]) -> str:
        """A new QC password, typed twice. Never one another dataset uses: the password says which dataset."""
        c = self.console
        check = SystemHashes()
        for _ in range(3):
            first = c.ask_hidden(f"New QC password, at least {MIN_PASSWORD} characters (it stays hidden): ")
            if not first:
                raise Cancelled()
            if len(first) < MIN_PASSWORD or len(first) > MAX_PASSWORD or not first.isprintable():
                c.say(f"  Use {MIN_PASSWORD} to {MAX_PASSWORD} letters, digits, spaces or punctuation.")
                continue
            if c.ask_hidden("The same password again: ") != first:
                c.say("  The two don't match. Try again.")
                continue
            if any(check.matches(first, hashed) for hashed in others.values()):
                c.say("  Another dataset on this Pi already has that QC password. Choose a different one.")
                continue
            return first
        raise Cancelled()

    def _hashes(self) -> dict[str, str]:
        try:
            data = json.loads(self.passwords_path.read_text())
        except FileNotFoundError:
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, settings: dict[str, qc.QcDataset], hashes: dict[str, str]) -> None:
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        write_durably(self.passwords_path, json.dumps(hashes, indent=2) + "\n", 0o600)
        write_durably(self.settings_path, qc.settings_text(settings), 0o644)

    def run(self) -> int:
        c = self.console
        if not self.is_root():
            c.say("'hyperwheel qc setup' needs administrator rights. Run it as root.")
            return 2
        routing = self.routing()
        if not routing.projects:
            c.say("There are no GRIP datasets on this Pi yet. To add one, type: hyperwheel datasets add")
            return 1
        settings, hashes = qc.load_settings(self.settings_path), self._hashes()
        c.say("Visual QC: reviewers look at a dataset's sessions on the QC page and fill in its form. The Pi keeps "
              f"that dataset's DICOM for {qc.KEEP_DAYS} days for it.")
        c.say("")
        names = list(routing.projects)
        try:
            pick = names[self._choose("Which dataset", [
                f"{routing.projects[n].label}: " + (f"QC on, form {settings[n].form}, one per {settings[n].level}"
                                                    if n in settings else "QC off") for n in names])]
            label = routing.projects[pick].label
            if pick in settings:
                what = self._choose("What do you want to do", [
                    "Change its form", "Change its QC password", "Turn QC off"])
            else:
                what = 0
            if what == 2:
                settings.pop(pick)
                hashes.pop(pick, None)
                self._save(settings, hashes)
                c.say(f"QC is off for {label}. Images already kept for QC go when their {qc.KEEP_DAYS} days are up.")
                return self._restarted()
            if what == 0:
                forms = qc.forms_on_pi(self.forms_dir)
                if not forms:
                    c.say("There are no QC forms on this Pi. Ask your Hyperwheel admin to add one.")
                    return 1
                form = forms[self._choose("Which form", forms)]
                try:
                    qc.read_form(form, self.forms_dir)
                except qc.FormError as e:
                    c.say(f"That form can't be used: {e}. Nothing was changed. Ask your Hyperwheel admin.")
                    return 1
                level = qc.LEVELS[self._choose("How often is it filled in", [
                    "One form per session", "One form per series"])]
                settings[pick] = qc.QcDataset(form, level)
            if what == 1 or pick not in hashes:
                hashes[pick] = passwords.sha512_crypt(self._password({n: h for n, h in hashes.items() if n != pick}))
        except (Cancelled, EOFError, KeyboardInterrupt):
            c.say("")
            c.say("Stopped. Nothing was changed.")
            return 1
        self._save(settings, hashes)
        d = settings[pick]
        c.say(f"Saved. QC is on for {label}, form {d.form}, one per {d.level}.")
        c.say("Reviewers open https://192.168.99.1:8444/qc/ on the hotspot and sign in with the QC password.")
        return self._restarted()

    def _restarted(self) -> int:
        try:
            self.console.say(self.restart())
        except Exception as e:  # noqa: BLE001 - saved; say so plainly
            self.console.say(f"Hyperwheel couldn't be restarted ({e}), so it uses the change only when it next "
                             "starts. Ask your Hyperwheel admin.")
            return 1
        return 0


def main(site: SiteConfig, args: list[str], routing_path: Path = ROUTING) -> int:
    if args != ["setup"]:
        print("Usage: hyperwheel qc setup")
        return 2
    return QcSetup(site, routing_path).run()
