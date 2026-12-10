"""``hyperwheel uploads report <dataset> <from> <to>``: what of a dataset's sessions is on GRIP, as a CSV.

One row per DICOM series and one per RRDF file, for every session of one dataset received between two dates
(the site's own dates, both included). Only the CSV goes to standard output, so from a laptop
``ssh datamanager@192.168.99.1 hyperwheel uploads report <dataset> <from> <to> > uploads.csv`` saves just it.

Read-only: it opens the state store read-only and changes nothing. The data-manager account runs it as root
through sudo with exactly the words ``hyperwheel uploads report`` (no wildcards in the sudo rule), so the
dataset and dates reach it as one line on standard input (see ``cli.run_as_root``).

The Pi keeps every session's and file's record, its Patient ID included, until its dataset is removed from the
Pi (or the card is flashed again), so the report covers any period since then. An archived session's Patient ID
is kept for this report only: the Upload Monitor shows the last week.
"""

from __future__ import annotations

import csv
import io
import re
import sys
from datetime import date, datetime
from zoneinfo import ZoneInfo

from . import qc, qccsv
from .config import Routing, SiteConfig
from .state import DONE_FILE_STATES, File, Store

HEADER = ["Subject Label", "Session Label", "Session Timestamp", "Type", "Series Number", "Name", "On GRIP"]
def example(routing: Routing) -> str:
    """One of this Pi's own datasets and two dates."""
    return min((p.name for p in routing.projects.values()), default="<dataset>") + " 2026-12-01 2026-12-09"


def usage(routing: Routing) -> str:
    return ("Type it as: hyperwheel uploads report <dataset> <from> <to>\n"
            f"For example: hyperwheel uploads report {example(routing)}\n"
            "The dates are this site's, both included. To see the datasets, type: hyperwheel datasets list")


def table(store: Store, project: str, start: date, end: date, tz: ZoneInfo | None) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(HEADER)
    on_scanner = store.files(kind="rrdf", states=("seen",))  # listed on the scanner, not fetched yet
    for study in store.studies():
        received = datetime.fromtimestamp(study.created_at, tz).date()
        if study.project != project or not start <= received <= end:
            continue
        session = [study.patient_id or "", qccsv.session_label(study.study_date, study.study_time),
                   qccsv.timestamp(study.study_date, study.study_time)]
        files = qc.without_qc(store.files(study.id))  # a QC form isn't RRDF
        folder = f"rrdf_{study.study_date}_{(study.study_time or '')[:6]}"  # as the Upload Monitor finds them
        rrdf = [f for f in files if f.kind == "rrdf" and f.state != "seen"]
        rrdf += [f for f in on_scanner if f.scanner_folder == folder]
        series: dict[str, list[File]] = {}
        for f in files:
            if f.kind == "dicom":
                series.setdefault(f.series_uid or "", []).append(f)
        for group in sorted(series.values(), key=lambda g: (_number(g[0].series_number), g[0].series_number or "")):
            writer.writerow([*session, "DICOM", group[0].series_number or "", group[0].series_description or "",
                             _yes(all(f.state in DONE_FILE_STATES for f in group))])
        for f in sorted(rrdf, key=lambda f: f.name):
            writer.writerow([*session, "RRDF", "", f.name, _yes(f.state in DONE_FILE_STATES)])
    return out.getvalue()


def _number(text: str | None) -> int:
    return int(text) if text and text.strip().isdigit() else 1 << 31


def _yes(done: bool) -> str:
    return "yes" if done else "no"


def main(site: SiteConfig, routing: Routing, words: list[str], *, stdin=None, out=None) -> int:
    stdin, out = stdin or sys.stdin, out or sys.stdout
    if not words:  # the data manager's way in through sudo: the words come as one line (see the module notes)
        if stdin.isatty():
            print(f"Dataset and two dates, e.g. {example(routing)}: ", end="", file=sys.stderr, flush=True)
        words = stdin.readline().split()
    if len(words) != 3:
        print(usage(routing), file=sys.stderr)
        return 2
    wanted, *dates = words
    try:
        start, end = (date.fromisoformat(d) for d in dates if re.fullmatch(r"\d{4}-\d\d-\d\d", d))
    except ValueError:
        print(f"The dates must look like 2026-12-01.\n{usage(routing)}", file=sys.stderr)
        return 2
    if start > end:
        print("The first date must not be after the second.", file=sys.stderr)
        return 2
    project = next((p for p in routing.projects.values()
                    if wanted.lower() in {x.lower() for x in (p.name, p.client_id, p.display_name) if x}), None)
    if project is None:
        print(f"There's no dataset '{wanted}' on this Pi. To see them, type: hyperwheel datasets list",
              file=sys.stderr)
        return 2
    store = Store(site.state_db, readonly=True)
    try:
        out.write(table(store, project.name, start, end, ZoneInfo(site.time_zone) if site.time_zone else None))
    finally:
        store.close()
    return 0
