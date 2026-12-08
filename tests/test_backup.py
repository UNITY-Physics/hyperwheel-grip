"""Local backup: the settings, the hold on deleting, letting go when the disk is nearly full, and the copy to the
drive."""

from __future__ import annotations

import errno
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pyrage
import pytest
from pyrage import x25519

from conftest import PATIENT_ID, PROJECT
from hyperwheel import backup, service

KEY = "age1" + "q" * 58


def on(env, after_study: int = 0, key: str = KEY, drives: tuple[str, ...] = ()) -> dict:
    return {PROJECT: backup.BackupDataset(key, after_study, drives)}


def uploader(env, settings, qc_projects=frozenset()):
    up = env.uploader()
    up.backup, up.qc_projects = settings, qc_projects
    return up


def states(env, study) -> list[str]:
    return sorted(f.state for f in env.store.files(study.id))


def back_up_all(env, study) -> None:
    for f in env.store.files(study.id):
        env.store.backed_up(f.id, env.clock())


# ---- settings ---------------------------------------------------------------------------------------------------


def test_settings_are_read_without_ever_failing(tmp_path):
    path = tmp_path / "backup.toml"
    assert backup.load_settings(path) == {}
    path.write_text(f'[datasets.a]\nrecipient = "{KEY}"\nafter_study = 41\ndrives = ["1A2B-3C4D"]\n'
                    '[datasets.b]\nrecipient = "not a key"\nafter_study = 1\n'
                    f'[datasets.c]\nrecipient = "{KEY}"\nafter_study = true\n'
                    f'[datasets.d]\nrecipient = "{KEY}"\nafter_study = 1\ndrives = ["../etc"]\n')
    assert backup.load_settings(path) == {"a": backup.BackupDataset(KEY, 41, ("1A2B-3C4D",))}
    path.write_text("[datasets\n")
    assert backup.load_settings(path) == {}


# ---- the hold: a file goes once GRIP and the backup both have it, in either order -------------------------------


def test_a_file_grip_has_stays_until_the_backup_has_it_too(env):
    study = env.stage_study(n_dicom=2, raw_sizes=(1000,))
    up = uploader(env, on(env))
    up.run_once()
    files = env.store.files(study.id)
    assert {f.state for f in files} == {"confirmed"} and all(Path(f.path).exists() for f in files)
    assert env.orthanc.deleted == [] and env.store.study(study.id).state == "uploading"
    up.run_once()
    assert {f.state for f in env.store.files(study.id)} == {"confirmed"}  # asked again every round, still held
    back_up_all(env, study)
    up.run_once()
    assert states(env, study) == ["deleted"] * 3 and not any(Path(f.path).exists() for f in files)
    assert len(env.orthanc.deleted) == 2 and env.store.study(study.id).state == "uploaded"


def test_a_file_the_backup_has_first_goes_as_soon_as_grip_confirms_it(env):
    study = env.stage_study(n_dicom=2, raw_sizes=(1000,))
    back_up_all(env, study)
    uploader(env, on(env)).run_once()
    assert states(env, study) == ["deleted"] * 3


def test_the_backup_never_lets_a_file_go_before_grip_has_it(env):
    study = env.stage_study(n_dicom=1, raw_sizes=())
    back_up_all(env, study)
    env.fake.add_fault("POST", r"/dicomweb/studies/.*", 503, count=50, retry_after=5)
    uploader(env, on(env)).run_once()
    assert states(env, study) == ["retry_wait"] and Path(env.store.files(study.id)[0].path).exists()


def test_qc_keeps_orthancs_copy_once_grip_and_the_backup_have_released_it(env):
    study = env.stage_study(n_dicom=1, raw_sizes=())
    up = uploader(env, on(env), frozenset({PROJECT}))
    up.run_once()
    assert env.store.qc_copies(study.id) == []  # not yet: the backup holds it
    back_up_all(env, study)
    up.run_once()
    [f] = env.store.files(study.id)
    assert f.state == "deleted" and not Path(f.path).exists() and env.orthanc.deleted == []
    assert [r["orthanc_instance_id"] for r in env.store.qc_copies(study.id)] == [f.orthanc_instance_id]


def test_sessions_from_before_backup_was_on_and_other_datasets_are_not_held(env):
    study = env.stage_study(n_dicom=1, raw_sizes=())
    uploader(env, on(env, after_study=study.id)).run_once()
    assert states(env, study) == ["deleted"]
    other = env.stage_study(n_dicom=1, raw_sizes=())
    uploader(env, {"another": backup.BackupDataset(KEY, 0)}).run_once()
    assert states(env, other) == ["deleted"]


# ---- disk nearly full -------------------------------------------------------------------------------------------


def test_a_nearly_full_disk_lets_go_of_the_oldest_session_first_and_flags_it(env):
    first = env.stage_study(n_dicom=2, raw_sizes=())
    env.advance(60)
    second = env.stage_study(n_dicom=1, raw_sizes=())
    settings = on(env)
    up = uploader(env, settings)
    up.run_once()

    def let_go(free):
        return backup.let_go_when_low(env.store, settings, free_gb=lambda: free, warn_free_gb=10, now=env.clock())

    assert let_go(50.0) == 0
    assert let_go(5.0) == 2 and {f.state for f in env.store.files(first.id)} == {"confirmed"}
    [flag] = [fl for fl in env.store.open_flags(study_id=first.id) if fl.code == backup.SKIPPED]
    assert flag.level == "flag" and "GRIP has the session" in flag.detail  # nothing an operator can do
    assert let_go(5.0) == 0  # waits until those are deleted, then looks at the space again
    up.run_once()
    assert states(env, first) == ["deleted", "deleted"] and states(env, second) == ["confirmed"]
    assert let_go(50.0) == 0 and states(env, second) == ["confirmed"]  # room again: the rest keep waiting
    assert let_go(5.0) == 1
    up.run_once()
    assert states(env, second) == ["deleted"]
    waiting = env.stage_study(n_dicom=1, raw_sizes=())
    assert let_go(5.0) == 0 and states(env, waiting) == ["staged"]  # only files GRIP has


def test_a_session_whose_delete_keeps_failing_doesnt_stop_the_next_being_let_go(env):
    first = env.stage_study(n_dicom=1, raw_sizes=())
    env.advance(60)
    second = env.stage_study(n_dicom=1, raw_sizes=())
    settings = on(env)
    uploader(env, settings).run_once()
    low = dict(free_gb=lambda: 5.0, warn_free_gb=10)
    assert backup.let_go_when_low(env.store, settings, now=env.clock(), **low) == 1  # first: never deleted
    assert backup.let_go_when_low(env.store, settings, now=env.clock() + 60, **low) == 0
    assert backup.let_go_when_low(env.store, settings, now=env.clock() + backup.LET_GO_WAIT_S, **low) == 1
    assert all(f.backup_skipped_at for s in (first, second) for f in env.store.files(s.id))


def test_nothing_is_let_go_without_backup_settings(env):
    env.stage_study(n_dicom=1, raw_sizes=())
    assert backup.let_go_when_low(env.store, {}, free_gb=lambda: 0.0, warn_free_gb=10, now=env.clock()) == 0


def test_held_by_arrival_order_even_with_the_clock_wrong(env):
    before = env.stage_study(n_dicom=1, raw_sizes=())
    settings = on(env, after_study=before.id)
    env.now[0] = 1_000_000_000.0  # booted offline: the clock is years behind
    later = env.stage_study(n_dicom=1, raw_sizes=())
    uploader(env, settings).run_once()
    assert states(env, before) == ["deleted"] and states(env, later) == ["confirmed"]


def test_the_service_hands_its_backup_settings_to_the_uploader_and_frees_space_before_qc_copies(env, monkeypatch):
    settings = on(env)
    svc = service.Service(env.site, env.routing, orthanc=lambda: env.orthanc, keys=env.keys, clock=env.clock,
                          synced=lambda: True, qc_settings={}, backup_settings=settings)
    up = svc.make_uploader(env.store)
    assert up.backup is settings
    study = env.stage_study(n_dicom=1, raw_sizes=())
    up.run_once()
    env.store.keep_for_qc("qc-copy", study.id, "1.2.3", env.clock() + 86400)
    monkeypatch.setattr(service.shutil, "disk_usage", lambda p: SimpleNamespace(free=1024 ** 3))  # 1 GB free
    order = []
    monkeypatch.setattr(svc, "file_qc_forms", lambda *a: order.append("forms"))
    real_let_go, real_clean = svc.let_go_for_space, svc.clean_qc_copies
    monkeypatch.setattr(svc, "let_go_for_space", lambda *a: (order.append("backup"), real_let_go(*a)))
    monkeypatch.setattr(svc, "clean_qc_copies", lambda *a: (order.append("qc"), real_clean(*a)))
    organiser = SimpleNamespace(follow=lambda: None, orthanc=env.orthanc, housekeeping=lambda: None)
    svc.local_round(env.store, organiser, SimpleNamespace(pull_once=lambda: None))
    assert order[:2] == ["backup", "qc"]
    assert all(f.backup_skipped_at for f in env.store.files(study.id))  # the waiting session went first
    assert env.store.qc_copy("qc-copy") is not None  # the QC copy stays while that is being deleted
    up.run_once()
    svc.local_round(env.store, organiser, SimpleNamespace(pull_once=lambda: None))
    assert env.store.qc_copy("qc-copy") is None  # nothing left to let go: then the QC copies


# ---- the copy to the drive ----------------------------------------------------------------------------------------


UUID = "1A2B-3C4D"


@pytest.fixture
def drive(tmp_path):
    root = tmp_path / "drives" / UUID
    root.mkdir(parents=True)
    (root / backup.MARKER).write_text(json.dumps({"datasets": [PROJECT]}))
    return root


def writer(env, drive, settings):
    return backup.Writer(env.store, env.routing, settings, clock=env.clock, drives=drive.parent,
                         mounted=lambda p: p.is_dir())


def opened(path: Path, identity) -> bytes:
    return pyrage.decrypt(path.read_bytes(), [identity])


def test_every_file_is_locked_to_the_drive_and_opens_only_with_its_key(env, drive):
    identity = x25519.Identity.generate()
    study = env.stage_study(n_dicom=2, raw_sizes=(1000,))
    settings = on(env, key=str(identity.to_public()), drives=(UUID,))
    assert writer(env, drive, settings).run_once() == 3
    files = env.store.files(study.id)
    assert all(f.backed_up_at == env.clock() for f in files)
    session = next(drive.glob(f"*/{backup.session_folder(study)}"))
    assert session.parent.name == backup.safe_name(env.routing.projects[PROJECT].client_id or PROJECT)
    for f in files:
        locked = session / backup.file_path(f)
        assert opened(locked, identity) == Path(f.path).read_bytes()
        with pytest.raises(pyrage.DecryptError):
            opened(locked, x25519.Identity.generate())
    raw = next(f for f in files if f.kind == "rrdf")
    assert (session / "RRDF" / f"{raw.name}.age").exists()  # an RRDF file keeps its own name
    details = json.loads(opened(session / "session.json.age", identity))
    assert details["patient_id"] == PATIENT_ID and details["study_instance_uid"] == study.study_uid
    assert {d["sha256"] for d in details["files"]} == {f.sha256 for f in files}
    names = [str(p.relative_to(drive)) for p in drive.rglob("*")]
    assert not any(PATIENT_ID in n for n in names) and not any(n.endswith(".part") for n in names)
    assert writer(env, drive, settings).run_once() == 0  # never copied twice
    uploader(env, settings).run_once()
    assert states(env, study) == ["deleted"] * 3  # GRIP and the backup have them: they go


def test_no_drive_an_unregistered_one_or_one_for_another_dataset_takes_nothing(env, drive):
    study = env.stage_study(n_dicom=1, raw_sizes=())
    assert writer(env, drive, on(env, drives=("FFFF-0000",))).run_once() == 0  # not registered for it
    assert backup.Writer(env.store, env.routing, on(env, drives=(UUID,)), clock=env.clock, drives=drive.parent,
                         mounted=lambda p: False).run_once() == 0  # not mounted
    (drive / backup.MARKER).write_text(json.dumps({"datasets": ["another"]}))
    assert writer(env, drive, on(env, drives=(UUID,))).run_once() == 0  # its marker names another dataset
    assert all(f.backed_up_at is None for f in env.store.files(study.id))
    assert [p.name for p in drive.iterdir()] == [backup.MARKER]


def test_a_drive_pulled_mid_copy_leaves_nothing_counted_and_no_part_file(env, drive, monkeypatch):
    study = env.stage_study(n_dicom=1, raw_sizes=())
    real = pyrage.encrypt_io

    def pulled(source, out, recipients):
        out.write(b"age-encryption.org/v1\nhalf")
        (drive / backup.MARKER).unlink()
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(pyrage, "encrypt_io", pulled)
    settings = on(env, key=str(x25519.Identity.generate().to_public()), drives=(UUID,))
    assert writer(env, drive, settings).run_once() == 0
    assert env.store.files(study.id)[0].backed_up_at is None
    assert not [p for p in drive.rglob("*") if p.is_file()]  # no .part, nothing under its real name
    assert env.store.cursor(backup.COPYING) == 0
    monkeypatch.setattr(pyrage, "encrypt_io", real)
    (drive / backup.MARKER).write_text(json.dumps({"datasets": [PROJECT]}))
    top = drive / backup.safe_name(env.routing.projects[PROJECT].client_id or PROJECT)
    leftover = top / "x" / ".old.dcm.age.part"
    leftover.parent.mkdir(parents=True)
    leftover.write_bytes(b"from a power cut")
    sites_own = drive / "site files" / ".draft.docx.part"
    sites_own.parent.mkdir()
    sites_own.write_bytes(b"the site's own")
    assert writer(env, drive, settings).run_once() == 1 and not leftover.exists()
    assert sites_own.read_bytes() == b"the site's own"  # outside Hyperwheel's folder: never touched


def test_a_full_drive_says_so_and_the_files_wait(env, drive, monkeypatch):
    env.stage_study(n_dicom=2, raw_sizes=())

    def full(source, out, recipients):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(pyrage, "encrypt_io", full)
    settings = on(env, key=str(x25519.Identity.generate().to_public()), drives=(UUID,))
    assert writer(env, drive, settings).run_once() == 0
    assert env.store.cursor(backup.DRIVE_FULL + PROJECT) == int(env.clock())
    assert env.store.cursor(backup.DRIVE_SEEN + PROJECT) == int(env.clock())


def test_a_copy_on_the_pi_that_doesnt_match_its_checksum_isnt_counted(env, drive):
    study = env.stage_study(n_dicom=0, raw_sizes=(1000,))
    [f] = env.store.files(study.id)
    Path(f.path).write_bytes(os.urandom(1000))  # changed on the Pi's disk since it was pulled
    settings = on(env, key=str(x25519.Identity.generate().to_public()), drives=(UUID,))
    assert writer(env, drive, settings).run_once() == 0
    assert env.store.file(f.id).backed_up_at is None and not list(drive.rglob("*.h5.age"))


def test_names_are_made_safe_for_exfat_but_rrdf_names_never_change():
    assert backup.safe_name('3 T2 (AXI) a/b: c*d?"e<f>g|h. ') == "3 T2 (AXI) a_b_ c_d__e_f_g_h"
    assert backup.safe_name("...") == "_"
    rrdf = SimpleNamespace(kind="rrdf", name="fse_t2_rrdf_20261027_134000.h5", scanner_folder="rrdf_x")
    assert backup.file_path(rrdf) == "RRDF/fse_t2_rrdf_20261027_134000.h5.age"
    assert backup.file_path(SimpleNamespace(kind="rrdf", name="a:b.h5", scanner_folder="rrdf_x")) is None
    form = SimpleNamespace(kind="rrdf", name="qc_clinical-qc_20261208_101010.json", scanner_folder=None)
    assert backup.file_path(form) == "QC/qc_clinical-qc_20261208_101010.json.age"
    dicom = SimpleNamespace(kind="dicom", name="x.dcm", sop_uid="1.2.3", series_number="4",
                            series_description="T2 (COR, Fast)")
    assert backup.file_path(dicom) == "DICOM/4 T2 (COR, Fast)/1.2.3.dcm.age"


def test_locking_streams_and_checks_what_the_drive_holds(tmp_path):
    identity = x25519.Identity.generate()
    data = os.urandom(3 * 1024 * 1024 + 5)
    sha, size = backup.write_locked(io.BytesIO(data), tmp_path / "a" / "f.age", str(identity.to_public()))
    assert size == len(data) and opened(tmp_path / "a" / "f.age", identity) == data
    assert [p.name for p in (tmp_path / "a").iterdir()] == ["f.age"]


def test_a_file_the_pi_cant_read_is_flagged_and_the_rest_carry_on(env, drive):
    study = env.stage_study(n_dicom=2, raw_sizes=())
    bad, good = env.store.files(study.id)
    Path(bad.path).chmod(0)
    try:
        settings = on(env, key=str(x25519.Identity.generate().to_public()), drives=(UUID,))
        assert writer(env, drive, settings).run_once() == 1
    finally:
        Path(bad.path).chmod(0o644)
    assert env.store.file(good.id).backed_up_at and env.store.file(bad.id).backed_up_at is None
    assert [fl.file_id for fl in env.store.open_flags(study_id=study.id) if fl.code == backup.UNREADABLE] == [bad.id]
    assert writer(env, drive, settings).run_once() == 1  # readable again: copied, and its flag goes
    assert not [fl for fl in env.store.open_flags(study_id=study.id) if fl.code == backup.UNREADABLE]


def test_a_checksum_mismatch_is_flagged_once_and_left_for_the_low_disk_release(env, drive, monkeypatch):
    study = env.stage_study(n_dicom=0, raw_sizes=(1000,))
    [f] = env.store.files(study.id)
    Path(f.path).write_bytes(os.urandom(1000))
    settings = on(env, key=str(x25519.Identity.generate().to_public()), drives=(UUID,))
    w = writer(env, drive, settings)
    assert w.run_once() == 0
    [flag] = [fl for fl in env.store.open_flags(study_id=study.id) if fl.code == backup.MISMATCH]
    assert flag.level == "flag" and flag.file_id == f.id
    calls = []
    monkeypatch.setattr(backup, "write_locked", lambda *a: calls.append(a))
    assert w.run_once() == 0 and calls == []  # not tried again
    assert backup.held(env.store.file(f.id), env.store.study(study.id), settings)  # the low-disk release decides


def test_session_details_are_retried_every_round_until_written(env, drive, monkeypatch):
    identity = x25519.Identity.generate()
    study = env.stage_study(n_dicom=1, raw_sizes=())
    settings = on(env, key=str(identity.to_public()), drives=(UUID,))
    real = backup.write_locked

    def no_details(source, dest, recipient):
        if dest.name == "session.json.age":
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(source, dest, recipient)

    monkeypatch.setattr(backup, "write_locked", no_details)
    w = writer(env, drive, settings)
    assert w.run_once() == 1
    details = drive.glob(f"*/{backup.session_folder(study)}/session.json.age")
    assert list(details) == [] and env.store.cursor(backup.SESSION_DUE + str(study.id)) == 1
    monkeypatch.setattr(backup, "write_locked", real)
    assert w.run_once() == 0  # no file left to copy, and the details are written anyway
    [path] = drive.glob(f"*/{backup.session_folder(study)}/session.json.age")
    assert json.loads(opened(path, identity))["patient_id"] == PATIENT_ID
    assert env.store.cursor(backup.SESSION_DUE + str(study.id)) == 0


def test_an_archived_session_keeps_its_patient_id_on_the_drive(env, drive):
    identity = x25519.Identity.generate()
    study = env.stage_study(n_dicom=1, raw_sizes=())
    settings = on(env, key=str(identity.to_public()), drives=(UUID,))
    writer(env, drive, settings).run_once()
    env.store.update_study(study.id, patient_id=None)  # archived on the Pi: its patient data cleared
    env.add_dicom(env.store.study(study.id), "1.2.3.4")  # a late file
    assert writer(env, drive, settings).run_once() == 1
    [path] = drive.glob(f"*/{backup.session_folder(study)}/session.json.age")
    assert json.loads(opened(path, identity))["patient_id"] == PATIENT_ID


def test_a_drive_unmounted_mid_copy_never_counts_a_copy_left_on_the_pis_own_disk(env, drive):
    study = env.stage_study(n_dicom=1, raw_sizes=())
    answers = iter([True, True, False])  # found, still there before the copy, gone after it

    w = backup.Writer(env.store, env.routing, on(env, key=str(x25519.Identity.generate().to_public()),
                                                 drives=(UUID,)),
                      clock=env.clock, drives=drive.parent, mounted=lambda p: next(answers, False))
    assert w.run_once() == 0
    assert env.store.files(study.id)[0].backed_up_at is None
    assert not list(drive.rglob("*.dcm.age"))  # what landed in the empty folder is removed


def test_a_full_drive_is_seen_as_full_through_the_real_locking(env, drive, monkeypatch):
    env.stage_study(n_dicom=1, raw_sizes=(300_000,))
    real_open = open

    class Full:
        def __init__(self, f):
            self.f = f

        def write(self, data):
            raise OSError(errno.ENOSPC, "No space left on device")

        def __getattr__(self, name):
            return getattr(self.f, name)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.f.close()

    def opener(path, mode="r", *a, **kw):
        f = real_open(path, mode, *a, **kw)
        return Full(f) if "w" in mode and str(path).endswith(".part") else f

    monkeypatch.setattr(backup, "open", opener, raising=False)
    settings = on(env, key=str(x25519.Identity.generate().to_public()), drives=(UUID,))
    assert writer(env, drive, settings).run_once() == 0
    assert env.store.cursor(backup.DRIVE_FULL + PROJECT) == int(env.clock())
    assert not list(drive.rglob("*.part"))


def test_an_rrdf_file_whose_name_cant_go_on_the_drive_is_flagged_and_the_rest_carry_on(env, drive):
    study = env.stage_study(n_dicom=1, raw_sizes=())
    odd = env.add_raw(study, "scan:1.h5", 100)
    settings = on(env, key=str(x25519.Identity.generate().to_public()), drives=(UUID,))
    assert writer(env, drive, settings).run_once() == 1  # the DICOM file
    assert env.store.file(odd).backed_up_at is None
    assert [fl.file_id for fl in env.store.open_flags(study_id=study.id) if fl.code == "BACKUP_NAME"] == [odd]
