"""One QC form as a line of the UNITY form parser's table (``UNITY-Physics/fw-form-parser``, MIT): the columns, in
the order, and with the values of its ``parsed_qc_annotations`` CSV, so a study reads a form from the Pi as it read
the parser's output.

- A session form (Clinical QC) follows the parser's ``app/session_level.py``: ``quality_t2_axi`` 0, 1, 2 become
  good, unsure, bad (anything else, such as "Not acquired", is left blank). The artefact columns of a sequence are
  filled only if its quality isn't good or artefacts were ticked: bad for each one ticked, good for the rest.
  Repeats aren't in the table (the JSON next to it has them).
- A series form (QC) follows the parser's file-level pivot in ``app/main.py``: the series becomes AXI_T2, COR_T2 and
  so on (``simplify_label``), and each answer 0, 1, 2 becomes good, unsure, bad in that series' column.
- ``QC_all_T1`` and ``QC_all_T2`` follow ``app/main.py``, step 8, with the fix proposed in the parser's PR #2 (not
  merged yet), which leaves the orientation-less ``quality_T2`` column out of the "incomplete" check, as
  ``session_level.py`` does. Until the parser has it, its own output still says "incomplete" there. T2 is
  "incomplete" when the AXI, COR or SAG quality is blank, and the other rules look at every quality column.
- ``reviewer_email`` is the reviewer's email if the data manager added one, otherwise the name.
- A cell starting with = + - or @ gets a ' in front, so a spreadsheet shows it as text and never runs it.
"""

from __future__ import annotations

import csv
import io
import re

HEADER = [
    "Subject Label", "Session Label", "Session Timestamp", "reviewer_type", "reviewer_email",
    "quality_AXI_T1", "quality_AXI_T2", "quality_COR_T2", "quality_SAG_T2", "quality_T2",
    "banding_AXI_T1", "banding_AXI_T2", "banding_COR_T2", "banding_SAG_T2",
    "contrast_AXI_T1", "contrast_AXI_T2", "contrast_COR_T2", "contrast_SAG_T2",
    "fov_AXI_T1", "fov_AXI_T2", "fov_COR_T2", "fov_SAG_T2",
    "motion_AXI_T1", "motion_AXI_T2", "motion_COR_T2", "motion_SAG_T2",
    "noise_AXI_T1", "noise_AXI_T2", "noise_COR_T2", "noise_SAG_T2",
    "other_AXI_T1", "other_AXI_T2", "other_COR_T2", "other_SAG_T2",
    "zipper_AXI_T1", "zipper_AXI_T2", "zipper_COR_T2", "zipper_SAG_T2",
    "QC_all_T1", "QC_all_T2",
]
LABELS = {0: "good", 1: "unsure", 2: "bad"}
ARTIFACTS = ["banding", "contrast", "fov", "motion", "noise", "other", "zipper"]
_QUALITY = re.compile(r"quality_(t1|t2)_(axi|cor|sag)")
_ARTIFACTS = re.compile(r"artifacts_(t1|t2)_(axi|cor|sag)")
SUFFIX = " -NOT FOR DIAGNOSTIC USE"


def session_label(date: str | None, time: str | None) -> str:
    """The old Hyperwheel's Flywheel session label: YYYY-MM-DD_HH_MM_SS of the session's start."""
    d, t = date or "UnknownStudyDate", re.match(r"\d*", time or "").group()
    if re.fullmatch(r"\d{8}", d) and len(t) >= 6:
        return f"{d[:4]}-{d[4:6]}-{d[6:]}_{t[:2]}_{t[2:4]}_{t[4:6]}"
    return f"{d}_{time or 'UnknownStudyTime'}"


def timestamp(date: str | None, time: str | None) -> str:
    d, t = date or "", re.match(r"\d*", time or "").group()
    return f"{d[:4]}-{d[4:6]}-{d[6:]}T{t[:2]}:{t[2:4]}:{t[4:6]}" if len(d) == 8 and len(t) >= 6 else ""


def _label(answer: object) -> str | None:
    """'0', '1', '2' -> good, unsure, bad, else None (the parser's ``_to_label``)."""
    try:
        return LABELS.get(int(float(str(answer).strip())))
    except (TypeError, ValueError, OverflowError):
        return None


def simplify(label: str) -> str:
    """The parser's ``simplify_label``: AXI, COR or SAG, then T1 or T2, joined. The label itself if neither."""
    up, out = label.upper(), []
    for o in ("AXI", "COR", "SAG"):
        if o in up:
            out.append(o)
            break
    for c in ("T1", "T2"):
        if c in up:
            out.append(c)
            break
    return "_".join(out) if out else label


def _series_label(series: dict) -> str:
    """The acquisition label the old Hyperwheel gave a series: its number, then its description."""
    description = series.get("description") or ""
    if description.endswith(SUFFIX):
        description = description[: -len(SUFFIX)]
    return f"{series.get('number') or '00'}_{description or 'NoDescription'}"


def qc_status(values: list[str | None], contrast: str, required: list[str | None] | None = None) -> str:
    """The parser's ``determine_qc_status`` (app/main.py, step 8), blanks as None. ``required``: the columns whose
    blank makes T2 incomplete (all of them if not given)."""
    filled = [v if v is not None else "good" for v in values]
    if any(v is None for v in (values if required is None else required)) and contrast == "T2":
        return "incomplete"
    if all(v == "good" for v in filled):
        return "passed"
    if any(v == "unsure" for v in filled) and all(v in ("good", "unsure") for v in filled):
        return "unsure"
    if any(v == "good" for v in values) and contrast == "T1":
        return "passed"
    return "failed"


def row(body: dict) -> dict[str, str]:
    """One form (the JSON the Pi uploads) as one line of the table."""
    out: dict[str, str | None] = dict.fromkeys(HEADER)
    out["Subject Label"] = body.get("patient_id") or ""
    out["Session Label"] = session_label(body.get("study_date"), body.get("study_time"))
    out["Session Timestamp"] = timestamp(body.get("study_date"), body.get("study_time"))
    out["reviewer_email"] = body.get("reviewer_email") or body.get("reviewer") or ""
    answers = body.get("answers") or {}
    series = body.get("series")
    if series:  # a series form: the file-level pivot
        place = simplify(_series_label(series))
        for question, answer in answers.items():
            column = f"{question}_{place}"
            if question in ("quality", *ARTIFACTS) and column in out:
                out[column] = _label(answer)
    else:  # a session form: session_level.py
        out["reviewer_type"] = str(answers["reviewer_type"]).strip() if answers.get("reviewer_type") else None
        ticked: dict[str, list[str]] = {}
        for question, answer in answers.items():
            if m := _QUALITY.fullmatch(question):
                out[f"quality_{m.group(2).upper()}_{m.group(1).upper()}"] = _label(answer)
            elif (m := _ARTIFACTS.fullmatch(question)) and answer:
                items = answer if isinstance(answer, list) else [answer]
                ticked[f"{m.group(2).upper()}_{m.group(1).upper()}"] = [
                    a if a in ARTIFACTS else "other" for a in (str(i).strip().lower() for i in items) if a]
        for place in ("AXI_T1", "AXI_T2", "COR_T2", "SAG_T2"):
            arts = ticked.get(place, [])
            if out.get(f"quality_{place}") in ("unsure", "bad") or arts:
                for a in ARTIFACTS:
                    out[f"{a}_{place}"] = "bad" if a in arts else "good"
    for contrast in ("T1", "T2"):
        pattern = re.compile(f"quality_{contrast}|quality_AXI_{contrast}|quality_SAG_{contrast}|quality_COR_{contrast}")
        columns = [c for c in HEADER if pattern.search(c)]
        required = [out[c] for c in columns if c != f"quality_{contrast}"]
        out[f"QC_all_{contrast}"] = qc_status([out[c] for c in columns], contrast, required)
    return {k: _cell(v) for k, v in out.items()}


def _cell(value: str | None) -> str:
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


def table(bodies: list[dict]) -> str:
    """The CSV: one header line, then one line per form."""
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=HEADER, lineterminator="\n")
    writer.writeheader()
    for body in bodies:
        writer.writerow(row(body))
    return buffer.getvalue()
