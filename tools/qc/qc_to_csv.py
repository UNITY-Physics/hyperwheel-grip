#!/usr/bin/env python3
"""Turn a folder of QC forms sent from the Pi (``qc_<form>_<time>.json``, downloaded from GRIP) into the long CSV
that Flywheel's form and annotations exporter wrote, so the UNITY form parser reads them as it read Flywheel's.

One row per question and answer, with the columns the parser reads:

    Project Label, Subject Label, Session Label, Session Timestamp, Acquisition Label, Protocol Name,
    formresponse.id, session.id, Created, Question, Answer

- Session Label is the old Hyperwheel's Flywheel session label: ``YYYY-MM-DD_HH_MM_SS`` of the session's start.
- Acquisition Label (series forms only) is ``<series number>_<description>`` as the old Hyperwheel wrote it.
- Protocol Name is ``Clinical QC`` for a session form and ``QC`` for a series form, as on Flywheel.
- A list answer is written as Flywheel wrote it: ``['motion', 'zipper']``.
- A cell starting with = + - or @ gets a ' in front, so a spreadsheet shows it as text and never runs it.
- The reviewer's name is the question ``reviewer``. session.id is the StudyInstanceUID, so two sessions that started
  in the same second are never merged.

Standard library only:

    python3 qc_to_csv.py <folder of JSON files> -o qc_forms.csv
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path

COLUMNS = ["Project Label", "Subject Label", "Session Label", "Session Timestamp", "Acquisition Label",
           "Protocol Name", "formresponse.id", "session.id", "Created", "Question", "Answer"]
SUFFIX = " -NOT FOR DIAGNOSTIC USE"


def session_label(date: str | None, time: str | None) -> str:
    """The old Hyperwheel's: YYYY-MM-DD_HH_MM_SS, or the raw values joined when they aren't a date and time."""
    d, t = date or "UnknownStudyDate", re.match(r"\d*", time or "").group()
    if re.fullmatch(r"\d{8}", d) and len(t) >= 6:
        return f"{d[:4]}-{d[4:6]}-{d[6:]}_{t[:2]}_{t[2:4]}_{t[4:6]}"
    return f"{d}_{time or 'UnknownStudyTime'}"


def timestamp(date: str | None, time: str | None) -> str:
    d, t = date or "", re.match(r"\d*", time or "").group()
    return f"{d[:4]}-{d[4:6]}-{d[6:]}T{t[:2]}:{t[2:4]}:{t[4:6]}" if len(d) == 8 and len(t) >= 6 else ""


def acquisition_label(series: dict) -> str:
    """The old Hyperwheel's: series number, then the description without its suffix, spaces as '_'."""
    description = series.get("description") or ""
    if description.endswith(SUFFIX):
        description = description[: -len(SUFFIX)]
    description = re.sub(r"[^\w-]", "", re.sub(r"\s+", "_", re.sub(r"\s+-\s+", "_", description)), flags=re.ASCII)
    return f"{series.get('number') or '00'}_{description or 'NoDescription'}"


def answer_text(value: object) -> str:
    return repr([str(v) for v in value]) if isinstance(value, list) else str(value)


def cell(text: str) -> str:
    """A cell a spreadsheet won't run as a formula: one starting with = + - or @ gets a ' in front, the usual way."""
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


def rows(path: Path) -> list[dict]:
    form = json.loads(path.read_text())
    series = form.get("series")
    base = {
        "Project Label": form.get("dataset") or "",
        "Subject Label": form.get("patient_id") or "",
        "Session Label": session_label(form.get("study_date"), form.get("study_time")),
        "Session Timestamp": timestamp(form.get("study_date"), form.get("study_time")),
        "Acquisition Label": acquisition_label(series) if series else "",
        "Protocol Name": "QC" if series else "Clinical QC",
        "formresponse.id": path.name,
        "session.id": form.get("study_instance_uid") or "",
        "Created": form.get("submitted_at") or "",
    }
    answers = {"reviewer": form.get("reviewer") or "", **(form.get("answers") or {})}
    return [{k: cell(v) for k, v in {**base, "Question": q, "Answer": answer_text(a)}.items()}
            for q, a in answers.items()]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder", type=Path)
    ap.add_argument("-o", "--out", type=Path, default=Path("qc_forms.csv"))
    args = ap.parse_args(argv)
    files = sorted(p for p in args.folder.rglob("qc_*.json") if p.is_file())
    if not files:
        print(f"No qc_*.json files in {args.folder}.", file=sys.stderr)
        return 1
    with open(args.out, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        for path in files:
            writer.writerows(rows(path))
    print(f"{len(files)} form(s) -> {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
