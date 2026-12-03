"""Site configuration and routing, read from TOML files in /etc/hyperwheel.

Two files, both site-specific and both kept outside the release:

- ``site.toml``: paths, upload settings, the raw-data rule, disk limits, the
  site's phantom Patient ID, time zone and Wi-Fi country, and GRIP's address
  (``[grip]``, required: GRIP's addresses are never in the release) with the
  site's GRIP region (``region``: required in a site file, and a Pi set up
  before regions keeps working without one).
- ``routing.toml``: scanner login -> GRIP dataset (a "project" in the code).
  Each dataset is named by its GRIP client ID. A dataset may carry its own API
  address and token URL (Pis set up before GRIP's address was site-wide), else
  it uses the site's. Keys are not in here: they live in the key store (see
  ``keys.py``). ``hyperwheel datasets`` changes it after setup.

Next to ``routing.toml``, ``dataset-names.toml`` holds each dataset's display
name for the Upload Monitor (``hyperwheel datasets add`` and ``change`` set it).
It's a file of its own so a release that doesn't know names still reads
``routing.toml``. Display only: a missing or broken names file only means the
client IDs are shown, with a warning in the log.

Both are first written by ``hyperwheel setup`` from the site file (see ``sitesetup``).

Unknown settings are an error, so a typo can't silently fall back to a default.
"""

from __future__ import annotations

import logging
import re
import tomllib
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .ids import is_login, is_project_name

log = logging.getLogger("hyperwheel.config")

SCHEMA_VERSION = 1
MAX_CHUNK_BYTES = 64 * 1024 * 1024  # GRIP's limit per raw-file chunk
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class UploadSettings:
    chunk_bytes: int = 8 * 1024 * 1024
    timeout_s: float = 60.0
    # Each request gets at least the time to send its body at this rate (16 kB/s,
    # about 128 kbit/s), so a large DICOM file or chunk isn't cut off on a slow link.
    slowest_link_bytes_per_s: float = 16_000.0
    # Raw chunks shrink (halving) to this after a request gets no answer or takes longer
    # than target_chunk_s, and grow back after a run of quick ones. Short chunks mean
    # GRIP answers often, which also tells the Upload Monitor the link is working.
    min_chunk_bytes: int = 256 * 1024
    target_chunk_s: float = 30.0
    # Tries within one call (GRIP's retry rule) before the file is parked
    # in retry_wait and tried again on a later run.
    attempts_per_call: int = 4
    backoff_base_s: float = 2.0
    backoff_max_s: float = 60.0
    max_retry_after_s: float = 300.0
    # Back-off between runs for a parked file.
    retry_base_s: float = 60.0
    retry_max_s: float = 3600.0


@dataclass(frozen=True)
class RrdfSettings:
    # Off for a site that saves no raw data: nothing is pulled and nothing is flagged.
    enabled: bool = True
    # A raw file belongs to the study whose StudyDate+StudyTime its scanner folder names (see rawpull).
    # Days after its DICOM arrived that a study on GRIP is archived and its patient data removed from the Pi.
    watch_days: int = 7
    # No longer used (the Pi doesn't flag missing raw data). Kept so site settings that set it still load.
    folder_grace_minutes: int = 10


@dataclass(frozen=True)
class ScannerSettings:
    # Every scanner is on 10.42.0.1 (the Pi is 10.42.0.88 on the scanner cable).
    host: str = ""
    port: int = 25125
    username: str = "rrdf"
    rrdf_dir: str = "RRDF"
    # Optional: scanner SSH keys to take as already seen (OpenSSH known_hosts format). Read only
    # while the Pi's list of seen keys is empty; new keys are accepted and remembered (hostkeys.py).
    known_hosts: str = "/etc/hyperwheel/scanner_known_hosts"
    timeout_s: float = 20.0
    # The Pi's network interface on the scanner cable, to tell "no link" from "no answer".
    interface: str = "eth0"


@dataclass(frozen=True)
class OrthancSettings:
    url: str = "http://127.0.0.1:8042"
    timeout_s: float = 30.0


@dataclass(frozen=True)
class HotspotSettings:
    # Whether devices on the hotspot can reach the scanner and the internet beyond it, through the Pi.
    # The Pi itself is reached the same way either way (the firewall, ``firewall.py``).
    routing: bool = True


@dataclass(frozen=True)
class DashboardSettings:
    # The Upload Monitor listens on the hotspot address, and on 127.0.0.1 for the Pi's own browser.
    bind: str = "192.168.99.1"
    port: int = 5000
    # No longer used: the scanner may be switched off only once everything is on GRIP. Kept so site settings that
    # set it still load.
    leave_on_after_hours: float = 48.0


@dataclass(frozen=True)
class UpdateSettings:
    # Which releases this Pi takes: dev (the dev Pi) or stable (every site). pilot is retired, still read.
    channel: str = "stable"
    # Where releases and channel files are published (GitHub Releases downloads).
    url: str = "https://github.com/UNITY-Physics/hyperwheel-grip/releases/download"


# GRIP's address (one per region) is a site setting, [grip] in site.toml, never in the release: GRIP keeps its
# addresses out of public code. Every dataset uses it, unless its routing entry gives its own.
@dataclass(frozen=True)
class GripSettings:
    api_base_url: str
    token_url: str
    # GRIP's storage region for this site, a name GRIP gives. Only the two store calls (STOW-RS and the RRDF
    # PUT) carry it, as a prefix: /<region>/dicomweb/studies and /<region>/v1/studies/{uid}/raw/{name}. None on a
    # Pi set up before regions: those calls go without a prefix, as before.
    region: str | None = None


# A GRIP region name, as GRIP gives it: lower case, safe in a path.
REGION = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")


def check_region(value: object, where: str) -> str:
    if not isinstance(value, str) or not REGION.fullmatch(value):
        raise ConfigError(f"{where}: a GRIP region is one lower-case name, as GRIP gives it, found {value!r}")
    return value


@dataclass(frozen=True)
class DiskSettings:
    warn_free_gb: float = 10.0
    stop_free_gb: float = 4.0


@dataclass(frozen=True)
class SiteConfig:
    site: str
    staging_dir: Path
    state_db: Path
    keys_dir: Path
    phantom_patient_id: str | None = None
    # The site's time zone (e.g. "Africa/Nairobi") and Wi-Fi country (e.g. "KE"), set on the Pi by setup.
    time_zone: str | None = None
    wifi_country: str | None = None
    # Allows http:// API addresses on this machine only (a local fake GRIP).
    test_mode: bool = False
    upload: UploadSettings = field(default_factory=UploadSettings)
    rrdf: RrdfSettings = field(default_factory=RrdfSettings)
    disk: DiskSettings = field(default_factory=DiskSettings)
    scanner: ScannerSettings = field(default_factory=ScannerSettings)
    orthanc: OrthancSettings = field(default_factory=OrthancSettings)
    dashboard: DashboardSettings = field(default_factory=DashboardSettings)
    updates: UpdateSettings = field(default_factory=UpdateSettings)
    hotspot: HotspotSettings = field(default_factory=HotspotSettings)
    grip: GripSettings | None = None  # always set by load_site


@dataclass(frozen=True)
class Project:
    # The name on the Pi: a safe folder and file name (the key file, the staging folder, the state store).
    name: str
    logins: tuple[str, ...]
    api_base_url: str
    token_url: str
    # Optional: what this study's Patient IDs look like, e.g. "R2-\\d{4}".
    # A Patient ID that doesn't match is flagged, never changed.
    patient_id_pattern: str | None = None
    # The dataset's GRIP client ID, which is its name for people. Datasets from before it was stored have none.
    client_id: str | None = None
    # The site's GRIP region, for a dataset that uses the site's address. None for one with an address of its own,
    # or on a Pi with no region yet: its store calls then go without a region prefix.
    region: str | None = None
    # The name the Upload Monitor shows (from dataset-names.toml). None: the client ID is shown.
    display_name: str | None = None

    @property
    def label(self) -> str:
        """The dataset as messages name it: "Name (client-id)" once it has a display name, else its client ID (or
        the name on the Pi if none is stored)."""
        ident = self.client_id or self.name
        return f"{self.display_name} ({ident})" if self.display_name else ident

    @property
    def short(self) -> str:
        """The dataset as the Upload Monitor's sessions show it: its display name, else its client ID."""
        return self.display_name or self.client_id or self.name


@dataclass(frozen=True)
class Routing:
    projects: dict[str, Project]

    def project_for_login(self, login: str | None) -> Project | None:
        if not login:
            return None
        for project in self.projects.values():
            if login in project.logins:
                return project
        return None

    def label(self, name: str | None) -> str:
        """A dataset's name as people see it, also for one no longer on this Pi."""
        project = self.projects.get(name or "")
        return project.label if project else (name or "")

    def short(self, name: str | None) -> str:
        """A dataset's name on the Upload Monitor's sessions, also for one no longer on this Pi."""
        project = self.projects.get(name or "")
        return project.short if project else (name or "")


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        raise ConfigError(f"{path}: file not found") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: not valid TOML ({e})") from None
    version = data.pop("schema_version", None)
    if version != SCHEMA_VERSION:
        raise ConfigError(f"{path}: schema_version must be {SCHEMA_VERSION}, found {version!r}")
    return data


def _section(cls, data: dict[str, Any], where: str):
    known = {f.name: f for f in fields(cls)}
    unknown = set(data) - set(known)
    if unknown:
        raise ConfigError(f"{where}: unknown setting(s) {', '.join(sorted(unknown))}")
    values = {}
    for name, value in data.items():
        default = known[name].default
        expected = type(default)
        if expected is float and isinstance(value, int) and not isinstance(value, bool):
            value = float(value)
        if not isinstance(value, expected) or (expected is int and isinstance(value, bool)):
            raise ConfigError(f"{where}.{name}: expected {expected.__name__}, found {value!r}")
        values[name] = value
    return cls(**values)


def load_site(path: Path) -> SiteConfig:
    data = _read_toml(path)
    where = str(path)
    allowed = {f.name for f in fields(SiteConfig)}
    unknown = set(data) - allowed
    if unknown:
        raise ConfigError(f"{where}: unknown setting(s) {', '.join(sorted(unknown))}")
    for required in ("site", "staging_dir", "state_db", "keys_dir"):
        if not isinstance(data.get(required), str) or not data[required]:
            raise ConfigError(f"{where}: '{required}' is required")

    upload = _section(UploadSettings, data.get("upload", {}), f"{where} [upload]")
    if not 0 < upload.chunk_bytes <= MAX_CHUNK_BYTES:
        raise ConfigError(f"{where} [upload].chunk_bytes must be between 1 and {MAX_CHUNK_BYTES}")
    if not 0 < upload.min_chunk_bytes <= upload.chunk_bytes:
        raise ConfigError(f"{where} [upload].min_chunk_bytes must be between 1 and chunk_bytes")
    if upload.slowest_link_bytes_per_s <= 0:
        raise ConfigError(f"{where} [upload].slowest_link_bytes_per_s must be more than 0")
    if upload.attempts_per_call < 1:
        raise ConfigError(f"{where} [upload].attempts_per_call must be at least 1")
    rrdf_data = data.get("rrdf", {})
    if isinstance(rrdf_data, dict):  # no longer used (raw files are matched by folder only): ignored if set
        rrdf_data = {k: v for k, v in rrdf_data.items() if k != "margin_minutes"}
    rrdf = _section(RrdfSettings, rrdf_data, f"{where} [rrdf]")
    disk = _section(DiskSettings, data.get("disk", {}), f"{where} [disk]")
    scanner = _section(ScannerSettings, data.get("scanner", {}), f"{where} [scanner]")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", scanner.interface) or scanner.interface.startswith("."):
        raise ConfigError(f"{where} [scanner].interface is not a network interface name")
    orthanc = _section(OrthancSettings, data.get("orthanc", {}), f"{where} [orthanc]")
    if urlsplit(orthanc.url).hostname not in _LOCAL_HOSTS:
        raise ConfigError(f"{where} [orthanc].url must point at this machine")
    dashboard = _section(DashboardSettings, data.get("dashboard", {}), f"{where} [dashboard]")
    hotspot = _section(HotspotSettings, data.get("hotspot", {}), f"{where} [hotspot]")
    if not isinstance(hotspot.routing, bool):
        raise ConfigError(f"{where} [hotspot].routing must be true or false")
    if "grip" not in data:
        raise ConfigError(f"{where}: the [grip] section (GRIP's api_base_url and token_url) is required")
    grip_data = data["grip"]
    if not isinstance(grip_data, dict):
        raise ConfigError(f"{where} [grip]: expected a table")
    unknown = set(grip_data) - {"api_base_url", "token_url", "region"}
    if unknown:
        raise ConfigError(f"{where} [grip]: unknown setting(s) {', '.join(sorted(unknown))}")
    if not {"api_base_url", "token_url"} <= set(grip_data):
        raise ConfigError(f"{where} [grip]: give both api_base_url and token_url")
    region = check_region(grip_data["region"], f"{where} [grip].region") if "region" in grip_data else None
    updates = _section(UpdateSettings, data.get("updates", {}), f"{where} [updates]")
    if updates.channel not in ("dev", "pilot", "stable"):
        raise ConfigError(f"{where} [updates].channel must be dev or stable")

    phantom = data.get("phantom_patient_id")
    if phantom is not None and (not isinstance(phantom, str) or not phantom.strip()):
        raise ConfigError(f"{where}: phantom_patient_id must be a non-empty string, or left out")
    time_zone = data.get("time_zone")
    if time_zone is not None and not is_time_zone_name(time_zone):
        raise ConfigError(f"{where}: time_zone must be a name such as \"Europe/London\", or left out")
    country = data.get("wifi_country")
    if country is not None and not (isinstance(country, str) and re.fullmatch(r"[A-Z]{2}", country)):
        raise ConfigError(f"{where}: wifi_country must be a two-letter country code such as \"GB\", or left out")
    test_mode = data.get("test_mode", False)
    if not isinstance(test_mode, bool):
        raise ConfigError(f"{where}: test_mode must be true or false")

    return SiteConfig(
        site=data["site"],
        staging_dir=Path(data["staging_dir"]),
        state_db=Path(data["state_db"]),
        keys_dir=Path(data["keys_dir"]),
        phantom_patient_id=phantom,
        time_zone=time_zone,
        wifi_country=country,
        test_mode=test_mode,
        upload=upload,
        rrdf=rrdf,
        disk=disk,
        scanner=scanner,
        orthanc=orthanc,
        dashboard=dashboard,
        updates=UpdateSettings(updates.channel, check_url(updates.url, f"{where} [updates].url",
                                                          test_mode=test_mode)),
        hotspot=hotspot,
        grip=GripSettings(
            check_url(grip_data["api_base_url"], f"{where} [grip].api_base_url", test_mode=test_mode),
            check_url(grip_data["token_url"], f"{where} [grip].token_url", test_mode=test_mode),
            region),
    )


def is_time_zone_name(value: object) -> bool:
    """Looks like a tz database name ("Europe/London", "UTC"). Whether this Pi knows it is checked at setup."""
    return isinstance(value, str) and len(value) <= 64 and bool(
        re.fullmatch(r"[A-Za-z][A-Za-z0-9_+-]*(/[A-Za-z0-9][A-Za-z0-9_+-]*)*", value))


def check_url(url: object, where: str, *, test_mode: bool) -> str:
    if not isinstance(url, str):
        raise ConfigError(f"{where}: expected a URL")
    parts = urlsplit(url)
    try:
        bad_port = parts.port == 0  # a bad port would otherwise stop every upload round later
    except ValueError:
        bad_port = True
    if bad_port:
        raise ConfigError(f"{where}: the port isn't a port number (1 to 65535): {url!r}")
    if not parts.hostname:
        raise ConfigError(f"{where}: not a URL: {url!r}")
    if parts.scheme == "https":
        return url.rstrip("/")
    if parts.scheme == "http" and test_mode and parts.hostname in _LOCAL_HOSTS:
        return url.rstrip("/")
    raise ConfigError(f"{where}: must be https:// (plain http:// only to this machine, with test_mode on)")


CLIENT_ID = re.compile(r"[\x21-\x7e]{1,256}")  # printable, no spaces
NAMES_FILE = "dataset-names.toml"
DISPLAY_NAME_MAX = 40


def names_path(routing_path: Path) -> Path:
    return routing_path.with_name(NAMES_FILE)


def display_name_problem(name: str, project: str, projects: dict[str, Project]) -> str | None:
    """Why ``name`` can't be the display name of dataset ``project`` (its name on the Pi), or None."""
    if not name or len(name) > DISPLAY_NAME_MAX or not name.isprintable() or name != name.strip():
        return f"a name is 1 to {DISPLAY_NAME_MAX} letters, digits, spaces or punctuation"
    if name.isdigit():
        # The datasets commands pick a dataset by its number in a list: a name "2" could pick the wrong one.
        return "a name can't be only digits, because the commands pick datasets by number"
    return name_clash(name, project, projects)


def name_clash(name: str, project: str, projects: dict[str, Project]) -> str | None:
    """Which other dataset the Upload Monitor already shows as ``name`` (any case), or None."""
    for other in projects.values():
        if other.name != project and name.casefold() in {other.short.casefold(),
                                                          (other.client_id or other.name).casefold()}:
            return f"the dataset {other.label} already goes by {name}"
    return None


def read_names(routing_path: Path) -> dict[str, str]:
    """The display names in dataset-names.toml, by dataset name on the Pi. Never fails: a missing file has none,
    and a broken one is logged and has none."""
    path = names_path(routing_path)
    try:
        with open(path, "rb") as f:
            names = tomllib.load(f).get("names", {})
        if not isinstance(names, dict):
            raise ValueError("[names] isn't a table")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:  # TOMLDecodeError is a ValueError
        log.warning("%s can't be read (%s). The Upload Monitor shows client IDs", path, e)
        return {}
    return {k: v for k, v in names.items() if isinstance(k, str) and isinstance(v, str)}


def _with_names(projects: dict[str, Project], names: dict[str, str]) -> dict[str, Project]:
    """Each dataset with its display name, skipping any name that is invalid or already another's."""
    out = dict(projects)
    for name, display in names.items():
        if name not in out:
            continue  # a dataset no longer on this Pi
        problem = display_name_problem(display, name, out)
        if problem:
            log.warning("Display name %r for %s not used: %s", display, name, problem)
            continue
        out[name] = replace(out[name], display_name=display)
    return out


def load_routing(path: Path, *, grip: GripSettings, test_mode: bool = False) -> Routing:
    """The routing file. A dataset with no address of its own uses ``grip`` (the site's)."""
    data = _read_toml(path)
    where = str(path)
    unknown = set(data) - {"projects"}
    if unknown:
        raise ConfigError(f"{where}: unknown setting(s) {', '.join(sorted(unknown))}")
    projects: dict[str, Project] = {}
    owner: dict[str, str] = {}
    for name, entry in data.get("projects", {}).items():
        at = f"{where} [projects.{name}]"
        if not is_project_name(name):
            raise ConfigError(f"{at}: project names use letters, digits, '-' and '_' only")
        if name.lower() in {p.lower() for p in projects}:
            raise ConfigError(f"{at}: project listed twice")
        if not isinstance(entry, dict):
            raise ConfigError(f"{at}: expected a table")
        unknown = set(entry) - {"logins", "api_base_url", "token_url", "patient_id_pattern", "client_id"}
        if unknown:
            raise ConfigError(f"{at}: unknown setting(s) {', '.join(sorted(unknown))}")
        logins = entry.get("logins")
        if not isinstance(logins, list) or not logins:
            raise ConfigError(f"{at}: 'logins' must list at least one scanner login")
        for login in logins:
            if not is_login(login):
                raise ConfigError(f"{at}: login {login!r} must be lower case letters, digits, '.', '-' or '_'")
            if login in owner:
                raise ConfigError(f"{at}: login {login!r} is already routed to {owner[login]}")
            owner[login] = name
        client_id = entry.get("client_id")
        if client_id is not None:
            if not isinstance(client_id, str) or not CLIENT_ID.fullmatch(client_id):
                raise ConfigError(f"{at}.client_id: expected a client ID (printable characters, no spaces)")
            if client_id in {p.client_id for p in projects.values()}:
                raise ConfigError(f"{at}: client ID {client_id!r} is listed twice")
        if ("api_base_url" in entry) != ("token_url" in entry):
            raise ConfigError(f"{at}: give both api_base_url and token_url, or neither (then GRIP's address is "
                              "the site's)")
        pattern = entry.get("patient_id_pattern")
        if pattern is not None:
            try:
                re.compile(pattern)
            except (re.error, TypeError):
                raise ConfigError(f"{at}.patient_id_pattern: not a valid regular expression") from None
        api_base_url = check_url(entry.get("api_base_url", grip.api_base_url), f"{at}.api_base_url",
                                 test_mode=test_mode)
        token_url = check_url(entry.get("token_url", grip.token_url), f"{at}.token_url", test_mode=test_mode)
        # The site's region goes with the site's address: a dataset with an address of its own has none.
        site_address = (api_base_url, token_url) == (grip.api_base_url, grip.token_url)
        projects[name] = Project(
            name=name,
            logins=tuple(logins),
            api_base_url=api_base_url,
            token_url=token_url,
            patient_id_pattern=pattern,
            client_id=client_id,
            region=grip.region if site_address else None,
        )
    return Routing(projects=_with_names(projects, read_names(path)))
