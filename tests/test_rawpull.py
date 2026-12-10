"""The raw-data pull and the raw-data-to-session rule."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest
from conftest import PROJECT, make_dicom
from fakes import FakeScanner
from pydicom.uid import generate_uid

from hyperwheel.organiser import Organiser
from hyperwheel.rawpull import RawPuller

# A phantom study: series (description, acquisition time, image type) and the
# raw files in its scanner folder, as on the scanner.
PHANTOM_SERIES = [
    ("Localizer Auto Align", "133251", ("ORIGINAL", "PRIMARY", "LOCALIZER")),
    ("DWI b0", "133429", ("ORIGINAL", "PRIMARY", "DIFFUSION")),
    ("ADC", "134747", ("DERIVED", "PRIMARY", "DIFFUSION")),
    ("DWI", "134747", ("DERIVED", "PRIMARY", "DIFFUSION")),
    ("FLAIR ISO", "134807", ("ORIGINAL", "PRIMARY", "FLUID")),
    ("FLAIR ISO", "134807", ("ORIGINAL", "PRIMARY", "FLUID")),
    ("FLAIR ISO", "134807", ("ORIGINAL", "PRIMARY", "FLUID")),
    ("T2 AXI Fast", "135907", ("ORIGINAL", "PRIMARY", "T2")),
    ("T2 COR Fast", "140200", ("ORIGINAL", "PRIMARY", "T2")),
    ("T2 SAG Fast", "141031", ("ORIGINAL", "PRIMARY", "T2")),
    ("T2 Map CALIPR UNITY v1100 Beta1", "141317", ("ORIGINAL", "PRIMARY", "T2")),
]
PHANTOM_RAW = [
    "T2map_CALIPR_UNITY_v1100_beta1.user_rrdf_20261027_141317.h5",
    "dwi_xyz_v1_b0_rrdf_20261027_133429.h5",
    "dwi_xyz_v1_x_rrdf_20261027_134400.h5",
    "dwi_xyz_v1_y_rrdf_20261027_133957.h5",
    "dwi_xyz_v1_z_rrdf_20261027_133555.h5",
    "flair_iso_rrdf_20261027_134807.h5",
    "fse_fast_t2_cor_rrdf_20261027_140200.h5",
    "fse_fast_t2_rrdf_20261027_135907.h5",
    "fse_fast_t2_sag_rrdf_20261027_141031.h5",
]
FOLDER = "rrdf_20261027_132802"


@pytest.fixture
def scanner(tmp_path):
    return FakeScanner(tmp_path / "scanner")


def puller(env, scanner, free=10 ** 12) -> RawPuller:
    return RawPuller(env.store, env.site, scanner.connect, clock=env.clock, free_bytes=lambda p: free)


def phantom_study(env, *, operators="site_a/sandbox", study_time="132802", series=PHANTOM_SERIES) -> str:
    uid = generate_uid()
    for description, acq, image_type in series:
        _, data = make_dicom(uid, generate_uid(), acq=acq, description=description, image_type=image_type,
                             operators=operators, study_time=study_time)
        env.orthanc.receive(data)
    env.orthanc.stable(uid)
    Organiser(env.store, env.site, env.routing, env.orthanc, clock=env.clock).follow()
    return uid


def raw(scanner, folder, name, size=2000) -> bytes:
    data = os.urandom(size)
    scanner.add(folder, name, data)
    return data


def test_phantom_study_raw_files_all_assigned_unchanged(env, scanner):
    uid = phantom_study(env)
    contents = {name: raw(scanner, FOLDER, name) for name in PHANTOM_RAW}
    p = puller(env, scanner)
    first = p.pull_once()
    assert first.waiting == 9 and first.pulled == 0  # sizes are checked twice before pulling
    second = p.pull_once()
    assert second.pulled == 9
    study = env.store.study_by_uid(uid)
    files = env.store.files(study.id, kind="rrdf")
    assert sorted(f.name for f in files) == sorted(PHANTOM_RAW) and {f.state for f in files} == {"pulled"}
    for f in files:
        assert Path(f.path) == env.site.staging_dir / PROJECT / uid / "RRDF" / f.name
        assert Path(f.path).read_bytes() == contents[f.name]
        assert f.sha256 == hashlib.sha256(contents[f.name]).hexdigest()
    assert env.store.open_flags(study_id=study.id) == []
    assert p.pull_once().pulled == 0 and len(scanner.reads) == 9  # never pulled twice


def test_a_series_with_no_raw_file_isnt_flagged_and_what_is_there_uploads(env, scanner):
    """Raw files aren't matched to series: whatever raw data is there goes to the study, and nothing is flagged."""
    uid = phantom_study(env)
    present = [name for name in PHANTOM_RAW if "flair" not in name]
    for name in present:
        raw(scanner, FOLDER, name)
    p = puller(env, scanner)
    p.pull_once()
    p.pull_once()
    study = env.store.study_by_uid(uid)
    files = env.store.files(study.id, kind="rrdf")
    assert sorted(f.name for f in files) == sorted(present) and {f.state for f in files} == {"pulled"}
    assert env.store.open_flags(study_id=study.id) == []


def test_every_h5_file_in_the_folder_is_the_studys_whatever_its_name_says(env, scanner):
    uid = phantom_study(env)
    phantom_study(env, study_time="142500", series=[("T2 AXI Fast", "142600", ("ORIGINAL", "PRIMARY", "T2"))])
    names = ["fse_fast_t2_rrdf_20261027_151400.h5",  # long after the last acquisition
             "fse_fast_t2_rrdf_20261027_132801.h5",  # before the study started
             "fse_fast_t2_rrdf_20261027_142700.h5",  # after the next study began
             "a scan with no time.h5"]
    for name in names:
        raw(scanner, FOLDER, name)
    raw(scanner, FOLDER, "notes.txt")  # not RRDF
    p = puller(env, scanner)
    p.pull_once()
    report = p.pull_once()
    study = env.store.study_by_uid(uid)
    files = env.store.files(study.id, kind="rrdf")
    assert report.pulled == 4 and sorted(f.name for f in files) == sorted(names)
    assert {f.state for f in files} == {"pulled"}
    assert all(Path(f.path) == env.site.staging_dir / PROJECT / uid / "RRDF" / f.name for f in files)
    assert not [f for f in env.store.open_flags() if f.code.startswith(("RAW", "UNASSIGNED"))]
    assert not (env.site.staging_dir / "_unassigned").exists()


def test_a_name_grip_would_refuse_stays_on_the_scanner_and_is_flagged(env, scanner):
    phantom_study(env)
    raw(scanner, FOLDER, "x..y.h5")
    raw(scanner, FOLDER, "ok_rrdf_20261027_133500.h5")
    p = puller(env, scanner)
    p.pull_once()
    p.pull_once()
    assert [f.name for f in env.store.files(kind="rrdf")] == ["ok_rrdf_20261027_133500.h5"]
    flags = [f for f in env.store.open_flags() if f.code == "RAW_NAME_UNEXPECTED"]
    assert len(flags) == 1 and "x..y.h5" in flags[0].ref and "stays on the scanner" in flags[0].detail


def test_raw_files_an_earlier_release_held_as_unassigned_move_into_their_study(env, scanner):
    uid = phantom_study(env)
    held = env.site.staging_dir / "_unassigned" / FOLDER / "fse_fast_t2_rrdf_20261027_151400.h5"
    held.parent.mkdir(parents=True)
    held.write_bytes(b"raw")
    row = env.store.add_file(kind="rrdf", name=held.name, state="seen", study_id=None, scanner_folder=FOLDER,
                             size=3, path=None)
    env.store.move_file(row.id, "unassigned", path=str(held))
    env.store.raise_flag("UNASSIGNED_RAW", "held", file_id=row.id, level="hold")
    study = env.store.study_by_uid(uid)
    env.store.raise_flag("RAW_FILE_UNASSIGNED", "held", study_id=study.id)
    other = env.store.add_file(kind="rrdf", name="lost_rrdf_20261001_090000.h5", state="seen", study_id=None,
                               scanner_folder="rrdf_20261001_090000", size=1)
    env.store.move_file(other.id, "unassigned", path=str(env.tmp / "lost.h5"))
    puller(env, scanner).pull_once()
    moved = env.store.file(row.id)
    assert moved.state == "pulled" and moved.study_id == study.id
    assert Path(moved.path) == env.site.staging_dir / PROJECT / uid / "RRDF" / held.name
    assert Path(moved.path).read_bytes() == b"raw" and not held.exists()
    assert not (env.site.staging_dir / "_unassigned").exists()
    assert not [f for f in env.store.open_flags() if f.code in ("UNASSIGNED_RAW", "RAW_FILE_UNASSIGNED")]
    assert env.store.file(other.id).state == "unassigned"  # no study for its folder: left as it was


def test_unrouted_and_unknown_exams_are_never_pulled(env, scanner):
    phantom_study(env, operators="hospital/clinical")
    raw(scanner, FOLDER, "fse_fast_t2_rrdf_20261027_135907.h5")
    raw(scanner, "rrdf_20261027_090000", "fse_fast_t2_rrdf_20261027_090100.h5")
    phantom_study(env, study_time="160000", series=[("T2", "160100", ("ORIGINAL", "PRIMARY", "T2"))])
    p = puller(env, scanner)
    p.pull_once()
    p.pull_once()
    assert env.store.files(kind="rrdf") == [] and scanner.reads == []


def test_growing_file_waits_until_its_size_settles(env, scanner):
    phantom_study(env)
    name = "fse_fast_t2_rrdf_20261027_135907.h5"
    raw(scanner, FOLDER, name, size=1000)
    p = puller(env, scanner)
    p.pull_once()
    raw(scanner, FOLDER, name, size=5000)
    assert p.pull_once().pulled == 0
    assert p.pull_once().pulled == 1
    assert env.store.files(kind="rrdf")[0].size == 5000


def test_study_still_receiving_waits(env, scanner):
    uid = generate_uid()
    _, data = make_dicom(uid, generate_uid(), acq="133429")
    env.orthanc.receive(data)
    Organiser(env.store, env.site, env.routing, env.orthanc, clock=env.clock).follow()
    raw(scanner, FOLDER, "dwi_xyz_v1_b0_rrdf_20261027_133429.h5")
    p = puller(env, scanner)
    p.pull_once()
    p.pull_once()
    assert env.store.files(kind="rrdf") == []


def test_late_raw_file_reopens_an_uploaded_study(env, scanner):
    uid = phantom_study(env)
    study = env.store.study_by_uid(uid)
    env.store.move_study(study.id, "uploading")
    env.store.move_study(study.id, "uploaded")
    raw(scanner, FOLDER, "fse_fast_t2_rrdf_20261027_135907.h5")
    p = puller(env, scanner)
    p.pull_once()
    p.pull_once()
    assert env.store.study(study.id).state == "uploading"


def test_deleted_raw_file_still_on_the_scanner_is_never_pulled_again(env, scanner):
    phantom_study(env)
    raw(scanner, FOLDER, "fse_fast_t2_rrdf_20261027_135907.h5")
    p = puller(env, scanner)
    p.pull_once()
    p.pull_once()
    f = env.store.files(kind="rrdf")[0]
    for state in ("sending", "confirmed", "deleted"):
        env.store.move_file(f.id, state)
    Path(f.path).unlink()
    p.pull_once()
    p.pull_once()
    assert env.store.file(f.id).state == "deleted" and not Path(f.path).exists() and len(scanner.reads) == 1


def test_scanner_unreachable_alerts_after_30_minutes_and_clears(env, scanner):
    phantom_study(env)
    scanner.fail = True
    p = puller(env, scanner)
    p.pull_once()
    assert not env.store.open_flags()
    env.advance(31 * 60)
    p.pull_once()
    assert [(f.code, f.level) for f in env.store.open_flags() if f.study_id is None] == [("RAW_PULL_FAILING", "alert")]
    scanner.fail = False
    env.advance(RawPuller.RETRY_S)
    p.pull_once()
    assert not [f for f in env.store.open_flags() if f.code == "RAW_PULL_FAILING"]



def test_refused_login_alerts_at_once_and_is_not_retried_for_15_minutes(env, scanner):
    """Repeated failed logins could lock the raw-data account on the scanner."""
    phantom_study(env)
    raw(scanner, FOLDER, PHANTOM_RAW[0])
    scanner.refuse_login = True
    p = puller(env, scanner)
    p.pull_once()
    flags = [f for f in env.store.open_flags() if f.code == "RAW_LOGIN_REFUSED"]
    assert len(flags) == 1 and flags[0].level == "alert"
    assert flags[0].detail.startswith(
        "The scanner refused the RRDF login, most likely because its software was upgraded or it's missing "
        "the RRDF entitlement. Set the new password with: hyperwheel scanner password. If that doesn't help, "
        "tell your Hyperwheel admin.")
    for _ in range(20):  # a local round every 15 s for 5 minutes: no new tries
        env.advance(15)
        p.pull_once()
    assert scanner.attempts == 1
    env.advance(15 * 60)
    p.pull_once()
    assert scanner.attempts == 2  # one try after 15 minutes
    scanner.refuse_login = False  # the right login is set
    env.advance(15 * 60)
    p.pull_once()
    p.pull_once()
    assert not [f for f in env.store.open_flags() if f.code == "RAW_LOGIN_REFUSED"]
    assert env.store.rrdf_file(FOLDER, PHANTOM_RAW[0]).state == "pulled"

def test_low_disk_stops_pulling(env, scanner):
    phantom_study(env)
    raw(scanner, FOLDER, "fse_fast_t2_rrdf_20261027_135907.h5")
    p = puller(env, scanner, free=3 * 1024 ** 3)
    p.pull_once()
    p.pull_once()
    assert env.store.files(kind="rrdf")[0].state == "seen"
    assert "DISK_LOW" in {f.code for f in env.store.open_flags()}


def test_no_scanner_folder_isnt_flagged(env, scanner):
    uid = phantom_study(env)
    p = puller(env, scanner)
    p.pull_once()
    env.advance(60 * 60)
    p.pull_once()
    study = env.store.study_by_uid(uid)
    assert env.store.open_flags(study_id=study.id) == []
    assert study.raw_checked_at is not None  # complete without raw data


def test_raw_data_flags_from_an_earlier_release_are_cleared(env, scanner):
    from hyperwheel.organiser import Organiser
    uid = phantom_study(env)
    study = env.store.study_by_uid(uid)
    env.store.raise_flag("RAW_FOLDER_NOT_FOUND", "an old flag", study_id=study.id)
    env.store.raise_flag("RAW_MISSING_FOR_SERIES", "an old flag", study_id=study.id)
    env.store.raise_flag("BLANK_PATIENT_ID", "another kind of flag", study_id=study.id)
    Organiser(env.store, env.site, env.routing, env.orthanc, clock=env.clock).housekeeping()
    assert [f.code for f in env.store.open_flags(study_id=study.id)] == ["BLANK_PATIENT_ID"]


def test_no_raw_pull_when_disabled(env, scanner):
    from dataclasses import replace
    phantom_study(env)
    raw(scanner, FOLDER, "fse_fast_t2_rrdf_20261027_135907.h5")
    env.site = replace(env.site, rrdf=replace(env.site.rrdf, enabled=False))
    p = puller(env, scanner)
    p.pull_once()
    p.pull_once()
    assert scanner.connections == 0


def test_end_to_end_orthanc_to_grip(env, scanner):
    """Scanner -> Orthanc -> organiser -> raw pull -> uploader -> everything on GRIP, nothing left on the Pi."""
    uid = phantom_study(env)
    for name in PHANTOM_RAW:
        raw(scanner, FOLDER, name, size=300_000)
    p = puller(env, scanner)
    p.pull_once()
    p.pull_once()
    report = env.uploader().run_once()
    assert report.confirmed == 11 + 9
    study = env.store.study_by_uid(uid)
    assert study.state == "uploaded"
    assert env.orthanc.instances == {}
    assert not [p for p in env.site.staging_dir.rglob("*") if p.is_file()]
    session = env.fake.study_for(uid)
    assert len(session.stored) == 11 and sorted(session.raw) == sorted(PHANTOM_RAW)
    assert all(r.complete for r in session.raw.values())


def test_a_name_near_the_length_limit_is_fetched(env, scanner):
    uid = phantom_study(env)
    long_name = "x" * 252 + ".h5"  # 255 bytes: the Pi's temporary name for it must still fit
    raw(scanner, FOLDER, long_name)
    p = puller(env, scanner)
    p.pull_once()
    p.pull_once()
    f = env.store.rrdf_file(FOLDER, long_name)
    assert f.state == "pulled" and f.study_id == env.store.study_by_uid(uid).id


def test_a_held_file_of_an_archived_study_moves_in_and_goes_up(env, scanner):
    uid = phantom_study(env)
    study = env.store.study_by_uid(uid)
    for state in ("uploading", "uploaded", "archived"):
        env.store.move_study(study.id, state)  # its 7 days passed while the file was held
    held = env.site.staging_dir / "_unassigned" / FOLDER / "late_rrdf_20261027_151400.h5"
    held.parent.mkdir(parents=True)
    held.write_bytes(b"raw")
    row = env.store.add_file(kind="rrdf", name=held.name, state="seen", study_id=None, scanner_folder=FOLDER, size=3)
    env.store.move_file(row.id, "unassigned", path=str(held))
    puller(env, scanner).pull_once()
    assert env.store.file(row.id).state == "pulled" and env.store.file(row.id).study_id == study.id
    assert env.store.study(study.id).state == "uploading"


def test_a_held_file_that_cant_be_moved_doesnt_stop_the_others_or_the_pass(env, scanner, monkeypatch):
    uid = phantom_study(env)
    rows = []
    for name in ("a_rrdf_20261027_151400.h5", "b_rrdf_20261027_151401.h5"):
        held = env.site.staging_dir / "_unassigned" / FOLDER / name
        held.parent.mkdir(parents=True, exist_ok=True)
        held.write_bytes(b"raw")
        row = env.store.add_file(kind="rrdf", name=name, state="seen", study_id=None, scanner_folder=FOLDER, size=3)
        rows.append(env.store.move_file(row.id, "unassigned", path=str(held)))
    import hyperwheel.rawpull as rp
    real_link = rp.os.link

    def link(src, dst):
        if Path(src).name.startswith("a_"):
            raise OSError(28, "No space left on device")
        return real_link(src, dst)
    monkeypatch.setattr(rp.os, "link", link)
    raw(scanner, FOLDER, "fse_fast_t2_rrdf_20261027_134000.h5")
    p = puller(env, scanner)
    p.pull_once()
    p.pull_once()  # no exception: the pass carries on
    assert env.store.file(rows[0].id).state == "unassigned" and env.store.file(rows[1].id).state == "pulled"
    assert env.store.rrdf_file(FOLDER, "fse_fast_t2_rrdf_20261027_134000.h5").state == "pulled"


@pytest.mark.parametrize("saved", [None, "{}", '{"password": ""}'])
def test_no_rrdf_password_on_the_pi_is_a_refused_login_with_its_alert(env, scanner, tmp_path, monkeypatch, saved):
    """The password can be skipped at setup. Then systemd hands over {} (SetCredential), or there's no file."""
    from hyperwheel import service
    from hyperwheel.hostkeys import HostKeyBook

    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    monkeypatch.setattr(service, "ETC", tmp_path / "etc")
    (tmp_path / "etc").mkdir()
    if saved is not None:
        path = tmp_path / "etc" / "scanner.json"
        path.write_text(saved)
        path.chmod(0o600)
    phantom_study(env)
    raw(scanner, FOLDER, PHANTOM_RAW[0])
    svc = service.Service(env.site, env.routing, orthanc=lambda: env.orthanc, keys=env.keys, clock=env.clock)
    book = HostKeyBook(env.store, tmp_path / "known_hosts", clock=env.clock)
    p = RawPuller(env.store, env.site, lambda: svc._scanner(book), clock=env.clock, free_bytes=lambda p: 10 ** 12)
    p.pull_once()  # returns: the rest of the local round goes on
    flags = [f for f in env.store.open_flags() if f.code == "RAW_LOGIN_REFUSED"]
    assert len(flags) == 1 and "hyperwheel scanner password" in flags[0].detail
    assert scanner.reads == []


def test_a_file_put_in_place_just_before_a_restart_is_recorded_not_flagged_as_a_clash(env, scanner, monkeypatch):
    """The power goes after the file is in place but before it's recorded: the next pass records it."""
    phantom_study(env)
    data = raw(scanner, FOLDER, PHANTOM_RAW[0])
    record = env.store.move_file

    def power_cut(file_id, state, **kw):
        if state == "pulled":
            raise KeyboardInterrupt  # stands in for the power going
        return record(file_id, state, **kw)
    p = puller(env, scanner)
    p.pull_once()  # sizes are checked twice before pulling
    monkeypatch.setattr(env.store, "move_file", power_cut)
    with pytest.raises(KeyboardInterrupt):
        p.pull_once()
    monkeypatch.setattr(env.store, "move_file", record)
    reads = len(scanner.reads)
    p = puller(env, scanner)  # after the restart
    p.pull_once()
    p.pull_once()
    f = next(f for f in env.store.files(kind="rrdf") if f.name == PHANTOM_RAW[0])
    assert f.state == "pulled" and f.sha256 == hashlib.sha256(data).hexdigest()
    assert len(scanner.reads) == reads  # not fetched again
    assert not [fl for fl in env.store.open_flags() if fl.code == "RAW_NAME_CLASH"]


def test_a_different_file_with_the_same_name_is_still_a_clash(env, scanner):
    uid = phantom_study(env)
    raw(scanner, FOLDER, PHANTOM_RAW[0])
    study = env.store.study_by_uid(uid)
    folder = env.site.staging_dir / study.project / uid / "RRDF"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / PHANTOM_RAW[0]).write_bytes(b"something else")
    p = puller(env, scanner)
    p.pull_once()
    p.pull_once()
    assert [fl for fl in env.store.open_flags() if fl.code == "RAW_NAME_CLASH"]
    assert (folder / PHANTOM_RAW[0]).read_bytes() == b"something else"  # never overwritten


def test_a_full_size_file_another_row_owns_is_still_a_clash(env, scanner):
    uid = phantom_study(env)
    data = raw(scanner, FOLDER, PHANTOM_RAW[0])
    study = env.store.study_by_uid(uid)
    final = env.site.staging_dir / study.project / uid / "RRDF" / PHANTOM_RAW[0]
    final.parent.mkdir(parents=True, exist_ok=True)
    final.write_bytes(data)
    env.store.add_file(kind="rrdf", name=PHANTOM_RAW[0], state="pulled", study_id=study.id,
                       scanner_folder="rrdf_20261027_090000", path=str(final), size=len(data))
    p = puller(env, scanner)
    p.pull_once()
    p.pull_once()
    assert env.store.rrdf_file(FOLDER, PHANTOM_RAW[0]).state == "seen"  # not taken as this pull's own
    assert [fl for fl in env.store.open_flags() if fl.code == "RAW_NAME_CLASH"]


def test_recording_an_interrupted_pull_clears_its_earlier_clash_flag(env, scanner):
    uid = phantom_study(env)
    data = raw(scanner, FOLDER, PHANTOM_RAW[0])
    p = puller(env, scanner)
    p.pull_once()
    study = env.store.study_by_uid(uid)
    final = env.site.staging_dir / study.project / uid / "RRDF" / PHANTOM_RAW[0]
    final.parent.mkdir(parents=True, exist_ok=True)
    final.write_bytes(data)  # put in place before a restart, as an older release then flagged it
    env.store.raise_flag("RAW_NAME_CLASH", "clash", level="alert", ref=f"{FOLDER}/{PHANTOM_RAW[0]}")  # as _pull does
    p.pull_once()
    assert env.store.rrdf_file(FOLDER, PHANTOM_RAW[0]).state == "pulled" and scanner.reads == []
    assert not [fl for fl in env.store.open_flags() if fl.code == "RAW_NAME_CLASH"]


# ---- when the scanner is read ------------------------------------------------------------------------------


def test_a_normal_exam_takes_two_logins_then_none(env, scanner):
    """Sent once at the end: the first listing, and the second listing that fetches. Then nothing for days."""
    phantom_study(env)
    for name in PHANTOM_RAW:
        raw(scanner, FOLDER, name)
    p = puller(env, scanner)
    for _ in range(4 * 24 * 60 * 4):  # four days of local rounds every 15 s
        p.pull_once()
        env.advance(15)
    assert scanner.connections == 2 and len(scanner.reads) == 9


def test_a_second_part_is_listed_again(env, scanner):
    uid = phantom_study(env, series=PHANTOM_SERIES[:3])
    raw(scanner, FOLDER, PHANTOM_RAW[1])
    p = puller(env, scanner)
    p.pull_once()
    p.pull_once()
    env.advance(10 * 60)
    p.pull_once()
    assert scanner.connections == 2
    raw(scanner, FOLDER, PHANTOM_RAW[5])  # scanned after the first part was sent
    env.advance(5 * 60)
    _, data = make_dicom(uid, generate_uid(), acq="134807", description="FLAIR ISO", operators="site_a/sandbox",
                         study_time="132802")
    env.orthanc.receive(data)
    env.orthanc.stable(uid)
    Organiser(env.store, env.site, env.routing, env.orthanc, clock=env.clock).follow()
    for _ in range(4 * 60):  # an hour of rounds
        env.advance(15)
        p.pull_once()
    assert scanner.connections == 4
    assert env.store.rrdf_file(FOLDER, PHANTOM_RAW[5]).state == "pulled"


def test_a_second_part_is_listed_even_if_the_clock_stepped_back(env, scanner):
    """A power cut between two parts: the Pi restarts with its clock behind, and the second part arrives before
    the clock is set from the network. Its RRDF is fetched all the same."""
    uid = phantom_study(env, series=PHANTOM_SERIES[:3])
    raw(scanner, FOLDER, PHANTOM_RAW[1])
    p = puller(env, scanner)
    p.pull_once()
    p.pull_once()
    assert scanner.connections == 2
    env.advance(-3600)
    raw(scanner, FOLDER, PHANTOM_RAW[5])
    _, data = make_dicom(uid, generate_uid(), acq="134807", description="FLAIR ISO", operators="site_a/sandbox",
                         study_time="132802")
    env.orthanc.receive(data)
    env.orthanc.stable(uid)
    Organiser(env.store, env.site, env.routing, env.orthanc, clock=env.clock).follow()
    for _ in range(4):
        env.advance(15)
        p.pull_once()
    assert env.store.rrdf_file(FOLDER, PHANTOM_RAW[5]).state == "pulled"


def test_a_session_with_no_folder_is_listed_once(env, scanner):
    """No RRDF folder for the session (no raw data kept): one listing, then no more logins."""
    phantom_study(env)
    raw(scanner, "rrdf_20261027_090000", "other_session_rrdf_20261027_090000.h5")  # another session's folder
    p = puller(env, scanner)
    for _ in range(4 * 60):  # an hour of rounds
        p.pull_once()
        env.advance(15)
    assert scanner.connections == 1 and scanner.reads == []


def test_scanner_off_is_tried_every_few_minutes(env, scanner):
    phantom_study(env)
    raw(scanner, FOLDER, PHANTOM_RAW[0])
    scanner.fail = True
    p = puller(env, scanner)
    for _ in range(4 * 60):  # an hour of rounds every 15 s
        p.pull_once()
        env.advance(15)
    assert 15 <= scanner.attempts <= 21  # every 3 minutes, not every round
    env.advance(5 * 86400)  # off for days, within the 7
    scanner.fail = False
    p.pull_once()
    env.advance(15)
    p.pull_once()
    assert env.store.rrdf_file(FOLDER, PHANTOM_RAW[0]).state == "pulled"


def test_an_archived_session_isnt_listed_again_without_more_dicom(env, scanner):
    """After a scanner upgrade the RRDF password changes. Not set within 7 days: the session is archived all the
    same (patient data cleared, off the Upload Monitor), and its RRDF stays on the scanner unless more DICOM
    for it arrives."""
    from hyperwheel.dashboard import HEARTBEAT, snapshot
    uid = phantom_study(env)
    raw(scanner, FOLDER, PHANTOM_RAW[0])
    scanner.refuse_login = True
    p = puller(env, scanner)
    p.pull_once()
    env.uploader().run_once()
    study = env.store.study_by_uid(uid)
    assert study.state == "uploaded" and study.raw_checked_at is None
    env.advance(8 * 86400)
    Organiser(env.store, env.site, env.routing, env.orthanc, clock=env.clock).housekeeping()
    study = env.store.study(study.id)
    assert study.state == "archived" and study.patient_name is None  # the ID stays, for the uploads report
    env.store.set_cursor(HEARTBEAT, int(env.clock()))
    snap = snapshot(env.store, env.site, env.routing, now=env.clock(), free_bytes=lambda p: 50 * 1024 ** 3)
    assert snap["studies"] == [] and snap["safe_to_switch_off"]

    scanner.refuse_login = False  # the new password is set
    tries = scanner.attempts
    for _ in range(4 * 60):  # an hour of rounds
        env.advance(15)
        p.pull_once()
    assert scanner.attempts == tries and scanner.reads == []
    assert env.store.files(kind="rrdf") == [] and env.store.study(study.id).state == "archived"


def test_a_second_part_sent_after_archiving_is_listed_again(env, scanner):
    """More DICOM for an archived session brings it back, and its folder is listed for that send."""
    uid = phantom_study(env, series=PHANTOM_SERIES[:3])
    raw(scanner, FOLDER, PHANTOM_RAW[1])
    p = puller(env, scanner)
    p.pull_once()
    p.pull_once()
    env.uploader().run_once()
    env.advance(8 * 86400)
    Organiser(env.store, env.site, env.routing, env.orthanc, clock=env.clock).housekeeping()
    assert env.store.study_by_uid(uid).state == "archived"
    logins = scanner.connections

    raw(scanner, FOLDER, PHANTOM_RAW[5])
    _, data = make_dicom(uid, generate_uid(), acq="134807", description="FLAIR ISO", operators="site_a/sandbox",
                         study_time="132802")
    env.orthanc.receive(data)
    env.orthanc.stable(uid)
    Organiser(env.store, env.site, env.routing, env.orthanc, clock=env.clock).follow()
    env.uploader().run_once()
    for _ in range(4):
        env.advance(15)
        p.pull_once()
    assert scanner.connections == logins + 2  # the usual two listings for the send, then none
    assert env.store.rrdf_file(FOLDER, PHANTOM_RAW[5]).state == "pulled"


def test_a_file_that_cant_be_fetched_doesnt_keep_the_pi_logging_in(env, scanner):
    """One that vanished from the scanner before its second listing, and one with a clashing name: neither
    brings back a listing every round."""
    uid = phantom_study(env)
    gone = raw(scanner, FOLDER, PHANTOM_RAW[0])
    raw(scanner, FOLDER, PHANTOM_RAW[1])
    clash = env.site.staging_dir / PROJECT / uid / "RRDF" / PHANTOM_RAW[1]
    clash.parent.mkdir(parents=True)
    clash.write_bytes(b"a different file")
    p = puller(env, scanner)
    p.pull_once()
    (scanner.root / FOLDER / PHANTOM_RAW[0]).unlink()
    for _ in range(4 * 60):  # an hour of rounds
        env.advance(15)
        p.pull_once()
    assert scanner.connections == 2 and gone
    assert [f.code for f in env.store.open_flags() if f.code == "RAW_NAME_CLASH"] == ["RAW_NAME_CLASH"]


def test_low_disk_keeps_the_folder_listed_until_there_is_space(env, scanner):
    phantom_study(env)
    raw(scanner, FOLDER, PHANTOM_RAW[0])
    free = {"bytes": 3 * 1024 ** 3}
    p = RawPuller(env.store, env.site, scanner.connect, clock=env.clock, free_bytes=lambda path: free["bytes"])
    p.pull_once()
    env.advance(15)
    p.pull_once()
    assert env.store.rrdf_file(FOLDER, PHANTOM_RAW[0]).state == "seen"
    free["bytes"] = 10 ** 12  # uploads freed space
    env.advance(15)
    p.pull_once()
    assert env.store.rrdf_file(FOLDER, PHANTOM_RAW[0]).state == "pulled"
