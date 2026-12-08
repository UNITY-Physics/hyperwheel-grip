"""Local backup: the settings, the backup's hold on deleting, and letting go when the disk is nearly full."""

from __future__ import annotations

from pathlib import Path

from conftest import PROJECT
from hyperwheel import backup

KEY = "age1" + "q" * 58


def on(env, since: float | None = None) -> dict:
    return {PROJECT: backup.BackupDataset(KEY, env.clock() - 1 if since is None else since)}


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
    path.write_text(f'[datasets.a]\nrecipient = "{KEY}"\nsince = 1765180000\n'
                    '[datasets.b]\nrecipient = "not a key"\nsince = 1\n'
                    f'[datasets.c]\nrecipient = "{KEY}"\nsince = true\n')
    assert backup.load_settings(path) == {"a": backup.BackupDataset(KEY, 1765180000.0)}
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
    uploader(env, on(env, since=env.clock() + 1)).run_once()
    assert states(env, study) == ["deleted"]
    other = env.stage_study(n_dicom=1, raw_sizes=())
    uploader(env, {"another": backup.BackupDataset(KEY, 0)}).run_once()
    assert states(env, other) == ["deleted"]


# ---- disk nearly full -------------------------------------------------------------------------------------------


def test_a_nearly_full_disk_lets_go_of_the_oldest_session_first_and_flags_it(env):
    first = env.stage_study(n_dicom=2, raw_sizes=())
    env.advance(60)
    second = env.stage_study(n_dicom=1, raw_sizes=())
    settings = on(env, since=0)
    up = uploader(env, settings)
    up.run_once()

    def let_go(free):
        return backup.let_go_when_low(env.store, settings, free_gb=lambda: free, warn_free_gb=10, now=env.clock())

    assert let_go(50.0) == 0
    assert let_go(5.0) == 2 and {f.state for f in env.store.files(first.id)} == {"confirmed"}
    [flag] = [fl for fl in env.store.open_flags(study_id=first.id) if fl.code == backup.SKIPPED]
    assert flag.level == "alert" and "Get them from GRIP" in flag.detail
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
    settings = on(env, since=0)
    uploader(env, settings).run_once()
    low = dict(free_gb=lambda: 5.0, warn_free_gb=10)
    assert backup.let_go_when_low(env.store, settings, now=env.clock(), **low) == 1  # first: never deleted
    assert backup.let_go_when_low(env.store, settings, now=env.clock() + 60, **low) == 0
    assert backup.let_go_when_low(env.store, settings, now=env.clock() + backup.LET_GO_WAIT_S, **low) == 1
    assert all(f.backup_skipped_at for s in (first, second) for f in env.store.files(s.id))


def test_nothing_is_let_go_without_backup_settings(env):
    env.stage_study(n_dicom=1, raw_sizes=())
    assert backup.let_go_when_low(env.store, {}, free_gb=lambda: 0.0, warn_free_gb=10, now=env.clock()) == 0
