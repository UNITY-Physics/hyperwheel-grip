"""The organiser: Orthanc's change log -> studies, routing, staging and checks."""

from __future__ import annotations

import hashlib
import io
from dataclasses import replace
from pathlib import Path

from conftest import PATIENT_ID, PROJECT, make_dicom
from pydicom.uid import generate_uid

import pydicom
import pytest

from hyperwheel import checks, dashboard
from hyperwheel.config import Project, Routing
from hyperwheel.organiser import CURSOR, Organiser


def organiser(env, **site_changes) -> Organiser:
    site = replace(env.site, **site_changes) if site_changes else env.site
    return Organiser(env.store, site, env.routing, env.orthanc, clock=env.clock)


def scan(env, n=3, *, study_uid=None, stable=True, **kw) -> str:
    study_uid = study_uid or generate_uid()
    series = generate_uid()
    for i in range(n):
        _, data = make_dicom(study_uid, series, acq=f"1334{10 + i:02d}", **kw)
        env.orthanc.receive(data)
    if stable:
        env.orthanc.stable(study_uid)
    return study_uid


def codes(env, study):
    return {f.code for f in env.store.open_flags(study_id=study.id)}


def test_routed_study_is_staged_unchanged_and_ready(env):
    uid = scan(env)
    assert organiser(env).follow() == 4
    study = env.store.study_by_uid(uid)
    assert study.state == "ready" and study.project == PROJECT
    assert study.last_acquisition == "2026-10-27T13:34:12"
    files = env.store.files(study.id, kind="dicom")
    assert len(files) == 3
    for f in files:
        path = Path(f.path)
        assert path == env.site.staging_dir / PROJECT / uid / "DICOM" / f"{f.sop_uid}.dcm"
        original = env.orthanc.instances[f.orthanc_instance_id][0]
        assert path.read_bytes() == original and f.sha256 == hashlib.sha256(original).hexdigest()
    assert env.store.cursor(CURSOR) == 4
    assert organiser(env).follow() == 0  # nothing new


def test_unrouted_login_is_deleted_and_never_staged(env):
    uid = scan(env, operators="hospital/clinical")
    organiser(env).follow()
    study = env.store.study_by_uid(uid)
    assert study.state == "purged" and study.project is None
    assert study.patient_id is None and study.patient_name is None
    assert env.orthanc.deleted_studies == [env.orthanc.study_id(uid)]
    assert env.store.files(study.id) == []
    assert not (env.site.staging_dir).exists() or not any(env.site.staging_dir.rglob("*.dcm"))


def test_login_without_slash_is_unrouted(env):
    uid = scan(env, operators="admin")
    organiser(env).follow()
    assert env.store.study_by_uid(uid).state == "purged"


def test_mixed_logins_hold_the_study(env):
    uid = generate_uid()
    scan(env, n=1, study_uid=uid, stable=False)
    scan(env, n=1, study_uid=uid, operators="hospital/clinical")
    organiser(env).follow()
    study = env.store.study_by_uid(uid)
    assert study.state == "held"
    flags = env.store.open_flags(study_id=study.id)
    assert [(f.code, f.level) for f in flags] == [("MIXED_LOGINS", "hold")]
    assert env.store.files(study.id) == [] and env.orthanc.deleted_studies == []


def test_bad_uid_is_held_in_orthanc(env):
    _, data = make_dicom("1.2.3.abc", generate_uid())
    iid = env.orthanc.receive(data)
    env.orthanc.stable("1.2.3.abc")
    organiser(env).follow()
    assert env.store.studies() == []
    flags = env.store.open_flags()
    assert [(f.code, f.level, f.ref) for f in flags] == [("BAD_UID", "hold", iid)]
    assert iid in env.orthanc.instances


def test_late_instance_reopens_the_study_and_is_staged(env):
    uid = scan(env, n=2)
    organiser(env).follow()
    study = env.store.study_by_uid(uid)
    for state in ("uploading", "uploaded"):
        env.store.move_study(study.id, state)
    _, data = make_dicom(uid, generate_uid(), acq="141317")
    env.orthanc.receive(data)
    organiser(env).follow()
    assert env.store.study(study.id).state == "receiving"
    env.orthanc.stable(uid)
    organiser(env).follow()
    study = env.store.study(study.id)
    assert study.state == "ready" and study.last_acquisition == "2026-10-27T14:13:17"
    assert len(env.store.files(study.id, kind="dicom")) == 3


def test_instance_sent_again_after_upload_is_staged_again(env):
    uid = scan(env, n=1)
    organiser(env).follow()
    study = env.store.study_by_uid(uid)
    f = env.store.files(study.id)[0]
    for state in ("sending", "confirmed", "deleted"):
        env.store.move_file(f.id, state)
    Path(f.path).unlink()
    env.store.move_study(study.id, "uploading")
    env.orthanc.receive(env.orthanc.instances[f.orthanc_instance_id][0])
    env.orthanc.stable(uid)
    organiser(env).follow()
    assert env.store.file(f.id).state == "staged" and Path(f.path).exists()


def test_patient_id_problems_are_flagged_but_sent_unchanged(env):
    uid = scan(env, n=1, patient_id=" R2-0042")
    organiser(env).follow()
    study = env.store.study_by_uid(uid)
    assert study.state == "ready" and study.patient_id == " R2-0042"
    assert codes(env, study) == {"PATIENT_ID_SPACES"}

    blank = scan(env, n=1, patient_id="", patient_name="^ ^")  # no name to fill it in from
    organiser(env).follow()
    assert codes(env, env.store.study_by_uid(blank)) == {"BLANK_PATIENT_ID"}
    assert env.store.study_by_uid(blank).state == "ready"
    assert "MISSING_" in env.store.open_flags(study_id=env.store.study_by_uid(blank).id)[0].detail
    assert env.store.open_flags(study_id=study.id)[0].detail.startswith("The ID starts or ends with a space.")


def test_patient_id_0_is_flagged_as_blank_and_says_what_the_scanner_sent(env):
    """Swoop software 9.0.1 sends 0 when the field is left empty."""
    uid = scan(env, n=1, patient_id="0", patient_name="")
    organiser(env).follow()
    study = env.store.study_by_uid(uid)
    assert study.state == "ready" and study.patient_id == "0"  # flagged, not held, sent unchanged
    flags = env.store.open_flags(study_id=study.id)
    assert [f.code for f in flags] == ["BLANK_PATIENT_ID"]
    assert flags[0].detail.startswith("The ID is blank (the scanner sent 0).")
    assert "MISSING_" not in flags[0].detail


def test_patient_id_pattern_and_name(env):
    env.routing = Routing(projects={PROJECT: replace(env.routing.projects[PROJECT], patient_id_pattern=r"R2-\d{4}")})
    uid = scan(env, n=1, patient_id="R2-042", patient_name="R2-0042^Baby")
    organiser(env).follow()
    assert codes(env, env.store.study_by_uid(uid)) == {"PATIENT_ID_PATTERN", "PATIENT_ID_NAME_DIFFER"}
    details = {f.code: f.detail for f in env.store.open_flags(study_id=env.store.study_by_uid(uid).id)}
    assert details["PATIENT_ID_PATTERN"].startswith("The ID doesn't look like this study's IDs.")
    assert details["PATIENT_ID_NAME_DIFFER"] == ("The name contains a different ID, which suggests a typo "
                                                 "in one of them.")
    assert not any("Patient ID" in d for d in details.values())


def test_phantom_checks_only_with_a_phantom_id(env):
    uid = scan(env, n=1, patient_id="R2-0001", description="Temperature Vial Measurement")
    organiser(env).follow()
    assert codes(env, env.store.study_by_uid(uid)) == set()

    uid = scan(env, n=1, patient_id="R2-0002", description="Temperature Vial Measurement")
    organiser(env, phantom_patient_id="PH-0001").follow()
    assert codes(env, env.store.study_by_uid(uid)) == {"PHANTOM_UNDER_PARTICIPANT_ID"}

    uid = scan(env, n=1, patient_id="PH-0001", description="T2_AXI")
    organiser(env, phantom_patient_id="PH-0001").follow()
    assert codes(env, env.store.study_by_uid(uid)) == {"PARTICIPANT_UNDER_PHANTOM_ID"}


def test_same_id_twice_a_day_and_different_sex(env):
    scan(env, n=1, patient_id="R2-0007", sex="F")
    organiser(env).follow()
    uid = scan(env, n=1, patient_id="R2-0007", sex="M", study_time="150000")
    organiser(env).follow()
    assert codes(env, env.store.study_by_uid(uid)) == {"SAME_ID_SAME_DAY", "DEMOGRAPHICS_DIFFER"}
    details = {f.code: f.detail for f in env.store.open_flags(study_id=env.store.study_by_uid(uid).id)}
    assert details["SAME_ID_SAME_DAY"].startswith("The same ID was scanned twice on the same day")
    assert details["DEMOGRAPHICS_DIFFER"].startswith("Another session with this ID (")


def test_routing_change_keeps_the_first_project(env):
    uid = scan(env, n=1)
    organiser(env).follow()
    study = env.store.study_by_uid(uid)
    env.store.move_study(study.id, "receiving")
    env.routing = Routing(projects={"Other": Project("Other", ("sandbox",), "https://h/api", "https://h/t"),
                                    PROJECT: Project(PROJECT, ("old",), "https://h/api", "https://h/t")})
    env.orthanc.stable(uid)
    organiser(env).follow()
    study = env.store.study(study.id)
    assert study.project == PROJECT and "ROUTING_CHANGED" in codes(env, study)


def test_change_for_an_instance_orthanc_no_longer_has_is_skipped(env):
    uid = scan(env, n=1, stable=False)
    env.orthanc.instances.clear()
    env.orthanc.studies.clear()
    env.orthanc.stable(uid)
    assert organiser(env).follow() == 2
    assert env.store.cursor(CURSOR) == 2


def test_failed_purge_is_retried(env):
    uid = scan(env, n=1, operators="hospital/clinical")
    env.orthanc.fail = True
    organiser(env).follow()
    assert env.store.study_by_uid(uid).state == "unrouted"
    env.orthanc.fail = False
    organiser(env).housekeeping()
    assert env.store.study_by_uid(uid).state == "purged"


def test_archive_after_watch_period_drops_patient_data(env):
    uid = scan(env, n=1)
    organiser(env).follow()
    study = env.store.study_by_uid(uid)
    env.store.move_study(study.id, "uploading")
    env.store.move_study(study.id, "uploaded")
    organiser(env).housekeeping()
    assert env.store.study(study.id).state == "uploaded"
    env.advance(8 * 86400)
    organiser(env).housekeeping()
    study = env.store.study(study.id)
    assert study.state == "archived" and study.patient_id is None and study.patient_name is None


def test_patient_data_not_logged(env, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    scan(env, n=2)
    scan(env, n=1, operators="hospital/clinical")
    organiser(env).follow()
    assert PATIENT_ID not in caplog.text and "DONOTLOG" not in caplog.text


def test_a_study_deleted_before_its_login_had_a_dataset_goes_through_when_sent_again(env):
    uid = scan(env, operators="site_a/later")
    organiser(env).follow()
    study = env.store.study_by_uid(uid)
    assert study.state == "purged" and env.store.files(study.id) == []
    later = Project("SiteA-Later", ("later",), env.fake.base_url, env.fake.token_url)
    env.routing = Routing(projects={**env.routing.projects, later.name: later})
    scan(env, study_uid=uid, operators="site_a/later")  # the scanner sends it again
    organiser(env).follow()
    study = env.store.study_by_uid(uid)
    assert study.state == "ready" and study.project == "SiteA-Later" and study.patient_id == PATIENT_ID
    assert len(env.store.files(study.id, kind="dicom")) == 3
    assert "SENT_AGAIN" in codes(env, study)  # only what was sent again goes up: check it's complete
    organiser(env).housekeeping()
    assert env.store.study_by_uid(uid).state == "ready"  # not purged again


def test_a_re_sent_study_isnt_purged_while_it_arrives(env):
    uid = scan(env, operators="site_a/later")
    organiser(env).follow()
    assert env.store.study_by_uid(uid).state == "purged"
    later = Project("SiteA-Later", ("later",), env.fake.base_url, env.fake.token_url)
    env.routing = Routing(projects={**env.routing.projects, later.name: later})
    scan(env, n=2, study_uid=uid, operators="site_a/later", stable=False)  # the first images of the re-send
    organiser(env).follow()
    deleted = list(env.orthanc.deleted_studies)
    organiser(env).housekeeping()  # runs while the rest is still arriving
    assert env.orthanc.deleted_studies == deleted and env.store.study_by_uid(uid).state == "unrouted"
    scan(env, n=3, study_uid=uid, operators="site_a/later")  # the rest, then stable
    organiser(env).follow()
    study = env.store.study_by_uid(uid)
    assert study.state == "ready" and len(env.store.files(study.id, kind="dicom")) == 5


def test_a_re_sent_study_whose_login_still_has_no_dataset_is_purged_once_stable(env):
    uid = scan(env, operators="hospital/clinical")
    organiser(env).follow()
    scan(env, n=1, study_uid=uid, operators="hospital/clinical")
    organiser(env).follow()
    organiser(env).housekeeping()
    assert env.store.study_by_uid(uid).state == "purged"
    assert env.orthanc.deleted_studies.count(env.orthanc.study_id(uid)) == 2


def test_a_re_sent_unrouted_study_that_never_gets_stable_is_purged_after_an_hour_if_its_login_has_no_dataset(env):
    from hyperwheel.organiser import STUCK_S
    uid = scan(env, operators="hospital/clinical")
    organiser(env).follow()
    scan(env, n=1, study_uid=uid, operators="hospital/clinical", stable=False)  # its StableStudy never comes
    organiser(env).follow()
    organiser(env).housekeeping()
    assert env.store.study_by_uid(uid).state == "unrouted"
    env.advance(STUCK_S + 1)
    organiser(env).housekeeping()
    assert env.store.study_by_uid(uid).state == "purged"


def test_a_re_sent_study_that_never_finishes_arriving_for_a_dataset_raises_an_alert_and_is_kept(env):
    from hyperwheel.organiser import STUCK_S
    uid = scan(env, operators="site_a/later")
    organiser(env).follow()
    later = Project("SiteA-Later", ("later",), env.fake.base_url, env.fake.token_url)
    env.routing = Routing(projects={**env.routing.projects, later.name: later})
    scan(env, n=1, study_uid=uid, operators="site_a/later", stable=False)  # its StableStudy never comes
    organiser(env).follow()
    env.advance(STUCK_S + 1)
    organiser(env).housekeeping()
    assert env.store.study_by_uid(uid).state == "unrouted"  # kept, in Orthanc
    flags = [f for f in env.store.open_flags() if f.code == "SENT_AGAIN_UNFINISHED"]
    assert len(flags) == 1 and flags[0].level == "alert" and "Send it again from the scanner" in flags[0].detail
    scan(env, n=3, study_uid=uid, operators="site_a/later")  # sent again, complete this time
    organiser(env).follow()
    assert env.store.study_by_uid(uid).state == "ready"
    assert not [f for f in env.store.open_flags() if f.code == "SENT_AGAIN_UNFINISHED"]


def test_a_two_part_send_whose_stable_change_meets_an_upload_still_finishes(env):
    """Part 2 arrives while part 1 uploads. When it's stable, a confirmed part-1 image is deleted from Orthanc
    between the listing and the reading: that image is skipped, not the whole study."""
    uid = scan(env, n=2)
    organiser(env).follow()
    study = env.store.study_by_uid(uid)
    first = [f.orthanc_instance_id for f in env.store.files(study.id, kind="dicom")]
    env.store.move_study(study.id, "uploading")
    env.orthanc.receive(make_dicom(uid, generate_uid(), acq="141317", description="T2 SAG")[1])  # part 2
    organiser(env).follow()
    assert env.store.study(study.id).state == "receiving"
    env.orthanc.stable(uid)
    listing = env.orthanc.study_instances

    def upload_deletes_one(sid):
        out = listing(sid)
        env.orthanc.delete_instance(first[0])
        return out

    env.orthanc.study_instances = upload_deletes_one
    organiser(env).follow()
    study = env.store.study(study.id)
    assert study.state == "ready"
    assert len(env.store.files(study.id, kind="dicom")) == 3  # the part-2 image is staged


def test_a_routed_study_orthanc_never_calls_stable_is_handled_as_stable_after_an_hour(env):
    """Orthanc's stable timer is lost when it restarts mid-exam, so its StableStudy never comes."""
    from hyperwheel.organiser import STUCK_S
    uid = scan(env, stable=False)
    organiser(env).follow()
    organiser(env).housekeeping()
    assert env.store.study_by_uid(uid).state == "receiving"
    env.advance(STUCK_S + 1)
    organiser(env).housekeeping()
    study = env.store.study_by_uid(uid)
    assert study.state == "ready" and study.project == PROJECT
    assert len(env.store.files(study.id, kind="dicom")) == 3


def test_a_rescue_that_orthanc_breaks_off_is_tried_again(env):
    """Orthanc doesn't answer halfway through: the study is left "stable", and the next try finishes it."""
    from hyperwheel.orthanc import OrthancError
    from hyperwheel.organiser import STUCK_S
    uid = scan(env, stable=False)
    organiser(env).follow()
    env.advance(STUCK_S + 1)
    files = env.orthanc.instance_file

    def busy(iid):
        raise OrthancError("Orthanc did not answer (Timeout)")

    env.orthanc.instance_file = busy
    organiser(env).housekeeping()
    assert env.store.study_by_uid(uid).state == "stable"
    env.orthanc.instance_file = files
    env.advance(STUCK_S + 1)
    organiser(env).housekeeping()
    study = env.store.study_by_uid(uid)
    assert study.state == "ready" and len(env.store.files(study.id, kind="dicom")) == 3


def test_an_unrouted_study_orthanc_never_calls_stable_is_left_alone(env):
    """Only routed studies are finished this way: nothing is deleted without Orthanc saying it's complete."""
    from hyperwheel.organiser import STUCK_S
    uid = scan(env, stable=False, operators="hospital/clinical")
    organiser(env).follow()
    env.advance(STUCK_S + 1)
    organiser(env).housekeeping()
    assert env.store.study_by_uid(uid).state == "receiving"
    assert env.orthanc.deleted_studies == []


def test_orthanc_finds_a_study_by_its_uid():
    from hyperwheel.orthanc import OrthancClient

    class Session:
        auth = None

        def post(self, url, data, timeout):
            self.sent = (url, data)
            return type("R", (), {"status_code": 200, "json": lambda self: [
                {"ID": "abc", "Type": "Study", "Path": "/studies/abc"}, {"ID": "x", "Type": "Series"}]})()

    session = Session()
    assert OrthancClient("http://127.0.0.1:8042", session=session).find_studies("1.2.3") == ["abc"]
    assert session.sent == ("http://127.0.0.1:8042/tools/lookup", "1.2.3")


def staged(env, study):
    return [pydicom.dcmread(f.path) for f in env.store.files(study.id, kind="dicom")]


def monitor_flags(env, study):
    s = dashboard.snapshot(env.store, env.site, env.routing, now=env.clock(), free_bytes=lambda p: 50 * 1024 ** 3)
    return next(c for c in s["studies"] if c["id"] == study.id)["flags"]


@pytest.mark.parametrize("blank", ["", "0", " 0 "])
def test_a_blank_patient_id_is_filled_in_from_the_name_and_nothing_else_changes(env, blank):
    uid = scan(env, n=2, patient_id=blank, patient_name=" ^R2-0042^Baby^ ")
    organiser(env).follow()
    study = env.store.study_by_uid(uid)
    assert study.state == "ready" and study.patient_id == "R2-0042^Baby"
    for f in env.store.files(study.id, kind="dicom"):
        new = pydicom.dcmread(f.path)
        old = pydicom.dcmread(io.BytesIO(env.orthanc.instances[f.orthanc_instance_id][0]))
        assert new.PatientID == "R2-0042^Baby"
        assert new.file_meta == old.file_meta
        assert [e for e in new if e.keyword != "PatientID"] == [e for e in old if e.keyword != "PatientID"]
        assert hashlib.sha256(Path(f.path).read_bytes()).hexdigest() == f.sha256
    assert codes(env, study) == {"PATIENT_ID_FROM_NAME"}
    assert [f["text"] for f in monitor_flags(env, study)] == [
        "The ID was blank, so the Pi used the name field: R2-0042^Baby."]
    assert all("R2-0042" not in f.detail for f in env.store.open_flags(study_id=study.id))  # kept in no flag


def test_the_id_format_check_runs_on_the_filled_in_id(env):
    env.routing = Routing(projects={PROJECT: replace(env.routing.projects[PROJECT], patient_id_pattern=r"R2-\d{4}")})
    good, bad = scan(env, n=1, patient_id="", patient_name="R2-0042"), scan(env, n=1, patient_id="", patient_name="Baby")
    organiser(env).follow()
    assert codes(env, env.store.study_by_uid(good)) == {"PATIENT_ID_FROM_NAME"}
    assert codes(env, env.store.study_by_uid(bad)) == {"PATIENT_ID_FROM_NAME", "PATIENT_ID_PATTERN"}


def test_a_late_image_of_a_filled_in_session_is_filled_in_too(env):
    uid = scan(env, n=1, patient_id="", patient_name="R2-0042")
    organiser(env).follow()
    scan(env, n=1, study_uid=uid, patient_id="", patient_name="R2-0042")
    organiser(env).follow()
    study = env.store.study_by_uid(uid)
    assert [d.PatientID for d in staged(env, study)] == ["R2-0042", "R2-0042"]


def test_an_image_the_pi_cant_rewrite_is_sent_as_it_came_with_a_flag(env, monkeypatch):
    monkeypatch.setattr("hyperwheel.organiser.with_patient_id", lambda data, pid: 1 / 0)
    uid = scan(env, n=1, patient_id="", patient_name="R2-0042")
    organiser(env).follow()
    study = env.store.study_by_uid(uid)
    assert study.state == "ready" and "PATIENT_ID_NOT_FILLED" in codes(env, study)
    f = env.store.files(study.id, kind="dicom")[0]
    assert Path(f.path).read_bytes() == env.orthanc.instances[f.orthanc_instance_id][0]

    # It clears as the blank-ID flag does: once the checks find it no longer applies. A late image doesn't do
    # that (the first went blank), but the image staged again, filled in, does.
    monkeypatch.undo()
    scan(env, n=1, study_uid=uid, patient_id="", patient_name="R2-0042")
    organiser(env).follow()
    assert "PATIENT_ID_NOT_FILLED" in codes(env, env.store.study_by_uid(uid))
    for g in env.store.files(study.id, kind="dicom"):  # both sent again by the scanner after upload
        for state in ("sending", "confirmed", "deleted"):
            env.store.move_file(g.id, state)
        env.orthanc.receive(env.orthanc.instances[g.orthanc_instance_id][0])
    env.orthanc.stable(uid)
    organiser(env).follow()
    study = env.store.study_by_uid(uid)
    assert pydicom.dcmread(f.path).PatientID == "R2-0042" and "PATIENT_ID_NOT_FILLED" not in codes(env, study)


def test_a_patient_id_that_isnt_blank_is_never_changed(env):
    uid = scan(env, n=1, patient_id="R2-0042", patient_name="Someone^Else")
    organiser(env).follow()
    study = env.store.study_by_uid(uid)
    f = env.store.files(study.id, kind="dicom")[0]
    assert Path(f.path).read_bytes() == env.orthanc.instances[f.orthanc_instance_id][0]
    assert "PATIENT_ID_FROM_NAME" not in codes(env, study)


def test_an_id_and_a_name_that_nearly_match_are_flagged_and_sent_unchanged(env):
    near = scan(env, n=1, patient_id="R2-0042", patient_name="^r2-0024^")  # two characters swapped, other case
    far = scan(env, n=1, patient_id="R2-0051", patient_name="R2-9999")
    same = scan(env, n=1, patient_id="R2-0063", patient_name="R2-0063")
    organiser(env).follow()
    study = env.store.study_by_uid(near)
    assert study.state == "ready" and codes(env, study) == {"PATIENT_ID_NAME_TYPO"}
    f = env.store.files(study.id, kind="dicom")[0]
    assert Path(f.path).read_bytes() == env.orthanc.instances[f.orthanc_instance_id][0]
    assert [x["text"] for x in monitor_flags(env, study)] == [
        "The ID R2-0042 and the name ^r2-0024^ nearly match. One may have a typo: check which is right."]
    assert not codes(env, env.store.study_by_uid(far)) and not codes(env, env.store.study_by_uid(same))


@pytest.mark.parametrize("a, b, near", [
    ("R2-0042", "R2-0043", True),     # one wrong
    ("R2-0042", "R2-042", True),      # one missing
    ("R2-0042", "R2-00422", True),    # one extra
    ("R2-0042", "R2-0024", True),     # two swapped
    ("R2-0042", "R2-0911", False),    # three apart
    ("R2-0042", "r2-0042^", False),   # the same, ignoring case and ^
    ("", "R2", False),
])
def test_near_miss(a, b, near):
    assert checks.near_miss(a, b) is near


def test_the_name_used_as_the_id_is_not_logged(env, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    scan(env, n=1, patient_id="", patient_name="DONOTLOG^NAME")
    scan(env, n=1, patient_id="DONOTLOG^NAMF", patient_name="DONOTLOG^NAME")
    organiser(env).follow()
    assert "DONOTLOG" not in caplog.text


def test_rewriting_the_patient_id_changes_no_other_byte():
    from hyperwheel.organiser import with_patient_id
    _, data = make_dicom(generate_uid(), generate_uid(), patient_id="")
    assert with_patient_id(data, "") == data  # written back as read: only the ID's own bytes can change
    assert pydicom.dcmread(io.BytesIO(with_patient_id(data, "R2-0042"))).PatientID == "R2-0042"


def test_a_session_part_of_which_went_with_the_blank_id_isnt_split(env, monkeypatch):
    monkeypatch.setattr("hyperwheel.checks.id_from_name", lambda info: None)  # as the release before this one
    uid = scan(env, n=1, patient_id="", patient_name="R2-0042")
    organiser(env).follow()
    monkeypatch.undo()
    scan(env, n=1, study_uid=uid, patient_id="", patient_name="R2-0042")  # a late image, after the update
    organiser(env).follow()
    study = env.store.study_by_uid(uid)
    assert [d.get("PatientID") for d in staged(env, study)] == ["", ""] and study.patient_id == ""
    assert "PATIENT_ID_FROM_NAME" not in codes(env, study)


def test_a_name_the_file_cant_hold_is_not_written_as_question_marks(env):
    uid = scan(env, n=1, patient_id="", patient_name="Zoë")  # the file declares no character set
    organiser(env).follow()
    study = env.store.study_by_uid(uid)
    f = env.store.files(study.id, kind="dicom")[0]
    assert Path(f.path).read_bytes() == env.orthanc.instances[f.orthanc_instance_id][0]
    assert "PATIENT_ID_NOT_FILLED" in codes(env, study) and study.state == "ready"


@pytest.mark.parametrize("name", ["", "^ ^", "0", "A" * 65, "R2\\0042"])
def test_a_name_that_cant_be_an_id_isnt_used(name):
    from hyperwheel.dicominfo import InstanceInfo
    fields = {f: None for f in InstanceInfo.__dataclass_fields__}
    assert checks.id_from_name(InstanceInfo(**{**fields, "patient_id": "", "patient_name": name})) is None
    assert checks.id_from_name(InstanceInfo(**{**fields, "patient_id": "0", "patient_name": " R2-0042^"})) == "R2-0042"


def test_with_both_the_typo_and_the_name_id_flag_only_the_typo_one_shows(env):
    env.routing = Routing(projects={PROJECT: replace(env.routing.projects[PROJECT], patient_id_pattern=r"R2-\d{4}")})
    typo = scan(env, n=1, patient_id="R2-0042", patient_name="R2-0043")
    other = scan(env, n=1, patient_id="R2-0051", patient_name="R2-7777^Baby")  # far apart: the name-ID flag
    organiser(env).follow()
    assert codes(env, env.store.study_by_uid(typo)) == {"PATIENT_ID_NAME_TYPO"}
    assert codes(env, env.store.study_by_uid(other)) == {"PATIENT_ID_NAME_DIFFER"}


def test_a_qc_form_after_archiving_has_the_id_that_went_to_grip(env):
    from hyperwheel import qc
    filled, plain = (scan(env, n=1, patient_id="", patient_name="R2-0042"),
                     scan(env, n=1, patient_id="0", patient_name="^ ^"))
    organiser(env).follow()
    out = {}
    for uid in (filled, plain):
        study = env.store.study_by_uid(uid)
        f = env.store.files(study.id, kind="dicom")[0]
        env.store.keep_for_qc(f.orthanc_instance_id, study.id, f.series_uid, env.clock() + 86400)
        before = qc.patient_id(env.store, study, env.orthanc)
        study = env.store.update_study(study.id, patient_id=None, patient_name=None)  # as when archived
        out[uid] = (before, qc.patient_id(env.store, study, env.orthanc))
    assert out[filled] == ("R2-0042", "R2-0042")
    assert out[plain] == ("0", "0")  # not filled in, so as the scanner sent it


def test_a_filled_in_session_sent_again_after_archiving_is_filled_in_again(env):
    from hyperwheel import qc
    uid = scan(env, n=1, patient_id="", patient_name="R2-0042")
    organiser(env).follow()
    study = env.store.study_by_uid(uid)
    f = env.store.files(study.id, kind="dicom")[0]
    for state in ("sending", "confirmed", "deleted"):
        env.store.move_file(f.id, state)
    env.store.keep_for_qc(f.orthanc_instance_id, study.id, f.series_uid, env.clock() + 86400)
    study = env.store.update_study(study.id, patient_id=None, patient_name=None)  # as when archived
    assert qc.patient_id(env.store, study, env.orthanc) == "R2-0042"
    env.orthanc.receive(env.orthanc.instances[f.orthanc_instance_id][0])  # sent again from the scanner
    env.orthanc.stable(uid)
    organiser(env).follow()
    study = env.store.study_by_uid(uid)
    assert pydicom.dcmread(f.path).PatientID == "R2-0042" and study.patient_id == "R2-0042"
    assert codes(env, study) == {"PATIENT_ID_FROM_NAME"}


def test_a_qc_form_of_a_session_that_wasnt_filled_in_keeps_the_scanners_id(env, monkeypatch):
    from hyperwheel import qc
    monkeypatch.setattr("hyperwheel.checks.id_from_name", lambda info: None)  # as the release before this one
    uid = scan(env, n=1, patient_id="0", patient_name="R2-0042")
    organiser(env).follow()
    monkeypatch.undo()
    study = env.store.study_by_uid(uid)
    f = env.store.files(study.id, kind="dicom")[0]
    env.store.keep_for_qc(f.orthanc_instance_id, study.id, f.series_uid, env.clock() + 86400)
    study = env.store.update_study(study.id, patient_id=None, patient_name=None)  # as when archived
    assert qc.patient_id(env.store, study, env.orthanc) == "0"  # as it went to GRIP


def test_an_image_with_its_own_id_in_a_filled_in_session_keeps_it(env):
    uid = generate_uid()
    series = generate_uid()
    for pid, acq in (("", "133410"), ("R2-0099", "133411")):  # the first image blank, a later one not
        env.orthanc.receive(make_dicom(uid, series, acq=acq, patient_id=pid, patient_name="R2-0042")[1])
    env.orthanc.stable(uid)
    organiser(env).follow()
    study = env.store.study_by_uid(uid)
    assert sorted(d.PatientID for d in staged(env, study)) == ["R2-0042", "R2-0099"]
