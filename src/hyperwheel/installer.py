"""Install a verified release on a Pi, offline. Run as root:

    python3 -m hyperwheel.installer <release-folder> [--signers FILE] [--site-setup DIR]
                                    [--service-user NAME] [--no-start] [--image]

The same steps are used to build the image (release 1 pre-loaded, with
``--image``) and, later, by the updater:

1. Check the release: signature and every file (``hyperwheel.release``).
2. The service account: created as a system account if missing. An existing
   account of that name that isn't a system account is never taken over.
3. Orthanc and its libraries from the release's ``.deb`` files, with apt shown
   no other source, and only if a version differs. The release's OS security
   updates (``OS_PACKAGES``) wait until the release has been accepted, then its
   updater installs them (``updater``). An image build, or a Pi's first
   release, installs them here: there's nothing to roll back to.
4. The release copied to ``/opt/hyperwheel/releases/<version>/`` (read-only),
   with a venv built offline from its wheels.
5. Orthanc's settings, the systemd units and the data-manager sudo rule
   (``/etc/sudoers.d/hyperwheel``, checked with ``visudo`` before it's put in
   place), which belong to the release.
6. Site settings and secrets in ``/etc/hyperwheel``: added from ``--site-setup``
   only where missing, never overwritten, reset, printed or logged. Releases
   before 0.1.17 had GRIP's address built in: a Pi whose ``site.toml`` has no
   ``[grip]`` gets the address its current release uses added to it, and
   nothing else in the file changes. If there's none to copy, the install
   stops before anything is switched.
7. ``current`` switched to the new release (``previous`` kept), services
   restarted, and a health check.

Nothing is downloaded. Paths are relative to ``--root`` (tests use a scratch folder).

With ``--image`` it runs inside the image being built, so nothing can be started,
and it leaves out what must differ on each Pi: Orthanc's login is made at first
boot (``firstboot``), and units are only enabled.
"""

from __future__ import annotations

import argparse
import ast
import grp
import json
import os
import pwd
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .release import Manifest, ReleaseError, verify_release

SERVICE_USER = "hyperwheel"
ORTHANC_USER = "orthanc"
DATA_MANAGER = "datamanager"

# What the data-manager account may run as root: exactly these command lines and nothing else
# (sudo allows no other arguments when a rule lists them). Setting a key or the scanner password
# asks for the data manager's own password; looking at the status doesn't. Until the Pi is set up,
# it may also run ``hyperwheel setup`` without a password (there's no admin yet to ask).
SETUP_DONE = "setup-done"
# The viewer's (OE2 over HTTPS) certificate and key, made once on each Pi. The key is root-only.
VIEWER_CERT = "/etc/hyperwheel/viewer/cert.pem"
VIEWER_KEY = "/etc/hyperwheel/viewer/key.pem"
VIEWER_NAMES = "IP:192.168.99.1,IP:127.0.0.1"
SETUP_PROGRESS = "setup.json"


def sudo_rule(set_up: bool = True) -> str:
    setup = "" if set_up else (f"# Only until this Pi is set up: setup removes this line.\n"
                               f"{DATA_MANAGER} ALL = (root) NOPASSWD: /usr/local/bin/hyperwheel setup\n")
    return f"""\
# Written by Hyperwheel (installer and setup), and written again by every release: changes made here are lost.
# The {DATA_MANAGER} account may run only these Hyperwheel commands as root, with exactly these words.
Cmnd_Alias HYPERWHEEL_LOOK = /usr/local/bin/hyperwheel status, /usr/local/bin/hyperwheel doctor, \\
    /usr/local/bin/hyperwheel datasets list, /usr/local/bin/hyperwheel update status, \\
    /usr/local/bin/hyperwheel qc reviewers list, /usr/local/bin/hyperwheel uploads report
Cmnd_Alias HYPERWHEEL_KEYS = /usr/local/bin/hyperwheel datasets add, /usr/local/bin/hyperwheel datasets change, \\
    /usr/local/bin/hyperwheel datasets remove, /usr/local/bin/hyperwheel scanner password, \\
    /usr/local/bin/hyperwheel qc setup, /usr/local/bin/hyperwheel qc reviewers add, \\
    /usr/local/bin/hyperwheel qc reviewers remove, /usr/local/bin/hyperwheel qc report
{DATA_MANAGER} ALL = (root) NOPASSWD: HYPERWHEEL_LOOK
{DATA_MANAGER} ALL = (root) HYPERWHEEL_KEYS
{setup}"""


SUDO_RULE = sudo_rule()

# The two sign-ins' group (see viewer.SharedFailures), and its folder in /run, made at each start of the Pi.
SIGNIN_GROUP = "hyperwheel-signin"
TMPFILES = "/etc/tmpfiles.d/hyperwheel.conf"
TMPFILES_TEXT = f"""# Written by Hyperwheel (each release). The sign-ins' shared count of wrong passwords.
d /run/hyperwheel-signin 2770 root {SIGNIN_GROUP} -
"""


def is_set_up(etc: Path) -> bool:
    """Set up by ``hyperwheel setup`` (its marker), or by hand before setup existed (site settings there,
    and setup never started on it). Only a Pi that isn't lets the data manager run setup."""
    if (etc / SETUP_DONE).exists():
        return True
    return (etc / "site.toml").exists() and not (etc / SETUP_PROGRESS).exists()


class InstallError(Exception):
    """The install stopped; the message says why. Nothing already working was changed."""


@dataclass(frozen=True)
class Layout:
    root: Path = Path("/")

    def p(self, path: str) -> Path:
        return self.root / path.lstrip("/")

    @property
    def opt(self) -> Path: return self.p("/opt/hyperwheel")
    @property
    def releases(self) -> Path: return self.opt / "releases"
    @property
    def current(self) -> Path: return self.opt / "current"
    @property
    def previous(self) -> Path: return self.opt / "previous"
    @property
    def etc(self) -> Path: return self.p("/etc/hyperwheel")
    @property
    def orthanc_conf(self) -> Path: return self.etc / "orthanc.d"
    @property
    def var(self) -> Path: return self.p("/var/lib/hyperwheel")
    @property
    def units(self) -> Path: return self.p("/etc/systemd/system")


def run_command(cmd: Sequence[str], env: dict[str, str] | None = None) -> str:
    out = subprocess.run(list(cmd), capture_output=True, text=True, env={**os.environ, **(env or {})})
    if out.returncode != 0:
        raise InstallError(f"{cmd[0]} failed (exit {out.returncode}): {out.stderr.strip()[-400:]}")
    return out.stdout


@dataclass
class Installer:
    release_dir: Path
    signers: Path
    layout: Layout = field(default_factory=Layout)
    service_user: str = SERVICE_USER
    site_setup: Path | None = None
    start: bool = True
    image: bool = False
    run: Callable[..., str] = run_command
    getpwnam: Callable[[str], pwd.struct_passwd] = pwd.getpwnam
    getgrnam: Callable[[str], grp.struct_group] = grp.getgrnam
    chown: Callable[[Path, str, str], None] = None  # type: ignore[assignment]
    say: Callable[[str], None] = print
    python: str = "/usr/bin/python3"

    def __post_init__(self):
        if self.chown is None:
            self.chown = lambda path, user, group: shutil.chown(path, user, group)

    # ---- the whole install ------------------------------------------------------------

    def install(self) -> Manifest:
        try:
            manifest, signer = verify_release(self.release_dir, self.signers)
        except ReleaseError as e:
            raise InstallError(f"the release can't be used: {e}") from None
        self.say(f"Release {manifest.version} ({manifest.channel}), signed by {signer}: checked.")
        self._grip_to_add()  # stops here, before anything changes, if GRIP's address can't be kept
        self.service_account()
        self.signin_group()
        self.debs()
        target = self.copy_release(manifest)
        self.venv(target, manifest)
        self.orthanc_settings(target)
        self.directories()
        configured = self.site_settings()
        self.units()
        self.sudo_rule()
        self.switch(target)
        self.restart(configured)
        return manifest

    # ---- 2. the service account ------------------------------------------------------

    def service_account(self) -> None:
        try:
            entry = self.getpwnam(self.service_user)
        except KeyError:
            self.run(["useradd", "--system", "--user-group", "--home-dir", "/var/lib/hyperwheel",
                      "--no-create-home", "--shell", "/usr/sbin/nologin", self.service_user])
            self.say(f"Service account {self.service_user}: created (system account, no login).")
            return
        if entry.pw_uid >= 1000 or not entry.pw_shell.endswith(("nologin", "/false")):
            raise InstallError(f"an account called {self.service_user} already exists and isn't a system account "
                               f"(UID {entry.pw_uid}, shell {entry.pw_shell}). It won't be taken over. "
                               "Use --service-user with another name on this Pi.")
        self.say(f"Service account {self.service_user}: already there.")

    def signin_group(self) -> None:
        """The group of the two sign-ins (Orthanc Explorer 2's and the QC page's), which share one count of wrong
        passwords in /run/hyperwheel-signin."""
        try:
            self.getgrnam(SIGNIN_GROUP)
        except KeyError:
            self.run(["groupadd", "--system", SIGNIN_GROUP])
            self.say(f"Group {SIGNIN_GROUP}: created (the sign-ins' shared count of wrong passwords).")

    # ---- 3. Orthanc and its libraries ---------------------------------------------------

    def debs(self) -> None:
        wanted, os_debs = plan_debs(self.release_dir / "debs", self.run)
        if self.image or not self.layout.current.is_symlink():
            wanted += os_debs  # an image, or a Pi's first release: nothing to roll back to, so they go in now
        elif os_debs:
            self.say(f"OS security updates: {len(os_debs)} package{'s' if len(os_debs) != 1 else ''} wait until this "
                     "release has been accepted. Its update check installs them then, and restarts the Pi.")
        if not wanted:
            self.say("Orthanc packages: already the release's versions.")
            return
        # A power cut during an earlier apt run leaves dpkg "interrupted", and apt then refuses everything.
        self.run(["dpkg", "--configure", "-a"], env={"DEBIAN_FRONTEND": "noninteractive"})
        with tempfile.TemporaryDirectory(prefix="hyperwheel-apt.") as scratch:
            self.run(["apt-get", "install", "-y", "-q", "--no-install-recommends", *apt_with_no_sources(Path(scratch)),
                      *wanted], env={"DEBIAN_FRONTEND": "noninteractive"})
        self.say(f"Orthanc packages: installed {len(wanted)} from the release (nothing downloaded).")

    # ---- 4. the release and its venv --------------------------------------------------

    def copy_release(self, manifest: Manifest) -> Path:
        target = self.layout.releases / manifest.version
        if target.exists():
            try:
                verify_release(target / "release", self.signers)
            except ReleaseError as e:
                raise InstallError(f"{target} exists but doesn't verify ({e}). Remove it to reinstall") from None
            self.say(f"Release folder {target}: already there and checked.")
            return target
        tmp = target.with_name(f".{manifest.version}.partial")
        if tmp.exists():
            shutil.rmtree(tmp)
        shutil.copytree(self.release_dir, tmp / "release", symlinks=False)
        for path in [tmp, *tmp.rglob("*")]:
            if path.is_dir():
                path.chmod(0o755)
            else:
                path.chmod(0o644 if not path.name.endswith(".so") else 0o755)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp.rename(target)
        self.say(f"Release folder {target}: copied.")
        return target

    def venv(self, target: Path, manifest: Manifest) -> None:
        venv = target / "venv"
        if (venv / "bin" / "hyperwheel").exists():
            self.say("Python environment: already there.")
            return
        self.run([self.python, "-m", "venv", str(venv)])
        self.run([str(venv / "bin" / "pip"), "install", "-q", "--no-index", "--find-links",
                  str(target / "release" / "wheels"), f"hyperwheel=={manifest.version}"])
        self.say("Python environment: built offline from the release's wheels.")

    # ---- 5. Orthanc's settings and the units -----------------------------------------

    def orthanc_settings(self, target: Path) -> None:
        # Each release's settings load that release's own OE2, by its versioned path,
        # so switching back to an older release brings back its plugin too.
        plugins = []
        if (target / "release" / "oe2" / "libOrthancExplorer2.so").exists():
            plugins.append(f"/opt/hyperwheel/releases/{target.name}/release/oe2/libOrthancExplorer2.so")
        write_durably(target / "orthanc.json", json.dumps(orthanc_json(plugins), indent=2) + "\n")

    def units(self) -> None:
        self.layout.units.mkdir(parents=True, exist_ok=True)
        for name, text in UNITS.items():
            path = self.layout.units / name
            path.parent.mkdir(parents=True, exist_ok=True)
            write_durably(path, text.replace("@USER@", self.service_user))
        tmpfiles = self.layout.p(TMPFILES)
        tmpfiles.parent.mkdir(parents=True, exist_ok=True)
        write_durably(tmpfiles, TMPFILES_TEXT)
        self.say("Systemd units: written (hyperwheel, hyperwheel-dashboard, hyperwheel-connect, hyperwheel-viewer, "
                 "hyperwheel-qc, hyperwheel-firewall, hyperwheel-update with its check script and timer, Orthanc's settings "
                 "drop-in).")
        # The hyperwheel command (status, doctor, update ...), always the current release's.
        command = self.layout.p("/usr/local/bin/hyperwheel")
        command.parent.mkdir(parents=True, exist_ok=True)
        if not (command.is_symlink() and os.readlink(command) == "/opt/hyperwheel/current/venv/bin/hyperwheel"):
            _atomic_link(command, "/opt/hyperwheel/current/venv/bin/hyperwheel")

    def sudo_rule(self) -> None:
        set_up = is_set_up(self.layout.etc)
        if write_sudo_rule(self.layout, set_up, self.run):
            self.say(f"Data-manager commands: sudo rule written ({DATA_MANAGER} may run only the dataset commands, "
                     "the scanner password, status, doctor and update status as root"
                     + (")." if set_up else ", and setup until this Pi is set up)."))
        else:
            self.say("Data-manager commands: sudo rule already there.")

    # ---- 6. site settings and secrets: add what's missing, never overwrite ----------

    def directories(self) -> None:
        for path, mode in ((self.layout.etc, 0o755), (self.layout.etc / "keys", 0o700)):
            path.mkdir(parents=True, exist_ok=True)
            path.chmod(mode)
        self.layout.var.mkdir(parents=True, exist_ok=True)
        self.layout.var.chmod(0o750)
        self.chown(self.layout.var, self.service_user, self.service_user)
        # Connect's state is written by root, and the Upload Monitor reads it.
        connect = self.layout.var / "connect"
        connect.mkdir(parents=True, exist_ok=True)
        connect.chmod(0o755)
        self.chown(connect, "root", "root")
        # Releases before 0.1.15 kept a Connect key pasted on the Upload Monitor here. Sign-in is by link only now.
        inbox = connect / "inbox"
        if inbox.is_dir() and not inbox.is_symlink():
            shutil.rmtree(inbox)
        # Visual QC: the forms (site settings, added by the admin), and the inbox where the QC page leaves finished
        # forms for Hyperwheel to file. The QC page writes there through the service account's group (setgid, so
        # its files belong to that group), and can write nowhere else.
        (self.layout.etc / "qc-forms").mkdir(exist_ok=True)
        qc_inbox = self.layout.var / "qc-inbox"
        qc_inbox.mkdir(exist_ok=True)
        qc_inbox.chmod(0o2770)
        self.chown(qc_inbox, self.service_user, self.service_user)
        self.layout.orthanc_conf.mkdir(exist_ok=True)
        self.layout.orthanc_conf.chmod(0o750)
        self.chown(self.layout.orthanc_conf, "root", ORTHANC_USER)

    def site_settings(self) -> bool:
        etc = self.layout.etc
        added = []
        if self.site_setup is not None:
            for name, mode in (("site.toml", 0o644), ("routing.toml", 0o644), ("scanner_known_hosts", 0o644),
                               ("scanner.json", 0o600)):
                if self._add_if_missing(self.site_setup / name, etc / name, mode):
                    added.append(name)
            for key in sorted((self.site_setup / "keys").glob("*.json")) if (self.site_setup / "keys").is_dir() else []:
                if self._add_if_missing(key, etc / "keys" / key.name, 0o600):
                    added.append(f"keys/{key.name}")
        # Who may sign releases, for the updater: from --signers on the first install,
        # never replaced by an update (the image ships the real one).
        if self.signers.resolve() != (etc / "release_allowed_signers").resolve():
            if self._add_if_missing(self.signers, etc / "release_allowed_signers", 0o644):
                added.append("release_allowed_signers")
        # An image goes to every Pi, so each Pi makes its own login at first boot.
        if not self.image and self.orthanc_login():
            added.append("orthanc.json (new Orthanc login)")
        if not self.image and self.viewer_certificate():
            added.append("viewer (new certificate for Orthanc Explorer 2)")
        if self.grip_address():
            added.append("site.toml ([grip], the GRIP address this Pi already used)")
        link = self.layout.orthanc_conf / "hyperwheel.json"
        if not (link.is_symlink() and os.readlink(link) == "/opt/hyperwheel/current/orthanc.json"):
            # Replaced in one step: a power cut never leaves Orthanc without Hyperwheel's settings.
            _atomic_link(link, "/opt/hyperwheel/current/orthanc.json")
            sync_folder(link.parent)
        if added:
            self.say(f"Site settings added where missing: {', '.join(added)}.")
        just_added = {a.split(" ")[0] for a in added}
        present = [p.name for p in etc.iterdir() if p.is_file()]
        if (etc / "keys").is_dir():
            present += [f"keys/{p.name}" for p in (etc / "keys").iterdir() if p.is_file()]
        kept = sorted(name for name in present if name not in just_added)
        if kept:
            self.say(f"Site settings kept as they are: {', '.join(kept)}.")
        configured = (etc / "site.toml").exists() and (etc / "routing.toml").exists()
        if not configured:
            self.say("This Pi isn't set up yet (no site.toml or routing.toml): Hyperwheel won't start until it is.")
        return configured

    def grip_address(self) -> bool:
        """GRIP's address into site.toml if it has none, from the release this Pi runs now (releases before 0.1.17
        had it built in). Only a [grip] section is added at the end: nothing else in the file changes. Returns True
        if it was added."""
        missing = self._grip_to_add()
        if missing is None:
            return False
        text, (api, token) = missing
        self._write_secret(self.layout.etc / "site.toml", text.rstrip("\n") + "\n\n[grip]\n"
                           "# GRIP's address for this site's region, kept from the release this Pi ran before 0.1.17\n"
                           f"api_base_url = {json.dumps(api)}\ntoken_url = {json.dumps(token)}\n", mode=0o644)
        return True

    def _grip_to_add(self) -> tuple[str, tuple[str, str]] | None:
        """site.toml's text and the address to add to it, or None if there's nothing to add. Raises InstallError if
        site.toml has no GRIP address and there's none to copy (checked first, so the install stops before
        anything changes)."""
        site = self.layout.etc / "site.toml"
        if not site.is_file():
            return None
        text = site.read_text()
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return None  # left as it is: the health check reports it, and the update is rolled back
        if "grip" in data:
            return None
        found = release_grip_address(self.layout.current)
        if found is None:
            raise InstallError("site.toml has no [grip] section with GRIP's address, and the release this Pi runs "
                               "now has none to copy. Add [grip] with api_base_url and token_url to "
                               "/etc/hyperwheel/site.toml, then install again")
        return text, found

    def orthanc_login(self) -> bool:
        """Orthanc's login: made once and never changed by an update. Returns True if it was made now."""
        login = self.layout.etc / "orthanc.json"
        made = not login.exists()
        if made:
            self._write_secret(login, json.dumps({"username": self.service_user,
                                                  "password": secrets.token_urlsafe(24)}) + "\n")
        users = json.loads(login.read_text())
        users_file = self.layout.orthanc_conf / "users.json"
        self._write_secret(users_file, json.dumps({"RegisteredUsers": {users["username"]: users["password"]}}) + "\n",
                           group=ORTHANC_USER, mode=0o640)
        return made

    def ssh_settings(self) -> None:
        """sshd's slowdown for wrong passwords. Put in place only if sshd accepts it, as with the sudo rule."""
        from .firewall import SSHD_DROP_IN, SSHD_SETTINGS
        path = self.layout.p(SSHD_DROP_IN)
        if not path.parent.is_dir():
            self.say("SSH settings: not changed (this Pi has no SSH server).")
            return
        if path.is_file() and path.read_text() == SSHD_SETTINGS:
            return
        old = path.read_text() if path.is_file() else None
        write_durably(path, SSHD_SETTINGS)
        if self.image:
            return  # checked in CI, since the image has no host keys yet
        try:
            self.run(["sshd", "-t"])
        except InstallError as e:
            if old is None:
                path.unlink()
                sync_folder(path.parent)
            else:
                write_durably(path, old)
            self.say(f"SSH settings: not changed, because sshd didn't accept them ({e}).")
            return
        self.run(["systemctl", "reload", "ssh"])
        self.say("SSH settings: wrong passwords are slowed down.")

    def viewer_certificate(self) -> bool:
        """The certificate Orthanc Explorer 2 is served with: made once on each Pi, never replaced by an update.
        Returns True if it was made now."""
        cert, key = self.layout.p(VIEWER_CERT), self.layout.p(VIEWER_KEY)
        if cert.is_file() and key.is_file():
            return False
        folder = cert.parent
        folder.mkdir(parents=True, exist_ok=True)
        folder.chmod(0o755)
        work = folder / ".new"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(mode=0o700)
        try:
            self.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                      "-noenc", "-days", "3650", "-subj", "/CN=Hyperwheel",
                      "-addext", f"subjectAltName={VIEWER_NAMES}", "-addext", "basicConstraints=critical,CA:FALSE",
                      "-addext", "keyUsage=critical,digitalSignature", "-addext", "extendedKeyUsage=serverAuth",
                      "-keyout", str(work / "key.pem"), "-out", str(work / "cert.pem")])
            for name, mode in (("key.pem", 0o600), ("cert.pem", 0o644)):
                os.chmod(work / name, mode)
                self.chown(work / name, "root", "root")
            os.replace(work / "key.pem", key)
            os.replace(work / "cert.pem", cert)  # last: both are there once this is
        finally:
            shutil.rmtree(work, ignore_errors=True)
        return True

    def _add_if_missing(self, src: Path, dest: Path, mode: int) -> bool:
        if not src.is_file() or dest.exists():
            return False
        self._write_secret(dest, src.read_bytes(), mode=mode)
        return True

    def _write_secret(self, dest: Path, data: str | bytes, *, group: str = "root", mode: int = 0o600) -> None:
        write_durably(dest, data, mode, prepare=lambda tmp: self.chown(tmp, "root", group))

    # ---- 7. switch, restart, check ----------------------------------------------------

    def switch(self, target: Path) -> None:
        current = self.layout.current
        if current.is_symlink():
            old = os.readlink(current)
            if Path(old).name == target.name:
                self.say(f"Current release: already {target.name}.")
                return
        # The release and its venv were just written and may still be only in memory. A power cut after the
        # switch would then leave current pointing at empty files, the updater among them: so all of it goes
        # to disk first, and the switch itself right after.
        os.sync()
        if current.is_symlink():
            _atomic_link(self.layout.previous, old)
        _atomic_link(current, f"releases/{target.name}")
        os.sync()
        self.say(f"Current release: now {target.name}.")

    def restart(self, configured: bool) -> None:
        if self.image:
            self.ssh_settings()
            self.run(["systemctl", "enable", "hyperwheel-firstboot.service", "hyperwheel-update.timer",
                      "hyperwheel-connect.service", "hyperwheel-dashboard.service", "hyperwheel-viewer.service",
                      "hyperwheel-qc.service", "hyperwheel-firewall.service"])
            self.say("In the image: first boot, update checks, Connect's sign-in, the Upload Monitor, Orthanc "
                     "Explorer 2 and the firewall are on, and nothing was started.")
            return
        self.run(["systemctl", "daemon-reload"])
        self.run(["systemctl", "enable", "hyperwheel-firewall.service"])
        # A reload replaces the rules in one step. On the first install it starts the firewall.
        self.run(["systemctl", "reload-or-restart", "hyperwheel-firewall.service"])
        self.say("Firewall: on.")
        self.ssh_settings()
        self.run(["systemctl", "restart", "orthanc"])
        self.say("Orthanc: restarted with the release's settings.")
        self.run(["systemd-tmpfiles", "--create", TMPFILES])  # at boot too, but needed now for the sign-ins
        if self.start:
            self.run(["systemctl", "enable", "hyperwheel-update.timer", "hyperwheel-connect.service",
                      "hyperwheel-viewer.service", "hyperwheel-qc.service"])
            # A restart, so services already running take this release's code.
            self.run(["systemctl", "restart", "hyperwheel-update.timer", "hyperwheel-connect.service",
                      "hyperwheel-viewer.service", "hyperwheel-qc.service"])
            self.say("Update checks: on (every 6 hours). Connect's state: watched. Orthanc Explorer 2: at "
                     "https://192.168.99.1:8443")
        if self.start and not configured:
            # A Pi not set up yet shows the not-set-up page. If it's running, it takes this release's page too.
            self.run(["systemctl", "try-restart", "hyperwheel-dashboard.service"])
        if not (configured and self.start):
            return
        self.run(["systemctl", "enable", "hyperwheel.service", "hyperwheel-dashboard.service"])
        self.run(["systemctl", "restart", "hyperwheel.service", "hyperwheel-dashboard.service"])
        self.say("Hyperwheel and the Upload Monitor: started.")


# The Pi's own OS packages that a release brings security updates for (OpenSSL and what must move with it). On an
# update they're installed only once the release has been accepted, by its own update check: installing them before
# would leave the previous release unable to reinstall itself on a rollback (it pins libssl-dev at the old version,
# which needs the old libssl3t64, and the Pi has no copy of that). An image build, or a Pi's first release, installs
# them straight away. They're
# never downgraded, so a rollback to a release with older ones keeps the newer.
OS_PACKAGES = frozenset({"libssl3t64", "openssl", "libssl-dev", "openssl-provider-legacy"})


def release_grip_address(release: Path) -> tuple[str, str] | None:
    """The GRIP address an installed release had built in (GRIP_API_BASE_URL and GRIP_TOKEN_URL in its config.py,
    releases 0.1.16 and before), read without running any of its code. None if it has none."""
    for config in sorted(release.glob("venv/lib/python3*/site-packages/hyperwheel/config.py")):
        try:
            tree = ast.parse(config.read_text())
        except (OSError, SyntaxError, ValueError):
            continue
        values = {}
        for node in tree.body:
            if (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                    and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)):
                values[node.targets[0].id] = node.value.value
        api, token = values.get("GRIP_API_BASE_URL"), values.get("GRIP_TOKEN_URL")
        if api and token and api.startswith("https://") and token.startswith("https://"):
            return api, token
    return None


def plan_debs(folder: Path, run: Callable[..., str]) -> tuple[list[str], list[str]]:
    """The release's .deb files to install: (the others, its OS packages). Each only if the installed version differs,
    and an OS package only if the installed one isn't newer. ``run`` raises InstallError when a command fails."""
    others, os_debs = [], []
    for deb in sorted(folder.glob("*.deb")):
        package, version = run(["dpkg-deb", "-f", str(deb), "Package", "Version"]).split("\n")[:2]
        package, version = package.split(":", 1)[1].strip(), version.split(":", 1)[1].strip()
        try:
            have = run(["dpkg-query", "-W", "-f", "${Version}", package]).strip()
        except InstallError:
            have = ""
        if have == version:
            continue
        if package not in OS_PACKAGES:
            others.append(str(deb))
            continue
        if have:
            try:
                run(["dpkg", "--compare-versions", have, "gt", version])
                continue  # the Pi has a newer one: never downgraded
            except InstallError:
                pass
        os_debs.append(str(deb))
    return others, os_debs


def apt_with_no_sources(scratch: Path) -> list[str]:
    """Options that make apt see only the Pi's installed packages and the files named on its command line.

    When a repository in apt's lists offers the same version as a local ``.deb``, apt prefers the
    repository's copy, and then has nothing to install without the network. With no sources and empty
    lists, the release's files are the only candidates, so nothing can be downloaded (and ``--no-download``
    must not be added: apt then stops with an internal error). A dependency that's neither installed nor in
    the release stops apt before it changes anything. The Pi's own lists and cache aren't touched.
    """
    (scratch / "lists" / "partial").mkdir(parents=True)
    (scratch / "cache" / "archives" / "partial").mkdir(parents=True)
    return ["-o", "Dir::Etc::sourcelist=/dev/null", "-o", "Dir::Etc::sourceparts=/dev/null",
            "-o", f"Dir::State::lists={scratch}/lists", "-o", f"Dir::Cache={scratch}/cache",
            "-o", "APT::Sandbox::User=root"]


def write_sudo_rule(layout: Layout, set_up: bool, run: Callable[..., str]) -> bool:
    """Put the data-manager sudo rule in place, checked by visudo first. Returns False if it was already there."""
    text = sudo_rule(set_up)
    folder = layout.p("/etc/sudoers.d")
    path = folder / "hyperwheel"
    if path.is_file() and not path.is_symlink() and path.read_text() == text:
        return False
    folder.mkdir(parents=True, exist_ok=True)
    try:  # the temporary file is .hyperwheel.new, and sudo skips files with a dot in the name
        write_durably(path, text, 0o440, prepare=lambda tmp: run(["visudo", "-c", "-q", "-f", str(tmp)]))
    except InstallError as e:
        raise InstallError(f"the data-manager sudo rule didn't pass visudo's check, so sudo was left as it "
                           f"was ({e})") from None
    return True


def write_durably(path: Path, data: str | bytes, mode: int = 0o644, *,
                  prepare: Callable[[Path], object] | None = None) -> None:
    """Replace a file so that a power cut leaves the old one or the new one, never a half-written one: a
    temporary file (made with ``mode``, never through a symlink), synced, ``prepare(tmp)`` (an owner, a check),
    renamed into place, and the rename synced. The temporary file is removed if anything fails."""
    tmp = path.with_name(f".{path.name}.new")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data.encode() if isinstance(data, str) else data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)  # the umask may have taken bits off
        if prepare is not None:
            prepare(tmp)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    sync_folder(path.parent)


def sync_folder(folder: Path) -> None:
    """Make a rename in this folder reach the disk (the file itself is synced before it's renamed)."""
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_link(link: Path, target: str) -> None:
    tmp = link.with_name(f".{link.name}.new")
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    tmp.symlink_to(target)
    os.replace(tmp, link)
    sync_folder(link.parent)


# OE2 is for looking, downloading and uploading. These hide what deletes or changes anything, and what this Pi
# doesn't have. The viewer refuses those requests as well, whatever the page shows. Uploaded studies are routed by
# their login like scanner exams.
OE2_UI = {
    "EnableUpload": True, "EnableDeleteResources": False, "EnableModification": False,
    "EnableAnonymization": False, "EnableAddSeries": False, "EnableSendTo": False, "EnableEditLabels": False,
    "EnableDicomModalities": False, "EnableDicomWebServers": False, "EnableWorklists": False,
    "EnableSettings": False, "EnableLinkToLegacyUi": False, "EnableApiViewMenu": False,
    "EnableViewerQuickButton": False, "EnableDownloadDicomDir": False,
    "EnableDownloadZip": True, "EnableDownloadDicomFile": True,
}


def orthanc_json(plugins: list[str]) -> dict:
    """The release's Orthanc settings. Logins are in users.json beside it (site secret)."""
    return {
        "Name": "Hyperwheel",
        "DicomAet": "HYPERWHEEL",
        "DicomPort": 4242,
        "DicomCheckCalledAet": False,
        "HttpPort": 8042,
        "RemoteAccessAllowed": False,
        "AuthenticationEnabled": True,
        "StorageDirectory": "/var/lib/orthanc/db-v6",
        "IndexDirectory": "/var/lib/orthanc/db-v6",
        "StableAge": 60,
        "OrthancExplorerEnabled": False,
        "Plugins": plugins,
        "OrthancExplorer2": {"Enable": True, "IsDefaultOrthancUI": True, "UiOptions": OE2_UI},
    }


# What hyperwheel-update.service runs. It isn't in a release, so a current release too damaged to run its own update
# check (a power cut during a switch before 0.1.26, a failing card) still falls back to the previous one.
UPDATE_CHECK = r"""#!/bin/sh
# Hyperwheel's update check, written by Hyperwheel's installer. HYPERWHEEL_ROOT is for tests only.
root=${HYPERWHEEL_ROOT:-}
opt=$root/opt/hyperwheel
state=$root/var/lib/hyperwheel-update
broken=$state/current-broken
mkdir -p "$state"
# An import of what the check runs, not just "did it run": an emptied file runs and does nothing. The error,
# which names the damaged file, goes to the journal.
if "$opt/current/venv/bin/python" -c "from hyperwheel.__main__ import main; from hyperwheel.updater import main, Updater" >/dev/null; then
    rm -f "$broken"
    exec "$opt/current/venv/bin/python" -m hyperwheel update check
fi
current=$(basename "$(readlink "$opt/current")")
previous=$(basename "$(readlink "$opt/previous")")
n=$(cat "$broken" 2>/dev/null)
case $n in ''|*[!0-9]*) n=0 ;; esac
n=$((n + 1))
echo "$n" >"$broken"
if [ "$n" -lt 2 ]; then
    echo "Release $current can't run its update check. If it still can't at the next check, the Pi goes back to $previous."
    exit 1
fi
if [ -e "$root/etc/hyperwheel/update-hold" ]; then
    echo "ALERT: release $current can't run its update check. The Pi is on hold, so it stays on $current."
    exit 1
fi
if [ -z "$previous" ] || [ "$previous" = "$current" ] ||
        ! "$opt/previous/venv/bin/python" -c "from hyperwheel.__main__ import main; from hyperwheel.updater import main, Updater" \
            >/dev/null 2>&1; then
    echo "ALERT: release $current can't run its update check, and there is no working release to go back to."
    exit 1
fi
echo "ALERT: release $current can't run its update check (its files may be damaged). Going back to $previous."
# Recorded as failed first: after a power cut past the switch, $previous's updater mustn't install it again.
python3 -c '
import fcntl, json, os, subprocess, sys
state, version, why = sys.argv[1:4]
path = os.path.join(state, "failed.json")
try:
    failed = json.load(open(path))
except (OSError, ValueError):
    failed = {}
failed = failed if isinstance(failed, dict) else {}
failed[version] = why
tmp = os.path.join(state, ".failed.json.new")
with open(tmp, "w") as f:
    f.write(json.dumps(failed, indent=2, sort_keys=True) + "\n")
    f.flush()
    os.fsync(f.fileno())
os.replace(tmp, path)
folder = os.open(state, os.O_RDONLY)
os.fsync(folder)
os.close(folder)
with open(os.path.join(state, ".installing"), "w") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)  # what the updater holds while it installs: hyperwheel datasets waits
    sys.exit(subprocess.call(sys.argv[4:]))
' "$state" "$current" "it couldn't run its update check, so the Pi went back to $previous" \
    sh "$opt/releases/$previous/release/install.sh" --signers "$root/etc/hyperwheel/release_allowed_signers" \
    --service-user @USER@
code=$?
if [ "$(basename "$(readlink "$opt/current")")" != "$previous" ]; then
    echo "ALERT: going back to $previous didn't work (exit $code). It's tried again at the next check."
    exit 1
fi
rm -f "$broken"
echo "Back on $previous. Release $current won't be tried again."
exec "$opt/current/venv/bin/python" -m hyperwheel update check
"""


UNITS = {
    "hyperwheel.service": """[Unit]
Description=Hyperwheel: scanner to GRIP uploads
After=network-online.target orthanc.service
Wants=network-online.target orthanc.service

[Service]
User=@USER@
Group=@USER@
ExecStart=/opt/hyperwheel/current/venv/bin/hyperwheel run
LoadCredential=keys:/etc/hyperwheel/keys
LoadCredential=orthanc:/etc/hyperwheel/orthanc.json
LoadCredential=scanner:/etc/hyperwheel/scanner.json
SetCredential=scanner:{}
Restart=on-failure
RestartSec=30
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=/var/lib/hyperwheel
ProtectHome=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
""",
    # Before NetworkManager, which then finds the hotspot's connection and starts it by itself. Before
    # Orthanc, which needs the login. Only an image enables it. It finishes once and never runs again.
    "hyperwheel-firstboot.service": """[Unit]
Description=Hyperwheel: first start of a newly flashed Pi
DefaultDependencies=no
After=local-fs.target systemd-remount-fs.service
RequiresMountsFor=/boot/firmware /etc/hyperwheel
Before=NetworkManager.service orthanc.service hyperwheel.service hyperwheel-dashboard.service \
       hyperwheel-viewer.service multi-user.target
ConditionPathExists=!/etc/hyperwheel/first-boot-done

[Service]
Type=oneshot
ExecStart=/opt/hyperwheel/current/venv/bin/hyperwheel first-boot

[Install]
WantedBy=multi-user.target
""",
    # As root, because Connect belongs to a person's account and may need turning on for it.
    "hyperwheel-connect.service": """[Unit]
Description=Hyperwheel: Raspberry Pi Connect's sign-in and state
After=systemd-logind.service hyperwheel-firstboot.service

[Service]
ExecStart=/opt/hyperwheel/current/venv/bin/hyperwheel connect-watch
Restart=always
RestartSec=30
ProtectSystem=full
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
""",
    # Before the network comes up, so there's never a moment without it. A reload replaces the rules in one step.
    "hyperwheel-firewall.service": """[Unit]
Description=Hyperwheel: the firewall (what the hotspot and the scanner cable may reach)
DefaultDependencies=no
After=local-fs.target
Before=network-pre.target shutdown.target
Wants=network-pre.target
Conflicts=shutdown.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/opt/hyperwheel/current/venv/bin/hyperwheel firewall
ExecReload=/opt/hyperwheel/current/venv/bin/hyperwheel firewall
ExecStop=/usr/sbin/nft delete table inet hyperwheel

[Install]
WantedBy=sysinit.target
""",
    # A user made by systemd for this service alone, in the shadow group so it can check passwords. It can't
    # read the staged files, and gets Orthanc's login and the certificate's key only from systemd.
    "hyperwheel-viewer.service": """[Unit]
Description=Hyperwheel: Orthanc Explorer 2 over HTTPS, signed in with the Pi's own accounts
After=network.target orthanc.service hyperwheel-firstboot.service

[Service]
DynamicUser=yes
SupplementaryGroups=shadow hyperwheel-signin
ExecStart=/opt/hyperwheel/current/venv/bin/hyperwheel viewer
LoadCredential=orthanc:/etc/hyperwheel/orthanc.json
LoadCredential=viewer-key:/etc/hyperwheel/viewer/key.pem
Restart=always
RestartSec=10
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
ReadWritePaths=-/run/hyperwheel-signin
InaccessiblePaths=-/var/lib/hyperwheel -/etc/hyperwheel/keys

[Install]
WantedBy=multi-user.target
""",
    # The QC page: a user made by systemd for this service alone. It reads the state store (read-only, through the
    # service account's group) and the kept images through Orthanc, and writes only finished forms, into the QC
    # inbox. Never the staged files or the GRIP keys. The empty set of passwords is used when there's no file.
    # ExecCondition: after a rollback to a release without the QC page, the unit just doesn't start.
    "hyperwheel-qc.service": """[Unit]
Description=Hyperwheel: the QC page over HTTPS
After=network.target orthanc.service hyperwheel-firstboot.service

[Service]
DynamicUser=yes
SupplementaryGroups=@USER@ hyperwheel-signin
ExecCondition=/opt/hyperwheel/current/venv/bin/hyperwheel qc-page --available
ExecStart=/opt/hyperwheel/current/venv/bin/hyperwheel qc-page
LoadCredential=orthanc:/etc/hyperwheel/orthanc.json
LoadCredential=viewer-key:/etc/hyperwheel/viewer/key.pem
SetCredential=qc-passwords:{}
LoadCredential=qc-passwords:/etc/hyperwheel/qc-passwords.json
SetCredential=qc-reviewers:{}
LoadCredential=qc-reviewers:/etc/hyperwheel/qc-reviewers.json
Restart=always
RestartSec=10
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
ReadOnlyPaths=/var/lib/hyperwheel
ReadWritePaths=/var/lib/hyperwheel/qc-inbox -/run/hyperwheel-signin
InaccessiblePaths=-/var/lib/hyperwheel/stagingArea -/etc/hyperwheel/keys

[Install]
WantedBy=multi-user.target
""",
    "hyperwheel-dashboard.service": """[Unit]
Description=Hyperwheel Upload Monitor (read-only web page on the hotspot and on the Pi itself)
After=network-online.target hyperwheel.service

[Service]
User=@USER@
Group=@USER@
ExecStart=/opt/hyperwheel/current/venv/bin/hyperwheel dashboard
Restart=always
RestartSec=10
NoNewPrivileges=yes
# It writes nothing.
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
""",
    "hyperwheel-update.service": """[Unit]
Description=Hyperwheel: check for an update and apply it (hyperwheel update)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
# Through a script outside the releases: a release too damaged to run its own check still falls back.
ExecStart=/bin/sh /etc/systemd/system/hyperwheel-update-check.sh
# It waits until the Pi is idle, up to 5 hours, before installing.
TimeoutStartSec=8h
""",
    "hyperwheel-update-check.sh": UPDATE_CHECK,
    "hyperwheel-update.timer": """[Unit]
Description=Hyperwheel: update check every 6 hours

[Timer]
OnBootSec=20min
OnUnitInactiveSec=6h
RandomizedDelaySec=30min

[Install]
WantedBy=timers.target
""",
    "orthanc.service.d/hyperwheel.conf": """# Orthanc reads the Hyperwheel release's settings (and the site's login), not Debian's.
[Service]
ExecStart=
ExecStart=/usr/sbin/Orthanc --logdir=/var/log/orthanc /etc/hyperwheel/orthanc.d
""",
}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m hyperwheel.installer")
    ap.add_argument("release", type=Path, help="unpacked release folder (with manifest.json and its signature)")
    ap.add_argument("--signers", type=Path, default=Path("/etc/hyperwheel/release_allowed_signers"))
    ap.add_argument("--site-setup", type=Path, help="folder with site.toml, routing.toml, scanner.json, keys/ "
                                                     "(first setup: only missing files are added)")
    ap.add_argument("--service-user", default=SERVICE_USER)
    ap.add_argument("--no-start", action="store_true", help="install, but don't start Hyperwheel")
    ap.add_argument("--image", action="store_true", help="install into the image being built: start nothing, and "
                                                         "leave what differs on each Pi to first boot")
    ap.add_argument("--root", type=Path, default=Path("/"), help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if os.geteuid() != 0 and args.root == Path("/"):
        print("Please run as root (sudo).", file=sys.stderr)
        return 1
    started = time.monotonic()
    try:
        manifest = Installer(args.release.resolve(), args.signers, Layout(args.root), args.service_user,
                             args.site_setup, not (args.no_start or args.image), args.image).install()
    except InstallError as e:
        print(f"Install stopped: {e}", file=sys.stderr)
        return 1
    print(f"Hyperwheel {manifest.version} installed in {time.monotonic() - started:.0f} s.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
