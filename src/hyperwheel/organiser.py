"""Turns what Orthanc receives into studies and staged files.

Follows Orthanc's change log (``/changes``) instead of running inside Lua
callbacks, so Orthanc stays free to receive:

- NewInstance: the study is recorded (or sent back to ``receiving``).
- StableStudy: the study is routed by its login. A login with no routing
  entry is deleted from Orthanc and never uploaded. A routed study's DICOM is
  copied into ``stagingArea/<project>/<StudyInstanceUID>/DICOM/`` and hashed,
  then the checks run and the study becomes ``ready`` for the uploader.

The last change handled is saved after each change, so nothing is skipped or
handled twice after a restart (and handling one twice is harmless).
"""

from __future__ import annotations

import hashlib
import io
import logging
import time
from collections.abc import Callable
from pathlib import Path

import pydicom

from . import checks
from .config import Project, Routing, SiteConfig
from .dicominfo import InstanceInfo, instance_info
from .installer import write_durably
from .ids import login_from_operators_name, is_uid
from .orthanc import Orthanc, OrthancError, OrthancNotFound
from .state import DONE_FILE_STATES, Store, Study

# A session with no word from Orthanc for this long isn't arriving any more.
STUCK_S = 3600

log = logging.getLogger("hyperwheel.organiser")

CURSOR = "orthanc_changes"
# + a study's id: how many of its images are on the Pi while a send arrives (those of earlier sends not yet on GRIP,
# and each new one), so the Upload Monitor counts them live. Its files are recorded only once the send is complete.
ARRIVED = "arrived:"


class Organiser:
    def __init__(self, store: Store, site: SiteConfig, routing: Routing, orthanc: Orthanc, *,
                 clock: Callable[[], float] = time.time):
        self.store = store
        self.site = site
        self.routing = routing
        self.orthanc = orthanc
        self.clock = clock

    # ---- change log --------------------------------------------------------------

    def follow(self, limit: int = 100) -> int:
        """Handle every new change in Orthanc's log. Returns how many were handled."""
        handled = 0
        while True:
            since = self.store.cursor(CURSOR)
            body = self.orthanc.changes(since, limit)
            changes = body.get("Changes") or []
            for change in changes:
                self._handle(change)
                self.store.set_cursor(CURSOR, int(change["Seq"]))
                handled += 1
            if body.get("Done", True) or not changes:
                last = body.get("Last")
                if isinstance(last, int) and last > self.store.cursor(CURSOR) and not changes:
                    self.store.set_cursor(CURSOR, last)
                return handled

    def _handle(self, change: dict) -> None:
        kind, resource, rid = change.get("ChangeType"), change.get("ResourceType"), change.get("ID")
        try:
            if kind == "NewInstance" and resource == "Instance":
                self.on_new_instance(rid)
            elif kind == "StableStudy" and resource == "Study":
                self.on_stable_study(rid)
        except OrthancNotFound:
            log.info("%s %s: no longer in Orthanc, skipped", kind, rid)

    # ---- new instance --------------------------------------------------------------

    def on_new_instance(self, instance_id: str) -> None:
        info = instance_info(self.orthanc.instance_tags(instance_id))
        if not self._uids_ok(info, instance_id):
            return
        study = self.store.study_by_uid(info.study_uid)
        if study is None:
            study = self.store.add_study(
                info.study_uid, state="receiving", study_date=info.study_date, study_time=info.study_time,
                patient_id=info.patient_id, patient_name=info.patient_name, operators_name=info.operators_name,
                patient_sex=info.patient_sex, patient_birth_date=info.patient_birth_date,
                last_acquisition=_iso(info.acquisition),
            )
            log.info("study %s: receiving", info.study_uid)
            self._count_arrival(study.id, lambda: 1)
            return
        fields = {}
        if info.acquisition and (study.last_acquisition is None or _iso(info.acquisition) > study.last_acquisition):
            fields["last_acquisition"] = _iso(info.acquisition)
        if study.state in ("purged", "unrouted"):
            # Sent again: not stable until Orthanc says so, so housekeeping leaves it while it arrives (its login
            # may have a dataset now, and a purge then would cut the study short).
            self.store.move_study(study.id, "unrouted", stable_at=None, operators_name=info.operators_name, **fields)
        elif study.state == "receiving":
            if fields:
                self.store.update_study(study.id, **fields)
            self._count_arrival(study.id, lambda: self.store.cursor(f"{ARRIVED}{study.id}") + 1)
        else:
            self.store.move_study(study.id, "receiving", **fields)
            log.info("study %s: more images arrived. Receiving again", info.study_uid)
            self._count_arrival(study.id, lambda: 1 + sum(
                f.state not in DONE_FILE_STATES for f in self.store.files(study.id, kind="dicom")))

    def _count_arrival(self, study_id: int, count: Callable[[], int]) -> None:
        """Set a study's count of arrived images for the Upload Monitor. Display only: a failure is logged and never
        stops the change being handled, so staging and uploads go on."""
        try:
            self.store.set_cursor(f"{ARRIVED}{study_id}", count())
        except Exception as e:
            log.warning("study id %d: the count of arrived images wasn't updated (%s). The Upload Monitor may show "
                        "a lower count until the images are recorded", study_id, e)

    def _uids_ok(self, info: InstanceInfo, instance_id: str) -> bool:
        if is_uid(info.study_uid) and is_uid(info.sop_uid) and is_uid(info.series_uid):
            self.store.clear_flags("BAD_UID", ref=instance_id)
            return True
        self.store.raise_flag(
            "BAD_UID", "An image has an invalid StudyInstanceUID, SeriesInstanceUID or SOP Instance UID. It is "
            "kept in Orthanc and not uploaded. Please contact your Hyperwheel admin.", level="hold", ref=instance_id)
        log.error("Orthanc instance %s: invalid UID. Kept in Orthanc, not uploaded", instance_id)
        return False

    # ---- stable study --------------------------------------------------------------

    def on_stable_study(self, orthanc_study_id: str) -> None:
        instances: list[tuple[str, InstanceInfo]] = []
        for iid in self.orthanc.study_instances(orthanc_study_id):
            try:
                info = instance_info(self.orthanc.instance_tags(iid))
            except OrthancNotFound:
                continue  # uploaded and deleted from Orthanc since the listing: the rest of the study still counts
            if self._uids_ok(info, iid):
                instances.append((iid, info))
        if not instances:
            return
        infos = [i for _, i in instances]
        uid = infos[0].study_uid
        study = self.store.study_by_uid(uid)
        if study is None:
            first = infos[0]
            study = self.store.add_study(
                uid, state="receiving", study_date=first.study_date, study_time=first.study_time,
                patient_id=first.patient_id, patient_name=first.patient_name, operators_name=first.operators_name,
                patient_sex=first.patient_sex, patient_birth_date=first.patient_birth_date)
        last = max((i.acquisition for i in infos if i.acquisition), default=None)
        # raw_checked_at cleared: this send's RRDF folder is listed again (rawpull.listing_due).
        fields = {"orthanc_id": orthanc_study_id, "stable_at": self.clock(), "raw_checked_at": None}
        if last is not None:
            fields["last_acquisition"] = _iso(last)
        if study.state == "receiving":
            study = self.store.move_study(study.id, "stable", **fields)
        else:
            study = self.store.update_study(study.id, **fields)

        mixed = checks.mixed_logins(infos)
        if mixed is not None:
            if study.state == "stable":
                study = self.store.move_study(study.id, "checking")
            if study.state == "checking":
                study = self.store.move_study(study.id, "held")
            checks.apply(self.store, study, [mixed], ["MIXED_LOGINS"])
            log.warning("study %s: images from more than one login. Held", uid)
            return

        login = infos[0].login
        project = self.routing.project_for_login(login)
        if study.project and (project is None or project.name != study.project):
            # The routing changed after this study was routed: keep it with its first project.
            self.store.raise_flag("ROUTING_CHANGED", f"This study's login now goes to "
                                  f"{project.label if project else 'no dataset'}. It stays with "
                                  f"{self.routing.label(study.project)}.",
                                  study_id=study.id, level="alert")
            project = self.routing.projects.get(study.project)
        if project is None:
            self._purge(study, login)
            return
        if study.state in ("unrouted", "purged"):
            # Deleted on the Pi while its login had no dataset (or after its dataset was removed), and sent again
            # now that the login has one: it goes through as a new study does, with its details from the images.
            first = infos[0]
            study = self.store.move_study(study.id, "stable", project=None, patient_id=first.patient_id,
                                          patient_name=first.patient_name, patient_sex=first.patient_sex,
                                          patient_birth_date=first.patient_birth_date,
                                          operators_name=first.operators_name)
            self.store.clear_study_flags(study.id, ["ROUTING_CHANGED"])
            self.store.clear_flags("SENT_AGAIN_UNFINISHED", ref=study.study_uid)
            self.store.raise_flag("SENT_AGAIN", "Sent again after it was deleted on this Pi, so only what the "
                                  "scanner sent again is uploaded. Check it is complete on GRIP.", study_id=study.id,
                                  level="flag")
            log.info("study %s: sent again, and its login now goes to %s", uid, project.name)

        if study.project is None:
            study = self.store.update_study(study.id, project=project.name)
        filled = checks.id_from_name(infos[0])
        if filled and self.store.files(study.id, kind="dicom") and not any(
                f.code == "PATIENT_ID_FROM_NAME" for f in self.store.open_flags(study_id=study.id)):
            # Images of it already went with the blank ID (staged before this release): the rest go the same way,
            # not split. Its flag (kept after archiving) says it was filled in, so a resend is filled in again.
            filled = None
        if filled and study.patient_id != filled:
            study = self.store.update_study(study.id, patient_id=filled)
            log.info("study %s: the Patient ID was blank, so the Patient Name is sent as the ID", uid)
        staged = []
        for iid, info in instances:
            try:
                staged.append(self._stage(study, project, iid, info, filled))
            except OrthancNotFound:
                log.info("study %s: instance %s no longer in Orthanc, skipped", uid, iid)
        # Images sent with the ID blank although it was filled in: still so until each is staged again, filled in.
        not_filled = "not filled" in staged or (
            "already" in staged and any(f.code == "PATIENT_ID_NOT_FILLED" for f in self.store.open_flags(study_id=study.id)))

        if study.state == "stable":
            study = self.store.move_study(study.id, "checking")
        if study.state in ("checking", "held"):
            checks.apply(self.store, study, checks.study_issues(self.store, study, infos, self.site, project, filled,
                                                                 not_filled),
                         [c for c in checks.STUDY_CHECK_CODES if c != "MIXED_LOGINS"])
            self.store.clear_study_flags(study.id, ["MIXED_LOGINS"])
            if not any(f.level == "hold" for f in self.store.open_flags(study_id=study.id) if f.file_id is None):
                study = self.store.move_study(study.id, "ready")
                log.info("study %s: ready to upload to %s", uid, project.name)

    def _purge(self, study: Study, login: str | None) -> None:
        if study.state == "stable":
            study = self.store.move_study(study.id, "unrouted")
        elif study.state == "purged":
            study = self.store.move_study(study.id, "unrouted")
        if study.state != "unrouted":
            return
        log.info("study %s: login %r has no routing entry. Deleting it from the Pi, never uploaded",
                 study.study_uid, login or "")
        try:
            if study.orthanc_id:
                self.orthanc.delete_study(study.orthanc_id)
        except OrthancError as e:
            log.error("study %s: could not delete from Orthanc yet (%s). Will try again", study.study_uid, e)
            return
        self.store.move_study(study.id, "purged", patient_id=None, patient_name=None, patient_sex=None,
                              patient_birth_date=None, operators_name=None)

    def _stage(self, study: Study, project: Project, instance_id: str, info: InstanceInfo,
               filled: str | None = None) -> str:
        """Stages one image. Returns "already" (staged before), "staged" or "not filled" (sent with the ID blank
        although it was filled in)."""
        existing = next(iter(f for f in self.store.files(study.id, kind="dicom") if f.sop_uid == info.sop_uid), None)
        if existing is not None and existing.state != "deleted":
            return "already"  # already staged (Orthanc keeps one copy per SOP Instance UID)
        if existing is not None and self.store.is_qc_copy(instance_id):
            return "already"  # on GRIP, and kept in Orthanc for visual QC: not sent again
        data = self.orthanc.instance_file(instance_id)
        result = "staged"
        if filled and (info.patient_id or "").strip() in ("", "0"):
            try:
                data = with_patient_id(data, filled)
            except Exception as e:  # sent as it came, with a flag: never held back for this
                log.warning("study %s: the Patient ID couldn't be filled in in one image (%s). It is sent as it "
                            "came", study.study_uid, type(e).__name__)
                result = "not filled"
        folder = self.site.staging_dir / project.name / study.study_uid / "DICOM"
        path = folder / f"{info.sop_uid}.dcm"
        _write_durably(path, data)
        fields = dict(path=str(path), size=len(data), sha256=hashlib.sha256(data).hexdigest())
        descriptive = dict(series_description=info.series_description, acquisition_time=_iso(info.acquisition),
                           image_type=info.image_type, series_number=info.series_number,
                           orthanc_instance_id=instance_id)
        if existing is None:
            self.store.add_file(kind="dicom", name=path.name, state="staged", study_id=study.id,
                                sop_uid=info.sop_uid, series_uid=info.series_uid, **fields, **descriptive)
        else:
            # The scanner sent an instance again after it was uploaded: upload it again.
            self.store.move_file(existing.id, "staged", **fields)
            self.store.update_descriptive(existing.id, **descriptive)
        return result

    # ---- housekeeping --------------------------------------------------------------

    def housekeeping(self) -> None:
        """Retry purges that failed, archive studies past the watch period, clear retired raw-data flags, and
        finish routed studies Orthanc never said were stable."""
        if cleared := checks.clear_retired_flags(self.store):
            log.info("cleared %d RRDF flag(s) from an earlier release. The Pi no longer raises them", cleared)
        for study in self.store.studies(states=("unrouted",)):
            if study.stable_at is not None:
                self._purge(study, None)
            elif self.clock() - study.updated_at > STUCK_S:
                # Sent again, and Orthanc never said it was complete (its timer is lost if Orthanc restarts).
                if self.routing.project_for_login(login_from_operators_name(study.operators_name)) is None:
                    self._purge(study, None)  # no dataset for its login: deleted as it would have been
                else:
                    self.store.raise_flag("SENT_AGAIN_UNFINISHED", "A session sent again from the scanner never "
                                          "finished arriving, so it isn't uploaded. Send it again from the "
                                          "scanner.", ref=study.study_uid, level="alert")
        cutoff = self.clock() - self.site.rrdf.watch_days * 86400
        for study in self.store.studies(states=("uploaded",)):
            if study.stable_at is not None and study.stable_at < cutoff:
                # Nothing of this study is left on the Pi; keep no patient data either.
                self.store.move_study(study.id, "archived", patient_id=None, patient_name=None, patient_sex=None,
                                      patient_birth_date=None)
        try:  # display only, so a failure never stops the rest of housekeeping
            self.store.delete_cursors(ARRIVED, keep={f"{ARRIVED}{s.id}" for s in self.store.studies(
                states=("receiving", "stable", "checking"))})
        except Exception as e:
            log.warning("old counts of arrived images weren't removed (%s). Tried again at the next housekeeping", e)
        for study in self.store.studies(states=("receiving", "stable")):  # stable: an earlier try broke off
            routed = study.project or self.routing.project_for_login(login_from_operators_name(study.operators_name))
            if routed and self.clock() - study.updated_at > STUCK_S:
                # Orthanc's stable timer is lost if it restarts, and a stable study is skipped if an image of it
                # is deleted while it's read: handle it as stable now, so it's uploaded and its RRDF pulled.
                log.warning("study %s: still receiving after %d min with no word from Orthanc. Handling it as "
                            "complete", study.study_uid, STUCK_S // 60)
                try:
                    for orthanc_id in self.orthanc.find_studies(study.study_uid):
                        self.on_stable_study(orthanc_id)
                except OrthancError as e:
                    log.error("study %s: Orthanc didn't answer (%s). Will try again", study.study_uid, e)


def with_patient_id(data: bytes, patient_id: str) -> bytes:
    """The same DICOM file with only its Patient ID changed: every UID, tag and the pixel data as they were."""
    ds = pydicom.dcmread(io.BytesIO(data))
    if not patient_id.isascii() and "SpecificCharacterSet" not in ds:
        raise ValueError("the name has characters the file declares no character set for")
    ds.PatientID = patient_id
    out = io.BytesIO()
    ds.save_as(out, enforce_file_format=False)  # written like the original (its preamble and transfer syntax)
    if pydicom.dcmread(io.BytesIO(out.getvalue())).PatientID != patient_id:  # e.g. written as ??? in its charset
        raise ValueError("the ID doesn't read back as written")
    return out.getvalue()


def _iso(when) -> str | None:
    return when.isoformat(timespec="seconds") if when is not None else None


def _write_durably(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_durably(path, data, 0o640)
