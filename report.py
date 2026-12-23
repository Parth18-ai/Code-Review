"""Builds the review report (PDF) and the prompt log (Markdown text file).

The PDF covers every file in the report and has, for the Week-1 deliverables:
  - a review summary for each file and each finding with what was done about it
  - test evidence (the test, and its result before and after the fix)
  - before/after code (a diff, plus the full code in an appendix)
  - a summary of the prompt log
"""
import difflib
import io
import json
from datetime import datetime
from xml.sax.saxutils import escape

from reviewer import ANGLE_NAMES

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (KeepTogether, PageBreak, Paragraph, Preformatted,
                                SimpleDocTemplate, Spacer, Table, TableStyle, XPreformatted)

SEVERITY_COLORS = {
    "critical": colors.HexColor("#c92a2a"),
    "high": colors.HexColor("#e8590c"),
    "medium": colors.HexColor("#b08900"),
    "low": colors.HexColor("#1864ab"),
}
SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}
GREY = colors.HexColor("#6b7280")
BORDER = colors.HexColor("#dfe3ea")
MAX_CODE_LINES = 400  # keep the appendix from making a huge PDF
WRAP_AT = 95          # characters per code line before wrapping

# The PDF's built-in fonts only know basic Latin letters, so swap common
# "fancy" characters for plain ones instead of printing empty boxes.
REPLACEMENTS = {"‘": "'", "’": "'", "“": '"', "”": '"',
                "–": "-", "—": "-", "…": "...", "→": "->",
                "←": "<-", "✔": "OK", "✘": "X", "≤": "<=",
                "≥": ">=", "≠": "!=", " ": " ", "\t": "    "}


# ---------------- small helpers ----------------

def _plain(text) -> str:
    text = str(text or "")
    for fancy, simple in REPLACEMENTS.items():
        text = text.replace(fancy, simple)
    return text.encode("latin-1", "replace").decode("latin-1")


def _p(text) -> str:
    """Make text safe to put inside a Paragraph (which reads < and & as markup)."""
    return escape(_plain(text)).replace("\n", "<br/>")


def _wrap(text: str) -> list[str]:
    lines = []
    for line in _plain(text).splitlines() or [""]:
        while len(line) > WRAP_AT:
            lines.append(line[:WRAP_AT])
            line = "    " + line[WRAP_AT:]
        lines.append(line)
    return lines


def _styles():
    base = getSampleStyleSheet()
    return {
        "title": ParagraphStyle("title", parent=base["Title"], alignment=TA_LEFT, fontSize=22),
        "h1": ParagraphStyle("h1", parent=base["Heading1"], fontSize=16, spaceBefore=6),
        "h2": ParagraphStyle("h2", parent=base["Heading2"], fontSize=13, spaceBefore=10),
        "h3": ParagraphStyle("h3", parent=base["Heading3"], fontSize=11, spaceBefore=6, spaceAfter=2),
        "body": ParagraphStyle("body", parent=base["BodyText"], fontSize=10, leading=14),
        "small": ParagraphStyle("small", parent=base["BodyText"], fontSize=8.5, textColor=GREY),
        "label": ParagraphStyle("label", parent=base["BodyText"], fontSize=8.5, textColor=GREY,
                                spaceBefore=4),
        "code": ParagraphStyle("code", fontName="Courier", fontSize=8, leading=10),
        "cell": ParagraphStyle("cell", parent=base["BodyText"], fontSize=8.5, leading=11),
    }


def _code_block(code: str, style, background: str = "#f8f9fa"):
    """A coloured box of monospaced code that wraps long lines and can continue
    onto the next page."""
    box = ParagraphStyle("codebox", parent=style, backColor=colors.HexColor(background),
                         borderColor=BORDER, borderWidth=0.5, borderPadding=5,
                         spaceBefore=6, spaceAfter=6)
    return Preformatted("\n".join(_wrap(code)), box)


def _diff_block(before: str, after: str, style):
    """Unified diff: removed lines in red, added lines in green."""
    diff = list(difflib.unified_diff(before.splitlines(), after.splitlines(),
                                     "before", "after", lineterm="", n=2))
    if not diff:
        return None
    lines = []
    for raw in diff:
        color = ("#c92a2a" if raw.startswith("-") and not raw.startswith("---") else
                 "#2f9e44" if raw.startswith("+") and not raw.startswith("+++") else
                 "#1864ab" if raw.startswith("@@") else "#495057")
        for piece in _wrap(raw):
            lines.append(f'<font color="{color}">{escape(piece)}</font>')
    box = ParagraphStyle("diffbox", parent=style, backColor=colors.HexColor("#f8f9fa"),
                         borderColor=BORDER, borderWidth=0.5, borderPadding=5,
                         spaceBefore=6, spaceAfter=6)
    return XPreformatted("\n".join(lines), box)


def _table(rows, widths, header=True, styles=None):
    table = Table(rows, colWidths=widths, repeatRows=1 if header else 0)
    commands = [
        ("FONTSIZE", (0, 0), (-1, -1), 8.5),
        ("GRID", (0, 0), (-1, -1), 0.5, BORDER),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]
    if header:
        commands += [("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef1f6")),
                     ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold")]
    table.setStyle(TableStyle(commands + (styles or [])))
    return table


def _status(finding: dict) -> tuple[str, str]:
    """(short label, colour) describing what was decided about a finding."""
    st = finding.get("status") or {}
    if st.get("not_needed"):
        if st["not_needed"].get("already_fixed"):
            return "Already fixed by another fix", "#2f9e44"
        if st["not_needed"].get("auto"):
            return "No fix needed (second review: not a real problem)", "#6b7280"
        return "Fix not needed", "#6b7280"
    if st.get("applied"):
        return "Fixed (validated + applied)", "#2f9e44"
    if st.get("valid") is True:
        return "Validated, not applied", "#2f9e44"
    if st.get("valid") is False:
        return "Fix failed validation", "#c92a2a"
    return "Not addressed", "#b08900"


def _test_label(finding: dict) -> str:
    test = (finding.get("status") or {}).get("test")
    if not test:
        return "-"
    if not test.get("available"):
        return "No auto test"
    if test.get("success"):
        return "Reproduced + fixed"
    if not test.get("reproduced"):
        return "Not reproduced"
    return "Fix failed test"


# ---------------- the PDF ----------------

def build_pdf(entries: list[dict], prompts: list[dict], username: str, app_name: str,
              ai_name: str = "Claude") -> bytes:
    """entries: one per reviewed file (or GitHub scan). Each has source, language,
    original_code, code (after fixes), summary, parts and findings (each finding
    with its `status`: validation checks, applied, test results, not_needed)."""
    s = _styles()
    story = []
    all_findings = [f for e in entries for f in e.get("findings") or []]

    def count(label):
        return sum(1 for f in all_findings if _status(f)[0] == label)

    tested = [f for f in all_findings if _test_label(f) == "Reproduced + fixed"]

    # ----- Cover: title, details and totals -----
    story.append(Paragraph(f"{_p(app_name)} Report", s["title"]))
    story.append(Paragraph("AI-assisted code review and bug fixing", s["body"]))
    story.append(Spacer(1, 6))
    details = [
        ["Prepared by", _plain(username) + f" (with {_plain(ai_name)})"],
        ["Date", datetime.now().strftime("%d %b %Y, %H:%M")],
        ["Files reviewed", _files_reviewed_text(entries)],
        ["Prompts sent to the AI", str(len(prompts))],
    ]
    t = Table(details, colWidths=[40 * mm, 130 * mm])
    t.setStyle(TableStyle([("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
                           ("FONTSIZE", (0, 0), (-1, -1), 9), ("TEXTCOLOR", (0, 0), (0, -1), GREY),
                           ("BOTTOMPADDING", (0, 0), (-1, -1), 2), ("TOPPADDING", (0, 0), (-1, -1), 1)]))
    story += [t, Spacer(1, 8)]

    totals = [["Findings", "Fixed", "Validated only", "Fix not needed", "Not addressed",
               "Bugs proven by test"],
              [str(len(all_findings)), str(count("Fixed (validated + applied)")),
               str(count("Validated, not applied")), str(count("Fix not needed")),
               str(count("Not addressed") + count("Fix failed validation")), str(len(tested))]]
    story.append(_table(totals, [25 * mm, 22 * mm, 30 * mm, 30 * mm, 30 * mm, 36 * mm], styles=[("ALIGN", (0, 0), (-1, -1), "CENTER"),
                                                         ("FONTSIZE", (0, 1), (-1, 1), 12)]))

    # ----- Overview table: one row per file -----
    story.append(Paragraph("Overview", s["h2"]))
    rows = [["#", "File", "Findings", "Fixed", "Not needed", "Tests passed"]]
    def counts(fs):
        return [str(len(fs)), str(sum(1 for f in fs if _status(f)[0].startswith("Fixed"))),
                str(sum(1 for f in fs if _status(f)[0] == "Fix not needed")),
                str(sum(1 for f in fs if _test_label(f) == "Reproduced + fixed"))]
    for i, e in enumerate(entries, 1):
        rows.append([str(i), Paragraph(_p(e.get("source")), s["cell"]), *counts(e.get("findings") or [])])
        if e.get("kind") == "repo":   # one extra row per file of the scan
            for path, fs in _group_by_file(e):
                rows.append(["", Paragraph(f"&nbsp;&nbsp;&nbsp;&rsaquo; {_p(path)}", s["cell"]), *counts(fs)])
    story.append(_table(rows, [8 * mm, 80 * mm, 20 * mm, 18 * mm, 22 * mm, 22 * mm]))

    # ----- One section per file -----
    for i, e in enumerate(entries, 1):
        story.append(PageBreak())
        story += _entry_section(i, e, s)

    # ----- Appendix A: full before / after code -----
    code_entries = [e for e in entries if e.get("original_code") or _changed_files(e)]
    if code_entries:
        story.append(PageBreak())
        story.append(Paragraph("Appendix A: Full code before and after", s["h1"]))
        for i, e in enumerate(entries, 1):
            if not e.get("original_code"):
                continue
            story.append(Paragraph(f"File {i}: {_p(e.get('source'))}", s["h2"]))
            changed = (e.get("code") or "") != e["original_code"]
            story.append(Paragraph("Before (as reviewed)", s["h3"]))
            story.append(_code_block(_numbered(e["original_code"]), s["code"]))
            story.append(Paragraph("After (with applied fixes)" if changed
                                   else "After: unchanged (no fixes applied)", s["h3"]))
            if changed:
                story.append(_code_block(_numbered(e.get("code") or ""), s["code"], "#f4fbf5"))
        for i, e in enumerate(entries, 1):
            for path, f in _changed_files(e):
                story.append(Paragraph(f"File {i}: {_p(e.get('source'))} › {_p(path)}", s["h2"]))
                story.append(Paragraph("Before (from the repo)", s["h3"]))
                story.append(_code_block(_numbered(f["original_code"]), s["code"]))
                story.append(Paragraph("After (with applied fixes)", s["h3"]))
                story.append(_code_block(_numbered(f.get("code") or ""), s["code"], "#f4fbf5"))

    # ----- Appendix B: prompt log summary -----
    story.append(PageBreak())
    story.append(Paragraph("Appendix B: Prompt log", s["h1"]))
    story.append(Paragraph(
        "Every request sent to the AI while this report was made. The full prompts and "
        "answers are in the separate prompt log file (Download prompt log).", s["body"]))
    if prompts:
        rows = [["#", "Time", "Purpose", "File", "Result", "Secs"]]
        for n, r in enumerate(prompts, 1):
            rows.append([str(n), _plain(r.get("time", ""))[11:],
                         Paragraph(_p(r.get("purpose")), s["cell"]),
                         Paragraph(_p(r.get("source")), s["cell"]),
                         "OK" if r.get("ok") else "Error", str(r.get("seconds", ""))])
        story.append(Spacer(1, 4))
        story.append(_table(rows, [8 * mm, 16 * mm, 76 * mm, 40 * mm, 14 * mm, 14 * mm]))
    else:
        story.append(Paragraph("No prompts recorded.", s["small"]))

    buffer = io.BytesIO()

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(GREY)
        canvas.drawString(20 * mm, 10 * mm, _plain(f"{app_name} Report"))
        canvas.drawRightString(190 * mm, 10 * mm, f"Page {doc.page}")
        canvas.restoreState()

    doc = SimpleDocTemplate(buffer, pagesize=A4, title=_plain(f"{app_name} Report"),
                            author=_plain(username), leftMargin=20 * mm, rightMargin=20 * mm,
                            topMargin=18 * mm, bottomMargin=18 * mm)
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buffer.getvalue()


def _numbered(code: str) -> str:
    lines = code.splitlines()
    text = "\n".join(f"{i:4d}  {line}" for i, line in enumerate(lines[:MAX_CODE_LINES], 1))
    if len(lines) > MAX_CODE_LINES:
        text += f"\n... ({len(lines) - MAX_CODE_LINES} more lines not shown)"
    return text


ANGLE_STATUS = {"issues_found": ("Issues found", "#c92a2a"), "no_issues": ("No issues", "#2f9e44"),
                "not_applicable": ("Not applicable", "#6b7280")}


def _angles_part(angles, s) -> list:
    """The table of the 10 review angles: what was found from each one."""
    if not angles:
        return []
    out = [Paragraph("The 10 review angles", s["h2"]),
           Paragraph("The code was checked from each of these 10 angles.", s["small"])]
    rows = [["#", "Angle", "Result", "What was checked"]]
    for a in angles:
        label, color = ANGLE_STATUS.get(a.get("status"), (a.get("status") or "", "#495057"))
        rows.append([str(a.get("angle", "")), Paragraph(_p(ANGLE_NAMES.get(a.get("angle"), "")), s["cell"]),
                     Paragraph(f'<font color="{color}"><b>{label}</b></font>', s["cell"]),
                     Paragraph(_p(a.get("note")), s["cell"])])
    out.append(_table(rows, [8 * mm, 40 * mm, 26 * mm, 100 * mm]))
    return out


ROUND_LABELS = {"still_there": "Still there", "caused_by_fix": "Caused by a fix",
                "missed_earlier": "Missed earlier"}
CHECK_LABELS = {"fixed": ("Fixed", "#1a7f37"), "still_there": ("Still there", "#c62828"),
                "not_checked": ("Not checked", "#666666")}


def _round(e: dict) -> int:
    return e.get("round") if isinstance(e.get("round"), int) and e["round"] > 0 else 1


def _round_part(e: dict, s) -> list:
    """A re-review: which round it is, and how each earlier fix held up."""
    n = _round(e)
    out = [Paragraph(f"Re-review: round {n}", s["h2"]),
           Paragraph(f"This file was reviewed before. Round {n} was checked against round {n - 1}: "
                     "each earlier fix was checked again, bugs marked \"fix not needed\" were not raised "
                     "again, and only bugs that are still there, problems caused by a fix and real bugs "
                     "missed earlier are listed as findings.", s["body"])]
    checks = [c for c in e.get("previous_checks") or [] if isinstance(c, dict)]
    if checks:
        rows = [["#", "Earlier bug (fixed in the previous round)", "Result", "What was checked"]]
        for c in checks:
            label, color = CHECK_LABELS.get(c.get("verdict"), CHECK_LABELS["not_checked"])
            rows.append([str(c.get("number") or ""), Paragraph(_p(c.get("title")), s["cell"]),
                         Paragraph(f'<font color="{color}">{label}</font>', s["cell"]),
                         Paragraph(_p(c.get("note")), s["cell"])])
        out.append(_table(rows, [8 * mm, 62 * mm, 24 * mm, 80 * mm]))
    if e.get("not_needed_skipped"):
        out.append(Paragraph(f"{e['not_needed_skipped']} bug(s) marked \"fix not needed\" earlier were "
                             "not raised again.", s["small"]))
    if not e.get("findings"):
        out.append(Paragraph("Every earlier fix held up and nothing new is wrong.", s["body"]))
    return out


def _entry_section(number: int, e: dict, s) -> list:
    title = f"File {number}: {_p(e.get('source'))}" + (f" (round {_round(e)})" if _round(e) > 1 else "")
    out = [Paragraph(title, s["h1"])]
    if e.get("language"):
        out.append(Paragraph("Language: " + _p(e["language"]), s["small"]))
    if e.get("commits"):
        out.append(Paragraph("Commits: " + _p(", ".join(c.get("sha", "") for c in e["commits"])),
                             s["small"]))
    elif e.get("commit"):
        out.append(Paragraph("Version reviewed: commit " + _p(e["commit"][:7]), s["small"]))

    out.append(Paragraph("What changed" if e.get("commits") else "Understanding the code", s["h2"]))
    out.append(Paragraph(_p(e.get("summary")), s["body"]))
    for part in e.get("parts") or []:
        out.append(Paragraph(f"&bull; <b>{_p(part.get('name'))}</b>: {_p(part.get('purpose'))}",
                             s["body"]))

    if _round(e) > 1:
        out += _round_part(e, s)

    out += _angles_part(e.get("angles"), s)

    if e.get("kind") == "repo" and e.get("findings"):
        # A GitHub scan: a summary per file, then one section per file with its
        # bugs (every detail), followed by that file's before / after.
        groups = _group_by_file(e)
        out.append(Paragraph(f"Findings by file ({len(e['findings'])} in {len(groups)} files)", s["h2"]))
        rows = [["File", "Bugs", "Lines", "Fixed", "Not needed", "Failed check", "Not addressed"]]
        for path, fs in groups:
            labels = [_status(f)[0] for f in fs]
            rows.append([Paragraph(_p(path), s["cell"]), str(len(fs)),
                         Paragraph(_p(", ".join(str(f.get("line") or "?") for f in fs)), s["cell"]),
                         str(sum(1 for x in labels if x.startswith("Fixed"))),
                         str(labels.count("Fix not needed")), str(labels.count("Fix failed validation")),
                         str(labels.count("Not addressed") + labels.count("Validated, not applied"))])
        out.append(_table(rows, [44 * mm, 11 * mm, 30 * mm, 13 * mm, 22 * mm, 25 * mm, 25 * mm]))
        files = e.get("files") if isinstance(e.get("files"), dict) else {}
        for path, fs in groups:
            out.append(Paragraph(f"File: {_p(path)} ({len(fs)} bug{'s' if len(fs) != 1 else ''})", s["h2"]))
            out += _findings_part(fs, s)
            f = files.get(path) or {}
            if f.get("original_code") is not None and (f.get("code") or "") != f["original_code"]:
                out.append(Paragraph(f"Before / after: {_p(path)}", s["h3"]))
                out.append(Paragraph("Lines starting with - were removed, + were added. "
                                     "Full code is in Appendix A.", s["small"]))
                diff = _diff_block(f["original_code"], f["code"], s["code"])
                if diff:
                    out.append(diff)
            else:
                out.append(Paragraph(f"No fixes were applied to {_p(path)}.", s["small"]))
        return out

    findings = e.get("findings") or []
    out.append(Paragraph(f"Findings ({len(findings)})", s["h2"]))
    out += _findings_part(findings, s)

    # Before / after for this file
    if e.get("original_code") and (e.get("code") or "") != e["original_code"]:
        out.append(Paragraph("Before / after (changes made)", s["h2"]))
        out.append(Paragraph("Lines starting with - were removed, + were added. "
                             "Full code is in Appendix A.", s["small"]))
        diff = _diff_block(e["original_code"], e.get("code") or "", s["code"])
        if diff:
            out.append(diff)
    return out


def _findings_part(findings: list, s) -> list:
    """The summary table, then every finding with all its details."""
    findings = sorted(findings, key=lambda f: (SEVERITY_ORDER.get(f.get("severity"), 9), f.get("line") or 0))
    if not findings:
        return [Paragraph("No real defects were found.", s["body"])]
    rows = [["#", "Line", "Severity", "Finding", "Decision", "Test"]]
    for n, f in enumerate(findings, 1):
        label, color = _status(f)
        tag = ROUND_LABELS.get(f.get("round_status"))
        rows.append([str(n), str(f.get("line") or "?"), _plain(f.get("severity", "")).upper(),
                     Paragraph((f"<b>[{tag}]</b> " if tag else "") + _p(f.get("title")), s["cell"]),
                     Paragraph(f'<font color="{color}">{_p(label)}</font>', s["cell"]),
                     _test_label(f)])
    out = [_table(rows, [8 * mm, 12 * mm, 18 * mm, 70 * mm, 38 * mm, 28 * mm])]
    for n, f in enumerate(findings, 1):
        out += _finding_block(n, f, s)
    return out


def _group_by_file(e: dict) -> list:
    """A GitHub scan's findings, grouped by file (in the order the files first appear)."""
    groups: dict[str, list] = {}
    for f in e.get("findings") or []:
        groups.setdefault(f.get("file") or "Other findings", []).append(f)
    return list(groups.items())


def _files_reviewed_text(entries: list) -> str:
    pasted = sum(1 for e in entries if e.get("kind") != "repo")
    scans = [e for e in entries if e.get("kind") == "repo"]
    from_repos = sum(len(e.get("files_reviewed") or []) for e in scans)
    if not scans:
        return str(pasted)
    return (f"{pasted + from_repos}  ({pasted} pasted/opened file{'s' if pasted != 1 else ''} + "
            f"{from_repos} from {len(scans)} GitHub scan{'s' if len(scans) != 1 else ''})")


def _changed_files(e: dict) -> list:
    """Repo files (from a GitHub scan) whose code was changed by applied fixes."""
    files = e.get("files") if isinstance(e.get("files"), dict) else {}
    return [(path, f) for path, f in sorted(files.items())
            if isinstance(f, dict) and f.get("original_code") is not None
            and (f.get("code") or "") != f["original_code"]]


def _finding_block(n: int, f: dict, s) -> list:
    color = SEVERITY_COLORS.get(f.get("severity"), colors.black).hexval()[2:]
    head = [Paragraph(f'{n}. <font color="#{color}">[{_p(f.get("severity", "")).upper()}]</font> '
                      f'{_p(f.get("title"))}', s["h3"])]
    angle = ANGLE_NAMES.get(f.get("angle"))
    where = ", ".join(x for x in [f.get("file") or "", f"line {f['line']}" if f.get("line") else "",
                                  f.get("category") or "",
                                  f"angle {f['angle']}: {angle}" if angle else ""] if x)
    if where:
        head.append(Paragraph(_p(where), s["small"]))
    if ROUND_LABELS.get(f.get("round_status")):
        head.append(Paragraph(f"Re-review: <b>{ROUND_LABELS[f['round_status']]}</b>", s["small"]))
    head.append(Paragraph(_p(f.get("explanation")), s["body"]))
    out = [KeepTogether(head)]

    edits = [(f.get("original_snippet") or "", f.get("suggested_fix") or "")]
    edits += [(e.get("find") or "", e.get("replace") or "") for e in f.get("extra_edits") or []]
    for i, (find, replace) in enumerate(edits, 1):
        if len(edits) > 1:
            out.append(Paragraph(f"Change {i} of {len(edits)}", s["label"]))
        if find:
            out += [Paragraph("Current code", s["label"]),
                    _code_block(find, s["code"], "#fff5f5")]
        out += [Paragraph("Suggested fix", s["label"]),
                _code_block(replace, s["code"], "#f4fbf5")]

    st = f.get("status") or {}
    for step in st.get("improved") or []:
        out.append(Paragraph(f"Automatic repair {step.get('attempt')}: the fix failed because "
                             f"{_p(step.get('failed_because'))} Change made: {_p(step.get('change'))}",
                             s["small"]))
    label, color = _status(f)
    out.append(Paragraph(f'Decision: <font color="{color}"><b>{_p(label)}</b></font>', s["label"]))
    if st.get("not_needed"):
        out.append(Paragraph("Reason: " + _p(st["not_needed"].get("reason")), s["body"]))
    if st.get("error"):
        out.append(Paragraph("Note: " + _p(st["error"]), s["small"]))
    if st.get("checks"):
        out.append(Paragraph("Validation checks", s["label"]))
    for check in st.get("checks") or []:
        mark = {True: "PASS", False: "FAIL"}.get(check.get("ok"), "SKIPPED")
        out.append(Paragraph(f"&nbsp;&nbsp;{mark} - <b>{_p(check.get('name'))}</b>: "
                             f"{_p(check.get('detail'))}", s["small"]))

    test = st.get("test")
    if test:
        out.append(Paragraph("Test evidence", s["label"]))
        if not test.get("available"):
            out.append(Paragraph(_p(test.get("message")), s["small"]))
        else:
            out.append(Paragraph(_p(test.get("explanation")), s["small"]))
            out.append(_code_block(test.get("test_code", ""), s["code"]))
            before, after = test.get("before") or {}, test.get("after") or {}
            out.append(Paragraph(
                f"<b>On the original code:</b> {'PASSED' if before.get('passed') else 'FAILED'} "
                f"{'(bug reproduced)' if not before.get('passed') else '(bug NOT reproduced)'}",
                s["small"]))
            out.append(_code_block(before.get("output", ""), s["code"], "#fff5f5"))
            out.append(Paragraph(
                f"<b>On the fixed code:</b> {'PASSED (fix verified)' if after.get('passed') else 'FAILED'}",
                s["small"]))
            out.append(_code_block(after.get("output", ""), s["code"], "#f4fbf5"))
            out.append(Paragraph("<b>Result:</b> " + _p(test.get("verdict")), s["small"]))
    out.append(Spacer(1, 8))
    return out


# ---------------- the prompt log file ----------------

def prompt_log_markdown(records: list[dict], username: str, app_name: str,
                        ai_name: str = "Claude") -> str:
    """Every prompt and answer, written as a readable Markdown file."""
    lines = [f"# Prompt log - {app_name}", "",
             f"- Prepared by: {username}",
             f"- AI: {ai_name}",
             f"- Downloaded: {datetime.now():%Y-%m-%d %H:%M}",
             f"- Prompts: {len(records)}", ""]
    if not records:
        lines.append("No prompts recorded yet.")
    for n, r in enumerate(records, 1):
        lines += [
            "---", "",
            f"## {n}. {r.get('purpose') or 'Request'}", "",
            f"- Time: {r.get('time')}  |  File: {r.get('source') or '-'}  |  "
            f"Model: {r.get('model')}  |  Effort: {r.get('effort')}  |  "
            f"Took: {r.get('seconds')} s  |  Result: {'OK' if r.get('ok') else 'Error'}", "",
            "### Instructions (system prompt)", "", "```text", r.get("system_prompt", ""), "```", "",
            "### Prompt", "", "```text", r.get("prompt", ""), "```", "",
            "### The AI's answer", "", "```json",
            json.dumps(r.get("response"), indent=2, ensure_ascii=False), "```", "",
        ]
    return "\n".join(lines)
