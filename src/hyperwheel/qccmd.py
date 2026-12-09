"""``hyperwheel qc setup``: turn visual QC on or off for a dataset, pick its form, and set its QC password.
``hyperwheel qc reviewers add|remove|list [dataset]``: the reviewers a dataset's QC page offers by name.
``hyperwheel qc report [dataset]``: every QC form sent for a dataset, as the form parser's CSV, on the screen
(``> file.csv`` saves it).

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

from . import passwords, qc, qccsv
from .config import Routing, SiteConfig, load_routing
from .datasetscmd import QC_PAGE, ROUTING, Cancelled, Console, erased, restart_service
from .installer import write_durably
from .viewer import SystemHashes

MIN_PASSWORD = 10
MAX_PASSWORD = 128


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


USAGE = """Usage:
  hyperwheel qc setup
  hyperwheel qc reviewers list [dataset]
  hyperwheel qc reviewers add [dataset]
  hyperwheel qc reviewers remove [dataset]
  hyperwheel qc report [dataset]"""


@dataclass
class Reviewers:
    """A dataset's reviewers: the names its QC page offers, each with an optional email that goes with the forms."""
    site: SiteConfig
    routing_path: Path = ROUTING
    settings_path: Path = qc.SETTINGS
    reviewers_path: Path = qc.REVIEWERS
    console: Console = field(default_factory=Console)
    restart: Callable[[], None] = lambda: subprocess.run(["systemctl", "try-restart", QC_PAGE], capture_output=True)
    is_root: Callable[[], bool] = lambda: os.geteuid() == 0

    def _dataset(self, given: str | None) -> tuple[str, str] | None:
        """The dataset with QC on that ``given`` names (its name on the Pi or its GRIP client ID), or the one picked."""
        routing = load_routing(self.routing_path, grip=self.site.grip, test_mode=self.site.test_mode)
        on = [n for n in routing.projects if n in qc.load_settings(self.settings_path)]
        c = self.console
        if not on:
            c.say("No dataset on this Pi has QC on. To turn it on, type: hyperwheel qc setup")
            return None
        if given is not None:
            for n in on:
                if given in (n, routing.projects[n].client_id):
                    return n, routing.projects[n].label
            c.say(f"No dataset with QC on this Pi is called {given!r}. These have QC on:")
            for n in on:
                c.say(f"  {routing.projects[n].client_id or n}")
            return None
        if len(on) == 1:
            return on[0], routing.projects[on[0]].label
        setup = QcSetup(self.site, self.routing_path, console=c)
        n = on[setup._choose("Which dataset", [routing.projects[n].label for n in on])]
        return n, routing.projects[n].label

    def _save(self, everyone: dict[str, list[qc.Reviewer]]) -> None:
        self.reviewers_path.parent.mkdir(parents=True, exist_ok=True)
        write_durably(self.reviewers_path, qc.reviewers_text(everyone), 0o600)
        self.restart()

    def run(self, action: str, given: str | None) -> int:
        c = self.console
        if not self.is_root():
            c.say(f"'hyperwheel qc reviewers {action}' needs administrator rights. Run it as root.")
            return 2
        try:
            picked = self._dataset(given)
            if picked is None:
                return 1
            name, label = picked
            everyone = qc.load_reviewers(self.reviewers_path)
            people = everyone.get(name, [])
            if action == "list":
                if not people:
                    c.say(f"{label} has no reviewers yet, so its QC page asks reviewers to type their name.")
                    c.say("To add one, type: hyperwheel qc reviewers add")
                for r in people:
                    c.say(f"  {r.name}" + (f"  <{r.email}>" if r.email else ""))
                return 0
            if action == "add":
                who = " ".join(c.ask("Reviewer's name, as it should appear on the QC forms: ").split())
                if not qc.good_name(who):
                    c.say(f"Use 1 to {qc.MAX_REVIEWER} letters, digits, spaces or punctuation. Nothing was changed.")
                    return 1
                if any(r.name == who for r in people):
                    c.say(f"{who} is already a reviewer of {label}. Nothing was changed.")
                    return 1
                email = c.ask("Their email, or Enter to leave it out: ").strip() or None
                if email is not None and not qc.good_email(email):
                    c.say("That isn't an email address. Nothing was changed.")
                    return 1
                everyone[name] = [*people, qc.Reviewer(who, email)]
                self._save(everyone)
                c.say(f"Saved. {who} is a reviewer of {label}. The QC page restarted, so reviewers sign in again.")
                return 0
            if not people:
                c.say(f"{label} has no reviewers to remove.")
                return 1
            setup = QcSetup(self.site, self.routing_path, console=c)
            gone = people[setup._choose("Which reviewer to remove", [
                r.name + (f" <{r.email}>" if r.email else "") for r in people])]
            everyone[name] = [r for r in people if r is not gone]
            self._save(everyone)
            c.say(f"Removed {gone.name} from {label}'s reviewers. Forms they sent are kept. The QC page restarted, "
                  "so reviewers sign in again.")
            return 0
        except (Cancelled, EOFError, KeyboardInterrupt):
            c.say("")
            c.say("Stopped. Nothing was changed.")
            return 1


def report(site: SiteConfig, given: str | None, routing_path: Path = ROUTING, settings_path: Path = qc.SETTINGS,
           out=None) -> int:
    """The dataset's QC report on the screen, nothing else, so ``> file.csv`` saves just the CSV."""
    import sys
    from .state import Store
    out = out or sys.stdout
    # Questions and messages go to the screen (stderr), never into the saved file.
    screen = Console(say=lambda text: print(text, file=sys.stderr),
                     ask=lambda prompt: (print(prompt, end="", file=sys.stderr, flush=True), erased(input()))[1])
    try:
        picked = Reviewers(site, routing_path, settings_path=settings_path, console=screen)._dataset(given)
    except (Cancelled, EOFError, KeyboardInterrupt):
        print("\nStopped.", file=sys.stderr)
        return 1
    if picked is None:
        return 1
    store = Store(site.state_db, readonly=True)
    try:
        bodies = [json.loads(b) for b in store.qc_report(picked[0])]
    finally:
        store.close()
    out.write(qccsv.table(bodies))
    return 0


def main(site: SiteConfig, args: list[str], routing_path: Path = ROUTING) -> int:
    if args == ["setup"]:
        return QcSetup(site, routing_path).run()
    if len(args) in (2, 3) and args[0] == "reviewers" and args[1] in ("list", "add", "remove"):
        return Reviewers(site, routing_path).run(args[1], args[2] if len(args) == 3 else None)
    if len(args) in (1, 2) and args[0] == "report":
        if os.geteuid() != 0:
            print("'hyperwheel qc report' needs administrator rights. Run it as root.")
            return 2
        return report(site, args[1] if len(args) == 2 else None, routing_path)
    print(USAGE)
    return 2
