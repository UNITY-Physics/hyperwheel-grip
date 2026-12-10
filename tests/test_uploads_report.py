"""hyperwheel uploads report: a dataset's sessions between two dates, each file and whether it's on GRIP."""

from __future__ import annotations

import csv
import hashlib
import io
import sqlite3
from dataclasses import replace

import pytest

from conftest import PATIENT_ID, PROJECT
from pydicom.uid import generate_uid

from hyperwheel import uploadsreport
from hyperwheel.config import Project, Routing

DAY = 86400


def done(env, file_id):
    for state in ("sending", "confirmed", "deleted"):
        env.store.move_file(file_id, state)


def report(env, words, stdin=""):
    out = io.StringIO()
    code = uploadsreport.main(env.site, env.routing, words, stdin=io.StringIO(stdin), out=out)
    return code, list(csv.reader(io.StringIO(out.getvalue())))


def test_one_row_per_dicom_series_and_per_rrdf_file_with_whether_it_is_on_grip(env):
    study = env.stage_study(n_dicom=0, raw_sizes=())  # 2026-10-27 13:28:02
    t2, flair = generate_uid(), generate_uid()
    ids = [env.add_dicom(study, t2), env.add_dicom(study, t2), env.add_dicom(study, flair)]
    env.store.update_descriptive(ids[0], series_number="3", series_description="T2 (AXI, Fast)")
    env.store.update_descriptive(ids[1], series_number="3", series_description="T2 (AXI, Fast)")
    env.store.update_descriptive(ids[2], series_number="12", series_description="FLAIR")
    for i in ids[:2]:
        done(env, i)  # T2 all on GRIP, FLAIR not yet
    raw = [env.add_raw(study, "b_rrdf_20261027_134100.h5", 10), env.add_raw(study, "a_rrdf_20261027_134000.h5", 10)]
    done(env, raw[0])
    env.store.add_file(kind="rrdf", name="c_rrdf_20261027_134200.h5", state="seen",  # still on the scanner
                       study_id=None, scanner_folder="rrdf_20261027_132802", size=10)
    env.store.add_file(kind="rrdf", name="qc_clinical-qc_20261027_150000.json", state="staged",  # a QC form
                       study_id=study.id, size=10)
    code, rows = report(env, [PROJECT, "2027-01-15", "2027-01-15"])  # the clock's day (08:00 UTC)
    session = [PATIENT_ID, "2026-10-27_13_28_02", "2026-10-27T13:28:02"]
    assert code == 0 and rows == [
        uploadsreport.HEADER,
        [*session, "DICOM", "3", "T2 (AXI, Fast)", "yes"],
        [*session, "DICOM", "12", "FLAIR", "no"],
        [*session, "RRDF", "", "a_rrdf_20261027_134000.h5", "no"],
        [*session, "RRDF", "", "b_rrdf_20261027_134100.h5", "yes"],
        [*session, "RRDF", "", "c_rrdf_20261027_134200.h5", "no"],
    ]


def test_only_this_dataset_and_sessions_received_between_the_dates_in_the_sites_time_zone(env):
    other = Project("Other", ("other",), "https://x", "https://x")
    env.routing = Routing(projects={**env.routing.projects, "Other": other})
    env.site = replace(env.site, time_zone="Pacific/Auckland")  # 13 hours ahead in December
    env.now[0] = 1_796_904_000.0  # 2026-12-10 12:00 UTC, 2026-12-11 01:00 in Auckland
    ours = env.stage_study(n_dicom=1, raw_sizes=())
    env.store.add_study(generate_uid(), state="ready", project="Other", study_date="20261210", study_time="1000")
    env.advance(-3 * DAY)
    env.stage_study(n_dicom=1, raw_sizes=())  # received 2026-12-08 in Auckland
    assert len(report(env, [PROJECT, "2026-12-11", "2026-12-11"])[1]) == 2  # the header and our one series
    assert report(env, [PROJECT, "2026-12-10", "2026-12-10"])[1] == [uploadsreport.HEADER]  # the UTC day
    assert len(report(env, [PROJECT, "2026-12-08", "2026-12-11"])[1]) == 3
    assert ours.project == PROJECT


def test_the_words_come_on_stdin_through_sudo_and_mistakes_say_how_to_type_it(env, capsys):
    env.stage_study(n_dicom=1, raw_sizes=())
    code, rows = report(env, [], stdin=f"{PROJECT.lower()} 2027-01-15 2027-01-15\n")  # any case
    assert code == 0 and len(rows) == 2
    for words in ([PROJECT, "2026-12-10"], [PROJECT, "10/12/2026", "2026-12-10"], [PROJECT, "2026-12-11", "2026-12-10"],
                  ["Nobody", "2026-12-10", "2026-12-10"]):
        assert report(env, words)[0] == 2
    err = capsys.readouterr()
    assert err.out == "" and "hyperwheel uploads report <dataset> <from> <to>" in err.err
    assert "There's no dataset 'Nobody' on this Pi." in err.err
    assert f"For example: hyperwheel uploads report {PROJECT} 2026-12-01" in err.err  # this Pi's own dataset


def test_it_changes_nothing(env, monkeypatch):
    env.stage_study(n_dicom=2)
    env.store.close()
    before = hashlib.sha256(env.site.state_db.read_bytes()).hexdigest()
    opened = []

    class Watched(uploadsreport.Store):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            opened.append(kw.get("readonly"))
            with pytest.raises(sqlite3.OperationalError, match="readonly"):  # the database itself refuses a write
                self._db.execute("UPDATE studies SET state = 'held'")

    monkeypatch.setattr(uploadsreport, "Store", Watched)
    assert report(env, [PROJECT, "2027-01-01", "2027-01-31"])[0] == 0
    assert opened == [True]
    assert hashlib.sha256(env.site.state_db.read_bytes()).hexdigest() == before


def test_from_the_command_line_only_the_csv_goes_to_standard_output(env, monkeypatch, capsys):
    from hyperwheel import __main__ as entry
    monkeypatch.setattr(entry.os, "geteuid", lambda: 0)  # as sudo runs it
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{PROJECT} 2027-01-15 2027-01-15\n"))
    site, routing = env.tmp / "site.toml", env.tmp / "routing.toml"
    site.write_text(f'schema_version = 1\nsite = "site-a"\nstaging_dir = "{env.site.staging_dir}"\n'
                    f'state_db = "{env.site.state_db}"\nkeys_dir = "{env.site.keys_dir}"\n'
                    '[grip]\napi_base_url = "https://grip.example.org/api"\n'
                    'token_url = "https://grip.example.org/api/get/token"\n')
    routing.write_text(f'schema_version = 1\n[projects.{PROJECT}]\nlogins = ["sandbox"]\n')
    env.stage_study(n_dicom=1, raw_sizes=(10,))
    assert entry.main(["--site", str(site), "--routing", str(routing), "uploads", "report"]) == 0
    rows = list(csv.reader(io.StringIO(capsys.readouterr().out)))
    assert rows[0] == uploadsreport.HEADER and [r[3] for r in rows[1:]] == ["DICOM", "RRDF"]


def test_a_session_archived_long_ago_still_has_its_subject_label(env):
    from hyperwheel.organiser import Organiser
    env.advance(-90 * DAY)  # received 2026-10-17
    study = env.stage_study(n_dicom=1, raw_sizes=())
    env.store.move_study(study.id, "uploading")
    env.store.update_study(study.id, stable_at=env.clock())
    env.store.move_study(study.id, "uploaded")
    env.advance(90 * DAY)
    Organiser(env.store, env.site, env.routing, env.orthanc, clock=env.clock).housekeeping()  # archives it
    assert env.store.study(study.id).state == "archived"
    rows = report(env, [PROJECT, "2026-10-17", "2026-10-17"])[1]
    assert rows[1][:3] == [PATIENT_ID, "2026-10-27_13_28_02", "2026-10-27T13:28:02"]
