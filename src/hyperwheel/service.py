"""The Hyperwheel service: two loops in one process.

- The local loop follows Orthanc, fetches raw data from the scanner and does
  housekeeping. It only talks to this Pi and the scanner, so it keeps going
  while a slow upload is running.
- The upload loop sends staged files to GRIP.

Each loop has its own connection to the state store. Anything unexpected is
logged and the loop carries on after a pause; nothing is deleted on an error.
"""

from __future__ import annotations

import fcntl
import logging
import shutil
import signal
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from . import backup, qc, reach
from .config import Routing, SiteConfig
from .dashboard import HEARTBEAT, clock_synced
from .keys import KeyMissing, KeyStore, read_secret_json
from .orthanc import Orthanc, OrthancClient, OrthancError
from .organiser import Organiser
from .hostkeys import HostKeyBook
from .rawpull import LoginRefused, RawPuller, ScannerFiles, SshScanner
from .state import StateError, Store
from .uploader import Uploader

log = logging.getLogger("hyperwheel.service")

ETC = Path("/etc/hyperwheel")


def scanner_password() -> str:
    """The RRDF password. None set (it can be skipped at setup) counts as a refused login, so the
    alert says how to set it and the rest of the round goes on."""
    try:
        password = read_secret_json("scanner", ETC / "scanner.json").get("password")
    except KeyMissing:
        password = None
    if not password:
        raise LoginRefused("no RRDF password is set on this Pi")
    return password


class Service:
    def __init__(self, site: SiteConfig, routing: Routing, *, orthanc: Callable[[], Orthanc] | None = None,
                 scanner: Callable[[], ScannerFiles] | None = None, keys: KeyStore | None = None,
                 clock: Callable[[], float] = time.time, synced: Callable[[], bool] = clock_synced,
                 scanner_probe: Callable[[SiteConfig], int | None] = reach.scanner_state,
                 internet_probe: Callable[[Routing], bool | None] = reach.internet_state,
                 local_every_s: float = 15.0, upload_every_s: float = 30.0, housekeeping_every_s: float = 600.0,
                 qc_settings: dict | None = None, qc_inbox: Path | None = None, backup_settings: dict | None = None,
                 **uploader_options):
        self.site, self.routing, self.clock, self.synced = site, routing, clock, synced
        self.scanner_probe, self.internet_probe = scanner_probe, internet_probe
        self.orthanc_factory = orthanc or self._orthanc
        self.scanner_factory = scanner  # None: the real scanner over SSH
        self.keys = keys or KeyStore.for_process(site.keys_dir)
        self.local_every_s, self.upload_every_s = local_every_s, upload_every_s
        self.housekeeping_every_s = housekeeping_every_s
        self.uploader_options = uploader_options
        self.qc = qc.load_settings() if qc_settings is None else qc_settings
        self.qc_inbox = qc.INBOX if qc_inbox is None else qc_inbox
        self.backup = backup.load_settings() if backup_settings is None else backup_settings
        self.stop = threading.Event()
        self.failed = False
        self._last_housekeeping = 0.0
        # Every key is checked when the service starts (so after every update) and then
        # every 12 hours, without waiting for something to upload.
        self.key_check_every_s = 12 * 3600
        self._last_key_check = float("-inf")

    # ---- real connections -----------------------------------------------------------

    def _orthanc(self) -> Orthanc:
        login = read_secret_json("orthanc", ETC / "orthanc.json")
        return OrthancClient(self.site.orthanc.url, auth=(login["username"], login["password"]),
                             timeout_s=self.site.orthanc.timeout_s)

    def _scanner(self, book: HostKeyBook) -> ScannerFiles:
        s = self.site.scanner
        return SshScanner(s.host, s.port, s.username, scanner_password, book.seen, s.rrdf_dir, s.timeout_s)

    # ---- one round of each loop (also used by tests) -----------------------------------

    def local_round(self, store: Store, organiser: Organiser, puller: RawPuller) -> None:
        store.set_cursor(HEARTBEAT, int(self.clock()))
        reach.record_scanner(store, self.scanner_probe(self.site), self.clock())
        organiser.follow()
        self.let_go_for_space(store)  # before the QC copies: those are small and the only way to review
        self.clean_qc_copies(store, organiser)
        self.file_qc_forms(store, organiser)
        puller.pull_once()
        if self.clock() - self._last_housekeeping >= self.housekeeping_every_s:
            organiser.housekeeping()
            self._last_housekeeping = self.clock()

    def clean_qc_copies(self, store: Store, organiser: Organiser) -> None:
        """QC copies past their days, or all the oldest while the disk is nearly full. Never stops the round."""
        try:
            orthanc = organiser.orthanc
            disk = self.site.staging_dir if self.site.staging_dir.exists() else Path("/")
            # While sessions waiting for the backup can still be let go, they free the space, not the QC copies.
            backup_first = backup.frees_space(store, self.backup)
            qc.clean_copies(store, orthanc, now=self.clock(), warn_free_gb=self.site.disk.warn_free_gb,
                            free_gb=lambda: float("inf") if backup_first else shutil.disk_usage(disk).free / 1024 ** 3)
        except Exception:
            log.exception("QC copies: clean-up failed this round. Tried again next round")

    def let_go_for_space(self, store: Store) -> None:
        """Disk nearly full even after the QC copies: files GRIP has stop waiting for the backup. Never stops the
        round."""
        try:
            disk = self.site.staging_dir if self.site.staging_dir.exists() else Path("/")
            backup.let_go_when_low(store, self.backup, now=self.clock(), warn_free_gb=self.site.disk.warn_free_gb,
                                   free_gb=lambda: shutil.disk_usage(disk).free / 1024 ** 3)
        except Exception:
            log.exception("Backup: freeing space failed this round. Tried again next round")

    def file_qc_forms(self, store: Store, organiser: Organiser) -> None:
        """Finished forms from the QC page's inbox, filed with their sessions for GRIP. Never stops the round."""
        try:  # with QC off too: a form left from before is set aside and flagged, not left unseen
            qc.file_inbox(store, inbox=self.qc_inbox, staging=self.site.staging_dir, settings=self.qc,
                          routing=self.routing, pi=self.site.site, orthanc=organiser.orthanc, now=self.clock())
        except Exception:
            log.exception("QC inbox: filing failed this round. Tried again next round")

    def upload_round(self, uploader: Uploader) -> None:
        reach.record_internet(uploader.store, self.internet_probe(self.routing), self.clock())
        if not self.synced():
            log.info("clock not set yet. Uploads wait")
            return
        if self.clock() - self._last_key_check >= self.key_check_every_s:
            uploader.check_keys()
            self._last_key_check = self.clock()
        uploader.run_once()

    # ---- the loops --------------------------------------------------------------------

    def _local_loop(self) -> None:
        store = Store(self.site.state_db, clock=self.clock)
        orthanc = self.orthanc_factory()
        organiser = Organiser(store, self.site, self.routing, orthanc, clock=self.clock)
        connect = self.scanner_factory
        if connect is None:
            book = HostKeyBook(store, Path(self.site.scanner.known_hosts), clock=self.clock)
            connect = lambda: self._scanner(book)  # noqa: E731
        puller = RawPuller(store, self.site, connect, clock=self.clock)
        self._loop("local", self.local_every_s, lambda: self.local_round(store, organiser, puller))
        store.close()

    def make_uploader(self, store: Store) -> Uploader:
        return Uploader(store, self.site, self.routing, self.keys, self.orthanc_factory(), clock=self.clock,
                        qc_projects=frozenset(self.qc), backup_settings=self.backup, **self.uploader_options)

    def _upload_loop(self) -> None:
        store = Store(self.site.state_db, clock=self.clock)
        uploader = self.make_uploader(store)
        self._loop("upload", self.upload_every_s, lambda: self.upload_round(uploader))
        store.close()

    def _backup_loop(self) -> None:
        """Copies to the backup drives, on its own so a big RRDF file never holds up receiving or uploading."""
        store = Store(self.site.state_db, clock=self.clock)
        writer = backup.Writer(store, self.routing, self.backup, clock=self.clock)
        self._loop("backup", self.local_every_s, writer.run_once)
        store.close()

    def _guard(self, loop: Callable[[], None]) -> Callable[[], None]:
        """A loop that can't even start (e.g. its secrets can't be read) stops the whole service,
        so systemd restarts it and the failure shows, instead of one loop silently missing."""
        def guarded() -> None:
            try:
                loop()
            except Exception:
                log.exception("a loop stopped with an error. Hyperwheel stops so it is restarted")
                self.failed = True
                self.stop.set()
        return guarded

    def _loop(self, name: str, every_s: float, round_: Callable[[], None]) -> None:
        while not self.stop.is_set():
            try:
                round_()
            except (OrthancError, StateError) as e:
                log.warning("%s loop: %s. Trying again shortly", name, e)
            except Exception:
                log.exception("%s loop: unexpected error. Trying again shortly", name)
            self.stop.wait(every_s)

    def run(self) -> None:
        with single_instance(self.site.state_db):
            self._run()

    def _run(self) -> None:
        self.site.staging_dir.mkdir(parents=True, exist_ok=True)
        Store(self.site.state_db).close()  # create or migrate before the loops start
        threads = [threading.Thread(target=self._guard(self._local_loop), name="local", daemon=True),
                   threading.Thread(target=self._guard(self._upload_loop), name="upload", daemon=True)]
        if self.backup:
            threads.append(threading.Thread(target=self._guard(self._backup_loop), name="backup", daemon=True))
        for t in threads:
            t.start()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: self.stop.set())
        log.info("Hyperwheel started for site %s", self.site.site)
        while not self.stop.is_set():
            self.stop.wait(1)
        for t in threads:
            t.join(timeout=120)
        log.info("Hyperwheel stopped")


class AlreadyRunning(RuntimeError):
    """Another Hyperwheel service already works on this state store."""


@contextmanager
def single_instance(state_db: Path):
    """Hold a lock beside the state store for as long as the service runs.

    Two copies working on the same files would upload and delete them twice over
    (seen when a test runner was left behind). The lock is released when the
    process ends, however it ends.
    """
    state_db.parent.mkdir(parents=True, exist_ok=True)
    fh = open(state_db.with_name(state_db.name + ".lock"), "a+")
    try:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AlreadyRunning(f"another Hyperwheel service is already running on {state_db}") from None
        yield
    finally:
        fh.close()
