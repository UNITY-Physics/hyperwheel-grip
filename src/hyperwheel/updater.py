"""Updates: take the release this Pi's channel names, safely. Run as root.

    hyperwheel update check                  what the timer runs, every 6 hours
    hyperwheel update now                    check now (in hyperwheel-update.service); apply once nothing
                                             is arriving from the scanner, flagged releases included
    hyperwheel update hold [--reason TEXT]   keep this Pi on its version until release-hold
    hyperwheel update release-hold
    hyperwheel update status

A check:

1. **Hold:** a held Pi changes nothing.
2. **Channel file:** ``channel-<channel>/channel.json`` and its signature are
   downloaded and checked against ``/etc/hyperwheel/release_allowed_signers``. A
   file for another channel is refused.
3. **Only forwards:** a version newer than the current one, never one that has
   already failed on this Pi.
4. **The release:** the tar is downloaded and checked against the channel file
   (size, SHA-256), unpacked, and checked as the installer checks it (signature,
   every file), and its manifest must be the one the channel file names.
5. **Flags:** ``manual_only`` and ``kernel_or_firmware`` releases are applied only
   by ``update now``; ``orthanc_db_change`` never by the updater.
6. **Idle:** nothing being received or fetched, and nothing new from the scanner
   for a minute (the timer and ``update now`` alike), looked at again right before
   the install starts. Otherwise it waits, up to 5 hours, then tries again at the
   next check.
7. **Install:** with the new release's own ``install.sh``, the same steps as an
   install by hand. Site settings and keys are never touched.
8. **Health check:** Orthanc answers; Hyperwheel runs and writes its heartbeat; the
   Upload Monitor answers.
9. **Key check:** every project whose key worked before must get a GRIP token
   again. GRIP not answering is not a failure.
10. **Rollback** if 8 or 9 fails: the previous release's own ``install.sh`` puts it
    back, ``previous`` points at the release it pointed at before, the failed
    release is removed, and that version is never tried again here. If the previous
    release can't use the key either, the key was revoked or expired, not broken by
    the release: the new release goes back on, and the key is flagged as usual.

Logs and the status file hold versions and file names only, never settings or keys.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlsplit

from .installer import Layout, _atomic_link, sync_folder, write_durably
from .release import (CHANNELS, CHANNEL_FILE, CHANNEL_SIGNATURE, MANIFEST, RETIRED_CHANNELS, Channel, ReleaseError,
                      sha256_file, verify_channel, verify_release, version_key)

log = logging.getLogger("hyperwheel.updater")

QUIET_S = 60  # the timer's update and 'update now' alike
MAX_WAIT_S = 5 * 3600
POLL_S = 60
HEALTH_WAIT_S = 180
KEY_WAIT_S = 15 * 60
MAX_TAR_BYTES = 1024 ** 3
_LOCAL = {"localhost", "127.0.0.1", "::1"}


class UpdateError(Exception):
    """This check stopped; the message says why (safe to log). Nothing was changed."""


@dataclass(frozen=True)
class Paths:
    layout: Layout = field(default_factory=Layout)

    @property
    def signers(self) -> Path: return self.layout.etc / "release_allowed_signers"
    @property
    def hold(self) -> Path: return self.layout.etc / "update-hold"
    @property
    def site(self) -> Path: return self.layout.etc / "site.toml"
    @property
    def routing(self) -> Path: return self.layout.etc / "routing.toml"
    @property
    def image(self) -> Path: return self.layout.p("/etc/hyperwheel-image")
    @property
    def state(self) -> Path: return self.layout.p("/var/lib/hyperwheel-update")
    @property
    def downloads(self) -> Path: return self.state / "downloads"
    @property
    def status(self) -> Path: return self.state / "status.json"
    @property
    def failed(self) -> Path: return self.state / "failed.json"
    @property
    def lock(self) -> Path: return self.state / ".lock"
    @property
    def installing(self) -> Path: return self.state / ".installing"  # held only while a release installs
    @property
    def os_failed(self) -> Path: return self.state / "os-failed.json"
    @property
    def pending(self) -> Path: return self.state / "pending.json"  # an install whose verdict isn't in yet
    @property
    def request(self) -> Path: return self.state / "now-requested"
    @property
    def service_unit(self) -> Path: return self.layout.units / "hyperwheel.service"


def fetching_rrdf(staging: Path, now: float, quiet_s: float) -> bool:
    """An RRDF file is downloading: rawpull writes it to a .part file next to where it goes, and removes that when
    done. One left by a power cut stops changing, so only one written to within quiet_s counts."""
    for part in staging.glob("*/*/RRDF/.hyperwheel-*.part"):
        try:
            if now - part.stat().st_mtime < quiet_s:
                return True
        except OSError:
            pass  # finished meanwhile
    return False


class Pi:
    """What the updater asks of the running Pi. Tests use a fake one."""

    def busy(self, quiet_s: float) -> str | None:
        """Why the Pi isn't idle now, or None."""
        raise NotImplementedError

    def orthanc_new_images(self, since: int | None) -> tuple[int | None, bool]:
        """Orthanc's latest change number, and whether a new image arrived after change ``since``.
        Other changes (a study turning stable, the service deleting what GRIP has) don't count."""
        raise NotImplementedError

    def working_keys(self) -> set[str]:
        """Projects whose key worked at the last check."""
        raise NotImplementedError

    def key_results(self, since: float) -> dict[str, str]:
        """Each project's key status, for checks made since ``since`` only."""
        raise NotImplementedError

    def health_problem(self, since: float) -> str | None:
        """What is wrong after a switch at ``since``, or None when all is well."""
        raise NotImplementedError


def download(url: str, dest: Path, max_bytes: int) -> None:
    parts = urlsplit(url)
    if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in _LOCAL):
        raise UpdateError(f"refusing to download over {parts.scheme}://")
    tmp = dest.with_name(f".{dest.name}.part")
    req = urllib.request.Request(url, headers={"User-Agent": "hyperwheel-updater"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as out:
            got = 0
            while block := r.read(1024 * 1024):
                got += len(block)
                if got > max_bytes:
                    raise UpdateError(f"{dest.name} is larger than expected")
                out.write(block)
    except OSError as e:  # URLError, HTTPError and timeouts are all OSErrors
        tmp.unlink(missing_ok=True)
        raise UpdateError(f"couldn't download {dest.name} ({getattr(e, 'code', None) or e.__class__.__name__})") \
            from None
    except UpdateError:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, dest)


def run_logged(cmd: Sequence[str], **kw) -> int:
    """Run an install.sh, apt or dpkg; its lines go to the updater's log (they hold file names and versions only)."""
    proc = subprocess.run(list(cmd), capture_output=True, text=True, **kw)
    for line in (proc.stdout + proc.stderr).splitlines():
        if line.strip():
            log.info("  %s", line.strip())
    return proc.returncode


def query(cmd: Sequence[str]) -> str:
    """A command's output, for the package checks. Raises InstallError when it fails (as the installer's do)."""
    from .installer import InstallError
    out = subprocess.run(list(cmd), capture_output=True, text=True)
    if out.returncode != 0:
        raise InstallError(f"{cmd[0]} failed (exit {out.returncode})")
    return out.stdout


def pending_os_packages(release: Path) -> list[str]:
    """The release's OS security updates (installer.OS_PACKAGES) the Pi doesn't have yet."""
    from .installer import plan_debs
    return plan_debs(release / "debs", query)[1]


def install_os_packages(debs: Sequence[str]) -> int:
    """Install them offline, from the release's files only, as the installer installs Orthanc."""
    import tempfile
    from .installer import apt_with_no_sources
    env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
    # A power cut during an earlier apt run leaves dpkg "interrupted", and apt then refuses everything.
    run_logged(["dpkg", "--configure", "-a"], env=env)
    with tempfile.TemporaryDirectory(prefix="hyperwheel-apt.") as scratch:
        return run_logged(["apt-get", "install", "-y", "-q", "--no-install-recommends",
                           *apt_with_no_sources(Path(scratch)), *debs], env=env)


def reboot_pi() -> None:
    subprocess.run(["systemctl", "reboot"], capture_output=True)


@dataclass
class Updater:
    paths: Paths
    channel: str
    base_url: str
    pi: Pi
    fetch: Callable[[str, Path, int], None] = download
    run: Callable[[Sequence[str]], int] = run_logged
    clock: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    # The admin password and setup's last step (see adminpw), every check, on hold or not.
    # Returns what happened, in one line. None: not done here (tests of releases only).
    admin: Callable[[], str] | None = None
    # The current release's OS security updates, once it has been accepted (see installer.OS_PACKAGES).
    os_pending: Callable[[Path], list[str]] = pending_os_packages
    os_install: Callable[[Sequence[str]], int] = install_os_packages
    reboot: Callable[[], None] = reboot_pi
    _reboot_now: bool = field(default=False, init=False, repr=False)
    _orthanc_seen: int | None = field(default=None, init=False, repr=False)  # Orthanc's change log, last looked at

    # ---- the whole check ----------------------------------------------------------------

    def check(self, *, now: bool = False) -> str:
        """One check; returns what happened, in one line (also kept in the status file)."""
        self.paths.state.mkdir(parents=True, exist_ok=True)
        self.paths.state.chmod(0o755)
        with open(self.paths.lock, "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return "another update check is already running"
            admin = self._admin()
            try:
                result = self._check(now)
            except UpdateError as e:
                result = f"no update: {e}"
            self._status(result, admin)
            if self._reboot_now:
                # New OS libraries are installed: a restart is the one way nothing keeps the old ones in memory.
                log.info("Restarting the Pi to use the new OS packages.")
                self.reboot()
            return result

    def _admin(self) -> str | None:
        if self.admin is None:
            return None
        try:
            line = self.admin()
        except Exception as e:  # noqa: BLE001 - never stops the release check
            line = f"admin password: not checked: {e}"
        log.info("%s", line)
        return line

    def _check(self, now: bool) -> str:
        if (pending := self._pending()) is not None:
            cut_short = self.current_version() == pending["version"]
            # Checked as an install is: once the Pi is idle (a service catching up after a restart isn't failing).
            if cut_short and not self.wait_until_idle(QUIET_S):
                return f"{pending['version']}'s checks were cut short by a restart. They're done again once the Pi " \
                       "is idle (will try again at the next check)"
            with open(self.paths.installing, "w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                if (result := self._resume(pending)) is not None:
                    return result
        current = self.current_version()
        if self.paths.hold.exists():
            return f"on hold at {current}: {self.hold_reason()}"
        channel = self.channel_file()
        if version_key(channel.version) <= version_key(current or "0.0.0"):
            self._prune_downloads(keep=None)
            return self._os_updates(current, f"up to date: {current} ({self.channel} names {channel.version})", now)
        failed = self.failed_versions()
        if channel.version in failed:
            return f"staying on {current}: {channel.version} failed here before ({failed[channel.version]})"
        folder, manifest = self.fetch_release(channel)
        if manifest.flags.get("orthanc_db_change"):
            return f"{channel.version} changes Orthanc's database: it must be installed by hand, not by the updater"
        flagged = [f for f in ("manual_only", "kernel_or_firmware") if manifest.flags.get(f)]
        if flagged and not now:
            return f"{channel.version} is ready but marked {', '.join(flagged)}: apply it with 'hyperwheel update now'"
        if manifest.min_image and self.image_version() < manifest.min_image:
            return f"{channel.version} needs an image from {manifest.min_image} or later (this Pi: " \
                   f"{self.image_version() or 'unknown'})"
        if not self.wait_until_idle(QUIET_S):
            return f"{channel.version} is ready. Waiting for the Pi to be idle (will try again at the next check)"
        return self.apply(folder, channel.version, current)

    def _os_updates(self, current: str | None, up_to_date: str, now: bool) -> str:
        """The current release has been accepted (it's running, and there's nothing newer): install its OS security
        updates if the Pi doesn't have them yet, once the Pi is idle, then restart the Pi. Never before a release is
        accepted, so a rollback can still reinstall the release before it (see installer.OS_PACKAGES)."""
        if not current:
            return up_to_date
        try:
            debs = self.os_pending(self.paths.layout.releases / current / "release")
        except Exception as e:  # noqa: BLE001 - the release check itself went fine
            return f"{up_to_date}. Its OS updates couldn't be checked ({e})"
        if not debs:
            return up_to_date
        failed = self.os_failed()
        if current in failed:
            return f"{up_to_date}. ALERT: its OS updates didn't install here before ({failed[current]}). The Pi " \
                   "keeps the ones it has. Ask your Hyperwheel admin"
        if not self.wait_until_idle(QUIET_S):
            return f"{up_to_date}. Its OS updates are ready. Waiting for the Pi to be idle (will try again at the " \
                   "next check)"
        if reason := self.busy_now():
            return f"{up_to_date}. Its OS updates are ready, but the Pi got busy just before they were installed " \
                   f"({reason}). Will try again at the next check"
        names = ", ".join(sorted(Path(d).name.split("_", 1)[0] for d in debs))
        code = self.os_install(debs)
        if code != 0:
            self._os_failed(current, f"apt ended with exit {code}")
            return f"ALERT: {current}'s OS updates ({names}) didn't install (exit {code}). The Pi keeps the ones it " \
                   "has, and it won't try again for this release. Ask your Hyperwheel admin"
        self._reboot_now = True
        return f"{up_to_date}. OS updates installed ({names}): restarting the Pi to use them"

    def os_failed(self) -> dict[str, str]:
        return _read_json(self.paths.os_failed)

    def _os_failed(self, version: str, why: str) -> None:
        _note_failed(self.paths.os_failed, version, why)

    # ---- 2. the channel file -------------------------------------------------------------

    def channel_file(self) -> Channel:
        folder = self.paths.downloads / "channel"
        if folder.exists():
            shutil.rmtree(folder)
        folder.mkdir(parents=True)
        folder.chmod(0o700)
        tag = quote(f"channel-{self.channel}")
        for name in (CHANNEL_FILE, CHANNEL_SIGNATURE):
            self.fetch(f"{self.base_url}/{tag}/{name}", folder / name, 64 * 1024)
        try:
            channel, signer = verify_channel(folder, self.paths.signers, expected=self.channel)
        except ReleaseError as e:
            raise UpdateError(f"the {self.channel} channel file can't be used: {e}") from None
        log.info("Channel %s names %s (signed by %s).", self.channel, channel.version, signer)
        return channel

    # ---- 4. the release --------------------------------------------------------------------

    def fetch_release(self, channel: Channel):
        if channel.tar_size > MAX_TAR_BYTES:
            raise UpdateError(f"{channel.tar} is larger than any release should be")
        free = shutil.disk_usage(self.paths.state).free
        if free < 4 * channel.tar_size:
            raise UpdateError(f"not enough free disk space for {channel.version}")
        self._prune_downloads(keep=channel.version)
        tar = self.paths.downloads / channel.tar
        if not (tar.exists() and tar.stat().st_size == channel.tar_size and sha256_file(tar) == channel.tar_sha256):
            log.info("Downloading %s (%.1f MB).", channel.tar, channel.tar_size / 1e6)
            self.fetch(f"{self.base_url}/{quote('v' + channel.version)}/{channel.tar}", tar, channel.tar_size)
            if tar.stat().st_size != channel.tar_size or sha256_file(tar) != channel.tar_sha256:
                tar.unlink()
                raise UpdateError(f"{channel.tar} doesn't match the channel file's checksum")
        unpacked = self.paths.downloads / f"hyperwheel-{channel.version}"
        if unpacked.exists():
            shutil.rmtree(unpacked)
        with tarfile.open(tar) as t:
            names = t.getnames()
            if not names or any(n != unpacked.name and not n.startswith(unpacked.name + "/") for n in names):
                raise UpdateError(f"{channel.tar} doesn't hold just hyperwheel-{channel.version}/")
            t.extractall(self.paths.downloads, filter="data")
        try:
            manifest, signer = verify_release(unpacked, self.paths.signers)
        except ReleaseError as e:
            raise UpdateError(f"release {channel.version} can't be used: {e}") from None
        if manifest.version != channel.version or sha256_file(unpacked / MANIFEST) != channel.manifest_sha256:
            raise UpdateError(f"release {channel.version} isn't the one the channel file names")
        log.info("Release %s downloaded and checked (signed by %s).", manifest.version, signer)
        return unpacked, manifest

    # ---- 6. idle ---------------------------------------------------------------------------

    def wait_until_idle(self, quiet_s: float) -> bool:
        """True once the Pi has been idle for quiet_s; False if it isn't within MAX_WAIT_S."""
        start = self.clock()
        quiet_since = start
        self._orthanc_seen, _ = self.pi.orthanc_new_images(None)
        while True:
            reason = self.busy_now(quiet_s)
            if reason:
                quiet_since = self.clock()
            elif self.clock() - quiet_since >= quiet_s:
                return True
            if self.clock() - start >= MAX_WAIT_S:
                log.info("Not idle for long enough within %d hours (last: %s).", MAX_WAIT_S // 3600,
                         reason or "waiting for a quiet spell")
                return False
            self.sleep(POLL_S)

    def busy_now(self, quiet_s: float = QUIET_S) -> str | None:
        """Why the Pi isn't idle at this moment, or None: something still to come from the scanner, something
        recorded or an RRDF file fetched within quiet_s, or an image into Orthanc since the last look. Checked at
        each poll of the wait, and once more right before an install starts."""
        reason = self.pi.busy(quiet_s)
        change, new_images = self.pi.orthanc_new_images(self._orthanc_seen)
        if change is not None:
            self._orthanc_seen = change
        return reason or ("Orthanc is receiving images" if new_images else None)

    # ---- 7-10. install, check, roll back ----------------------------------------------------

    def apply(self, folder: Path, version: str, before: str | None) -> str:
        """Install, then check it, holding the install lock: ``hyperwheel datasets`` refuses to change anything
        while it's held, so no dataset changes during an install or its rollback."""
        with open(self.paths.installing, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)  # a datasets command holds it only for a moment
            if reason := self.busy_now():
                return f"{version} is ready, but the Pi got busy just before the install ({reason}). Will try " \
                       "again at the next check"
            return self._apply(folder, version, before)

    def _apply(self, folder: Path, version: str, before: str | None) -> str:
        user = self.service_user()
        worked = self.pi.working_keys()
        previous = self.previous_version()
        log.info("Installing %s (now %s).", version, before)
        switched_at = self.clock()
        # Kept until the verdict is in, so a power cut during the checks has them done again at the next check.
        self._set_pending(version=version, before=before, previous=previous, worked=sorted(worked),
                          switched_at=switched_at)
        code = self.run(["sh", str(folder / "install.sh"), "--signers", str(self.paths.signers),
                         "--service-user", user])
        if self.current_version() != version:
            self._failed(version, f"the install stopped (exit {code})")
            self._clear_pending()
            return f"staying on {before}: installing {version} stopped before the switch (exit {code})"
        problem = None if code == 0 else f"its install ended with an error (exit {code})"
        # The old service keeps working while install.sh runs: only what happens after it counts.
        problem, lost = self._verdict(problem, self.clock(), switched_at, worked)
        if problem is None:
            return self._accept(before, version)
        return self.roll_back(version, before, previous, user, problem, lost)

    def _verdict(self, problem: str | None, installed_at: float, switched_at: float,
                 worked: set[str]) -> tuple[str | None, list[str]]:
        """Health since ``installed_at``, then every key that worked before, from checks since ``switched_at``
        (the new service checks them as it starts, inside install.sh)."""
        problem = problem or self._healthy(installed_at)
        lost: list[str] = []
        if problem is None and worked:
            results = self._wait_keys(switched_at, worked)
            for project in sorted(worked):
                log.info("Key check: %s %s.", project, results.get(project) or "not checked yet (GRIP not reached)")
            lost = sorted(p for p in worked if results.get(p) not in (None, "working", "unknown"))
            if lost:
                problem = f"the key for {', '.join(lost)} worked before and doesn't now"
        return problem, lost

    def _accept(self, before: str | None, version: str, note: str = "") -> str:
        self._clear_pending()
        self._prune_releases()
        self._prune_downloads(keep=None)
        return f"updated: {before} -> {version}{note}"

    def _resume(self, pending: dict) -> str | None:
        """Finish an install whose checks were cut short (the Pi restarted). None: nothing left to do here."""
        version, before = pending.get("version"), pending.get("before")
        current = self.current_version()
        if current != version:
            if pending.get("rolling_back") and current == before:
                self._failed(version, pending.get("problem") or "its checks were cut short")
            self._clear_pending()  # never switched, or the rollback had finished
            return None
        log.warning("The checks of %s were cut short (the Pi restarted). Doing them again.", version)
        user = self.service_user()
        if pending.get("rolling_back"):
            return self.roll_back(version, before, pending.get("previous"), user,
                                  pending.get("problem") or "its checks were cut short", [])
        problem, lost = self._verdict(None, self.clock(), float(pending.get("switched_at") or 0),
                                      set(pending.get("worked") or ()))
        if problem is None:
            return self._accept(before, version, " (checked again after a restart)")
        return self.roll_back(version, before, pending.get("previous"), user, problem, lost)

    def _pending(self) -> dict | None:
        try:
            pending = json.loads(self.paths.pending.read_text())
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            log.error("The record of an unfinished install can't be read (%s). It's ignored.", e)
            return None
        return pending if isinstance(pending, dict) and isinstance(pending.get("version"), str) else None

    def _set_pending(self, **fields) -> None:
        _write(self.paths.pending, json.dumps(fields, indent=2, sort_keys=True) + "\n")

    def _clear_pending(self) -> None:
        self.paths.pending.unlink(missing_ok=True)

    def roll_back(self, version: str, before: str | None, previous: str | None, user: str, problem: str,
                  lost: list[str]) -> str:
        log.warning("Rolling back %s: %s.", version, problem)
        pending = self._pending()
        if pending is not None:
            self._set_pending(**{**pending, "rolling_back": True, "problem": problem})
        if not before:
            self._failed(version, problem)
            self._clear_pending()
            return f"{version} failed ({problem}) and there is no earlier release to go back to"
        old = self.paths.layout.releases / before / "release"
        back_at = self.clock()
        code = self.run(["sh", str(old / "install.sh"), "--signers", str(self.paths.signers),
                         "--service-user", user])
        back_done = self.clock()
        if self.current_version() != before:
            self._failed(version, problem)
            self._clear_pending()
            return f"ALERT: {version} failed ({problem}) and going back to {before} failed too (exit {code})"
        if lost:
            again = self._wait_keys(back_at, set(lost))
            if all(again.get(p) not in (None, "working", "unknown") for p in lost):
                # The key fails with the old release too: it was revoked or expired, which isn't
                # the new release's fault. Go forward again; the project stays flagged as usual.
                keys = ", ".join(lost)
                self.run(["sh", str(self.paths.downloads / f"hyperwheel-{version}" / "install.sh"), "--signers",
                          str(self.paths.signers), "--service-user", user])
                if self.current_version() == version and self._healthy(self.clock()) is None:
                    return self._accept(before, version, f". The key for {keys} doesn't work with either "
                                        "release, so it was revoked or has expired: it needs replacing")
                problem = f"{problem}, and it also failed to start again after the key check"
                if self.current_version() != before:
                    return self.roll_back(version, before, previous, user, problem, [])
        self._failed(version, problem)
        # The reinstall made the failed release 'previous'; point it back at the release before.
        if previous:
            _atomic_link(self.paths.layout.previous, f"releases/{previous}")
        else:
            self.paths.layout.previous.unlink(missing_ok=True)
        # On disk before the prune removes a release: a power cut mustn't leave previous pointing at a deleted one.
        sync_folder(self.paths.layout.previous.parent)
        self._clear_pending()
        self._prune_releases()
        self._prune_downloads(keep=None)
        if (still := self._healthy(back_done)) is not None:
            return f"ALERT: {version} failed ({problem}). {before} is back on but isn't healthy either ({still})"
        return f"rolled back to {before}: {version} failed ({problem}) and won't be tried again"

    def _healthy(self, since: float) -> str | None:
        """None once the health check passes; what's wrong if it hasn't within HEALTH_WAIT_S."""
        start = self.clock()
        while (problem := self.pi.health_problem(since)) is not None and self.clock() - start < HEALTH_WAIT_S:
            self.sleep(10)
        if problem is None:
            log.info("Health check passed.")
            return None
        return f"{problem} within {HEALTH_WAIT_S // 60} minutes"

    def _wait_keys(self, since: float, projects: set[str]) -> dict[str, str]:
        start = self.clock()
        while True:
            results = self.pi.key_results(since)
            if all(p in results for p in projects) or self.clock() - start >= KEY_WAIT_S:
                return results
            self.sleep(15)

    # ---- small parts ----------------------------------------------------------------------

    def current_version(self) -> str | None:
        current = self.paths.layout.current
        return Path(os.readlink(current)).name if current.is_symlink() else None

    def previous_version(self) -> str | None:
        previous = self.paths.layout.previous
        return Path(os.readlink(previous)).name if previous.is_symlink() else None

    def service_user(self) -> str:
        unit = self.paths.service_unit
        for line in unit.read_text().splitlines() if unit.exists() else []:
            if line.startswith("User="):
                return line.split("=", 1)[1].strip()
        return "hyperwheel"

    def image_version(self) -> str:
        try:
            return self.paths.image.read_text().split()[0]
        except (OSError, IndexError):
            return ""

    def hold_reason(self) -> str:
        return _read_json(self.paths.hold).get("reason") or "no reason given"

    def failed_versions(self) -> dict[str, str]:
        return _read_json(self.paths.failed)

    def _failed(self, version: str, why: str) -> None:
        _note_failed(self.paths.failed, version, why)

    def _status(self, result: str, admin: str | None = None) -> None:
        log.info("Update check: %s", result)
        status = {"checked_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.clock())),
                  "channel": self.channel, "current": self.current_version(), "held": self.paths.hold.exists(),
                  "result": result}
        if admin is not None:
            status["admin"] = admin
        _write(self.paths.status, json.dumps(status, indent=2) + "\n")

    def _prune_releases(self) -> None:
        keep = {Path(os.readlink(p)).name for p in (self.paths.layout.current, self.paths.layout.previous)
                if p.is_symlink()}
        # A ".<version>.partial" left by a cut-short copy, or anything else not named as a version, isn't a release:
        # left alone (sorting it would crash the check after an install).
        releases = [f for f in self.paths.layout.releases.iterdir() if _is_version(f.name)]
        for folder in sorted(releases, key=lambda f: version_key(f.name)):
            if folder.is_dir() and folder.name not in keep:
                shutil.rmtree(folder)
                log.info("Removed old release %s.", folder.name)

    def _prune_downloads(self, keep: str | None) -> None:
        if not self.paths.downloads.is_dir():
            self.paths.downloads.mkdir(parents=True)
        self.paths.downloads.chmod(0o700)
        wanted = {"channel"} | ({f"hyperwheel-{keep}", f"hyperwheel-{keep}-arm64.tar"} if keep else set())
        for item in self.paths.downloads.iterdir():
            if item.name not in wanted:
                shutil.rmtree(item) if item.is_dir() else item.unlink()


def _read_json(path: Path) -> dict:
    """A small record the updater keeps (failed versions, a hold), or {} if it's missing or unreadable."""
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _note_failed(path: Path, version: str, why: str) -> None:
    failed = _read_json(path)
    failed[version] = why
    _write(path, json.dumps(failed, indent=2, sort_keys=True) + "\n")


def hold_text(paths: Paths) -> str | None:
    """What the Upload Monitor and the doctor say about a hold, or None."""
    if not paths.hold.exists():
        return None
    hold = _read_json(paths.hold)
    reason = f": {hold['reason']}" if hold.get("reason") else ""
    return f"Updates are on hold since {hold.get('since', '?')}{reason}. Release it with 'hyperwheel update release-hold'."


def summary(paths: Paths) -> str:
    """One line for the doctor: the last update check and any hold."""
    try:
        s = json.loads(paths.status.read_text())
        text = f"last check {s.get('checked_at')} ({s.get('channel')} channel): {s.get('result')}"
    except (OSError, ValueError):
        text = "no update check has run yet"
    held = hold_text(paths)
    return f"{held} {text[0].upper()}{text[1:]}" if held else text


_TABLE = re.compile(r"^\s*\[\s*([A-Za-z0-9_.-]+)\s*\]\s*(#.*)?$")
_CHANNEL_LINE = re.compile(r"^(\s*channel\s*=\s*)(\"[^\"]*\"|'[^']*')(\s*(#.*)?)$")


def set_channel(site_toml: Path, channel: str) -> str:
    """Point this Pi at another update channel, in its site settings. Only the channel's value changes, and
    the file is checked before it replaces the old one (in one step, flushed to disk first, so a power cut
    leaves the old file or the new one). Returns what happened, in plain words."""
    from .config import ConfigError, load_site

    if channel in RETIRED_CHANNELS:
        raise UpdateError(f"the {channel} channel is retired. Use dev or stable")
    if channel not in CHANNELS:
        raise UpdateError(f"there's no channel {channel!r}. Use dev or stable")
    if not site_toml.exists():
        raise UpdateError("this Pi isn't set up yet, so it has no site settings to change")
    try:
        before = load_site(site_toml).updates.channel
    except ConfigError as e:
        raise UpdateError(f"the site settings can't be read ({e}). Fix them first") from None
    if before == channel:
        return f"This Pi is already on the {channel} channel. Nothing was changed."
    lines = site_toml.read_text().splitlines(keepends=True)
    section, header, done = None, None, False
    for i, line in enumerate(lines):
        body = line.rstrip("\r\n")
        table = _TABLE.match(body)
        if table:
            section = table.group(1)
            if section == "updates":
                header = i
            continue
        found = _CHANNEL_LINE.match(body) if section == "updates" else None
        if found:
            lines[i] = f'{found.group(1)}"{channel}"{found.group(3)}' + line[len(body):]
            done = True
            break
    if not done:
        if header is None:
            lines += ([] if not lines or lines[-1].endswith("\n") else ["\n"]) + ["\n[updates]\n"]
            header = len(lines) - 1
        lines.insert(header + 1, f'channel = "{channel}"\n')
    tmp = site_toml.with_name(f".{site_toml.name}.new")
    try:
        tmp.unlink(missing_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, site_toml.stat().st_mode & 0o777)
        with os.fdopen(fd, "w") as f:
            f.write("".join(lines))
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, site_toml.stat().st_mode & 0o777)  # the umask may have taken bits off
        if load_site(tmp).updates.channel != channel:
            raise ConfigError("the new channel didn't take")
        os.replace(tmp, site_toml)
        folder = os.open(site_toml.parent, os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)
    except (ConfigError, OSError) as e:
        tmp.unlink(missing_ok=True)
        why = str(e).replace(str(tmp), "the new site settings")
        raise UpdateError(f"the site settings couldn't be changed ({why}). They are as they were") from None
    return (f"This Pi now takes releases from the {channel} channel (it was on {before}), from the next update "
            "check. A channel that names an older release than this Pi's leaves it on its version until the "
            "channel names a newer one.")


def _is_version(name: str) -> bool:
    try:
        version_key(name)
    except ReleaseError:
        return False
    return True


_write = write_durably  # replaced in one step, on disk before this returns


# ---- the live Pi ---------------------------------------------------------------------------

class LivePi(Pi):
    """The real checks: the state store, Orthanc's REST API, systemd, the Upload Monitor."""

    def __init__(self, paths: Paths):
        from .config import load_routing, load_site
        self.paths = paths
        self.site = load_site(paths.site) if paths.site.exists() else None
        self.routing = (load_routing(paths.routing, test_mode=self.site.test_mode, grip=self.site.grip)
                        if self.site and paths.routing.exists() else None)

    def _store(self):
        from .state import Store
        if not self.site or not self.site.state_db.exists():
            return None
        return Store(self.site.state_db, readonly=True)

    def busy(self, quiet_s: float) -> str | None:
        from .dashboard import HEARTBEAT, snapshot
        store = self._store()
        if store is None:
            return None
        try:
            now = time.time()
            running = now - store.cursor(HEARTBEAT) <= 120
            if running and self.routing is not None:
                s = snapshot(store, self.site, self.routing, now=now, free_bytes=lambda p: 1 << 40)
                if not s["on_pi_complete"]:
                    return "images or RRDF are still coming from the scanner"
            last = store.last_arrival()
            if last is not None and now - last < quiet_s:
                return f"something arrived from the scanner {int(now - last)} seconds ago"
            if self.site and fetching_rrdf(self.site.staging_dir, now, quiet_s):
                return "RRDF is being fetched from the scanner"
            return None
        finally:
            store.close()

    def _orthanc(self, path: str):
        import requests
        login = json.loads((self.paths.layout.etc / "orthanc.json").read_text())
        url = self.site.orthanc.url if self.site else "http://127.0.0.1:8042"
        r = requests.get(f"{url}{path}", auth=(login["username"], login["password"]), timeout=10)
        r.raise_for_status()
        return r.json()

    def orthanc_new_images(self, since: int | None) -> tuple[int | None, bool]:
        try:
            if since is None:
                return int(self._orthanc("/changes?last")["Last"]), False
            r = self._orthanc(f"/changes?since={int(since)}&limit=1000")
            return int(r["Last"]), any(c.get("ChangeType") == "NewInstance" for c in r.get("Changes", []))
        except Exception:  # Orthanc not answering means it isn't receiving either
            return None, False

    def working_keys(self) -> set[str]:
        store = self._store()
        if store is None or self.routing is None:
            return set()
        try:
            return {p for p in self.routing.projects if (store.key_status(p) or ("",))[0] == "working"}
        finally:
            store.close()

    def key_results(self, since: float) -> dict[str, str]:
        store = self._store()
        if store is None or self.routing is None:
            return {}
        try:
            results = {}
            for p in self.routing.projects:
                status = store.key_status(p)
                if status and status[2] >= since:
                    results[p] = status[0]
            return results
        finally:
            store.close()

    def health_problem(self, since: float) -> str | None:
        from .dashboard import HEARTBEAT
        units = {"orthanc": "Orthanc", "hyperwheel-viewer.service": "Orthanc Explorer 2",
                 "hyperwheel-firewall.service": "the firewall"}
        if self.routing:
            units |= {"hyperwheel.service": "Hyperwheel's service", "hyperwheel-dashboard.service": "the Upload Monitor"}
        for unit, name in units.items():
            state = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True).stdout.strip()
            if state != "active":
                return f"{name} didn't start"
        try:
            self._orthanc("/system")
        except Exception:
            return "Orthanc didn't answer"
        if not self.routing:
            return None
        store = self._store()
        if store is None:
            return "Hyperwheel didn't open its state database"
        try:
            if store.cursor(HEARTBEAT) < since:
                return "Hyperwheel didn't start its work"
        finally:
            store.close()
        d = self.site.dashboard
        try:
            with urllib.request.urlopen(f"http://{d.bind}:{d.port}/api/status", timeout=10) as r:
                if r.status != 200:
                    return f"the Upload Monitor didn't answer properly (HTTP {r.status})"
        except OSError:
            return "the Upload Monitor didn't answer"
        return None


# ---- command line -----------------------------------------------------------------------

def admin_check(layout: Layout, base_url: str) -> str:
    """Take a new admin password, then finish setup if it was waiting for one."""
    from .adminpw import AdminError, AdminPassword
    from .sitesetup import finish_waiting_setup
    try:
        line = AdminPassword(base_url, layout).check()
    except AdminError as e:
        line = f"admin password: not taken: {e}"
    lines: list[str] = []
    if finish_waiting_setup(layout, say=lambda text: lines.append(text) if text.strip() else None):
        for text in lines:
            log.info("Setup: %s", text)
        line += ". Setup's last step is done: password-free sudo is gone"
    return line



def start_service() -> None:
    """Run one check in hyperwheel-update.service and wait for it to finish."""
    subprocess.run(["systemctl", "start", "hyperwheel-update.service"], capture_output=True)


def main(argv: list[str], paths: Paths | None = None) -> int:
    ap = argparse.ArgumentParser(prog="hyperwheel update")
    sub = ap.add_subparsers(dest="action", required=True)
    sub.add_parser("check", help="what the timer runs")
    n = sub.add_parser("now", help="check now, and apply once nothing is arriving from the scanner")
    n.add_argument("--url", help=argparse.SUPPRESS)  # tests on the dev Pi: a local copy of the releases
    h = sub.add_parser("hold", help="keep this Pi on its version")
    h.add_argument("--reason", default="")
    sub.add_parser("release-hold", help="let this Pi take updates again")
    sub.add_parser("status", help="show the last update check")
    c = sub.add_parser("channel", help="take releases from another channel")
    c.add_argument("name", choices=CHANNELS)  # a retired one gets set_channel's own message
    args = ap.parse_args(argv)
    paths = paths or Paths()

    if args.action == "status":
        try:
            s = json.loads(paths.status.read_text())
        except (OSError, ValueError):
            s = {"result": "no update check has run yet"}
        current = Updater(paths, "", "", Pi()).current_version()
        print(f"Release: {current or 'none'}" + (" (on hold)" if paths.hold.exists() else ""))
        print(f"Last check: {s.get('checked_at', '-')}, channel {s.get('channel', '-')}: {s['result']}")
        from .cli import is_admin
        if s.get("admin") and is_admin():
            print(f"{s['admin'][:1].upper()}{s['admin'][1:]}")
        return 0
    if os.geteuid() != 0 and paths.layout.root == Path("/"):
        print(f"'hyperwheel update {args.action}' needs administrator rights. Run it as root.", file=sys.stderr)
        return 1
    if args.action == "hold":
        _write(paths.hold, json.dumps({"reason": args.reason, "since": time.strftime("%Y-%m-%d %H:%M")}) + "\n")
        print("This Pi is on hold: it keeps its version until 'hyperwheel update release-hold'.")
        return 0
    if args.action == "channel":
        try:
            print(set_channel(paths.site, args.name))
        except UpdateError as e:
            print(f"The channel wasn't changed: {e}.", file=sys.stderr)
            return 1
        print("To check for an update now, type: hyperwheel update now")
        return 0
    if args.action == "release-hold":
        paths.hold.unlink(missing_ok=True)
        print("Hold released: this Pi takes updates again at the next check.")
        return 0

    if args.action == "now":
        # The check runs in hyperwheel-update.service, not in this shell: closing the SSH
        # session or pressing Ctrl-C can't cut an install short.
        paths.state.mkdir(parents=True, exist_ok=True)
        _write(paths.request, json.dumps({"url": args.url}) + "\n")
        print("Checking for an update now (this waits until nothing is arriving from the scanner)...")
        started = time.time()
        start_service()  # systemd's own "Job ... failed" text isn't shown: the result below says what happened
        try:
            s = json.loads(paths.status.read_text()) if paths.status.stat().st_mtime >= started - 1 else None
        except (OSError, ValueError):
            s = None
        if s is None:
            print("The update check stopped without a result. Its log: journalctl -u hyperwheel-update.service")
            return 1
        main(["status"], paths)
        return 1 if s["result"].startswith(("ALERT", "rolled back")) else 0

    from .config import ConfigError, UpdateSettings, load_site
    try:
        settings = load_site(paths.site).updates if paths.site.exists() else UpdateSettings()
        pi = LivePi(paths)
    except ConfigError as e:
        print(f"Configuration problem: {e}", file=sys.stderr)
        return 2
    url, now = settings.url, False
    if paths.request.exists():  # from 'hyperwheel update now'
        try:
            url = json.loads(paths.request.read_text()).get("url") or url
        except (OSError, ValueError):
            pass
        paths.request.unlink(missing_ok=True)
        now = True
    result = Updater(paths, settings.channel, url.rstrip("/"), pi,
                     admin=lambda: admin_check(paths.layout, url.rstrip("/"))).check(now=now)
    print(result)
    return 1 if result.startswith(("ALERT", "rolled back")) else 0
