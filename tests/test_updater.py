"""The updater: channel file, download and checks, waiting until idle, install, health and key checks, rollback."""

from __future__ import annotations

import json
import os
import time
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
from test_release import keypair, sign, signers_file

from hyperwheel import updater as up
from hyperwheel.installer import Layout
from hyperwheel.release import FLAGS, MANIFEST, NAMESPACE, Channel, Manifest, ReleaseFile, sha256_file

BASE = "https://releases.example/download"


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class FakePi(up.Pi):
    def __init__(self, clock):
        self.clock = clock
        self.busy_until = 0.0
        self.new_images = [False]  # whether Orthanc got a new image, poll by poll
        self.worked: set[str] = set()
        self.keys: dict[str, dict[str, str]] = {}  # version -> project -> status after a start
        self.health: dict[str, str | None] = {}
        self.started: dict[str, float] = {}
        self.current = lambda: None
        self.last_beat: float | None = None  # None: the heartbeat isn't modelled (most tests)
        self.silent: set[str] = set()  # releases whose service never starts its work
        self.cut_during_health: set[str] = set()  # the power goes during these releases' health check, once

    def busy(self, quiet_s):
        return "receiving" if self.clock() < self.busy_until else None

    def orthanc_new_images(self, since):
        if since is None:
            return 5, False
        return 5, self.new_images.pop(0) if len(self.new_images) > 1 else self.new_images[0]

    def working_keys(self):
        return set(self.worked)

    def key_results(self, since):
        version = self.current()
        return dict(self.keys.get(version, {})) if self.started.get(version, -1) >= since else {}

    def health_problem(self, since):
        if self.current() in self.cut_during_health:
            self.cut_during_health.discard(self.current())
            raise PowerCut
        if self.last_beat is not None and self.last_beat < since:
            return "Hyperwheel didn't start its work"
        return self.health.get(self.current())


class PowerCut(BaseException):
    """The Pi loses power: the updater stops wherever it is."""


class Pi4:
    """A scratch Pi: releases on disk, a fake download site, a fake install.sh."""

    def __init__(self, tmp: Path, key: Path, signers: Path):
        self.tmp, self.key = tmp, key
        self.layout = Layout(tmp / "pi")
        self.paths = up.Paths(self.layout)
        self.paths.layout.etc.mkdir(parents=True)
        shutil.copy(signers, self.paths.signers)
        self.site: dict[str, Path] = {}  # url -> file
        self.clock = Clock()
        self.pi = FakePi(self.clock)
        self.pi.current = self.current
        self.installs: list[str] = []
        self.install_exit: dict[str, int] = {}
        self.stops_before_switch: set[str] = set()
        self.layout.releases.mkdir(parents=True)
        self.os_debs: dict[str, list[str]] = {}  # release version -> its OS updates the Pi doesn't have yet
        self.os_installed: list[list[str]] = []
        self.os_exit = 0
        self.reboots: list[float] = []
        self.install_s = 0.0  # how long install.sh takes
        self.cut_after_switch: set[str] = set()  # the power goes right after these installs switch, once

    def current(self):
        c = self.layout.current
        return Path(os.readlink(c)).name if c.is_symlink() else None

    def have(self, version):
        """A release already installed (as by hand)."""
        (self.layout.releases / version / "release").mkdir(parents=True)
        if self.layout.current.is_symlink():
            self._link(self.layout.previous, os.readlink(self.layout.current))
        self._link(self.layout.current, f"releases/{version}")

    @staticmethod
    def _link(link, target):
        if link.is_symlink():
            link.unlink()
        link.symlink_to(target)

    def run(self, cmd):
        script = Path(cmd[1])
        version = script.parent.name.removeprefix("hyperwheel-") if script.parent.name != "release" \
            else script.parent.parent.name
        self.installs.append(version)
        if self.pi.last_beat is not None:
            self.pi.last_beat = self.clock()  # the old service's last round, while install.sh runs
            self.clock.sleep(self.install_s)
        if version in self.stops_before_switch:
            return 1
        (self.layout.releases / version / "release").mkdir(parents=True, exist_ok=True)
        if self.current() != version:
            self._link(self.layout.previous, os.readlink(self.layout.current))
            self._link(self.layout.current, f"releases/{version}")
        self.pi.started[version] = self.clock()
        if self.pi.last_beat is not None and version not in self.pi.silent:
            self.pi.last_beat = self.clock()
        if version in self.cut_after_switch:
            raise PowerCut
        return self.install_exit.get(version, 0)

    def fetch(self, url, dest, max_bytes):
        if url not in self.site:
            raise up.UpdateError(f"couldn't download {dest.name} (404)")
        shutil.copy(self.site[url], dest)

    def publish(self, version, *, channel="dev", flags=(), key=None, tamper=None, channel_key=None):
        """Build, sign and pack a release, and publish it with its channel file."""
        folder = self.tmp / "build" / f"hyperwheel-{version}"
        if folder.exists():
            shutil.rmtree(folder)
        (folder / "wheels").mkdir(parents=True)
        (folder / "wheels" / f"hyperwheel-{version}-py3-none-any.whl").write_bytes(b"wheel " + version.encode())
        (folder / "install.sh").write_text("#!/bin/sh\n")
        files = tuple(ReleaseFile(p.relative_to(folder).as_posix(), p.stat().st_size, sha256_file(p))
                      for p in sorted(folder.rglob("*")) if p.is_file())
        m = Manifest(version=version, channel=channel, built_at="2026-11-06T12:00:00Z", min_image=None,
                     flags={f: f in flags for f in FLAGS}, components={}, files=files)
        (folder / MANIFEST).write_text(m.to_json())
        sign(key or self.key, folder)
        if tamper:
            tamper(folder)
        tar = self.tmp / "build" / f"hyperwheel-{version}-arm64.tar"
        with tarfile.open(tar, "w") as t:
            t.add(folder, arcname=folder.name)
        ch = Channel(channel, version, tar.name, tar.stat().st_size, sha256_file(tar),
                     sha256_file(folder / MANIFEST), "2026-11-06T12:00:00Z")
        chdir = self.tmp / "build" / f"channel-{channel}"
        chdir.mkdir(exist_ok=True)
        (chdir / "channel.json").write_text(ch.to_json())
        (chdir / "channel.json.sig").unlink(missing_ok=True)
        subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(channel_key or self.key), "-n", NAMESPACE,
                        str(chdir / "channel.json")], check=True, capture_output=True)
        self.site[f"{BASE}/v{version}/{tar.name}"] = tar
        self.site[f"{BASE}/channel-{channel}/channel.json"] = chdir / "channel.json"
        self.site[f"{BASE}/channel-{channel}/channel.json.sig"] = chdir / "channel.json.sig"
        return tar

    def updater(self, channel="dev"):
        return up.Updater(self.paths, channel, BASE, self.pi, fetch=self.fetch, run=self.run, clock=self.clock,
                          sleep=self.clock.sleep, os_pending=lambda release: list(self.os_debs.get(release.parent.name, [])),
                          os_install=self.install_os, reboot=lambda: self.reboots.append(self.clock()))

    def install_os(self, debs):
        self.os_installed.append(list(debs))
        if self.os_exit:
            return self.os_exit
        for version in self.os_debs:
            self.os_debs[version] = [d for d in self.os_debs[version] if d not in debs]
        return 0


@pytest.fixture
def key(tmp_path):
    return keypair(tmp_path, "signer")


@pytest.fixture
def pi(tmp_path, key):
    p = Pi4(tmp_path, key, signers_file(tmp_path, ("release-signer-1", key)))
    p.have("0.1.2")
    return p


def test_a_newer_release_is_installed_once_the_pi_is_idle(pi):
    pi.publish("0.1.3")
    pi.pi.busy_until = pi.clock() + 3600  # an exam is coming in
    result = pi.updater().check()
    assert result == "updated: 0.1.2 -> 0.1.3"
    assert pi.current() == "0.1.3" and os.readlink(pi.layout.previous) == "releases/0.1.2"
    # after the exam, plus 30 quiet minutes (counted from the last poll that saw it busy)
    assert pi.pi.started["0.1.3"] >= 1_800_000_000 + 3600 - up.POLL_S + up.QUIET_S
    assert list(pi.paths.downloads.iterdir()) == [pi.paths.downloads / "channel"]
    status = json.loads(pi.paths.status.read_text())
    assert status["current"] == "0.1.3" and status["result"] == result


def test_only_current_and_previous_releases_are_kept(pi):
    for v in ("0.1.3", "0.1.4"):
        pi.publish(v)
        assert pi.updater().check().startswith("updated")
    assert sorted(p.name for p in pi.layout.releases.iterdir()) == ["0.1.3", "0.1.4"]


def test_old_releases_are_removed_oldest_first(pi, caplog):
    for v in ("0.1.10", "0.1.9", "0.1.11"):
        pi.have(v)
    pi.publish("0.1.12")
    with caplog.at_level("INFO"):
        pi.updater().check()
    assert [r.getMessage() for r in caplog.records if r.getMessage().startswith("Removed")] == \
        ["Removed old release 0.1.2.", "Removed old release 0.1.9.", "Removed old release 0.1.10."]


def test_nothing_happens_when_the_channel_names_the_current_or_an_older_version(pi):
    pi.publish("0.1.2")
    assert pi.updater().check().startswith("up to date: 0.1.2")
    pi.publish("0.1.1")
    assert pi.updater().check().startswith("up to date: 0.1.2")
    assert pi.installs == [] and pi.current() == "0.1.2"


def test_a_held_pi_downloads_nothing(pi):
    pi.publish("0.1.3")
    assert up.main(["hold", "--reason", "site visit"], pi.paths) == 0
    assert pi.updater().check() == "on hold at 0.1.2: site visit"
    assert not pi.paths.downloads.exists() or not any(pi.paths.downloads.iterdir())
    assert up.main(["release-hold"], pi.paths) == 0
    assert pi.updater().check() == "updated: 0.1.2 -> 0.1.3"


def test_another_channels_file_is_refused(pi):
    pi.publish("0.1.3", channel="dev")
    pi.site[f"{BASE}/channel-stable/channel.json"] = pi.site[f"{BASE}/channel-dev/channel.json"]
    pi.site[f"{BASE}/channel-stable/channel.json.sig"] = pi.site[f"{BASE}/channel-dev/channel.json.sig"]
    result = pi.updater("stable").check()
    assert "dev channel's file, not stable's" in result and pi.installs == []


def test_a_channel_file_from_an_unknown_signer_is_refused(pi, tmp_path):
    pi.publish("0.1.3", channel_key=keypair(tmp_path, "stranger"))
    assert pi.updater().check().startswith("no update: the dev channel file can't be used") and pi.installs == []


def test_a_release_signed_by_an_unknown_key_is_refused(pi, tmp_path):
    pi.publish("0.1.3", key=keypair(tmp_path, "stranger"))
    assert pi.updater().check().startswith("no update: release 0.1.3 can't be used") and pi.installs == []


def test_a_release_with_a_changed_file_is_refused(pi):
    pi.publish("0.1.3", tamper=lambda f: (f / "install.sh").write_text("#!/bin/sh\nrm -rf /\n"))
    assert pi.updater().check().startswith("no update: release 0.1.3 can't be used") and pi.installs == []


def test_a_tar_that_does_not_match_the_channel_file_is_refused(pi):
    tar = pi.publish("0.1.3")
    with open(tar, "ab") as fh:
        fh.write(b"\0" * 512)
    result = pi.updater().check()
    assert "checksum" in result and pi.installs == []


def test_a_failed_health_check_rolls_back_and_the_version_is_not_tried_again(pi):
    pi.publish("0.1.3")
    pi.pi.health["0.1.3"] = "Hyperwheel's service didn't start"
    result = pi.updater().check()
    assert result == ("rolled back to 0.1.2: 0.1.3 failed (Hyperwheel's service didn't start within 3 minutes) "
                      "and won't be tried again")
    assert pi.installs == ["0.1.3", "0.1.2"] and pi.current() == "0.1.2"
    # 0.1.2 had no previous release before: the failed one doesn't become it, and is removed
    assert not pi.layout.previous.is_symlink() and not (pi.layout.releases / "0.1.3").exists()
    assert pi.updater().check().startswith("staying on 0.1.2: 0.1.3 failed here before")
    pi.publish("0.1.4")
    assert pi.updater().check() == "updated: 0.1.2 -> 0.1.4"


def test_after_a_rollback_previous_is_the_release_it_was_before(pi):
    pi.have("0.1.3")
    pi.publish("0.1.4")
    pi.pi.health["0.1.4"] = "Hyperwheel's service didn't start"
    assert pi.updater().check().startswith("rolled back to 0.1.3")
    assert os.readlink(pi.layout.previous) == "releases/0.1.2"
    assert sorted(f.name for f in pi.layout.releases.iterdir()) == ["0.1.2", "0.1.3"]
    assert [f.name for f in pi.paths.downloads.iterdir()] == ["channel"]


def test_an_alert_if_the_old_release_is_not_healthy_after_the_rollback_either(pi):
    pi.publish("0.1.3")
    pi.pi.health = {"0.1.3": "Hyperwheel's service didn't start", "0.1.2": "Orthanc didn't answer"}
    result = pi.updater().check()
    assert result.startswith("ALERT: 0.1.3 failed") and "0.1.2 is back on but isn't healthy either" in result
    assert pi.current() == "0.1.2" and "0.1.3" in json.loads(pi.paths.failed.read_text())


def test_the_passing_checks_are_logged(pi, caplog):
    pi.publish("0.1.3")
    pi.pi.worked = {"SiteA-Sandbox", "SiteA-Other"}
    pi.pi.keys = {"0.1.3": {"SiteA-Sandbox": "working"}}
    with caplog.at_level("INFO"):
        pi.updater().check()
    lines = [r.getMessage() for r in caplog.records]
    assert any(line.startswith("Health check passed") for line in lines)
    assert "Key check: SiteA-Sandbox working." in lines
    assert "Key check: SiteA-Other not checked yet (GRIP not reached)." in lines


def test_a_key_that_stops_working_with_the_new_release_rolls_back(pi):
    pi.publish("0.1.3")
    pi.pi.worked = {"SiteA-Sandbox", "SiteA-Other"}
    pi.pi.keys = {"0.1.3": {"SiteA-Sandbox": "rejected", "SiteA-Other": "working"},
                  "0.1.2": {"SiteA-Sandbox": "working", "SiteA-Other": "working"}}
    result = pi.updater().check()
    assert result.startswith("rolled back to 0.1.2: 0.1.3 failed (the key for SiteA-Sandbox worked before")
    assert "0.1.3" in json.loads(pi.paths.failed.read_text())


def test_a_key_revoked_meanwhile_is_not_blamed_on_the_release(pi):
    pi.publish("0.1.3")
    pi.pi.worked = {"SiteA-Sandbox"}
    pi.pi.keys = {"0.1.3": {"SiteA-Sandbox": "rejected"}, "0.1.2": {"SiteA-Sandbox": "rejected"}}
    result = pi.updater().check()
    assert result.startswith("updated: 0.1.2 -> 0.1.3. The key for SiteA-Sandbox doesn't work with either release")
    assert pi.installs == ["0.1.3", "0.1.2", "0.1.3"] and pi.current() == "0.1.3"
    assert os.readlink(pi.layout.previous) == "releases/0.1.2" and not pi.paths.failed.exists()


def test_a_revoked_key_and_a_release_that_then_fails_to_start_ends_on_the_old_release(pi):
    pi.publish("0.1.3")
    pi.pi.worked = {"SiteA-Sandbox"}
    pi.pi.keys = {"0.1.3": {"SiteA-Sandbox": "rejected"}, "0.1.2": {"SiteA-Sandbox": "rejected"}}
    healthy_once = iter([None])
    pi.pi.health_problem = lambda since: next(healthy_once, "Hyperwheel's service didn't start") \
        if pi.current() == "0.1.3" else None
    result = pi.updater().check()
    assert result.startswith("rolled back to 0.1.2") and "failed to start again" in result
    assert pi.installs == ["0.1.3", "0.1.2", "0.1.3", "0.1.2"] and pi.current() == "0.1.2"


def test_grip_not_answering_is_not_a_reason_to_roll_back(pi):
    pi.publish("0.1.3")
    pi.pi.worked = {"SiteA-Sandbox"}
    pi.pi.keys = {}  # no key check result at all: offline
    assert pi.updater().check() == "updated: 0.1.2 -> 0.1.3"


def test_orthanc_receiving_counts_as_busy_even_if_the_service_is_down(pi):
    pi.publish("0.1.3")
    pi.pi.new_images = [True, True, True, False]  # images arriving for the first three polls
    start = pi.clock()
    assert pi.updater().check() == "updated: 0.1.2 -> 0.1.3"
    assert pi.pi.started["0.1.3"] - start == 2 * up.POLL_S + up.QUIET_S  # quiet from the last poll that saw one


def test_the_timer_waits_one_quiet_minute_like_update_now(pi):
    pi.publish("0.1.3")
    start = pi.clock()
    assert pi.updater().check() == "updated: 0.1.2 -> 0.1.3"
    assert up.QUIET_S == 60 and pi.pi.started["0.1.3"] - start == up.POLL_S


def test_the_pi_is_checked_again_right_before_the_install(pi):
    """Idle through the wait, then an image arrives just before install.sh would start: nothing is installed, and
    the next check installs once the Pi is quiet again."""
    pi.publish("0.1.3")
    pi.pi.new_images = [False, False, True, False]  # two quiet polls, then one at the last look
    result = pi.updater().check()
    assert "got busy just before the install (Orthanc is receiving images)" in result
    assert pi.installs == [] and pi.current() == "0.1.2"
    assert pi.updater().check() == "updated: 0.1.2 -> 0.1.3"


def test_an_rrdf_download_keeps_the_pi_busy(env):
    """rawpull writes each RRDF file to a .part file while it downloads. One still being written means a fetch is
    running. One a power cut left behind stops changing and doesn't hold updates back."""
    pi = object.__new__(up.LivePi)
    pi.site, pi.routing = env.site, env.routing
    assert pi.busy(up.QUIET_S) is None
    part = env.site.staging_dir / "SiteA-Sandbox" / "1.2.3" / "RRDF" / ".hyperwheel-7.part"
    part.parent.mkdir(parents=True)
    part.write_bytes(b"x")
    assert pi.busy(up.QUIET_S) == "RRDF is being fetched from the scanner"
    os.utime(part, (time.time() - 120, time.time() - 120))
    assert pi.busy(up.QUIET_S) is None


def test_a_pi_that_is_never_idle_waits_for_the_next_check_and_keeps_the_download(pi):
    pi.publish("0.1.3")
    pi.pi.busy_until = pi.clock() + 24 * 3600
    result = pi.updater().check()
    assert "Waiting for the Pi to be idle" in result and pi.installs == []
    assert (pi.paths.downloads / "hyperwheel-0.1.3-arm64.tar").exists()
    pi.pi.busy_until = 0
    downloads = []
    pi.fetch, real = (lambda url, dest, n: (downloads.append(url), real(url, dest, n))), pi.fetch
    assert pi.updater().check() == "updated: 0.1.2 -> 0.1.3"
    assert not any(u.endswith(".tar") for u in downloads)  # the checked tar was kept, not fetched again


def test_flagged_releases_need_update_now_and_database_changes_are_never_automatic(pi):
    pi.publish("0.1.3", flags=("manual_only",))
    assert "apply it with 'hyperwheel update now'" in pi.updater().check() and pi.installs == []
    start = pi.clock()
    assert pi.updater().check(now=True) == "updated: 0.1.2 -> 0.1.3"
    assert pi.pi.started["0.1.3"] - start == up.POLL_S  # one quiet minute
    pi.publish("0.1.4", flags=("orthanc_db_change",))
    assert "must be installed by hand" in pi.updater().check(now=True) and pi.current() == "0.1.3"


def test_an_install_that_stops_before_the_switch_changes_nothing(pi):
    pi.publish("0.1.3")
    pi.stops_before_switch.add("0.1.3")
    result = pi.updater().check()
    assert result == "staying on 0.1.2: installing 0.1.3 stopped before the switch (exit 1)"
    assert pi.installs == ["0.1.3"] and pi.current() == "0.1.2"


def test_the_install_uses_the_release_signers_and_the_service_account(pi):
    pi.layout.units.mkdir(parents=True)
    (pi.layout.units / "hyperwheel.service").write_text("[Service]\nUser=hwsvc\n")
    calls = []
    run = pi.run
    pi.run = lambda cmd: (calls.append(cmd), run(cmd))[1]
    pi.publish("0.1.3")
    pi.updater().check()
    assert calls[0][0] == "sh" and calls[0][1].endswith("hyperwheel-0.1.3/install.sh")
    assert calls[0][2:] == ["--signers", str(pi.paths.signers), "--service-user", "hwsvc"]


def test_only_https_downloads_except_to_this_machine(tmp_path):
    with pytest.raises(up.UpdateError, match="refusing"):
        up.download("http://releases.example/x", tmp_path / "x", 10)
    with pytest.raises(up.UpdateError, match="refusing"):
        up.download("file:///etc/passwd", tmp_path / "x", 10)


def test_status_shows_the_last_check_and_a_hold(pi, capsys):
    pi.publish("0.1.3")
    pi.updater().check()
    up.main(["hold"], pi.paths)
    up.main(["status"], pi.paths)
    out = capsys.readouterr().out
    assert "Release: 0.1.3 (on hold)" in out and "updated: 0.1.2 -> 0.1.3" in out


def test_every_check_updates_the_last_check_time(pi):
    pi.publish("0.1.3")
    pi.updater().check()
    first = json.loads(pi.paths.status.read_text())["checked_at"]
    pi.clock.sleep(5)
    assert pi.updater().check().startswith("up to date")
    assert json.loads(pi.paths.status.read_text())["checked_at"] != first


def test_update_now_prints_the_result_in_plain_words(pi, capsys, monkeypatch):
    monkeypatch.setattr(up, "start_service", lambda: pi.updater()._status(
        "rolled back to 0.1.2: 0.1.3 failed (Hyperwheel's service didn't start within 3 minutes) "
        "and won't be tried again"))
    assert up.main(["now"], pi.paths) == 1
    out = capsys.readouterr().out
    assert "rolled back to 0.1.2" in out and "systemctl" not in out


def test_update_now_says_so_if_the_check_left_no_result(pi, capsys, monkeypatch):
    monkeypatch.setattr(up, "start_service", lambda: None)
    assert up.main(["now"], pi.paths) == 1
    assert "stopped without a result" in capsys.readouterr().out


def test_the_upload_monitor_and_the_doctor_show_a_hold(pi):
    assert up.hold_text(pi.paths) is None
    up.main(["hold", "--reason", "site visit"], pi.paths)
    assert "Updates are on hold since" in up.hold_text(pi.paths) and "site visit" in up.hold_text(pi.paths)
    assert up.summary(pi.paths).startswith("Updates are on hold") and "No update check has run yet" in \
        up.summary(pi.paths)


def test_the_update_command_works_without_site_settings():
    r = subprocess.run([sys.executable, "-m", "hyperwheel", "update", "--help"], capture_output=True, text=True)
    assert r.returncode == 0 and "release-hold" in r.stdout


# ---- hyperwheel update channel -----------------------------------------------------------------------------


def _site_toml(tmp_path: Path) -> Path:
    from hyperwheel.sitesetup import render_site_toml
    path = tmp_path / "etc" / "hyperwheel" / "site.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_site_toml({"site": "site-a", "time_zone": "Europe/London", "wifi_country": "GB",
                                      "update_channel": "pilot",
                                      "grip": {"api_base_url": "https://grip.example.org/api",
                                               "token_url": "https://grip.example.org/api/get/token"}}))
    path.chmod(0o644)
    return path


def test_update_channel_changes_only_the_channel_line(tmp_path, capsys):
    from hyperwheel.config import load_site
    from hyperwheel.updater import Paths, main
    site = _site_toml(tmp_path)
    before = site.read_text()
    assert main(["channel", "stable"], Paths(Layout(tmp_path))) == 0
    out = capsys.readouterr().out
    assert "now takes releases from the stable channel (it was on pilot)" in out and ";" not in out
    assert load_site(site).updates.channel == "stable"
    assert site.read_text() == before.replace('channel = "pilot"', 'channel = "stable"')
    assert oct(site.stat().st_mode & 0o777) == "0o644" and not list(site.parent.glob(".*.new"))
    assert main(["channel", "stable"], Paths(Layout(tmp_path))) == 0
    assert "already on the stable channel" in capsys.readouterr().out
    site.chmod(0o640)
    assert main(["channel", "dev"], Paths(Layout(tmp_path))) == 0
    assert oct(site.stat().st_mode & 0o777) == "0o640"  # the file keeps its own mode


def test_update_channel_adds_the_setting_when_the_site_file_has_none(tmp_path):
    from hyperwheel.config import load_site
    from hyperwheel.updater import set_channel
    site = _site_toml(tmp_path)
    text = site.read_text()
    site.write_text(text.replace('[updates]\nchannel = "pilot"\n', ""))
    assert load_site(site).updates.channel == "stable"  # the default
    set_channel(site, "dev")
    assert load_site(site).updates.channel == "dev"
    site.write_text(text.replace('channel = "pilot"\n', ""))  # the section, without the line
    set_channel(site, "stable")
    assert load_site(site).updates.channel == "stable"


def test_a_pi_on_the_retired_pilot_channel_still_works_but_cant_be_moved_to_it(tmp_path, capsys):
    from hyperwheel.config import load_site
    from hyperwheel.updater import Paths, UpdateError, main, set_channel
    site = _site_toml(tmp_path)  # set up while pilot was in use
    assert load_site(site).updates.channel == "pilot"
    set_channel(site, "dev")
    with pytest.raises(UpdateError, match="pilot channel is retired"):
        set_channel(site, "pilot")
    assert main(["channel", "pilot"], Paths(Layout(tmp_path))) == 1
    assert "the pilot channel is retired. Use dev or stable" in capsys.readouterr().err
    assert load_site(site).updates.channel == "dev"


def test_update_channel_refuses_other_names_and_a_pi_not_set_up(tmp_path, capsys):
    from hyperwheel.updater import Paths, main
    with pytest.raises(SystemExit):
        main(["channel", "beta"], Paths(Layout(tmp_path)))
    assert main(["channel", "stable"], Paths(Layout(tmp_path))) == 1
    assert "isn't set up yet" in capsys.readouterr().err


def test_update_channel_is_an_admin_command_only():
    from hyperwheel import cli
    from hyperwheel.installer import SUDO_RULE
    assert cli.problem(["update", "channel", "stable"]) is None and cli.needs_root(["update", "channel", "stable"])
    assert "update channel" in cli.help_text(True) and "update channel" not in cli.help_text(False)
    assert "update channel" not in SUDO_RULE  # the data-manager account can't run it


def test_update_channel_keeps_comments_on_its_lines(tmp_path):
    from hyperwheel.config import load_site
    from hyperwheel.updater import set_channel
    site = _site_toml(tmp_path)
    site.write_text(site.read_text().replace('[updates]\nchannel = "pilot"\n',
                                             '[updates]  # where releases come from\nchannel = "pilot"  # pilot site\n'))
    set_channel(site, "stable")
    assert '[updates]  # where releases come from\nchannel = "stable"  # pilot site\n' in site.read_text()
    assert load_site(site).updates.channel == "stable"


def test_update_channel_leaves_the_file_as_it_was_if_the_new_one_fails_its_check(tmp_path, monkeypatch, capsys):
    from hyperwheel import config
    from hyperwheel.updater import Paths, main
    site = _site_toml(tmp_path)
    before = site.read_text()
    real = config.load_site

    def failing(path, *a, **kw):
        if path.name.endswith(".new"):
            raise config.ConfigError(f"{path}: made to fail")
        return real(path, *a, **kw)

    monkeypatch.setattr(config, "load_site", failing)
    assert main(["channel", "stable"], Paths(Layout(tmp_path))) == 1
    err = capsys.readouterr().err
    assert "They are as they were" in err and ".new" not in err
    assert site.read_text() == before and not list(site.parent.glob(".*.new"))


def test_update_channel_says_plainly_when_the_site_settings_cant_be_read(tmp_path, capsys):
    from hyperwheel.updater import Paths, main
    site = _site_toml(tmp_path)
    site.write_text(site.read_text() + "\n[bogus]\nx = 1\n")
    before = site.read_text()
    assert main(["channel", "stable"], Paths(Layout(tmp_path))) == 1
    assert "can't be read" in capsys.readouterr().err and site.read_text() == before


def test_an_install_and_its_checks_hold_the_install_lock_and_the_wait_for_idle_does_not(pi, monkeypatch):
    import fcntl

    def held(paths) -> bool:
        with open(paths.installing, "a") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            return False
    seen = {}
    real_apply, real_wait = up.Updater._apply, up.Updater.wait_until_idle

    def probe_apply(self, *a):
        seen["apply"] = held(self.paths)
        return real_apply(self, *a)

    def probe_wait(self, *a, **kw):
        seen["wait"] = held(self.paths)
        return real_wait(self, *a, **kw)
    monkeypatch.setattr(up.Updater, "_apply", probe_apply)
    monkeypatch.setattr(up.Updater, "wait_until_idle", probe_wait)
    pi.publish("0.1.3")
    assert pi.updater().check() == "updated: 0.1.2 -> 0.1.3"
    assert seen == {"apply": True, "wait": False}
    assert not held(pi.paths)  # let go afterwards


# ---- the release's OS security updates, once it's accepted --------------------------------------------------------


OPENSSL = ["debs/libssl3t64_3.5.9-1~deb13u1+rpt1_arm64.deb", "debs/openssl_3.5.9-1~deb13u1+rpt1_arm64.deb"]


def test_the_pi_is_checked_again_right_before_os_updates(pi):
    """Idle through the wait, then an image arrives just before apt would start: nothing is installed and the Pi
    isn't restarted, and the next check installs once the Pi is quiet again."""
    pi.publish("0.1.3")
    pi.os_debs["0.1.3"] = list(OPENSSL)
    assert pi.updater().check() == "updated: 0.1.2 -> 0.1.3"
    pi.pi.new_images = [False, False, True, False]  # two quiet polls, then one at the last look
    result = pi.updater().check()
    assert "got busy just before they were installed (Orthanc is receiving images)" in result
    assert pi.os_installed == [] and pi.reboots == []
    assert "OS updates installed" in pi.updater().check() and pi.os_installed == [OPENSSL]


def test_os_updates_wait_until_the_release_is_accepted_then_install_when_idle_and_restart_the_pi(pi):
    pi.publish("0.1.3")
    pi.os_debs["0.1.3"] = list(OPENSSL)
    assert pi.updater().check() == "updated: 0.1.2 -> 0.1.3"
    assert pi.os_installed == [] and pi.reboots == []  # not with the update: a rollback must still work
    pi.pi.busy_until = pi.clock() + 3600  # an exam is coming in
    result = pi.updater().check()
    assert result.startswith("up to date: 0.1.3") and "OS updates installed (libssl3t64, openssl)" in result
    assert pi.os_installed == [OPENSSL] and len(pi.reboots) == 1
    assert pi.reboots[0] >= 1_800_000_000 + 3600  # only once the Pi was idle
    status = json.loads(pi.paths.status.read_text())
    assert "restarting the Pi" in status["result"]  # written before the restart
    assert pi.updater().check() == "up to date: 0.1.3 (dev names 0.1.3)" and len(pi.reboots) == 1  # done


def test_os_updates_not_while_the_pi_is_busy_or_on_hold(pi):
    pi.os_debs["0.1.2"] = list(OPENSSL)
    pi.publish("0.1.2")
    pi.pi.busy_until = pi.clock() + 10 * 3600
    assert "Waiting for the Pi to be idle" in pi.updater().check()
    assert pi.os_installed == [] and pi.reboots == []
    pi.pi.busy_until = 0
    pi.paths.hold.write_text("{}")
    assert pi.updater().check().startswith("on hold") and pi.os_installed == []


def test_os_updates_that_fail_keep_the_old_ones_and_arent_tried_again(pi):
    pi.os_debs["0.1.2"] = list(OPENSSL)
    pi.publish("0.1.2")
    pi.os_exit = 100
    result = pi.updater().check()
    assert result.startswith("ALERT: 0.1.2's OS updates (libssl3t64, openssl) didn't install (exit 100)")
    assert pi.reboots == []
    assert "didn't install here before" in pi.updater().check() and len(pi.os_installed) == 1


def test_a_newer_release_comes_first_and_its_os_updates_wait_for_it(pi):
    pi.os_debs["0.1.2"] = list(OPENSSL)
    pi.publish("0.1.3")
    assert pi.updater().check() == "updated: 0.1.2 -> 0.1.3" and pi.os_installed == []


# ---- the checks after an install, and power cuts ----------------------------------------------------------------


def test_the_health_check_counts_only_what_the_new_release_does(pi):
    """The old service keeps beating while install.sh runs: that must not pass for the new one."""
    pi.pi.last_beat = pi.clock()
    pi.install_s = 120
    pi.pi.silent.add("0.1.3")  # active, but never starts its work
    pi.publish("0.1.3")
    result = pi.updater().check()
    assert result.startswith("rolled back to 0.1.2: 0.1.3 failed (Hyperwheel didn't start its work")
    pi.publish("0.1.4")
    assert pi.updater().check() == "updated: 0.1.2 -> 0.1.4"  # a release that starts its work passes


def test_a_power_cut_during_the_health_check_has_it_done_again_and_a_bad_release_rolled_back(pi):
    pi.os_debs["0.1.3"] = list(OPENSSL)
    pi.publish("0.1.3")
    pi.pi.cut_during_health.add("0.1.3")
    with pytest.raises(PowerCut):
        pi.updater().check()
    assert pi.current() == "0.1.3" and pi.paths.pending.exists()
    pi.pi.health["0.1.3"] = "Hyperwheel's service didn't start"  # after the restart, it's clearly broken
    result = pi.updater().check()
    assert result.startswith("rolled back to 0.1.2: 0.1.3 failed (Hyperwheel's service didn't start")
    assert pi.current() == "0.1.2" and not pi.paths.pending.exists()
    assert pi.os_installed == [] and pi.reboots == []  # its OS updates never went in
    assert pi.updater().check().startswith("staying on 0.1.2: 0.1.3 failed here before")


def test_a_power_cut_during_the_checks_of_a_good_release_accepts_it_once_checked_again(pi):
    pi.publish("0.1.3")
    pi.pi.cut_during_health.add("0.1.3")
    with pytest.raises(PowerCut):
        pi.updater().check()
    assert pi.updater().check() == "updated: 0.1.2 -> 0.1.3 (checked again after a restart)"
    assert not pi.paths.pending.exists() and pi.current() == "0.1.3"
    assert pi.updater().check().startswith("up to date: 0.1.3")


def test_a_power_cut_during_the_install_after_the_switch_has_the_checks_done(pi):
    pi.publish("0.1.3")
    pi.cut_after_switch.add("0.1.3")
    with pytest.raises(PowerCut):
        pi.updater().check()
    pi.cut_after_switch.clear()
    pi.pi.health["0.1.3"] = "Orthanc didn't answer"
    assert pi.updater().check().startswith("rolled back to 0.1.2: 0.1.3 failed (Orthanc didn't answer")


def test_a_power_cut_once_the_rollback_is_back_on_the_old_release_still_marks_it_failed(pi):
    pi.publish("0.1.3")
    pi.pi.health["0.1.3"] = "Hyperwheel's service didn't start"
    pi.cut_after_switch.add("0.1.2")  # the rollback's install of 0.1.2
    with pytest.raises(PowerCut):
        pi.updater().check()
    pi.cut_after_switch.clear()
    assert pi.current() == "0.1.2"
    assert pi.updater().check().startswith("staying on 0.1.2: 0.1.3 failed here before")
    assert not pi.paths.pending.exists()


def test_a_power_cut_before_the_switch_just_tries_again(pi):
    pi.publish("0.1.3")
    real = pi.run

    def cut_before_switch(cmd):
        pi.installs.append("cut")
        raise PowerCut
    pi.run = cut_before_switch
    with pytest.raises(PowerCut):
        pi.updater().check()
    pi.run = real
    assert pi.current() == "0.1.2" and pi.paths.pending.exists()
    assert pi.updater().check() == "updated: 0.1.2 -> 0.1.3"
    assert not pi.paths.pending.exists()


def test_a_half_copied_release_folder_does_not_stop_old_releases_being_removed(pi):
    for v in ("0.1.9", "0.1.10"):
        pi.have(v)
    (pi.layout.releases / ".0.1.12.partial").mkdir()
    pi.publish("0.1.12")
    assert pi.updater().check() == "updated: 0.1.10 -> 0.1.12"
    assert sorted(p.name for p in pi.layout.releases.iterdir()) == [".0.1.12.partial", "0.1.10", "0.1.12"]


def test_os_updates_finish_an_interrupted_dpkg_first(monkeypatch):
    ran = []

    class Done:
        returncode, stdout, stderr = 0, "", ""
    monkeypatch.setattr(up.subprocess, "run", lambda cmd, **kw: ran.append(cmd[:3]) or Done())
    assert up.install_os_packages(["debs/openssl.deb"]) == 0
    assert ran[0] == ["dpkg", "--configure", "-a"] and ran[1][:2] == ["apt-get", "install"]


def test_after_a_power_cut_the_checks_wait_until_the_pi_is_idle(pi):
    """A service catching up after a restart isn't a failing release, and a rollback mustn't cut into an exam."""
    pi.publish("0.1.3")
    pi.pi.cut_during_health.add("0.1.3")
    with pytest.raises(PowerCut):
        pi.updater().check()
    pi.pi.busy_until = pi.clock() + 10 * 3600  # an exam is arriving, for longer than the updater waits
    result = pi.updater().check()
    assert result.startswith("0.1.3's checks were cut short by a restart") and pi.paths.pending.exists()
    assert pi.installs == ["0.1.3"] and pi.current() == "0.1.3"
    pi.pi.busy_until = 0
    assert pi.updater().check() == "updated: 0.1.2 -> 0.1.3 (checked again after a restart)"


def test_a_folder_in_releases_not_named_as_a_version_does_not_crash_the_prune(pi):
    for v in ("0.1.9", "0.1.10"):
        pi.have(v)
    (pi.layout.releases / "copy-of-0.1.9").mkdir()
    pi.publish("0.1.12")
    assert pi.updater().check() == "updated: 0.1.10 -> 0.1.12"
    assert sorted(p.name for p in pi.layout.releases.iterdir()) == ["0.1.10", "0.1.12", "copy-of-0.1.9"]


def test_os_updates_log_what_dpkg_says(monkeypatch, caplog):
    class Done:
        returncode, stdout, stderr = 0, "", ""

    class Dpkg(Done):
        stdout = "Setting up openssl (3.5.4-1) ..."
    monkeypatch.setattr(up.subprocess, "run", lambda cmd, **kw: Dpkg() if cmd[0] == "dpkg" else Done())
    caplog.set_level("INFO", logger="hyperwheel.updater")
    assert up.install_os_packages(["debs/openssl.deb"]) == 0
    assert "Setting up openssl" in caplog.text


# ---- the update-check script: a current release too damaged to run its own check ---------------------------


class Damaged:
    """A scratch Pi for the script hyperwheel-update.service runs. Its releases are fake: their python exits 0 (it
    imports) or 1 (damaged) and records what it was asked to run, and their install.sh switches current."""

    def __init__(self, tmp: Path):
        from hyperwheel.installer import UNITS
        self.root = tmp / "pi"
        self.opt = self.root / "opt/hyperwheel"
        self.state = self.root / "var/lib/hyperwheel-update"
        (self.root / "etc/hyperwheel").mkdir(parents=True)
        self.script = tmp / "hyperwheel-update-check.sh"
        self.script.write_text(UNITS["hyperwheel-update-check.sh"].replace("@USER@", "hyperwheel"))
        self.ran = tmp / "ran"

    def release(self, version: str, *, works: bool) -> None:
        folder = self.opt / "releases" / version
        (folder / "venv/bin").mkdir(parents=True, exist_ok=True)
        (folder / "release").mkdir(exist_ok=True)
        self.works(version, works)
        (folder / "release/install.sh").write_text(
            f'echo "install {version} $*" >>"{self.ran}"\n'
            # Run through the previous link, the installer would flip it under itself part-way through.
            f'case "$0" in */previous/*) echo "run through the previous link" >>"{self.ran}" ;; esac\n'
            f'cd "{self.opt}" && ln -sfn "$(readlink current)" previous && ln -sfn releases/{version} current\n')

    def works(self, version: str, works: bool) -> None:
        python = self.opt / "releases" / version / "venv/bin/python"
        python.write_text(f'#!/bin/sh\n[ "$1" = -m ] && echo "{version} $*" >>"{self.ran}"\nexit {0 if works else 1}\n')
        python.chmod(0o755)

    def link(self, name: str, version: str) -> None:
        (self.opt / name).unlink(missing_ok=True)
        (self.opt / name).symlink_to(f"releases/{version}")

    def check(self) -> subprocess.CompletedProcess:
        return subprocess.run(["sh", str(self.script)], capture_output=True, text=True,
                              env={**os.environ, "HYPERWHEEL_ROOT": str(self.root)})

    def runs(self) -> list[str]:
        return self.ran.read_text().splitlines() if self.ran.exists() else []

    def current(self) -> str:
        return Path(os.readlink(self.opt / "current")).name


@pytest.fixture
def damaged(tmp_path):
    d = Damaged(tmp_path)
    for v in ("0.1.27", "0.1.28"):
        d.release(v, works=True)
    d.link("previous", "0.1.27")
    d.link("current", "0.1.28")
    return d


def test_a_working_release_runs_its_own_update_check(damaged):
    assert damaged.check().returncode == 0 and damaged.runs() == ["0.1.28 -m hyperwheel update check"]
    assert not (damaged.state / "current-broken").exists()


def test_a_damaged_release_falls_back_to_the_previous_one_after_two_checks_in_a_row(damaged):
    damaged.works("0.1.28", False)
    first = damaged.check()
    assert first.returncode == 1 and damaged.runs() == [] and damaged.current() == "0.1.28"
    second = damaged.check()
    assert "ALERT: release 0.1.28 can't run its update check" in second.stdout
    assert damaged.current() == "0.1.27"
    assert damaged.runs() == [
        f"install 0.1.27 --signers {damaged.root}/etc/hyperwheel/release_allowed_signers --service-user hyperwheel",
        "0.1.27 -m hyperwheel update check"]  # then the release put back runs the check
    failed = json.loads((damaged.state / "failed.json").read_text())
    assert "went back to 0.1.27" in failed["0.1.28"]
    assert not (damaged.state / "current-broken").exists()


def test_a_check_that_works_in_between_starts_the_count_again(damaged):
    damaged.works("0.1.28", False)
    damaged.check()
    damaged.works("0.1.28", True)
    assert damaged.check().returncode == 0 and not (damaged.state / "current-broken").exists()
    damaged.works("0.1.28", False)
    damaged.check()
    assert damaged.current() == "0.1.28"  # one failed check again, not two in a row


def test_a_damaged_release_with_no_working_one_to_go_back_to_only_alerts(damaged):
    damaged.works("0.1.28", False)
    damaged.works("0.1.27", False)
    damaged.check()
    second = damaged.check()
    assert second.returncode == 1 and "no working release to go back to" in second.stdout
    assert damaged.current() == "0.1.28" and damaged.runs() == [] and not (damaged.state / "failed.json").exists()


def test_the_scripts_messages_follow_the_wording_rules():
    from hyperwheel.installer import UNITS
    said = [line for line in UNITS["hyperwheel-update-check.sh"].splitlines() if line.strip().startswith("echo \"")
            and not line.strip().startswith('echo "$n"')]
    assert len(said) == 6 and not any(";" in line for line in said)


def test_a_damaged_release_on_hold_stays(damaged):
    damaged.works("0.1.28", False)
    (damaged.root / "etc/hyperwheel/update-hold").write_text("{}\n")
    damaged.check()
    second = damaged.check()
    assert "on hold" in second.stdout and damaged.current() == "0.1.28" and damaged.runs() == []


def test_the_probe_catches_an_emptied_module_the_check_needs(tmp_path):
    """python -m hyperwheel runs __main__.py: emptied by a power cut, it runs and does nothing, so the script's
    probe must import what the check runs, not just the updater."""
    import re
    import shutil
    import sys

    from hyperwheel.installer import UNITS
    probe = re.search(r'python" -c "([^"]+)"', UNITS["hyperwheel-update-check.sh"]).group(1)
    src = Path(__file__).resolve().parents[1] / "src" / "hyperwheel"
    results = {}
    for emptied in (None, "__main__.py", "updater.py", "dashboard.py"):
        site = tmp_path / (emptied or "intact")
        shutil.copytree(src, site / "hyperwheel")
        if emptied:
            (site / "hyperwheel" / emptied).write_text("")
        run = subprocess.run([sys.executable, "-c", probe], capture_output=True,
                             env={**os.environ, "PYTHONPATH": str(site)})
        results[emptied] = run.returncode
    assert results[None] == 0 and all(results[name] != 0 for name in results if name)
