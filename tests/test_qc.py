"""Visual QC: the form's logic, the QC copies and their clean-up, the answers queued for GRIP, and the QC page's
per-dataset checks. The forms in use are site settings, never in the repo: these tests use a small made-up one with
each kind of question and condition they have."""

from __future__ import annotations

import hashlib
import http.client
import json
import time
import re
import threading
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlencode

import pytest
from pydicom.uid import generate_uid

from conftest import PATIENT_ID, PROJECT, make_dicom
from hyperwheel import passwords, qc, qccmd, qcpage, viewer
from hyperwheel.config import Project, Routing
from hyperwheel.dashboard import snapshot
from hyperwheel.organiser import Organiser
from hyperwheel.state import Store

OTHER = "SiteB-Other"
PW, OTHER_PW = "qc-password-one", "qc-password-two"
DAY = 86400

FORM = {"studyForm": {"components": [
    {"key": "banner", "label": "Review every series."},
    {"key": "reviewer_type", "label": "Type of reviewer", "type": "radio", "required": True,
     "values": [{"value": "clinical", "label": "Clinical"}, {"value": "qc", "label": "QC"}]},
    {"key": "quality", "label": "Good quality?", "type": "radio", "required": True,
     "values": [{"value": "0", "label": "Yes", "directive": "See the SOP",
                 "instruction": {"label": "Example", "images": ["https://example.org/qc.png", "http://plain"]}},
                {"value": "1", "label": "Uncertain"}, {"value": "2", "label": "No"}]},
    {"key": "motion", "label": "Motion?", "type": "radio", "required": True,
     "conditional": {"json": {"!=": [{"var": "quality"}, "0"]}},
     "values": [{"value": "0", "label": "None"}, {"value": "1", "label": "Some"}]},
    {"key": "artifacts", "label": "Which artefacts?", "type": "selectboxes", "required": True,
     "conditional": {"json": {"in": [{"var": "quality"}, ["1", "2"]]}},
     "values": [{"value": "motion", "label": "Motion"}, {"value": "zipper", "label": "Zipper"},
                {"value": "other", "label": "Other"}]},
    {"key": "other_desc", "label": "Describe it", "type": "textfield", "required": True,
     "conditional": {"json": {"and": [{"in": [{"var": "quality"}, ["1", "2"]]},
                                      {"in": ["other", {"var": "artifacts"}]}]}}},
    {"key": "repeat", "label": "Repeated?", "type": "radio", "required": True,
     "values": [{"value": "0", "label": "No"}, {"value": "1", "label": "Yes"}]},
    {"key": "repeat_series", "label": "Which series number?", "type": "textfield", "required": True,
     "conditional": {"json": {"==": [{"var": "repeat"}, "1"]}}},
    {"key": "notes", "label": "Notes", "type": "textarea"},
]}}


# ---- the form's logic -----------------------------------------------------------------------------------------


def components():
    return qc.check_form(FORM["studyForm"]["components"])


def test_every_condition_shows_and_hides_its_question():
    c = components()
    shown = lambda answers: [q["key"] for q in qc.visible(c, answers)]  # noqa: E731
    assert shown({"quality": "0", "repeat": "0"}) == ["banner", "reviewer_type", "quality", "repeat", "notes"]
    assert "motion" in shown({}) and "motion" in shown({"quality": "2"})  # != : unanswered counts as not "0"
    assert {"artifacts", "motion"} <= set(shown({"quality": "1"})) and "other_desc" not in shown({"quality": "1"})
    assert "other_desc" in shown({"quality": "2", "artifacts": ["motion", "other"]})  # in, with the list in a var
    assert "other_desc" not in shown({"quality": "0", "artifacts": ["other"]})  # and: hidden with its parent
    assert "repeat_series" in shown({"repeat": "1"}) and "repeat_series" not in shown({"repeat": "0"})


def test_hidden_questions_are_not_required_and_never_sent():
    answers = {"reviewer_type": "qc", "quality": "0", "repeat": "0",
               "motion": "1", "artifacts": ["other"], "other_desc": "left over", "repeat_series": "7"}
    assert qc.clean_answers(components(), answers) == {"reviewer_type": "qc", "quality": "0", "repeat": "0"}


def test_answers_are_checked_and_selectboxes_sent_as_a_list_in_the_forms_order():
    c = components()
    ok = {"reviewer_type": "qc", "quality": "2", "motion": "0", "artifacts": ["other", "motion"],
          "other_desc": "  ghosting  ", "repeat": "1", "repeat_series": "5", "notes": ""}
    assert qc.clean_answers(c, ok) == {"reviewer_type": "qc", "quality": "2", "motion": "0",
                                       "artifacts": ["motion", "other"], "other_desc": "ghosting", "repeat": "1",
                                       "repeat_series": "5"}
    with pytest.raises(qc.FormError, match="Please answer: Describe it"):
        qc.clean_answers(c, {**ok, "other_desc": " "})
    with pytest.raises(qc.FormError, match="not one of its options"):
        qc.clean_answers(c, {**ok, "quality": "9"})
    with pytest.raises(qc.FormError, match="not one of its options"):
        qc.clean_answers(c, {**ok, "artifacts": ["motion", "lasers"]})
    with pytest.raises(qc.FormError, match="Please answer: Type of reviewer"):
        qc.clean_answers(c, {k: v for k, v in ok.items() if k != "reviewer_type"})


def test_a_sequence_not_acquired_has_no_repeated_question():
    c = [{"key": "quality_t2_axi", "type": "radio", "required": True,
          "values": [{"value": "0", "label": "Yes"}, {"value": "3", "label": "Not acquired / NA"}]},
         {"key": "repeat_t2_axi", "type": "radio", "required": True,
          "values": [{"value": "0", "label": "No"}, {"value": "1", "label": "Yes"}]},
         {"key": "quality_t2_axi_repeat", "type": "radio", "required": True, "values": [{"value": "0", "label": "Yes"}],
          "conditional": {"json": {"==": [{"var": "repeat_t2_axi"}, "1"]}}}]
    # Not acquired: the required "repeated?" question is hidden, so it's neither asked for nor sent.
    assert qc.clean_answers(c, {"quality_t2_axi": "3", "repeat_t2_axi": "1", "quality_t2_axi_repeat": "0"}) == \
        {"quality_t2_axi": "3"}
    with pytest.raises(qc.FormError):
        qc.clean_answers(c, {"quality_t2_axi": "0"})


def test_a_form_the_pi_cant_show_is_refused_at_setup(tmp_path):
    bad = [{"key": "x", "type": "datetime"}], [{"key": "x", "type": "radio", "values": []}], \
        [{"key": "x", "type": "textfield", "conditional": {"json": {">": [{"var": "y"}, 1]}}}], \
        [{"key": "x", "type": "textfield"}, {"key": "x", "type": "textarea"}], [{"key": "reviewer", "type": "textfield"}]
    for components_ in bad:
        with pytest.raises(qc.FormError):
            qc.check_form(components_)
    (tmp_path / "f.json").write_text(json.dumps(FORM))
    c, sha = qc.read_form("f", tmp_path)
    assert len(c) == 9 and sha == hashlib.sha256((tmp_path / "f.json").read_bytes()).hexdigest()
    with pytest.raises(qc.FormError):
        qc.read_form("../f", tmp_path)


def test_settings_are_read_without_ever_failing(tmp_path):
    path = tmp_path / "qc.toml"
    assert qc.load_settings(path) == {}
    path.write_text(qc.settings_text({PROJECT: qc.QcDataset("clinical-qc", "session"),
                                      OTHER: qc.QcDataset("qc", "series")}))
    assert qc.load_settings(path) == {PROJECT: qc.QcDataset("clinical-qc", "session"),
                                      OTHER: qc.QcDataset("qc", "series")}
    path.write_text("[datasets.x\n")
    assert qc.load_settings(path) == {}


# ---- the copies -------------------------------------------------------------------------------------------------


def test_a_qc_dataset_keeps_orthancs_copy_for_30_days_and_others_dont(env):
    study = env.stage_study(n_dicom=2, raw_sizes=())
    up = env.uploader()
    up.qc_projects = frozenset({PROJECT})
    up.run_once()
    files = env.store.files(study.id, kind="dicom")
    assert [f.state for f in files] == ["deleted", "deleted"]
    assert not any(Path(f.path).exists() for f in files)  # the staged copy goes as before
    assert env.orthanc.deleted == []  # Orthanc's stays
    copies = env.store.qc_copies(study.id)
    assert {r["orthanc_instance_id"] for r in copies} == {f.orthanc_instance_id for f in files}
    assert all(r["until"] == env.clock() + 30 * DAY for r in copies)

    other = env.stage_study(n_dicom=1, raw_sizes=())
    env.uploader().run_once()  # no QC datasets
    assert env.orthanc.deleted == [env.store.files(other.id, kind="dicom")[0].orthanc_instance_id]
    assert env.store.qc_copies(other.id) == []


def test_a_kept_copy_is_never_sent_again_when_more_of_the_session_arrives(env):
    org = Organiser(env.store, env.site, env.routing, env.orthanc, clock=env.clock)
    study_uid, series = generate_uid(), generate_uid()
    env.orthanc.receive(make_dicom(study_uid, series, operators="site_a/sandbox")[1])
    env.orthanc.stable(study_uid)
    org.follow()
    up = env.uploader()
    up.qc_projects = frozenset({PROJECT})
    up.run_once()
    study = env.store.study_by_uid(study_uid)
    assert [f.state for f in env.store.files(study.id, kind="dicom")] == ["deleted"]
    env.orthanc.receive(make_dicom(study_uid, series, operators="site_a/sandbox", acq="140000")[1])  # a second send
    env.orthanc.stable(study_uid)
    org.follow()
    assert sorted(f.state for f in env.store.files(study.id, kind="dicom")) == ["deleted", "staged"]


def _copies(env, n: int, *, until: float, study_id: int = 1) -> list[str]:
    ids = [f"0000000{i}-00000000-00000000-00000000-00000000" for i in range(n)]
    for i, iid in enumerate(ids):
        env.store.keep_for_qc(iid, study_id, "1.2.3", until + i)
    return ids


def test_copies_go_after_their_30_days(env):
    ids = _copies(env, 3, until=env.clock() - 1)
    _copies_later = _copies(env, 0, until=0)  # noqa: F841
    env.store.keep_for_qc("later", 1, "1.2.3", env.clock() + DAY)
    gone = qc.clean_copies(env.store, env.orthanc, now=env.clock() + 2, free_gb=lambda: 100.0, warn_free_gb=10)
    assert gone == 3 and env.orthanc.deleted == ids
    assert [r["orthanc_instance_id"] for r in env.store.qc_copies()] == ["later"]


def test_a_nearly_full_disk_deletes_qc_copies_first_oldest_first(env):
    ids = _copies(env, 5, until=env.clock() + 10 * DAY)
    free = [8.0]
    o = env.orthanc
    assert qc.clean_copies(env.store, o, now=env.clock(), free_gb=lambda: free[0], warn_free_gb=10) == 5
    assert o.deleted == ids  # oldest first, all of them while the disk stays nearly full

    more = _copies(env, 30, until=env.clock() + 20 * DAY)
    o.deleted.clear()

    def free_gb():
        return free[0] + (5 if len(o.deleted) >= 20 else 0)  # room again once 20 have gone

    qc.clean_copies(env.store, o, now=env.clock(), free_gb=free_gb, warn_free_gb=10)
    assert o.deleted == more[:20]  # looked at again every 20, and stopped once there's room
    free[0] = 50.0
    assert qc.clean_copies(env.store, o, now=env.clock(), free_gb=lambda: free[0], warn_free_gb=10) == 0


def test_orthanc_not_answering_keeps_the_copies_listed_for_next_round(env):
    _copies(env, 2, until=env.clock() - 1)
    env.orthanc.fail = True
    assert qc.clean_copies(env.store, env.orthanc, now=env.clock(), free_gb=lambda: 1.0, warn_free_gb=10) == 0
    assert len(env.store.qc_copies()) == 2


# ---- the answers, queued for GRIP -------------------------------------------------------------------------------


def _uploaded_study(env, *, qc_on=True):
    study = env.stage_study(n_dicom=2, raw_sizes=(1000,))
    up = env.uploader()
    up.qc_projects = frozenset({PROJECT} if qc_on else ())
    up.run_once()
    up.run_once()
    assert env.store.study(study.id).state == "uploaded"
    return env.store.study(study.id), up


def test_a_qc_form_waiting_for_grip_never_changes_the_sessions_state(env):
    study, up = _uploaded_study(env)
    f = qc.submit(env.store, env.site.staging_dir, study=study, project_name=PROJECT, dataset="site-a-client",
                  pi="test", form="clinical-qc", form_sha256="ab" * 32, answers={"quality": "0"}, reviewer="Dr A",
                  patient_id=PATIENT_ID, series=None, now=env.clock())
    env.fake.add_fault("PUT", r".*/raw/qc_.*", 503, count=1000)  # GRIP busy: the form waits on the Pi
    for _ in range(3):
        up.run_once()
        env.advance(3600)
    assert env.store.file(f.id).state == "retry_wait"
    assert env.store.study(study.id).state == "uploaded"


def test_a_review_goes_to_grip_as_its_own_json_file_and_never_changes_the_session(env, caplog):
    caplog.set_level("INFO")
    study, up = _uploaded_study(env)
    before = snapshot(env.store, env.site, env.routing, now=env.clock(), clock_synced=True)
    f = qc.submit(env.store, env.site.staging_dir, study=study, project_name=PROJECT, dataset="site-a-client",
                  pi="test", form="clinical-qc", form_sha256="ab" * 32, answers={"quality": "0"}, reviewer="Dr A",
                  patient_id=PATIENT_ID, series=None, now=env.clock())
    assert f.name == "qc_clinical-qc_20270115_080000.json" and qc.is_qc_file(f)
    body = json.loads(Path(f.path).read_text())
    assert body == {"form": "clinical-qc", "form_sha256": "ab" * 32, "study_instance_uid": study.study_uid,
                    "study_date": "20261027", "study_time": "132802", "patient_id": PATIENT_ID,
                    "dataset": "site-a-client", "reviewer": "Dr A",
                    "submitted_at": "2027-01-15T08:00:00Z", "pi": "test", "answers": {"quality": "0"}}
    second = qc.submit(env.store, env.site.staging_dir, study=study, project_name=PROJECT, dataset="site-a-client",
                       pi="test", form="clinical-qc", form_sha256="ab" * 32, answers={"quality": "1"},
                       reviewer="Dr B", patient_id=PATIENT_ID, series=None, now=env.clock())
    assert second.name == "qc_clinical-qc_20270115_080001.json"  # never an overwrite
    after = snapshot(env.store, env.site, env.routing, now=env.clock(), clock_synced=True)
    assert after["badge"] == before["badge"] and after["safe_to_switch_off"] == before["safe_to_switch_off"]
    assert after["studies"][0]["strip"] == before["studies"][0]["strip"]

    up.run_once()
    up.run_once()
    assert env.store.study(study.id).state == "uploaded"  # never sent back to uploading
    assert env.store.file(f.id).state == "deleted" and not Path(f.path).exists()
    assert json.loads(bytes(env.fake.study_for(study.study_uid).raw[f.name].data)) == body
    assert [r["reviewer"] for r in env.store.qc_reviews(study.id)] == ["Dr A", "Dr B"]
    said = [r.getMessage() for r in caplog.records if f.name in r.getMessage()]
    assert any(f"QC form {f.name} of study" in m for m in said) and not any("RRDF" in m for m in said)


# ---- the page's per-dataset checks ------------------------------------------------------------------------------


class Renders:
    """Orthanc as the QC page and the inbox use it."""

    def __init__(self, tags):
        self.tags = tags
        self.rendered_calls = []

    def instance_tags(self, iid):
        return dict(self.tags[iid])

    def get_json(self, path):
        if path.endswith("/ordered-slices"):
            return {"Slices": [f"/instances/{i}/frames/0" for i in reversed(list(self.tags))]}
        return {"ParentSeries": "series-1"}

    def rendered(self, iid, frame, **window):
        self.rendered_calls.append((iid, frame, window))
        return b"\x89PNG fake"


def oid(n: int) -> str:
    return f"{n:08x}-00000000-00000000-00000000-00000000"


SETTINGS = {PROJECT: qc.QcDataset("clinical-qc", "session"), OTHER: qc.QcDataset("clinical-qc", "series")}


@pytest.fixture
def page(env, tmp_path):
    routing = Routing(projects={**env.routing.projects,
                                OTHER: Project(OTHER, ("other",), "http://x", "http://x/t", client_id="other-client")})
    (tmp_path / "forms").mkdir()
    (tmp_path / "forms" / "clinical-qc.json").write_text(json.dumps(FORM))
    (tmp_path / "inbox").mkdir()
    ours = env.store.add_study(generate_uid(), state="uploaded", project=PROJECT, study_date="20261207",
                               study_time="101500", patient_id=PATIENT_ID)
    theirs = env.store.add_study(generate_uid(), state="uploaded", project=OTHER, study_date="20261207",
                                 study_time="111500")
    old = env.store.add_study(generate_uid(), state="archived", project=PROJECT, study_date="20261101")
    tags = {}
    for n, study in ((1, ours), (2, ours), (3, theirs), (4, old)):
        series = f"1.2.{study.id}"
        env.store.add_file(kind="dicom", name=f"{n}.dcm", state="deleted", study_id=study.id, sop_uid=f"1.9.{n}",
                           series_uid=series, series_description="T2 AXI - NOT FOR DIAGNOSTIC USE",
                           series_number="3", orthanc_instance_id=oid(n))
        env.store.keep_for_qc(oid(n), study.id, series, env.clock() + (-1 if study is old else 5 * DAY))
        tags[oid(n)] = {"PatientID": "from-orthanc", "WindowCenter": "40\\50", "WindowWidth": "80"}
    renders = Renders(tags)
    p = qcpage.QcPage(site=env.site, routing=routing, datasets=dict(SETTINGS),
                      hashes={PROJECT: passwords.sha512_crypt(PW, rounds=1000),
                              OTHER: passwords.sha512_crypt(OTHER_PW, rounds=1000)},
                      orthanc=lambda: renders, forms_dir=tmp_path / "forms", inbox=tmp_path / "inbox",
                      clock=env.clock)
    return p, ours, theirs, old, renders


def file_inbox(env, p):
    """What Hyperwheel's service does each round."""
    return qc.file_inbox(env.store, inbox=p.inbox, staging=env.site.staging_dir, settings=SETTINGS,
                         routing=p.routing, pi="test", orthanc=p.orthanc(), forms_dir=p.forms_dir, now=env.clock())


def test_a_reviewer_sees_only_their_datasets_sessions_still_in_their_qc_days(page):
    p, ours, theirs, old, _ = page
    sessions = p.sessions_of(PROJECT)
    assert [s["id"] for s in sessions] == [ours.id]
    assert sessions[0] == {"id": ours.id, "when": "2026-12-07 10:15", "patient_id": PATIENT_ID, "days_left": 5,
                           "reviews": []}
    assert [s["id"] for s in p.sessions_of(OTHER)] == [theirs.id]
    assert p.sessions_of(OTHER)[0]["patient_id"] == "from-orthanc"  # a week on, the Pi's own record has none


def test_the_session_list_is_one_query_however_many_sessions(page, env):
    p, *_rest = page
    for n in range(30):
        study = env.store.add_study(generate_uid(), state="archived", project=PROJECT, study_date="20261120",
                                    patient_id=f"P{n}")
        env.store.keep_for_qc(oid(100 + n), study.id, "1.2.9", env.clock() + DAY)
    queries = []
    original = qcpage.Store

    class Counting(original):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self._db.set_trace_callback(lambda sql: queries.append(sql) if sql.lstrip().startswith("SELECT") else None)

    qcpage.Store = Counting
    try:
        queries.clear()  # opening the store reads its schema version
        assert len(p.sessions_of(PROJECT)) == 31
    finally:
        qcpage.Store = original
    assert len(queries) == 2  # the sessions, and the QC already sent


def test_another_datasets_session_series_or_image_is_refused_by_id(page):
    p, ours, theirs, old, renders = page
    session = p.session(PROJECT, ours.id)
    assert [s["label"] for s in session["series"]] == ["T2 AXI"]
    assert session["series"][0]["slices"] == [[oid(2), 0], [oid(1), 0]]  # Orthanc's slice order
    assert session["series"][0]["window"] == {"center": 40.0, "width": 80.0}
    for study_id in (theirs.id, old.id, 999, "1", None, True):
        with pytest.raises(qcpage.Refused):
            p.session(PROJECT, study_id)
    assert p.frame(PROJECT, oid(1), "0", "40", "80") == b"\x89PNG fake"
    assert renders.rendered_calls == [(oid(1), 0, {"window_center": 40.0, "window_width": 80.0})]
    for instance in (oid(3), oid(4), oid(9), "../studies", ""):
        with pytest.raises(qcpage.Refused):
            p.frame(PROJECT, instance, "0", None, None)
    with pytest.raises(qcpage.Refused):
        p.submit(PROJECT, {"session": theirs.id, "reviewer": "x", "answers": {}})
    assert len(renders.rendered_calls) == 1 and not list(p.inbox.iterdir())


def test_a_form_from_the_page_goes_to_the_inbox_and_hyperwheel_files_it(page, env):
    p, ours, theirs, _, _ = page
    answers = {"reviewer_type": "qc", "quality": "0", "repeat": "0", "motion": "1"}
    with pytest.raises(qcpage.Refused, match="type your name"):
        p.submit(PROJECT, {"session": ours.id, "reviewer": " ", "answers": answers})
    with pytest.raises(qcpage.Refused, match="Please answer: Repeated"):
        p.submit(PROJECT, {"session": ours.id, "reviewer": "Dr A", "answers": {"reviewer_type": "qc", "quality": "0"}})
    result = p.submit(PROJECT, {"session": ours.id, "reviewer": " Dr  A ", "answers": answers})
    assert [r["reviewer"] for r in result["reviews"]] == ["Dr A"]  # shown at once, while it waits to be filed
    assert result["sent_at"] == time.strftime("%H:%M", time.localtime(p.clock()))  # the Pi's time, as in the list
    assert env.store.files(ours.id, kind="rrdf") == []  # the page itself queues nothing
    assert file_inbox(env, p) == 1 and not list(p.inbox.glob("*.json"))
    f = env.store.files(ours.id, kind="rrdf")[0]
    body = json.loads(Path(f.path).read_text())
    assert body["answers"] == {"reviewer_type": "qc", "quality": "0", "repeat": "0"}  # motion was hidden
    assert body["reviewer"] == "Dr A" and body["dataset"] == PROJECT and "series" not in body
    assert body["patient_id"] == PATIENT_ID and body["form_sha256"] == hashlib.sha256(
        (p.forms_dir / "clinical-qc.json").read_bytes()).hexdigest()
    assert [r["reviewer"] for r in p.sessions_of(PROJECT)[0]["reviews"]] == ["Dr A"]  # filed: listed once
    # a series form names its series, exactly as in the DICOM, and only one of the session's
    with pytest.raises(qcpage.Refused, match="Pick the series"):
        p.submit(OTHER, {"session": theirs.id, "series": "1.2.999", "reviewer": "Dr B", "answers": answers})
    p.submit(OTHER, {"session": theirs.id, "series": f"1.2.{theirs.id}", "reviewer": "Dr B", "answers": answers})
    file_inbox(env, p)
    body = json.loads(Path(env.store.files(theirs.id, kind="rrdf")[0].path).read_text())
    assert body["series"] == {"uid": f"1.2.{theirs.id}", "number": "3",
                              "description": "T2 AXI - NOT FOR DIAGNOSTIC USE"}
    assert body["dataset"] == "other-client" and body["patient_id"] == "from-orthanc"


def _inbox_form(p, **changes) -> Path:
    name = qc.to_inbox(p.inbox, project=PROJECT, study_uid="x", form="clinical-qc", series_uid=None,
                       reviewer="Dr A", answers={}, submitted_at=0)
    path = p.inbox / name
    path.write_text(json.dumps(changes))
    return path


def test_one_form_that_fails_never_holds_up_the_others(page, env, monkeypatch):
    p, ours, *_rest = page
    answers = {"reviewer_type": "qc", "quality": "0", "repeat": "0"}
    for who in ("Dr A", "Dr B"):
        p.submit(PROJECT, {"session": ours.id, "reviewer": who, "answers": answers})
    real, calls = qc._file_one, []

    def first_fails(store, path, **kw):
        calls.append(path)
        if len(calls) == 1:
            raise TypeError("unexpected")
        return real(store, path, **kw)

    monkeypatch.setattr(qc, "_file_one", first_fails)
    assert file_inbox(env, p) == 1 and len(list(p.inbox.glob("*.json"))) == 1  # kept for the next round
    assert file_inbox(env, p) == 1 and not list(p.inbox.glob("*.json"))


def test_a_bad_form_in_the_inbox_is_set_aside_and_flagged_never_uploaded(page, env):
    p, ours, theirs, _, _ = page
    good = {"project": PROJECT, "study_instance_uid": ours.study_uid, "form": "clinical-qc", "series_uid": None,
            "reviewer": "Dr A", "answers": {"reviewer_type": "qc", "quality": "0", "repeat": "0"},
            "submitted_at": env.clock()}
    bad = [
        {**good, "study_instance_uid": theirs.study_uid},  # another dataset's session
        {**good, "project": "Nobody"},
        {**good, "answers": {**good["answers"], "motion": "1"}},  # a hidden answer slipped in
        {**good, "answers": {"reviewer_type": "qc"}},  # required answers missing
        {**good, "reviewer": ""},
        {**good, "series_uid": "1.2.3"},  # this dataset's form is one per session
        {**good, "form": "other-form"},
        {**good, "submitted_at": "yesterday"},
    ]
    for body in bad:
        _inbox_form(p, **body)
    (p.inbox / "notes.txt").write_text("hello")
    (p.inbox / f"{'0' * 32}.json").write_bytes(b"{not json")
    part = p.inbox / ".half.json.new"
    part.write_text("{")
    young = p.inbox / ".young.json.new"
    young.write_text("{")
    import os
    os.utime(part, (env.clock() - 2 * 3600, env.clock() - 2 * 3600))
    os.utime(young, (env.clock(), env.clock()))
    assert file_inbox(env, p) == 0
    assert env.store.files(kind="rrdf") == []
    aside = sorted(x.name for x in (p.inbox / qc.SET_ASIDE).iterdir())
    assert len(aside) == len(bad) + 3 and young.exists()  # still being written: left for now
    flags = [f for f in env.store.open_flags() if f.code == "QC_FORM_SET_ASIDE"]
    assert len(flags) == len(bad) + 3 and all(f.level == "alert" for f in flags)
    assert all("Ask your Hyperwheel admin" in f.detail and ";" not in f.detail for f in flags)


def test_a_form_is_filed_once_even_if_the_pi_stops_between_filing_and_tidying(page, env):
    p, ours, *_rest = page
    p.submit(PROJECT, {"session": ours.id, "reviewer": "Dr A",
                       "answers": {"reviewer_type": "qc", "quality": "0", "repeat": "0"}})
    path = next(p.inbox.glob("*.json"))
    kept = path.read_bytes()
    file_inbox(env, p)
    path.write_bytes(kept)  # as if the Pi stopped before the inbox copy was removed
    assert file_inbox(env, p) == 0 and not path.exists()
    assert sorted(f.name.rsplit(".", 1)[1] for f in env.store.files(ours.id, kind="rrdf")) == ["csv", "json"]


def test_if_a_form_cant_be_saved_the_page_says_so(page):
    p, ours, *_rest = page
    p.inbox = p.inbox / "missing"
    with pytest.raises(qcpage.Refused) as e:
        p.submit(PROJECT, {"session": ours.id, "reviewer": "Dr A",
                           "answers": {"reviewer_type": "qc", "quality": "0", "repeat": "0"}})
    assert e.value.status == 503 and "Your answers are still here" in str(e.value)


def test_the_page_gives_https_links_only_and_never_loads_from_the_internet(page):
    p = page[0]
    quality = next(c for c in p.form(PROJECT)["components"] if c["key"] == "quality")
    assert quality["values"][0]["links"] == {"label": "Example", "urls": ["https://example.org/qc.png"]}
    assert "default-src 'none'" in qcpage.CSP and "img-src 'self' blob:" in qcpage.CSP
    assert "http" not in qcpage.APP_PAGE.replace("https://", "")


# ---- over HTTP, its own service ------------------------------------------------------------------------------


def call(port, method, path, *, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request(method, path, body=body, headers=headers or {})
    r = conn.getresponse()
    data = r.read()
    conn.close()
    return r, data


def serve(thing):
    server = viewer.make_server(thing, "127.0.0.1", 0, None)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return server


@pytest.fixture
def served(page, tmp_path):
    p = page[0]
    shadow = tmp_path / "shadow"
    shadow.write_text(f"datamanager:{passwords.sha512_crypt('dm-password-x', rounds=1000)}:20000:0:99999:7:::\n")
    # two services: each with its own object, sharing only the file
    p.gate = viewer.Gate(failures=viewer.SharedFailures(tmp_path / "failures.json"))
    oe2 = viewer.Viewer(gate=viewer.Gate(hashes=viewer.SystemHashes(shadow),
                                         failures=viewer.SharedFailures(tmp_path / "failures.json")),
                        orthanc=("127.0.0.1", 9), orthanc_login=lambda: {"username": "u", "password": "p"})
    qc_server, oe2_server = serve(p), serve(oe2)
    yield qc_server.server_address[1], oe2_server.server_address[1], page
    qc_server.shutdown()
    oe2_server.shutdown()


def sign_in(port, password):
    return call(port, "POST", "/qc/sign-in", body=urlencode({"password": password}),
                headers={"Content-Type": "application/x-www-form-urlencoded"})


def test_the_password_alone_opens_its_dataset_and_nothing_else_on_the_pi(served):
    port, oe2_port, (p, ours, theirs, _, _) = served
    r, _ = call(port, "GET", "/qc/api/sessions")
    assert r.status == 401
    r, body = call(port, "GET", "/qc/sign-in")
    assert r.status == 200 and b"SiteA" not in body and b"SiteB" not in body and b"<select" not in body
    r, _ = sign_in(port, "not-a-qc-password")
    assert r.status == 401 and r.getheader("Set-Cookie") is None
    (p.gate.failures.path).unlink()
    r, _ = sign_in(port, OTHER_PW)
    other = {"Cookie": r.getheader("Set-Cookie").split(";")[0]}
    r, body = call(port, "GET", "/qc/api/sessions", headers=other)
    assert [s["id"] for s in json.loads(body)["sessions"]] == [theirs.id]  # the password said which dataset
    r, _ = sign_in(port, PW)
    assert r.status == 303 and "Path=/qc;" in r.getheader("Set-Cookie")
    cookie = {"Cookie": r.getheader("Set-Cookie").split(";")[0]}
    r, body = call(port, "GET", "/qc/api/sessions", headers=cookie)
    assert r.status == 200 and [s["id"] for s in json.loads(body)["sessions"]] == [ours.id]
    r, _ = call(port, "GET", f"/qc/api/session?id={theirs.id}", headers=cookie)
    assert r.status == 404
    r, _ = call(port, "GET", f"/qc/api/frame?i={oid(3)}&f=0", headers=cookie)
    assert r.status == 404
    r, body = call(port, "GET", f"/qc/api/frame?i={oid(1)}&f=0", headers=cookie)
    assert r.status == 200 and r.getheader("Content-Type") == "image/png" and r.getheader("Cache-Control") == "no-store"


def test_the_forms_example_pictures_come_from_the_pi_itself(served):
    port, _, _ = served
    source = "https://raw.githubusercontent.com/someone/qc-pictures/"
    assert qcpage._local(source + "main/motion.png") == "/qc/examples/motion.png"
    assert qcpage._local(source + "48d8a633c7dc55e52421794a04c76202143cc586/FOV.jpg") == "/qc/examples/FOV.jpg"
    for elsewhere in ("https://example.org/motion.png", source + "main/not-shipped.png"):
        assert qcpage._local(elsewhere) == elsewhere  # still a link to open in a new tab
    assert call(port, "GET", "/qc/examples/motion.png")[0].status == 303  # signed in only
    r, _ = sign_in(port, PW)
    cookie = {"Cookie": r.getheader("Set-Cookie").split(";")[0]}
    r, body = call(port, "GET", "/qc/examples/motion.png", headers=cookie)
    assert r.status == 200 and r.getheader("Content-Type") == "image/png"
    assert body == (qcpage.EXAMPLES / "motion.png").read_bytes()
    assert call(port, "GET", "/qc/examples/FOV.jpg", headers=cookie)[0].getheader("Content-Type") == "image/jpeg"
    for name in ("README.md", "..%2Fqcpage.py", "../qcpage.py", ""):
        assert call(port, "GET", "/qc/examples/" + name, headers=cookie)[0].status == 404


def test_the_page_knows_each_sign_in_apart_without_seeing_its_cookie(served):
    port, _, _ = served
    pages = []
    for _ in range(2):
        (served[2][0].gate.failures.path).unlink(missing_ok=True)
        r, _ = sign_in(port, PW)
        cookie = r.getheader("Set-Cookie").split(";")[0]
        _, body = call(port, "GET", "/qc/", headers={"Cookie": cookie})
        marker = re.search(rb'data-signin="([0-9a-f]{16})"', body).group(1).decode()
        assert cookie.split("=", 1)[1] not in body.decode()
        pages.append(marker)
    assert pages[0] != pages[1]  # a new sign-in starts with no remembered name


def test_each_sign_in_opens_only_its_own_page(served):
    port, oe2_port, _ = served
    r, _ = sign_in(port, PW)
    qc_cookie = r.getheader("Set-Cookie").split(";")[0]
    r, _ = call(oe2_port, "POST", "/hyperwheel/sign-in",
                body=urlencode({"account": "datamanager", "password": "dm-password-x", "next": "/ui/app/"}),
                headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.status == 303
    oe2_cookie = r.getheader("Set-Cookie").split(";")[0]
    # each works where it belongs
    assert call(port, "GET", "/qc/api/sessions", headers={"Cookie": qc_cookie})[0].status == 200
    # ... and nowhere else, sent as browsers send them (both cookies go to every port of the Pi)
    both = {"Cookie": f"{qc_cookie}; {oe2_cookie}"}
    assert call(oe2_port, "GET", "/studies", headers={"Cookie": qc_cookie, "Accept": "application/json"})[0].status \
        == 401
    assert call(port, "GET", "/qc/api/sessions", headers={"Cookie": oe2_cookie})[0].status == 401
    assert call(port, "GET", "/qc/api/sessions",
                headers={"Cookie": "hyperwheel_qc=" + oe2_cookie.split("=", 1)[1]})[0].status == 401
    assert call(oe2_port, "GET", "/studies", headers={"Cookie": "hyperwheel_viewer=" + qc_cookie.split("=", 1)[1],
                                                      "Accept": "application/json"})[0].status == 401
    assert call(port, "GET", "/qc/api/sessions", headers=both)[0].status == 200


def test_the_shared_count_can_be_written_by_the_other_sign_in_whatever_the_umask(tmp_path):
    import os
    import stat
    old = os.umask(0o022)  # as systemd runs the services
    try:
        shared = viewer.SharedFailures(tmp_path / "failures.json")
        with shared.edit() as data:
            data["10.0.0.1"] = (1, 5.0)
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / "failures.json").stat().st_mode) == 0o660


def test_wrong_passwords_are_counted_once_across_both_sign_ins(served):
    port, oe2_port, _ = served
    r, _ = sign_in(port, "guess-one")
    assert r.status == 401
    r, body = call(oe2_port, "POST", "/hyperwheel/sign-in",
                   body=urlencode({"account": "datamanager", "password": "dm-password-x", "next": "/ui/app/"}),
                   headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.status == 429 and r.getheader("Set-Cookie") is None  # the QC page's wrong password counts here too


def test_a_form_is_sent_only_from_the_qc_page_itself(served):
    port, _, (p, ours, *_rest) = served
    r, _ = sign_in(port, PW)
    cookie = r.getheader("Set-Cookie").split(";")[0]
    body = json.dumps({"session": ours.id, "reviewer": "Dr A",
                       "answers": {"reviewer_type": "qc", "quality": "0", "repeat": "0"}})
    r, _ = call(port, "POST", "/qc/api/submit", body=body, headers={
        "Cookie": cookie, "Content-Type": "application/json", "Origin": "http://elsewhere.example"})
    assert r.status == 403
    r, _ = call(port, "POST", "/qc/api/submit", body=body, headers={"Cookie": cookie, "Content-Type": "text/plain"})
    assert r.status == 400
    assert not list(p.inbox.glob("*.json"))
    r, answer = call(port, "POST", "/qc/api/submit", body=body, headers={
        "Cookie": cookie, "Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}",
        "Host": f"127.0.0.1:{port}"})
    assert r.status == 200 and json.loads(answer)["reviews"][0]["reviewer"] == "Dr A"
    assert len(list(p.inbox.glob("*.json"))) == 1


def test_it_starts_and_runs_with_qc_off_and_no_passwords(env, tmp_path):
    assert qcpage.read_hashes(tmp_path / "missing.json") == {}
    assert qcpage.read_hashes(Path(tmp_path / "empty.json")) == {}
    (tmp_path / "set.json").write_text("{}")  # what systemd gives it when there's no file (SetCredential)
    assert qcpage.read_hashes(tmp_path / "set.json") == {}
    p = qcpage.QcPage(site=env.site, routing=env.routing, datasets={}, hashes={}, orthanc=lambda: None,
                      inbox=tmp_path)
    server = serve(p)
    try:
        port = server.server_address[1]
        assert call(port, "GET", "/qc/sign-in")[0].status == 200
        assert sign_in(port, "anything-at-all")[0].status == 401
        assert call(port, "GET", "/")[0].getheader("Location") == "/qc/"
    finally:
        server.shutdown()
    assert qcpage.main(["--available"]) == 0


# ---- hyperwheel qc setup ----------------------------------------------------------------------------------------


class Typed:
    def __init__(self, answers, hidden):
        self.answers, self.hidden, self.shown = list(answers), list(hidden), []

    def console(self):
        from hyperwheel.datasetscmd import Console
        return Console(ask=lambda q: self.answers.pop(0), ask_hidden=lambda q: self.hidden.pop(0),
                       say=self.shown.append)


@pytest.fixture
def setup(env, tmp_path):
    from hyperwheel.sitesetup import render_routing_toml
    routing_path = tmp_path / "routing.toml"
    where = {"api_base_url": env.fake.base_url, "token_url": env.fake.token_url}
    routing_path.write_text(render_routing_toml({PROJECT: {"logins": ["sandbox"], **where},
                                                 OTHER: {"logins": ["other"], **where}}))
    (tmp_path / "forms").mkdir()
    (tmp_path / "forms" / "clinical-qc.json").write_text(json.dumps(FORM))
    restarts = []

    def run(answers, hidden=()):
        typed = Typed(answers, hidden)
        code = qccmd.QcSetup(env.site, routing_path, settings_path=tmp_path / "qc.toml",
                             passwords_path=tmp_path / "qc-passwords.json", forms_dir=tmp_path / "forms",
                             console=typed.console(), restart=lambda: restarts.append(1) or "restarted",
                             is_root=lambda: True).run()
        return code, typed
    return run, tmp_path, restarts


def test_qc_setup_turns_qc_on_stores_only_a_hash_and_turns_it_off(setup):
    import stat
    run, tmp, restarts = setup
    code, typed = run(["1", "1", "1"], ["short", PW, PW])  # dataset 1, form 1, one per session
    assert code == 0 and any("at least" in line or "letters" in line for line in typed.shown)
    assert qc.load_settings(tmp / "qc.toml") == {PROJECT: qc.QcDataset("clinical-qc", "session")}
    stored = json.loads((tmp / "qc-passwords.json").read_text())
    assert set(stored) == {PROJECT} and stored[PROJECT].startswith("$6$") and PW not in stored[PROJECT]
    assert passwords.matches(PW, stored[PROJECT])
    assert stat.S_IMODE((tmp / "qc-passwords.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp / "qc.toml").stat().st_mode) == 0o644
    assert PW not in "\n".join(typed.shown) and restarts == [1]
    # another dataset can't take the same password: it says which dataset
    code, typed = run(["2", "1", "2"], [PW, PW, OTHER_PW, OTHER_PW])
    assert code == 0 and any("Another dataset" in line for line in typed.shown)
    assert qc.load_settings(tmp / "qc.toml")[OTHER] == qc.QcDataset("clinical-qc", "series")
    # stopping changes nothing
    before = (tmp / "qc.toml").read_text(), (tmp / "qc-passwords.json").read_text()
    code, typed = run(["1", ""])
    assert code == 1 and before == ((tmp / "qc.toml").read_text(), (tmp / "qc-passwords.json").read_text())
    # off: its settings and its hash go
    code, typed = run(["1", "3"])
    assert code == 0 and PROJECT not in qc.load_settings(tmp / "qc.toml")
    assert PROJECT not in json.loads((tmp / "qc-passwords.json").read_text())


def test_qc_toml_quotes_every_value(tmp_path):
    path = tmp_path / "qc.toml"
    path.write_text(qc.settings_text({'odd"name\\': qc.QcDataset("clinical-qc", "session")}))
    import tomllib
    assert tomllib.loads(path.read_text())["datasets"] == {'odd"name\\': {"form": "clinical-qc", "level": "session"}}


def test_the_swoops_enhanced_mr_window_and_frames_are_used():
    tags = {"SharedFunctionalGroupsSequence": [{"FrameVOILUTSequence": [{"WindowCenter": "1023.75",
                                                                         "WindowWidth": "2047.5"}]}],
            "NumberOfFrames": "40", "BitsStored": "12"}
    assert qcpage._window(tags) == {"center": 1023.75, "width": 2047.5}
    assert qcpage._window({"BitsStored": "12"}) == {"center": 2048, "width": 4096}

    class NoOrder:
        def get_json(self, path):
            raise qcpage.OrthancError("no")

        def instance_tags(self, iid):
            return tags

    frames, window, bits, normal, positions = qcpage.QcPage._slices(NoOrder(), [oid(1)])
    assert frames == [[oid(1), n] for n in range(40)] and window["width"] == 2047.5 and bits == 12


def test_forms_from_grip_become_the_exporters_long_csv(tmp_path):
    import csv
    import importlib.util
    spec = importlib.util.spec_from_file_location("qc_to_csv", Path(__file__).resolve().parents[1] / "tools" / "qc"
                                                  / "qc_to_csv.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    common = {"form_sha256": "x", "study_instance_uid": "1.2.3", "study_date": "20261207", "study_time": "101502.5",
              "patient_id": "P-1", "dataset": "site-a-sandbox", "submitted_at": "2026-12-07T14:30:12Z", "pi": "dev"}
    (tmp_path / "qc_clinical-qc_20261207_143012.json").write_text(json.dumps({
        **common, "form": "clinical-qc", "reviewer": "Dr A",
        "answers": {"quality_t2_axi": "1", "artifacts_t2_axi": ["motion", "zipper"], "notes": "=HYPERLINK(1)"}}))
    (tmp_path / "qc_qc_20261207_150000.json").write_text(json.dumps({
        **common, "form": "qc", "reviewer": "Dr B", "answers": {"quality": "0"},
        "series": {"uid": "1.2.3.4", "number": "7", "description": "T2 (AXI, Fast) -NOT FOR DIAGNOSTIC USE"}}))
    assert tool.main([str(tmp_path), "-o", str(tmp_path / "out.csv")]) == 0
    got = list(csv.DictReader(open(tmp_path / "out.csv")))
    assert [(r["Protocol Name"], r["Acquisition Label"], r["Question"], r["Answer"]) for r in got] == [
        ("Clinical QC", "", "reviewer", "Dr A"), ("Clinical QC", "", "quality_t2_axi", "1"),
        ("Clinical QC", "", "artifacts_t2_axi", "['motion', 'zipper']"),
        ("Clinical QC", "", "notes", "'=HYPERLINK(1)"),
        ("QC", "7_T2_AXI_Fast", "reviewer", "Dr B"), ("QC", "7_T2_AXI_Fast", "quality", "0")]
    assert {(r["Session Label"], r["Session Timestamp"], r["Subject Label"], r["Project Label"]) for r in got} == {
        ("2026-12-07_10_15_02", "2026-12-07T10:15:02", "P-1", "site-a-sandbox")}
    assert got[0]["formresponse.id"] == "qc_clinical-qc_20261207_143012.json" and got[0]["session.id"] == "1.2.3"


def test_slice_positions_for_linked_scrolling_from_the_swoops_frames_or_each_image():
    per_frame = [{"PlanePositionSequence": [{"ImagePositionPatient": f"-100\\-100\\{-40 + 4 * n}"}]} for n in range(3)]
    enhanced = {"SharedFunctionalGroupsSequence": [{"PlaneOrientationSequence": [
        {"ImageOrientationPatient": "1\\0\\0\\0\\1\\0"}]}], "PerFrameFunctionalGroupsSequence": per_frame}
    normal, positions = qcpage._geometry(None, None, [[oid(1), n] for n in range(3)], enhanced)
    assert normal == [0, 0, 1] and positions == [-40, -36, -32]  # along the body, by frame

    class Images:
        def get_json(self, path):
            assert path == "/series/series-1/instances"
            return [{"ID": oid(i), "MainDicomTags": {"ImageOrientationPatient": "0\\1\\0\\0\\0\\-1",
                                                      "ImagePositionPatient": f"{10 * i}\\0\\0"}} for i in (1, 2)]

    normal, positions = qcpage._geometry(Images(), "series-1", [[oid(2), 0], [oid(1), 0]], {})
    assert normal == [-1, 0, 0] and positions == [-20, -10]  # a sagittal series, one image per slice

    assert qcpage._geometry(None, None, [[oid(1), 0]], {"ImageOrientationPatient": "bad"}) == (None, None)
    no_positions = {"ImageOrientationPatient": "1\\0\\0\\0\\1\\0"}
    assert qcpage._geometry(None, None, [[oid(1), n] for n in range(3)], no_positions) == ([0, 0, 1], None)
