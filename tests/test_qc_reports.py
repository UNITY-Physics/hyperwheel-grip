"""QC for the studies: reviewers per dataset, each form's line of the form parser's table (a CSV next to its JSON on
GRIP), the dataset's QC report, and the research-only note. Every row here is made up."""

from __future__ import annotations

import csv
import io
import json
import os
import stat
from pathlib import Path

from conftest import PATIENT_ID, PROJECT
from test_qc import page, file_inbox, _uploaded_study, OTHER  # noqa: F401 - the fixture and helpers
from hyperwheel import qc, qccmd, qccsv, qcpage
from hyperwheel.config import load_routing

T2_ALL_GOOD = {"reviewer_type": "clinical", "quality_t2_axi": "0", "quality_t2_cor": "0", "quality_t2_sag": "0",
               "quality_t1_axi": "1", "artifacts_t1_axi": ["motion", "spikes"], "repeat_t2_axi": "1",
               "quality_t2_axi_repeat": "2", "clinical_findings_description": "=SUM(1)"}


def body(answers, **more):
    return {"form": "clinical-qc", "study_instance_uid": "1.2.3", "study_date": "20261207", "study_time": "101502.5",
            "patient_id": "MADE-UP-001", "dataset": "site-a-client", "reviewer": "Dr Made Up",
            "submitted_at": "2026-12-09T10:00:00Z", "answers": answers, **more}


def parsed(text: str) -> list[dict]:
    return list(csv.DictReader(io.StringIO(text)))


# ---- the form parser's table --------------------------------------------------------------------------------


def test_a_session_form_becomes_one_line_with_the_parsers_columns_in_its_order():
    text = qccsv.table([body(T2_ALL_GOOD)])
    assert text.splitlines()[0].split(",") == qccsv.HEADER and len(text.splitlines()) == 2
    [line] = parsed(text)
    assert line["Subject Label"] == "MADE-UP-001" and line["Session Label"] == "2026-12-07_10_15_02"
    assert line["Session Timestamp"] == "2026-12-07T10:15:02" and line["reviewer_type"] == "clinical"
    assert line["reviewer_email"] == "Dr Made Up"  # no email given: the name
    assert [line[f"quality_{p}"] for p in ("AXI_T1", "AXI_T2", "COR_T2", "SAG_T2", "T2")] == [
        "unsure", "good", "good", "good", ""]
    assert line["motion_AXI_T1"] == "bad" and line["other_AXI_T1"] == "bad" and line["noise_AXI_T1"] == "good"
    assert line["motion_AXI_T2"] == ""  # good quality and nothing ticked: no artefact columns, as the parser
    assert line["QC_all_T1"] == "unsure"
    assert line["QC_all_T2"] == "passed"  # all three T2s good: the plain quality_T2 column no longer counts
    assert "=SUM" not in text  # free text isn't one of the table's columns, and no cell can run as a formula


def test_the_email_is_used_when_the_data_manager_gave_one_and_formulas_never_run():
    [line] = parsed(qccsv.table([body({"quality_t2_axi": "3"}, reviewer_email="made.up@example.org",
                                      patient_id="=HYPERLINK(1)")]))
    assert line["reviewer_email"] == "made.up@example.org"
    assert line["quality_AXI_T2"] == ""  # "Not acquired": blank, as the parser
    assert line["Subject Label"] == "'=HYPERLINK(1)"
    assert line["QC_all_T1"] == "passed"  # the parser's rule: a blank T1 counts as good


def test_a_series_form_fills_its_series_columns():
    series = {"uid": "1.2.3.4", "number": "7", "description": "T2 (COR, Fast) -NOT FOR DIAGNOSTIC USE"}
    [line] = parsed(qccsv.table([body({"quality": "2", "motion": "1", "zipper": "0"}, form="qc", series=series)]))
    assert line["quality_COR_T2"] == "bad" and line["motion_COR_T2"] == "unsure" and line["zipper_COR_T2"] == "good"
    assert line["reviewer_type"] == "" and line["QC_all_T2"] == "incomplete"  # AXI and SAG not rated on this form


# ---- filed with its session: the JSON and its CSV, both to GRIP ---------------------------------------------


def test_each_form_goes_to_grip_with_a_csv_named_to_sort_with_its_session(env):
    study, up = _uploaded_study(env)
    qc.submit(env.store, env.site.staging_dir, study=study, project_name=PROJECT, dataset="site-a-client", pi="test",
              form="clinical-qc", form_sha256="ab" * 32, answers={"quality_t2_axi": "0"}, reviewer="Dr A",
              patient_id=PATIENT_ID, series=None, now=env.clock(), reviewer_email="a@example.org")
    names = sorted(f.name for f in env.store.files(study.id, kind="rrdf") if qc.is_qc_file(f))
    assert names == ["qc_clinical-qc_2026-10-27_13_28_02_20270115_080000.csv", "qc_clinical-qc_20270115_080000.json"]
    up.run_once()
    on_grip = env.fake.study_for(study.study_uid).raw
    [line] = parsed(bytes(on_grip[names[0]].data).decode())
    assert line["Subject Label"] == PATIENT_ID and line["reviewer_email"] == "a@example.org"
    assert json.loads(bytes(on_grip[names[1]].data))["reviewer_email"] == "a@example.org"  # the full record too
    assert env.store.study(study.id).state == "uploaded"


# ---- reviewers ----------------------------------------------------------------------------------------------


def test_with_reviewers_the_page_offers_their_names_and_sends_the_email_with_the_form(page, env):
    p, ours, *_rest = page
    p.reviewers = {PROJECT: [qc.Reviewer("Dr A", "a@example.org"), qc.Reviewer("Dr B")]}
    assert p.form(PROJECT)["reviewers"] == ["Dr A", "Dr B"] and p.form(OTHER)["reviewers"] == []
    send = {"session": ours.id, "answers": {"reviewer_type": "qc", "quality": "0", "repeat": "0"}}
    try:
        p.submit(PROJECT, {**send, "reviewer": "Someone Else"})
        raise AssertionError("a name not on the list was taken")
    except qcpage.Refused as e:
        assert e.status == 400 and "choose your name" in str(e)
    p.submit(PROJECT, {**send, "reviewer": "Dr A"})
    file_inbox(env, p)
    [review] = env.store.qc_reviews(ours.id)
    assert json.loads(review["body"])["reviewer_email"] == "a@example.org"


def test_reviewers_are_added_listed_and_removed_by_the_data_manager(env, tmp_path):
    from test_datasetscmd import Scripted
    routing = tmp_path / "routing.toml"
    routing.write_text(f'schema_version = 1\n[projects."{PROJECT}"]\nlogins = ["sandbox"]\n'
                       'client_id = "site-a-client"\napi_base_url = "https://grip.example.org/api"\n'
                       'token_url = "https://grip.example.org/api/token"\n')
    settings = tmp_path / "qc.toml"
    settings.write_text(qc.settings_text({PROJECT: qc.QcDataset("clinical-qc", "session")}))
    path, restarts = tmp_path / "qc-reviewers.json", []

    def run(action, answers=(), given=None):
        typed = Scripted(answers=list(answers))
        r = qccmd.Reviewers(env.site, routing, settings_path=settings, reviewers_path=path, console=typed.console(),
                            restart=lambda: restarts.append(1), is_root=lambda: True)
        return r.run(action, given), "\n".join(typed.shown)

    assert "has no reviewers yet, so its QC page asks reviewers to type their name" in run("list")[1]
    assert run("add", ["Dr Made Up", "made.up@example.org"])[0] == 0
    assert run("add", ["Dr Second", ""], given="site-a-client")[0] == 0  # by its client ID, no email
    assert run("add", ["Dr Second", ""])[0] == 1  # already there
    assert run("add", ["Dr Third", "not an email"])[0] == 1
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600 and len(restarts) == 2
    out = run("list")[1]
    assert "Dr Made Up  <made.up@example.org>" in out and "Dr Second" in out and "Dr Third" not in out
    assert run("remove", ["1"])[0] == 0
    assert [r.name for r in qc.load_reviewers(path)[PROJECT]] == ["Dr Second"]
    assert run("list", given="nope")[0] == 1


# ---- the report ---------------------------------------------------------------------------------------------


def test_the_report_has_every_form_sent_for_the_dataset_and_outlives_the_qc_days(page, env):
    p, ours, theirs, *_rest = page
    for who in ("Dr A", "Dr B"):
        p.submit(PROJECT, {"session": ours.id, "reviewer": who,
                           "answers": {"reviewer_type": "qc", "quality": "0", "repeat": "0"}})
        env.advance(60)
    file_inbox(env, p)
    env.advance(40 * 86400)  # its DICOM long gone from the QC page
    lines = parsed(p.report(PROJECT).decode())
    assert [line["reviewer_email"] for line in lines] == ["Dr A", "Dr B"]
    assert p.report(OTHER).decode().splitlines() == [",".join(qccsv.HEADER)]  # only the dataset's own
    env.store.forget_project(PROJECT)
    assert parsed(p.report(PROJECT).decode()) == []  # the dataset taken off the Pi: its report goes too


def test_the_report_command_prints_only_the_csv(page, env, tmp_path, capsys):
    p, ours, *_rest = page
    p.submit(PROJECT, {"session": ours.id, "reviewer": "Dr A",
                       "answers": {"reviewer_type": "qc", "quality": "0", "repeat": "0"}})
    file_inbox(env, p)
    routing = tmp_path / "routing.toml"
    routing.write_text(f'schema_version = 1\n[projects."{PROJECT}"]\nlogins = ["sandbox"]\n'
                       'client_id = "site-a-client"\napi_base_url = "https://grip.example.org/api"\n'
                       'token_url = "https://grip.example.org/api/token"\n')
    settings = tmp_path / "qc.toml"
    settings.write_text(qc.settings_text({PROJECT: qc.QcDataset("clinical-qc", "session")}))
    out = io.StringIO()
    assert qccmd.report(env.site, "site-a-client", routing, settings, out=out) == 0
    assert [line["reviewer_email"] for line in parsed(out.getvalue())] == ["Dr A"]
    assert qccmd.report(env.site, "nope", routing, settings, out=io.StringIO()) == 1
    assert "No dataset with QC" in capsys.readouterr().err  # on the screen, never in the saved file
    assert load_routing(routing, grip=env.site.grip, test_mode=True).projects  # the test's routing is sound


def test_the_page_downloads_the_report_and_says_it_is_for_research_only(page):
    p = page[0]
    assert "For research quality review only. Not for diagnosis." in qcpage.SIGN_IN_PAGE
    assert "For research quality review only. Not for diagnosis." in qcpage.APP_PAGE
    assert "Download QC report (CSV)" in qcpage.APP_JS and "/qc/api/report" in qcpage.APP_JS
    assert p.report(PROJECT).decode().startswith("Subject Label,Session Label,")


def test_a_csv_line_that_cant_be_made_never_holds_back_the_forms_json(env, monkeypatch):
    study, up = _uploaded_study(env)
    monkeypatch.setattr(qccsv, "table", lambda bodies: 1 / 0)
    qc.submit(env.store, env.site.staging_dir, study=study, project_name=PROJECT, dataset="site-a-client", pi="test",
              form="clinical-qc", form_sha256="ab" * 32, answers={"quality_t2_axi": "inf"}, reviewer="Dr A",
              patient_id=PATIENT_ID, series=None, now=env.clock())
    assert [f.name for f in env.store.files(study.id, kind="rrdf") if qc.is_qc_file(f)] == [
        "qc_clinical-qc_20270115_080000.json"]
    assert any(fl.code == "QC_CSV_FAILED" for fl in env.store.open_flags(study_id=study.id))
    up.run_once()
    assert "qc_clinical-qc_20270115_080000.json" in env.fake.study_for(study.study_uid).raw
    assert qccsv._label("inf") is None and qccsv._label("1e999") is None


def test_qc_all_t2_is_incomplete_only_when_an_orientation_is_blank():
    def t2(answers):
        return parsed(qccsv.table([body(answers)]))[0]["QC_all_T2"]
    assert t2({"quality_t2_axi": "0", "quality_t2_cor": "1", "quality_t2_sag": "0"}) == "unsure"
    assert t2({"quality_t2_axi": "0", "quality_t2_cor": "2", "quality_t2_sag": "0"}) == "failed"
    assert t2({"quality_t2_axi": "0", "quality_t2_cor": "0"}) == "incomplete"  # SAG blank


def test_the_contrast_tool_has_brightness_and_contrast_sliders_on_the_selected_side():
    js = qcpage.APP_JS
    assert "'aria-label': 'Brightness'" in js and "'aria-label': 'Contrast'" in js
    assert "showLevels(tool === 'contrast' && v === (active || views[0]))" in js  # the selected side only
    assert "this.full() * (1 - this.bright.value / 1000)" in js  # right: a lower level, so brighter
