"""Visual QC: the form's logic, the QC copies and their clean-up, the answers queued for GRIP, and the QC page's
per-dataset checks. The forms in use are site settings, never in the repo: these tests use a small made-up one with
each kind of question and condition they have."""

from __future__ import annotations

import hashlib
import http.client
import json
import threading
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlencode

import pytest
from pydicom.uid import generate_uid

from conftest import PATIENT_ID, PROJECT, make_dicom
from hyperwheel import passwords, qc, qcpage, viewer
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


def test_a_review_goes_to_grip_as_its_own_json_file_and_never_changes_the_session(env):
    study, up = _uploaded_study(env)
    before = snapshot(env.store, env.site, env.routing, now=env.clock(), clock_synced=True)
    f = qc.submit(env.store, env.site.staging_dir, study=study, project_name=PROJECT, dataset="site-a-client",
                  pi="test", form="clinical-qc", form_sha256="ab" * 32, answers={"quality": "0"}, reviewer="Dr A",
                  patient_id=PATIENT_ID, series=None, now=env.clock())
    assert f.name == "qc_clinical-qc_20270115_080000.json" and qc.is_qc_file(f)
    body = json.loads(Path(f.path).read_text())
    assert body == {"form": "clinical-qc", "form_sha256": "ab" * 32, "study_instance_uid": study.study_uid,
                    "study_date": "20261027", "study_time": "132802", "patient_id": PATIENT_ID, "dataset": "site-a-client", "reviewer": "Dr A",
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


# ---- the page's per-dataset checks ------------------------------------------------------------------------------


class Renders:
    """Orthanc as the QC page uses it."""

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


@pytest.fixture
def page(env, tmp_path):
    routing = Routing(projects={**env.routing.projects,
                                OTHER: Project(OTHER, ("other",), "http://x", "http://x/t", client_id="other-client")})
    (tmp_path / "forms").mkdir()
    (tmp_path / "forms" / "clinical-qc.json").write_text(json.dumps(FORM))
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
    p = qcpage.QcPage(site=env.site, routing=routing,
                      datasets={PROJECT: qc.QcDataset("clinical-qc", "session"), OTHER: qc.QcDataset("clinical-qc",
                                                                                                    "series")},
                      hashes={PROJECT: passwords.sha512_crypt(PW, rounds=1000),
                              OTHER: passwords.sha512_crypt(OTHER_PW, rounds=1000)},
                      orthanc=lambda: renders, forms_dir=tmp_path / "forms", clock=env.clock)
    renders = Renders(tags)
    return p, ours, theirs, old, renders


def test_a_reviewer_sees_only_their_datasets_sessions_still_in_their_qc_days(page):
    p, ours, theirs, old, _ = page
    sessions = p.sessions_of(PROJECT)
    assert [s["id"] for s in sessions] == [ours.id]
    assert sessions[0] | {"reviews": []} == {"id": ours.id, "when": "2026-12-07 10:15", "patient_id": PATIENT_ID,
                                             "days_left": 5, "reviews": []}
    assert [s["id"] for s in p.sessions_of(OTHER)] == [theirs.id]
    assert p.sessions_of(OTHER)[0]["patient_id"] == "from-orthanc"  # a week on, the Pi's own record has none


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
    assert len(renders.rendered_calls) == 1


def test_a_form_from_the_page_is_checked_then_queued(page, env):
    p, ours, theirs, _, _ = page
    answers = {"reviewer_type": "qc", "quality": "0", "repeat": "0", "motion": "1"}
    with pytest.raises(qcpage.Refused, match="type your name"):
        p.submit(PROJECT, {"session": ours.id, "reviewer": " ", "answers": answers})
    with pytest.raises(qcpage.Refused, match="Please answer: Repeated"):
        p.submit(PROJECT, {"session": ours.id, "reviewer": "Dr A", "answers": {"reviewer_type": "qc", "quality": "0"}})
    result = p.submit(PROJECT, {"session": ours.id, "reviewer": " Dr  A ", "answers": answers})
    f = env.store.files(ours.id, kind="rrdf")[0]
    body = json.loads(Path(f.path).read_text())
    assert body["answers"] == {"reviewer_type": "qc", "quality": "0", "repeat": "0"}  # motion was hidden
    assert body["reviewer"] == "Dr A" and body["dataset"] == PROJECT and "series" not in body
    assert result["reviews"][0]["reviewer"] == "Dr A"
    # a series form names its series, exactly as in the DICOM, and only one of the session's
    with pytest.raises(qcpage.Refused, match="Pick the series"):
        p.submit(OTHER, {"session": theirs.id, "series": "1.2.999", "reviewer": "Dr B", "answers": answers})
    p.submit(OTHER, {"session": theirs.id, "series": f"1.2.{theirs.id}", "reviewer": "Dr B", "answers": answers})
    body = json.loads(Path(env.store.files(theirs.id, kind="rrdf")[0].path).read_text())
    assert body["series"] == {"uid": f"1.2.{theirs.id}", "number": "3",
                              "description": "T2 AXI - NOT FOR DIAGNOSTIC USE"}
    assert body["dataset"] == "other-client"


def test_the_page_gives_https_links_only_and_never_loads_from_the_internet(page):
    p = page[0]
    quality = next(c for c in p.form(PROJECT)["components"] if c["key"] == "quality")
    assert quality["values"][0]["links"] == {"label": "Example", "urls": ["https://example.org/qc.png"]}
    assert "default-src 'none'" in qcpage.CSP and "img-src 'self' blob:" in qcpage.CSP
    assert "http" not in qcpage.APP_PAGE.replace("https://", "")


# ---- over HTTP, in the viewer service ---------------------------------------------------------------------------


def call(port, method, path, *, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request(method, path, body=body, headers=headers or {})
    r = conn.getresponse()
    data = r.read()
    conn.close()
    return r, data


@pytest.fixture
def served(page):
    p = page[0]
    v = viewer.Viewer(orthanc=("127.0.0.1", 9), orthanc_login=lambda: {"username": "u", "password": "p"}, qc=p)
    server = viewer.make_server(v, "127.0.0.1", 0, None)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield server.server_address[1], page
    server.shutdown()


def sign_in(port, dataset, password):
    return call(port, "POST", "/qc/sign-in", body=urlencode({"dataset": dataset, "password": password}),
                headers={"Content-Type": "application/x-www-form-urlencoded"})


def test_signing_in_opens_one_dataset_and_nothing_else_on_the_pi(served):
    port, (p, ours, theirs, _, _) = served
    r, _ = call(port, "GET", "/qc/api/sessions")
    assert r.status == 401
    r, body = call(port, "GET", "/qc/sign-in")
    assert r.status == 200 and b"SiteA-Sandbox" in body and b"SiteB-Other" in body
    r, _ = sign_in(port, PROJECT, OTHER_PW)  # another dataset's password
    assert r.status == 401 and r.getheader("Set-Cookie") is None
    p.gate.failures.clear()
    r, _ = sign_in(port, PROJECT, PW)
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
    # the QC cookie opens nothing of Orthanc Explorer 2, and its cookie nothing of QC
    r, _ = call(port, "GET", "/studies", headers={**cookie, "Accept": "application/json"})
    assert r.status == 401
    r, _ = call(port, "GET", "/qc/api/sessions", headers={"Cookie": cookie["Cookie"].replace("hyperwheel_qc",
                                                                                               "hyperwheel_viewer")})
    assert r.status == 401


def test_a_form_is_sent_only_from_the_qc_page_itself(served):
    port, (p, ours, *_rest) = served
    r, _ = sign_in(port, PROJECT, PW)
    cookie = r.getheader("Set-Cookie").split(";")[0]
    body = json.dumps({"session": ours.id, "reviewer": "Dr A",
                       "answers": {"reviewer_type": "qc", "quality": "0", "repeat": "0"}})
    r, _ = call(port, "POST", "/qc/api/submit", body=body, headers={
        "Cookie": cookie, "Content-Type": "application/json", "Origin": "http://elsewhere.example"})
    assert r.status == 403
    r, _ = call(port, "POST", "/qc/api/submit", body=body, headers={"Cookie": cookie, "Content-Type": "text/plain"})
    assert r.status == 400
    r, answer = call(port, "POST", "/qc/api/submit", body=body, headers={
        "Cookie": cookie, "Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}",
        "Host": f"127.0.0.1:{port}"})
    assert r.status == 200 and json.loads(answer)["file"].startswith("qc_clinical-qc_")


def test_no_qc_on_the_pi_means_no_qc_page():
    v = viewer.Viewer(orthanc=("127.0.0.1", 9), orthanc_login=lambda: {"username": "u", "password": "p"})
    server = viewer.make_server(v, "127.0.0.1", 0, None)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    try:
        r, _ = call(server.server_address[1], "GET", "/qc/")
        assert r.status == 404
    finally:
        server.shutdown()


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

    frames, window, bits = qcpage.QcPage._slices(NoOrder(), [oid(1)])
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
        "answers": {"quality_t2_axi": "1", "artifacts_t2_axi": ["motion", "zipper"]}}))
    (tmp_path / "qc_qc_20261207_150000.json").write_text(json.dumps({
        **common, "form": "qc", "reviewer": "Dr B", "answers": {"quality": "0"},
        "series": {"uid": "1.2.3.4", "number": "7", "description": "T2 (AXI, Fast) -NOT FOR DIAGNOSTIC USE"}}))
    assert tool.main([str(tmp_path), "-o", str(tmp_path / "out.csv")]) == 0
    got = list(csv.DictReader(open(tmp_path / "out.csv")))
    assert [(r["Protocol Name"], r["Acquisition Label"], r["Question"], r["Answer"]) for r in got] == [
        ("Clinical QC", "", "reviewer", "Dr A"), ("Clinical QC", "", "quality_t2_axi", "1"),
        ("Clinical QC", "", "artifacts_t2_axi", "['motion', 'zipper']"),
        ("QC", "7_T2_AXI_Fast", "reviewer", "Dr B"), ("QC", "7_T2_AXI_Fast", "quality", "0")]
    assert {(r["Session Label"], r["Session Timestamp"], r["Subject Label"], r["Project Label"]) for r in got} == {
        ("2026-12-07_10_15_02", "2026-12-07T10:15:02", "P-1", "site-a-sandbox")}
    assert got[0]["formresponse.id"] == "qc_clinical-qc_20261207_143012.json" and got[0]["session.id"] == "1.2.3"


def test_reviews_sent_at_once_in_the_same_second_are_two_files(page, env):
    p, ours, *_rest = page
    answers = {"reviewer_type": "qc", "quality": "0", "repeat": "0"}
    threads = [threading.Thread(target=p.submit, args=(PROJECT, {"session": ours.id, "reviewer": f"Dr {n}",
                                                                  "answers": answers})) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    files = env.store.files(ours.id, kind="rrdf")
    assert len({f.name for f in files}) == 4
    assert {json.loads(Path(f.path).read_text())["reviewer"] for f in files} == {"Dr 0", "Dr 1", "Dr 2", "Dr 3"}
