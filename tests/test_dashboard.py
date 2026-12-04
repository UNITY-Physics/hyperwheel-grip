"""The Upload Monitor and the service rounds."""

from __future__ import annotations

from dataclasses import replace

import json
import socket
import sqlite3
import sys
import threading
import urllib.request

import pytest
from conftest import PATIENT_ID, PROJECT
from fakes import FakeScanner
from test_rawpull import FOLDER, PHANTOM_RAW, phantom_study, raw

from hyperwheel import dashboard
from hyperwheel.dashboard import HEARTBEAT, make_server, snapshot
from hyperwheel.service import Service
from hyperwheel.state import Store


@pytest.fixture
def scanner(tmp_path):
    return FakeScanner(tmp_path / "scanner")


def service(env, scanner) -> Service:
    return Service(env.site, env.routing, orthanc=lambda: env.orthanc, scanner=scanner.connect, keys=env.keys,
                   clock=env.clock, synced=lambda: True, scanner_probe=lambda site: 1,
                   internet_probe=lambda routing: True, sleep=env.sleeps.append, rng=lambda: 0.5)


def snap(env, **kw):
    return snapshot(env.store, env.site, env.routing, now=env.clock(), free_bytes=lambda p: 50 * 1024 ** 3, **kw)


def test_states_an_operator_sees(env, scanner):
    from hyperwheel.organiser import Organiser
    from hyperwheel.rawpull import RawPuller
    svc = service(env, scanner)
    organiser = Organiser(env.store, env.site, env.routing, env.orthanc, clock=env.clock)
    puller = RawPuller(env.store, env.site, scanner.connect, clock=env.clock, free_bytes=lambda p: 10 ** 12)

    s = snap(env)
    assert s["headline"] == "Hyperwheel is not running" and not s["on_pi_complete"]
    assert s["general"][0]["text"].startswith("The Hyperwheel service is not running")
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    assert snap(env)["headline"] == "Everything is on GRIP"

    uid = phantom_study(env)
    for name in PHANTOM_RAW:
        raw(scanner, FOLDER, name, size=200_000)
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    s = snap(env)
    assert s["headline"] == "Fetching RRDF from the scanner" and not s["on_pi_complete"]
    card = s["studies"][0]
    assert card["session"] == "2026-10-27 13:28" and card["project"] == PROJECT
    assert card["patient_id"] == PATIENT_ID
    assert {k: v for k, v in card["strip"].items() if k != "bytes"} == {
        "dicom": {"in": False, "in_held": False, "pi": 11, "out": True, "held": False, "grip": 0},
        "rrdf": {"scanner": None, "in": True, "in_held": False, "pi": 0, "out": False, "held": False, "grip": 0}}
    assert card["state"] == "Transferring"
    assert s["transfer"] == {"scanner": {"dicom": 0, "rrdf": None}, "pi": {"dicom": 11, "rrdf": 0},
                             "grip": {"dicom": 0, "rrdf": 0}, "in": True, "out": True, "in_held": False,
                             "out_held": False, "done": False, "bar": None}  # no bar before the first listing

    svc.local_round(env.store, organiser, puller)
    svc.local_round(env.store, organiser, puller)
    s = snap(env)
    assert s["on_pi_complete"] and s["headline"] == "Uploading to GRIP"

    svc.upload_round(env.uploader())
    s = snap(env)
    assert s["headline"] == "Everything is on GRIP"
    card = s["studies"][0]
    assert card["strip"] is None and card["state"] == "On GRIP"
    # Finished: the newest session's files, all on GRIP, until the next session starts.
    assert s["transfer"]["done"] and s["transfer"]["grip"] == {"dicom": 11, "rrdf": 9} and s["transfer"]["bar"] == 1
    assert s["transfer"]["pi"] == {"dicom": 0, "rrdf": 0} and not (s["transfer"]["in"] or s["transfer"]["out"])
    assert sum(x["on_grip"] for x in card["series"]) == 11 and len(card["rrdf_files"]) == 9
    assert s["keys"] == [{"project": PROJECT, "status": "Working", "ok": True}]
    assert env.store.study_by_uid(uid).state == "uploaded"


def test_a_session_says_transferring_until_every_file_is_on_grip(env):
    """Its DICOM all on GRIP while RRDF is still on the scanner: still Transferring. A refused file or a hold has
    its own words."""
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    study = env.store.add_study("1.2.20", state="uploaded", project=PROJECT, study_date="20261027",
                                study_time="132802", stable_at=env.clock(), raw_checked_at=env.clock())
    env.store.add_file(kind="dicom", name="a.dcm", state="deleted", study_id=study.id, sop_uid="1.2.20.1")
    f = env.store.add_file(kind="rrdf", name="x_rrdf_20261027_133000.h5", state="seen", study_id=None,
                           scanner_folder=FOLDER, size=5)
    assert snap(env)["studies"][0]["state"] == "Transferring"
    env.store.update_file(f.id, study_id=study.id)
    for state in ("pulled", "sending", "confirmed"):
        env.store.move_file(f.id, state)
    assert snap(env)["studies"][0]["state"] == "On GRIP"
    env.store.add_file(kind="dicom", name="b.dcm", state="refused", study_id=study.id, sop_uid="1.2.20.2")
    assert snap(env)["studies"][0]["state"] == dashboard.REFUSED_TEXT  # stuck until a person acts: not moving
    env.store.add_study("1.2.21", state="held", project=PROJECT, study_date="20261028", study_time="090000")
    assert snap(env)["studies"][0]["state"] == dashboard.HELD_TEXT


def test_counts_say_receiving_until_they_mean_something(env):
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    study = env.store.add_study("1.2.3", state="receiving", project=None, operators_name="site_a/sandbox")
    card = snap(env)["studies"][0]
    assert card["strip"]["dicom"]["pi"] is None and card["strip"]["dicom"]["in"]  # not counted until complete
    assert card["strip"]["rrdf"]["scanner"] is None
    assert card["project"] == PROJECT  # from the routing, before the study is routed
    # More images arriving for a study already counted: the count still means something.
    env.store.add_file(kind="dicom", name="a.dcm", state="staged", study_id=study.id, sop_uid="1.2.3.4")
    assert snap(env)["studies"][0]["strip"]["dicom"]["pi"] == 1


def test_files_waiting_for_a_key_say_so_not_uploading(env):
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    study = env.store.add_study("1.2.5", state="ready", project=PROJECT, raw_checked_at=env.clock())
    env.store.add_file(kind="dicom", name="a.dcm", state="staged", study_id=study.id, sop_uid="1.2.5.1")
    assert snap(env)["headline"] == "Uploading to GRIP"  # the key not checked yet: nothing known to stop it
    for status in ("missing", "unreadable", "rejected"):
        env.store.set_key_status(PROJECT, status, "test")
        s = snap(env)
        assert s["headline"] == "Waiting for a GRIP key", status
        assert f"Uploads for {PROJECT} start once a working GRIP key is set" in s["subline"]
        assert not s["safe_to_switch_off"] and ";" not in s["subline"]  # nothing is on GRIP yet
    # Without a key nothing reaches GRIP: the scanner stays on, as for any file still to upload.
    s = snapshot(env.store, env.site, env.routing, now=env.clock(), free_bytes=lambda p: 1024 ** 3,
                 connect_state=lambda: None, update_hold=lambda: None)
    assert s["headline"] == "Waiting for a GRIP key" and not s["safe_to_switch_off"]
    assert any("nearly full" in g["text"] for g in s["general"])
    # Another project's files still go up, so the Pi is uploading (the key alert names the one that isn't).
    env.routing.projects["Other"] = replace(env.routing.projects[PROJECT], name="Other", logins=("other",))
    other = env.store.add_study("1.2.6", state="ready", project="Other", raw_checked_at=env.clock())
    env.store.add_file(kind="dicom", name="b.dcm", state="staged", study_id=other.id, sop_uid="1.2.6.1")
    env.store.set_key_status("Other", "working")
    assert snap(env)["headline"] == "Uploading to GRIP"
    env.store.set_key_status("Other", "missing")
    s = snap(env)
    assert s["headline"] == "Waiting for a GRIP key"
    assert f"Uploads for Other and {PROJECT} start" in s["subline"]
    env.store.set_key_status("Other", "working")
    env.store.set_key_status(PROJECT, "working")
    assert snap(env)["headline"] == "Uploading to GRIP"
    # A project taken out of the routing settings can't get a key, so the headline doesn't ask for one.
    env.store.set_key_status("Other", "missing")
    env.store.set_key_status(PROJECT, "missing")
    assert snap(env)["headline"] == "Waiting for a GRIP key"
    gone = env.store.add_study("1.2.7", state="ready", project="Gone", raw_checked_at=env.clock())
    env.store.add_file(kind="dicom", name="c.dcm", state="staged", study_id=gone.id, sop_uid="1.2.7.1")
    env.store.set_key_status("Gone", "missing")
    assert snap(env)["headline"] == "Uploading to GRIP"


def test_a_study_with_no_raw_data_says_so(env):
    study = env.store.add_study("1.2.4", state="ready", project=PROJECT, raw_checked_at=env.clock())
    env.store.add_file(kind="dicom", name="a.dcm", state="staged", study_id=study.id, sop_uid="1.2.4.1")
    s = snap(env)
    assert s["studies"][0]["strip"]["rrdf"] is None and s["transfer"]["pi"] == {"dicom": 1, "rrdf": 0}


def test_connect_state_is_shown(env):
    now = env.clock()
    s = snap(env, connect_state=lambda: {"signed_in": True, "checked_at": now})
    assert s["connect"] == {"ok": True, "problem": False, "text": "signed in"}
    s = snap(env, connect_state=lambda: {"signed_in": False, "checked_at": now})
    assert s["connect"]["problem"] and "not signed in" in s["connect"]["text"]
    assert snap(env, connect_state=lambda: None)["connect"]["text"] == "not checked yet"


def test_unrouted_studies_are_never_shown(env):
    phantom_study(env, operators="hospital/clinical")
    assert snap(env)["studies"] == []


def test_unrouted_studies_are_not_shown_while_their_images_arrive(env):
    env.store.add_study("1.2.5", state="receiving", project=None, operators_name="hospital/clinical")
    env.store.add_study("1.2.6", state="stable", project=None, operators_name=None)
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    s = snap(env)
    assert s["studies"] == []
    # Hidden, but still arriving: never "safe to switch off" while they are.
    assert s["headline"] == "Receiving images from the scanner" and not s["safe_to_switch_off"]


def test_the_row_leaves_out_the_dot_with_no_project():
    assert 'st.project ? st.session + " · " + st.project : st.session' in dashboard.SCRIPT


def test_a_held_study_with_no_project_is_still_shown(env):
    # Held for images from two logins, before it was routed: the data manager has to see it.
    study = env.store.add_study("1.2.7", state="held", project=None, operators_name="hospital/clinical")
    env.store.raise_flag("MIXED_LOGINS", "Images from more than one login.", study_id=study.id, level="hold")
    card = snap(env)["studies"][0]
    assert card["project"] == "" and card["flags"][0]["level"] == "hold"


def test_attention_and_key_problems(env):
    (env.site.keys_dir / f"{PROJECT}.json").unlink()
    env.stage_study(n_dicom=1, raw_sizes=())
    env.uploader().run_once()
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    s = snap(env)
    assert s["attention"]
    assert s["keys"][0]["status"] == "No key stored" and not s["keys"][0]["ok"]
    assert any("GRIP key" in f["text"] for f in s["general"])


def test_low_disk_and_clock_messages(env):
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    s = snapshot(env.store, env.site, env.routing, now=env.clock(), free_bytes=lambda p: 2 * 1024 ** 3,
                 clock_synced=False)
    texts = [f["text"] for f in s["general"]]
    assert any("nearly full" in t for t in texts) and any("clock" in t for t in texts)


def test_upload_waits_for_the_clock(env):
    env.stage_study(n_dicom=1, raw_sizes=())
    svc = Service(env.site, env.routing, orthanc=lambda: env.orthanc, keys=env.keys, clock=env.clock,
                  synced=lambda: False, internet_probe=lambda routing: True)
    svc.upload_round(env.uploader())
    assert env.fake.requests == []


def test_page_and_api_over_http(env):
    phantom_study(env)
    server = make_server(env.site, env.routing, bind="127.0.0.1", port=0, now=env.clock, synced=lambda: True)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with urllib.request.urlopen(base + "/") as r:
            assert "Upload Monitor" in r.read().decode()
            assert "default-src 'self'" in r.headers["Content-Security-Policy"]
        with urllib.request.urlopen(base + "/api/status") as r:
            body = json.loads(r.read())
        assert body["studies"][0]["project"] == PROJECT
    finally:
        server.shutdown()
        server.server_close()


def test_session_card_says_id_not_patient_id():
    assert '"ID: " + (st.patient_id' in dashboard.SCRIPT and "Patient ID" not in dashboard.SCRIPT


def test_a_long_dataset_name_or_key_status_wraps_on_a_phone():
    page = dashboard.PAGE
    assert ".key { display:flex; flex-wrap:wrap;" in page
    assert ".key > span { min-width:0; overflow-wrap:anywhere; }" in page
    assert ".study-title { font-weight:600; font-size:19px; overflow-wrap:anywhere; }" in page


def test_page_never_inserts_data_as_html():
    assert "innerHTML" not in dashboard.SCRIPT and "insertAdjacentHTML" not in dashboard.SCRIPT


def test_dashboard_store_is_read_only(env):
    ro = Store(env.site.state_db, readonly=True)
    with pytest.raises(Exception):
        ro.set_cursor("x", 1)
    ro.close()


def test_a_second_service_on_the_same_state_store_refuses_to_start(env, tmp_path):
    import subprocess
    import sys
    from hyperwheel.service import AlreadyRunning, single_instance
    with single_instance(env.site.state_db):
        with pytest.raises(AlreadyRunning):
            with single_instance(env.site.state_db):
                pass
        # Also from another process (as two runs of `hyperwheel run` would be).
        code = ("import sys; from pathlib import Path; from hyperwheel.service import single_instance, AlreadyRunning\n"
                f"try:\n  with single_instance(Path({str(env.site.state_db)!r})): sys.exit(0)\n"
                "except AlreadyRunning: sys.exit(3)")
        assert subprocess.run([sys.executable, "-c", code]).returncode == 3
    with single_instance(env.site.state_db):  # free again once the first has stopped
        pass


def test_a_loop_that_cannot_start_stops_the_service(env):
    """Seen on the dev Pi: the Orthanc login couldn't be read, a loop thread died, and the process
    stayed 'active' doing nothing. Now the service stops with an error, so systemd restarts it."""
    def no_orthanc():
        raise RuntimeError("orthanc login can't be read")
    svc = Service(env.site, env.routing, orthanc=no_orthanc, keys=env.keys, clock=env.clock, synced=lambda: True)
    safety = threading.Timer(10, svc.stop.set)  # only if the service failed to stop by itself
    safety.daemon = True
    safety.start()
    svc.run()
    safety.cancel()
    assert svc.failed


def test_an_update_hold_is_shown(env):
    s = snap(env, update_hold=lambda: "Updates are on hold since 2026-11-06 15:00: site visit.")
    assert {"level": "flag", "text": "Updates are on hold since 2026-11-06 15:00: site visit."} in s["general"]
    assert not any("on hold" in g["text"] for g in snap(env, update_hold=lambda: None)["general"])


def test_a_study_with_no_raw_data_on_the_scanner_is_complete_at_the_first_look(env, scanner):
    """The scanner makes DICOM from raw data, so no folder when the DICOM is in means there's no raw data."""
    from hyperwheel.organiser import Organiser
    from hyperwheel.rawpull import RawPuller
    svc = service(env, scanner)
    organiser = Organiser(env.store, env.site, env.routing, env.orthanc, clock=env.clock)
    puller = RawPuller(env.store, env.site, scanner.connect, clock=env.clock, free_bytes=lambda p: 10 ** 12)
    uid = phantom_study(env)
    svc.local_round(env.store, organiser, puller)
    svc.upload_round(env.uploader())
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    s = snap(env)
    assert env.store.study_by_uid(uid).state == "uploaded"
    assert s["headline"] == "Everything is on GRIP" and s["safe_to_switch_off"]
    assert s["studies"][0]["strip"] is None and s["studies"][0]["rrdf_files"] == []


def test_a_scanner_that_cant_be_read_doesnt_count_as_no_raw_data(env, scanner):
    from hyperwheel.organiser import Organiser
    from hyperwheel.rawpull import RawPuller

    def unreachable():
        raise OSError("no route to host")

    svc = service(env, scanner)
    organiser = Organiser(env.store, env.site, env.routing, env.orthanc, clock=env.clock)
    puller = RawPuller(env.store, env.site, unreachable, clock=env.clock, free_bytes=lambda p: 10 ** 12)
    phantom_study(env)
    svc.local_round(env.store, organiser, puller)
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    s = snap(env)
    assert s["studies"][0]["strip"]["rrdf"]["scanner"] is None and not s["on_pi_complete"]


def test_the_upload_monitor_also_listens_on_the_pi_itself():
    assert dashboard.addresses("192.168.99.1") == ["192.168.99.1", "127.0.0.1"]
    for covers_it in ("127.0.0.1", "127.0.1.1", "localhost", "0.0.0.0", ""):
        assert dashboard.addresses(covers_it) == [covers_it]  # never two listeners on one port


def test_an_address_the_pi_doesnt_have_yet_is_bound_on_linux(monkeypatch):
    """Python's socket module names IP_FREEBIND only from 3.14. Trixie has 3.13, so it's set by its number."""
    from hyperwheel import reach

    class Sock:
        def __init__(self):
            self.options = []

        def setsockopt(self, *args):
            self.options.append(args)

    sock = Sock()
    monkeypatch.setattr(reach.sys, "platform", "linux")
    reach.allow_unassigned_address(sock)
    assert sock.options == [(socket.IPPROTO_IP, 15, 1)]
    monkeypatch.setattr(reach.sys, "platform", "darwin")
    sock = Sock()
    reach.allow_unassigned_address(sock)
    assert sock.options == []


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only (CI)")
def test_the_hotspot_address_binds_before_the_hotspot_is_up():
    from http.server import BaseHTTPRequestHandler

    from hyperwheel import viewer
    for server_class in (dashboard.Server, viewer.Server):
        server = server_class(("192.168.99.1", 0), BaseHTTPRequestHandler)  # not an address this machine has
        server.server_close()


def test_the_pis_own_bookmark_and_start_page_open_the_upload_monitor_on_127_0_0_1():
    import re
    from pathlib import Path
    files = Path(__file__).resolve().parents[1] / "image/files"
    bookmarks = (files / "usr/local/share/hyperwheel/chromium-bookmarks.html").read_text()
    urls = {name: url for url, name in re.findall(r'<DT><A HREF="([^"]+)">([^<]+)</A>', bookmarks)}
    assert urls == {"Scanner": "https://10.42.0.1:8080/", "Upload Monitor": "http://127.0.0.1:5000/",
                    "Orthanc Explorer 2": "http://127.0.0.1:8442/ui/app/"}
    policy = json.loads((files / "etc/chromium/policies/managed/hyperwheel.json").read_text())
    assert policy["HomepageLocation"] == "http://127.0.0.1:5000/"
    assert policy["RestoreOnStartup"] == 4 and policy["RestoreOnStartupURLs"] == ["http://127.0.0.1:5000/"]
    assert policy["BrowserSignin"] == 0 and policy["SyncDisabled"] is True


def test_a_dataset_is_shown_by_its_client_id(env):
    from hyperwheel.config import Routing
    named = replace(env.routing.projects[PROJECT], client_id="unity/site-a-sandbox")
    env.routing = Routing(projects={PROJECT: named})
    env.store.add_study("1.2.8", state="ready", project=PROJECT, raw_checked_at=env.clock())
    env.store.add_study("1.2.9", state="receiving", operators_name="site_a/sandbox")
    s = snap(env)
    assert [c["project"] for c in s["studies"]] == ["unity/site-a-sandbox", "unity/site-a-sandbox"]
    assert s["keys"][0]["project"] == "unity/site-a-sandbox"


def test_a_named_dataset_shows_its_name_on_sessions_and_both_by_its_key(env):
    from hyperwheel.config import Routing
    named = replace(env.routing.projects[PROJECT], client_id="site-a-sandbox", display_name="Sandbox")
    env.routing = Routing(projects={PROJECT: named})
    study = env.store.add_study("1.2.10", state="ready", project=PROJECT, raw_checked_at=env.clock())
    env.store.add_file(kind="dicom", name="a.dcm", state="staged", study_id=study.id, sop_uid="1.2.10.1")
    env.store.set_key_status(PROJECT, "rejected")
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    s = snap(env)
    assert s["studies"][0]["project"] == "Sandbox"
    assert s["keys"][0]["project"] == "Sandbox (site-a-sandbox)"
    assert "Uploads for Sandbox (site-a-sandbox) start once a working GRIP key is set" in s["subline"]
    env.store.add_study("1.2.9", state="receiving", operators_name="site_a/sandbox")  # not routed yet
    assert [c["project"] for c in snap(env)["studies"]] == ["Sandbox", "Sandbox"]


def test_a_session_sent_again_and_still_arriving_keeps_the_scanner_on(env):
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    env.store.add_study("1.2.70", state="unrouted", stable_at=None, operators_name="site_a/sandbox")
    s = snap(env)
    assert not s["on_pi_complete"] and s["headline"] == "Receiving images from the scanner" and s["studies"] == []


def test_a_session_sent_again_that_never_finished_stops_counting_as_receiving_after_an_hour(env):
    from hyperwheel.organiser import STUCK_S
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    env.store.add_study("1.2.71", state="unrouted", stable_at=None, operators_name="site_a/sandbox")
    env.advance(STUCK_S + 1)
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    assert snap(env)["on_pi_complete"]



def test_a_listing_that_is_due_holds_safe_to_switch_off(env, scanner):
    """Before the first listing, and again once a second part has finished arriving."""
    from hyperwheel.organiser import Organiser
    from hyperwheel.rawpull import RawPuller
    svc = service(env, scanner)
    organiser = Organiser(env.store, env.site, env.routing, env.orthanc, clock=env.clock)
    puller = RawPuller(env.store, env.site, scanner.connect, clock=env.clock, free_bytes=lambda p: 10 ** 12)
    uid = phantom_study(env)
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    assert not snap(env)["safe_to_switch_off"]  # its folder not listed yet
    svc.local_round(env.store, organiser, puller)
    svc.upload_round(env.uploader())
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    assert snap(env)["safe_to_switch_off"]
    study = env.store.study_by_uid(uid)
    env.store.update_study(study.id, stable_at=env.clock(), raw_checked_at=None)  # a second part finished arriving
    assert not snap(env)["safe_to_switch_off"]



def test_show_sequences_lists_what_the_pi_recorded_even_after_local_deletion(env, scanner):
    """DICOM by series (number, description, n/n on GRIP) and RRDF by the sequence part of its name. Not paired.
    The scanner's "-NOT FOR DIAGNOSTIC USE" ending is left out, and a sequence run twice shows each run's time."""
    from conftest import make_dicom
    from pydicom.uid import generate_uid

    from hyperwheel.organiser import Organiser
    from hyperwheel.rawpull import RawPuller
    uid, flair, t2 = generate_uid(), generate_uid(), generate_uid()
    for series, number, description, acq in ((t2, 7, "T2 AXI Fast-NOT FOR DIAGNOSTIC USE", "135907"),
                                             (flair, 3, "FLAIR ISO", "134807"),
                                             (flair, 3, "FLAIR ISO", "134807")):
        _, data = make_dicom(uid, series, acq=acq, description=description, series_number=number)
        env.orthanc.receive(data)
    env.orthanc.stable(uid)
    Organiser(env.store, env.site, env.routing, env.orthanc, clock=env.clock).follow()
    raw(scanner, FOLDER, "fse_fast_t2_rrdf_20261027_135907.h5")
    raw(scanner, FOLDER, "fse_fast_t2_rrdf_20261027_140215.h5")
    raw(scanner, FOLDER, "T2map_CALIPR_UNITY_v1100_beta1.user_rrdf_20261027_134807.h5")
    puller = RawPuller(env.store, env.site, scanner.connect, clock=env.clock, free_bytes=lambda p: 10 ** 12)
    puller.pull_once()
    puller.pull_once()
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    card = snap(env)["studies"][0]
    assert card["series"] == [{"number": "3", "description": "FLAIR ISO", "total": 2, "on_grip": 0},
                              {"number": "7", "description": "T2 AXI Fast", "total": 1, "on_grip": 0}]
    assert card["rrdf_files"] == [{"name": "T2map_CALIPR_UNITY_v1100_beta1.user", "on_grip": False},
                                  {"name": "fse_fast_t2 · 13:59:07", "on_grip": False},
                                  {"name": "fse_fast_t2 · 14:02:15", "on_grip": False}]  # in scan order

    env.uploader().run_once()
    assert not [p for p in env.site.staging_dir.rglob("*") if p.is_file()]  # local copies deleted
    card = snap(env)["studies"][0]
    assert [(x["number"], x["on_grip"], x["total"]) for x in card["series"]] == [("3", 2, 2), ("7", 1, 1)]
    assert card["series"][1]["description"] == "T2 AXI Fast"
    assert all(x["on_grip"] for x in card["rrdf_files"])
    assert PATIENT_ID not in json.dumps({k: card[k] for k in ("series", "rrdf_files")})


def test_show_sequences_stays_open_across_the_refresh_and_is_closed_at_first():
    script = dashboard.SCRIPT
    assert 'el("details", "seq")' in script and "det.open = openLists.has(st.id)" in script
    assert "openLists.add(st.id)" in script and "openLists.delete(st.id)" in script
    # A DICOM series reads like an RRDF file: "On GRIP" or "Not on GRIP yet", never a count.
    assert 'const row = (name, done) => [name, done ? "On GRIP" : "Not on GRIP yet", done];' in script
    assert 'x.total > 0 && x.on_grip === x.total))))' in script and '"/" + x.total' not in script


def test_an_odd_series_number_never_breaks_the_page(env):
    """isdigit() is true for "²", which int() refuses: one such upload through OE2 mustn't stop /api/status (the
    updater's idle and health checks read it too)."""
    study = env.store.add_study("1.2.11", state="ready", project=PROJECT, raw_checked_at=env.clock())
    for i, number in enumerate(("\u00b2", " 4 ", None)):
        env.store.add_file(kind="dicom", name=f"{i}.dcm", state="staged", study_id=study.id, sop_uid=f"1.2.11.{i}",
                           series_uid=f"1.2.11.9.{i}", series_number=number)
    assert [x["number"] for x in snap(env)["studies"][0]["series"]] == ["\u00b2", "4", ""]


def test_series_follow_the_exam_by_time_then_by_arrival(env):
    """The DWI run first comes first, whatever its number. Series with the same time (or none) keep the order they
    arrived in."""
    study = env.store.add_study("1.2.12", state="ready", project=PROJECT, raw_checked_at=env.clock())
    for i, (number, time) in enumerate((("3", "2026-12-04T15:20:00"), ("201", "2026-12-04T15:05:00"),
                                        ("206", "2026-12-04T15:05:00"), ("202", "2026-12-04T15:05:00"),
                                        ("9", None))):
        env.store.add_file(kind="dicom", name=f"{i}.dcm", state="staged", study_id=study.id, sop_uid=f"1.2.12.{i}",
                           series_uid=f"1.2.12.9.{i}", series_number=number, acquisition_time=time)
    assert [x["number"] for x in snap(env)["studies"][0]["series"]] == ["9", "201", "206", "202", "3"]


def test_the_transfer_view_moves_only_where_files_move_and_turns_amber_where_they_are_held(env):
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    study = env.store.add_study("1.2.9", state="uploading", project=PROJECT, study_date="20261027",
                                study_time="132802", stable_at=env.clock(), raw_checked_at=env.clock())
    env.store.add_file(kind="dicom", name="a.dcm", state="staged", study_id=study.id, sop_uid="1.2.9.1")
    env.store.add_file(kind="dicom", name="b.dcm", state="deleted", study_id=study.id, sop_uid="1.2.9.2")
    env.store.add_file(kind="rrdf", name="x_rrdf_20261027_133000.h5", state="seen", study_id=None,
                       scanner_folder=FOLDER, size=5)

    def lines(**kw):
        t = snap(env, **kw)["transfer"]
        return t["in"], t["in_held"], t["out"], t["out_held"]

    t = snap(env)["transfer"]
    assert (t["scanner"], t["pi"], t["grip"]) == ({"dicom": 0, "rrdf": 1}, {"dicom": 1, "rrdf": 0},
                                                  {"dicom": 1, "rrdf": 0})
    assert lines() == (True, False, True, False)
    assert lines(clock_synced=False) == (True, False, False, False)  # uploads wait, nothing is held

    env.store.raise_flag("RAW_LOGIN_REFUSED", "The scanner refused the RRDF login.", level="alert")
    assert lines() == (False, True, True, False)  # RRDF held on the scanner: amber, no dots
    env.store.clear_flags("RAW_LOGIN_REFUSED")
    env.store.raise_flag("RAW_PULL_FAILING", "RRDF can't be fetched from the scanner.", level="alert")
    assert lines() == (False, True, True, False)  # fetching keeps failing while the scanner answers: the same
    env.store.clear_flags("RAW_PULL_FAILING")

    env.store.set_key_status(PROJECT, "rejected")
    assert lines() == (True, False, False, True)  # held on the Pi until a working key is set
    env.store.set_key_status(PROJECT, "working")

    env.store.add_file(kind="dicom", name="c.dcm", state="refused", study_id=study.id, sop_uid="1.2.9.3")
    assert lines() == (True, False, True, False)  # one refused, the other still uploading: it moves
    env.store.move_file(env.store.files(study.id, kind="dicom", states=("staged",))[0].id, "sending")
    env.store.move_file(env.store.files(study.id, kind="dicom", states=("sending",))[0].id, "confirmed")
    assert lines()[2:] == (False, True)  # only the refused file is left: amber

    env.advance(600)  # the service stopped: nothing moves
    assert lines() == (False, True, False, True)


def test_the_bar_counts_bytes_and_waits_for_the_first_listing(env):
    """RRDF files are far bigger than DICOM: by file count the bar would race ahead and then crawl."""
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    study = env.store.add_study("1.2.10", state="uploading", project=PROJECT, study_date="20261027",
                                study_time="132802", stable_at=env.clock())
    env.store.add_file(kind="dicom", name="a.dcm", state="deleted", study_id=study.id, sop_uid="1.2.10.1", size=100)
    env.store.add_file(kind="dicom", name="b.dcm", state="staged", study_id=study.id, sop_uid="1.2.10.2", size=100)
    assert snap(env)["transfer"]["bar"] is None  # its folder isn't listed yet: no bar
    env.store.add_file(kind="rrdf", name="x_rrdf_20261027_133000.h5", state="seen", study_id=None,
                       scanner_folder=FOLDER, size=800)
    t = snap(env)["transfer"]
    assert t["bar"] == pytest.approx(0.1)  # 1 of 3 files, but 100 of 1000 bytes
    assert 'set("t-sum", t.bar === null ? "" : onGrip + " of " + total + " files on GRIP");' in dashboard.SCRIPT


def test_the_finished_view_stays_a_minute_then_fades_and_a_new_session_brings_it_back(env):
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    study = env.store.add_study("1.2.12", state="uploaded", project=PROJECT, stable_at=env.clock(),
                                raw_checked_at=env.clock())
    env.store.add_file(kind="dicom", name="a.dcm", state="deleted", study_id=study.id, sop_uid="1.2.12.1", size=9)
    env.advance(59)
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    assert snap(env)["transfer"]["done"]
    env.advance(2)
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    s = snap(env)
    assert s["transfer"] is None and s["headline"] == "Everything is on GRIP"  # the headline stays
    env.store.add_study("1.2.13", state="receiving", project=None, operators_name="site_a/sandbox")
    assert snap(env)["transfer"]["in"]  # a new session: back again
    script, page = dashboard.SCRIPT, dashboard.PAGE
    assert ".twrap { overflow:hidden; transition:height .5s ease, opacity .5s ease; }" in page
    assert "@media (prefers-reduced-motion: reduce) { .twrap { transition:none; } }" in page
    assert 'window.matchMedia("(prefers-reduced-motion: reduce)").matches' in script


def test_one_transfer_view_updated_in_place_and_still_under_reduced_motion():
    page, script = dashboard.PAGE, dashboard.SCRIPT
    assert page.count('id="transfer"') == 1 and "strip(" not in script  # one view for the Pi, none per session
    body = script[script.index("function transfer(t"):script.index("// Sessions whose")]
    assert "createElement" not in body and "replaceChildren" not in body  # numbers change, the lines don't restart
    # The dots move by script (Safari on an iPad didn't run the CSS animation), and stand still under reduced motion.
    assert "animation" not in page and "requestAnimationFrame(flow)" in script
    assert 'const moving = transferShown && document.querySelector(".flow.on");' in script  # stops while hidden
    assert 'if (!moving || matchMedia("(prefers-reduced-motion: reduce)").matches) { flowing = false; return; }' in script
    assert "http" not in page.split("<body>")[1]  # nothing loaded from the internet


def test_a_page_opened_on_0_1_26_keeps_working_and_later_pages_reload_on_a_new_release(env):
    """0.1.26's page reads these fields and has no reload, so they stay for one release. Later pages reload."""
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    study = env.store.add_study("1.2.9", state="uploading", project=PROJECT, raw_checked_at=env.clock())
    env.store.add_file(kind="dicom", name="a.dcm", state="deleted", study_id=study.id, sop_uid="1.2.9.1")
    env.store.add_file(kind="dicom", name="b.dcm", state="staged", study_id=study.id, sop_uid="1.2.9.2")
    s = snap(env)
    for field in ("headline", "subline", "badge", "badge_style", "safe_to_switch_off", "general", "keys",
                  "site", "updated", "free_gb", "upload_mb_s"):
        assert field in s
    assert {"text", "ok", "problem"} <= s["connect"].keys()
    card = s["studies"][0]
    assert {"session", "project", "state", "patient_id", "flags"} <= card.keys()
    assert card["dicom"] == {"total": 2, "on_grip": 1, "text": "DICOM 1/2 on GRIP"}
    assert card["raw"] == {"total": 0, "on_grip": 0, "still_fetching": False, "text": "No RRDF"}

    from hyperwheel import __version__
    assert s["version"] == __version__
    assert "if (version && s.version !== version) return location.reload();" in dashboard.SCRIPT



def test_the_pi_counts_dicom_live_as_it_arrives_and_the_scanner_stays_unknown(env):
    """While a send arrives, the Pi's DICOM count goes up with each image (the organiser counts them: the files are
    recorded only once the send is complete), and the scanner's count isn't known (a dash). A second part of the
    exam counts on from what is still on the Pi."""
    from conftest import make_dicom
    from pydicom.uid import generate_uid

    from hyperwheel.organiser import ARRIVED, Organiser
    organiser = Organiser(env.store, env.site, env.routing, env.orthanc, clock=env.clock)
    uid, series = generate_uid(), generate_uid()
    env.store.set_cursor(HEARTBEAT, int(env.clock()))

    def counts():
        t = snap(env)["transfer"]
        return t["scanner"]["dicom"], t["pi"]["dicom"], t["grip"]["dicom"], t["bar"]

    for expected in (1, 2, 3):
        env.orthanc.receive(make_dicom(uid, series)[1])
        organiser.follow()
        assert counts() == (None, expected, 0, None)  # no bar while images arrive
    env.orthanc.stable(uid)
    env.advance(1)
    organiser.follow()
    assert counts()[:3] == (0, 3, 0)  # the recorded files now

    for expected in (4, 5):  # a second part, before the first is on GRIP
        env.orthanc.receive(make_dicom(uid, series)[1])
        organiser.follow()
        assert counts() == (None, expected, 0, None)
    env.orthanc.stable(uid)
    env.advance(1)
    organiser.follow()
    assert counts()[:3] == (0, 5, 0)
    env.uploader().run_once()
    assert counts()[:3] == (0, 0, 5)

    env.orthanc.receive(make_dicom(uid, series)[1])  # a third part, after everything went up
    organiser.follow()
    assert counts() == (None, 1, 5, None)
    study = env.store.study_by_uid(uid)
    env.orthanc.stable(uid)
    env.advance(1)
    organiser.follow()
    organiser.housekeeping()  # the count of a send that has arrived isn't kept
    assert env.store.cursor(f"{ARRIVED}{study.id}") == 0
    assert "countOver" not in dashboard.SCRIPT and "batches" not in dashboard.SCRIPT


def test_the_pi_count_never_drops_while_a_send_is_recorded(env):
    """Once a send has all arrived, its images are recorded one by one: the count stays at what arrived until the
    recorded files catch up."""
    from hyperwheel.organiser import ARRIVED
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    study = env.store.add_study("1.2.13", state="stable", project=PROJECT, study_date="20261027",
                                study_time="132802")
    env.store.set_cursor(f"{ARRIVED}{study.id}", 5)
    for i in range(2):
        env.store.add_file(kind="dicom", name=f"{i}.dcm", state="staged", study_id=study.id, sop_uid=f"1.2.13.{i}")
    assert snap(env)["transfer"]["pi"]["dicom"] == 5


def test_a_failed_count_never_stops_staging(env, caplog, monkeypatch):
    """The count of arrived images is for the Upload Monitor only. If writing it fails, the images are still
    recorded and staged, the change log moves on, and the failure is logged."""
    from conftest import make_dicom
    from pydicom.uid import generate_uid

    from hyperwheel.organiser import ARRIVED, CURSOR, Organiser
    real = env.store.set_cursor

    def failing(name, value):
        if name.startswith(ARRIVED):
            raise sqlite3.OperationalError("disk I/O error")
        return real(name, value)

    monkeypatch.setattr(env.store, "set_cursor", failing)
    monkeypatch.setattr(env.store, "delete_cursors", lambda *a, **k: (_ for _ in ()).throw(
        sqlite3.OperationalError("disk I/O error")))
    organiser = Organiser(env.store, env.site, env.routing, env.orthanc, clock=env.clock)
    uid, series = generate_uid(), generate_uid()
    for _ in range(3):
        env.orthanc.receive(make_dicom(uid, series)[1])
    assert organiser.follow() == 3
    env.orthanc.stable(uid)
    env.advance(1)
    organiser.follow()
    organiser.housekeeping()
    study = env.store.study_by_uid(uid)
    assert study.state == "ready" and env.store.cursor(CURSOR) > 0
    assert [f.state for f in env.store.files(study.id)] == ["staged"] * 3
    assert "the count of arrived images wasn't updated" in caplog.text
    assert "old counts of arrived images weren't removed" in caplog.text
    env.uploader().run_once()
    assert all(f.state == "deleted" for f in env.store.files(study.id))
