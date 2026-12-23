"""Talks to the AI: reviews code, and double-checks each suggested fix.

Two choices (set AI in app.py):
- "claude": asks the Claude Code program on this computer (the `claude` command),
  using the account you logged in to Claude Code with. No API key needed, but it
  counts toward your Claude plan's usage limit.
- "ollama": asks a free AI model running on your own computer with Ollama
  (https://ollama.com). Free and unlimited, but weaker than Claude.
This is meant for running the site on your own computer, for yourself.
"""
import json
import os
import shutil
import subprocess
import tempfile
import time
from typing import Callable, Literal

import requests
from pydantic import BaseModel, Field, ValidationError

import learning

# Which AI to use: "claude" or "ollama". app.py sets these from its settings.
AI = "claude"
OLLAMA_MODEL = "qwen2.5-coder:7b"
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")

# Optional: set CLAUDE_MODEL (e.g. "opus" or "sonnet") to choose a model.
# If it isn't set, Claude Code uses its normal default model.
MODEL = os.environ.get("CLAUDE_MODEL", "")
TIMEOUT_SECONDS = 600  # big repo reviews can take a few minutes

# The web app sets this to a function that saves each prompt and answer
# (the "prompt log"). It gets one dict per request to Claude.
prompt_logger: Callable[[dict], None] | None = None

# The web app sets this to a function that returns the logged-in user's name
# ("" if nobody is logged in). The learning layer keeps lessons per user.
current_user: Callable[[], str] | None = None


def _user() -> str:
    try:
        return (current_user() if current_user else "") or ""
    except Exception:
        return ""


def _remember(kind: str, finding: dict, approach: str, detail: str, language: str) -> None:
    """Save a lesson for the learning layer. A problem here never breaks a fix."""
    try:
        learning.record(_user(), kind, finding, approach, detail, language)
    except Exception:
        pass


def _lessons_text(finding: dict | None, language: str, for_review: bool = False) -> str:
    """The relevant past lessons as prompt text ('' if there are none)."""
    try:
        return learning.prompt_block(learning.relevant(_user(), finding, language), for_review)
    except Exception:
        return ""


# ---------- The 10 review angles ----------
# Every review looks at the code from these 10 angles, one by one, and says
# for each one whether it found problems, found none, or doesn't apply.
ANGLES = [
    (1, "Data correctness", "wrong results, wrong maths, off-by-one, bad edge cases "
        "(empty, zero, None, negative, huge), wrong types or units"),
    (2, "Concurrency and transactions", "threads, async code or several users changing "
        "the same data at once; race conditions; half-finished updates"),
    (3, "Storage and crash safety", "files and databases: data lost or corrupted if the "
        "program crashes mid-write; partial writes; missing flush/close"),
    (4, "Distributed systems", "several servers, services or network calls: retries, "
        "timeouts, duplicate messages, data copies getting out of sync"),
    (5, "Security", "untrusted input, injection (SQL, shell, eval), path traversal, "
        "secrets in code, missing login/permission checks, unsafe parsing"),
    (6, "Resources and reliability", "files/connections left open, memory growth, "
        "missing timeouts, errors swallowed or crashing the program"),
    (7, "Performance", "slow algorithms, repeated work in loops, loading too much "
        "data, work that grows badly with input size"),
    (8, "API and compatibility", "functions, inputs and outputs that other code relies "
        "on: confusing or inconsistent behaviour, breaking changes, bad defaults"),
    (9, "Tests", "missing tests for important or risky behaviour, weak tests, code "
        "that is hard to test"),
    (10, "Maintainability and docs", "confusing structure, duplicated logic, misleading "
         "names or comments, missing documentation"),
]
ANGLE_NAMES = {n: name for n, name, _ in ANGLES}

# ---------- The shape of the answers we want back from Claude ----------

class Part(BaseModel):
    name: str      # a function, class or section of the code
    purpose: str   # what it does, in one sentence


class Edit(BaseModel):
    find: str      # exact code to replace (copied from the input)
    replace: str   # the code to put in its place


class AngleCheck(BaseModel):
    angle: int              # 1-10, see ANGLES
    status: Literal["issues_found", "no_issues", "not_applicable"]
    note: str               # what was checked, in one or two plain sentences


class Finding(BaseModel):
    title: str
    severity: Literal["critical", "high", "medium", "low"]
    category: Literal["bug", "security", "performance", "error-handling", "maintainability"]
    angle: int              # which of the 10 review angles found it (1-10)
    file: str               # file path ("" when reviewing pasted code)
    line: int               # best guess of the line number, 0 if unknown
    explanation: str        # why this is a problem, and when it goes wrong
    original_snippet: str   # exact code to replace (copied from the input)
    suggested_fix: str      # the code to put in its place
    # Other places that must change too for the fix to be complete
    # (e.g. the same bug in a second function). Usually empty.
    extra_edits: list[Edit] = []


class Review(BaseModel):
    summary: str            # what the module does, in plain words
    parts: list[Part]       # the main pieces of the module
    # One entry per review angle. (The schema asks for exactly 10; tidy_angles()
    # fixes the list up if the AI sends a few more or fewer.)
    angles: list[AngleCheck] = Field(json_schema_extra={"minItems": 10, "maxItems": 10})
    findings: list[Finding]


# ---------- A re-review: the same file again, after fixes ----------

class ReFinding(Finding):
    # still_there    = an earlier bug that is still in the code (a fix didn't work, or it wasn't fixed yet)
    # caused_by_fix  = a new problem that one of the applied fixes introduced
    # missed_earlier = a real bug the earlier review didn't report
    round_status: Literal["still_there", "caused_by_fix", "missed_earlier"]


class PreviousCheck(BaseModel):
    number: int             # the earlier bug's number, from the list we sent
    verdict: Literal["fixed", "still_there"]
    note: str               # what was checked, in one plain sentence


class ReReview(BaseModel):
    summary: str
    parts: list[Part]
    angles: list[AngleCheck] = Field(json_schema_extra={"minItems": 10, "maxItems": 10})
    previous_checks: list[PreviousCheck]
    findings: list[ReFinding]


ROUND_LABELS = {"still_there": "Still there", "caused_by_fix": "Caused by a fix",
                "missed_earlier": "Missed earlier"}


class FixCheck(BaseModel):
    problem_is_real: bool   # False = a false alarm, no fix needed
    verdict: Literal["valid", "invalid"]
    reason: str
    new_problems: list[str]


class BetterFix(BaseModel):
    note: str               # what was wrong with the last fix and what changed
    original_snippet: str
    suggested_fix: str
    extra_edits: list[Edit]


class BugTest(BaseModel):
    can_test: bool          # False if the bug can't be shown with a small automatic test
    reason_if_not: str
    explanation: str        # what the test checks, in plain words
    test_code: str          # a small Python script using `assert`


REVIEW_INSTRUCTIONS = """You are a careful senior code reviewer helping a beginner.
First understand the code: say what it does and list its main parts.
Then find real defects: bugs, security holes, crashes, wrong edge cases,
missing error handling, and serious performance problems. Skip pure style nits.
Only report a finding if you can describe a concrete situation where it goes wrong.

For every finding:
- original_snippet must be copied EXACTLY from the code (same spaces and line
  breaks, without the line-number prefixes added for your reference), and short:
  just the lines that need to change.
- suggested_fix is the replacement for exactly those lines, keeping the same indentation.
  Fix only that one problem with the smallest COMPLETE change. Don't bundle in other
  improvements: report those as separate findings.
- Prefer fixing the root cause in one place (e.g. fix the helper function that
  every caller uses) over patching each caller.
- If the fix really needs changes in more than one place (e.g. an import at the
  top, or the same bug in a second function), put each other place in
  extra_edits (find = exact code copied from the input, replace = new code).
  Otherwise leave extra_edits empty.
- explanation is in plain, beginner-friendly words.
If the code has no real defects, return an empty findings list.

Review the code from each of these 10 angles, one at a time:
""" + "\n".join(f"{n}. {name}: {what}" for n, name, what in ANGLES) + """

In `angles`, give exactly one entry per angle (1 to 10, in order): status
"issues_found" if at least one finding has that angle, "no_issues" if you checked
and found nothing, or "not_applicable" if the code has nothing of that kind
(e.g. no threads for angle 2). The note says in plain words what you checked.
Set each finding's `angle` to the angle that found it."""


RE_REVIEW_RULES = """

THIS IS A RE-REVIEW. The same file was reviewed before and fixes were applied. You
get the earlier bug list, with what was done about each bug. Don't start from zero:
- For EVERY earlier bug marked FIXED, look at the current code and add one
  previous_checks entry (number = that bug's number): verdict "fixed" if the problem
  is really gone, "still_there" if it isn't. A bug that is still there is ALSO
  reported as a finding with round_status "still_there".
- Earlier bugs marked NOT NEEDED were judged by a person: don't report them again,
  unless the reason given is clearly wrong for this code; then report it with
  round_status "missed_earlier" and say why the reason doesn't hold.
- Earlier bugs marked OPEN weren't handled yet: report them again only if they are
  still in the code, with round_status "still_there".
- A new problem that one of the fixes introduced: round_status "caused_by_fix".
- A real bug the earlier review missed: round_status "missed_earlier", only for a
  concrete defect with a situation where it goes wrong, never for style or an
  optional improvement.
- If every fix worked and nothing new is wrong, return an empty findings list. That
  is the expected result of a good round of fixes."""

RE_REVIEW_INSTRUCTIONS = REVIEW_INSTRUCTIONS + RE_REVIEW_RULES


CHECK_INSTRUCTIONS = """You are a careful second reviewer. Your job is to catch
suggested fixes that are wrong, that don't solve the problem, or that break
behaviour the code's callers realistically rely on.
Judge the code as it is plausibly used (its names, types and context), not
far-fetched inputs it never claimed to support. Reject a fix only for a concrete
reason; mention small optional improvements in `reason` without rejecting.
A behaviour change that IS the fix (e.g. raising a clear error instead of
crashing) is not a regression. Set problem_is_real=false only if the reported
problem cannot actually happen; then the verdict doesn't matter."""


FIX_INSTRUCTIONS = """You repair code fixes that failed a check. You get the code,
the problem, the fix that was tried, and exactly why it failed. Write a new fix
that solves the WHOLE problem and passes the check:
- original_snippet / every extra_edits.find must be copied EXACTLY from the code
  (same spaces and line breaks, without the line-number prefixes), and must be
  unique in the code: include a neighbouring line if needed.
- suggested_fix / extra_edits.replace keep the same indentation as the code.
- Cover every place the problem shows up. Put the main change in
  original_snippet/suggested_fix and every other place in extra_edits.
  Prefer fixing the root cause once (e.g. in a shared helper) over patching
  each caller.
- Address every concern the checker raised. Don't change unrelated behaviour.
- In note, say in one or two plain sentences what you changed and why."""


class ReviewError(Exception):
    """A problem we can show to the user as a friendly message."""


def _with_line_numbers(code: str) -> str:
    return "\n".join(f"{i:4d} | {line}" for i, line in enumerate(code.splitlines(), 1))


def ai_name() -> str:
    """The AI's name, as shown on the page and in the report."""
    return f"Ollama {OLLAMA_MODEL}" if AI == "ollama" else "Claude"


def _ask_claude(prompt: str, schema, effort: str = "high", system: str = REVIEW_INSTRUCTIONS,
                purpose: str = "", source: str = ""):
    """Ask the AI one question, save it to the prompt log, and return the answer."""
    started = time.time()
    use_ollama = AI == "ollama"
    record = {"ts": started, "time": time.strftime("%Y-%m-%d %H:%M:%S"),
              "purpose": purpose, "source": source,
              "model": f"Ollama {OLLAMA_MODEL}" if use_ollama else (MODEL or "Claude Code default"),
              "effort": "-" if use_ollama else effort,
              "system_prompt": system, "prompt": prompt}
    try:
        if use_ollama:
            answer = _run_ollama(prompt, schema, system)
        else:
            answer = _run_claude(prompt, schema, effort, system)
        record.update(ok=True, response=answer.model_dump())
        return answer
    except ReviewError as e:
        record.update(ok=False, response={"error": str(e)})
        raise
    finally:
        record["seconds"] = round(time.time() - started, 1)
        if prompt_logger:
            try:
                prompt_logger(record)
            except Exception:
                pass  # a logging problem must never break a review


def _run_claude(prompt: str, schema, effort: str, system: str):
    """Run the `claude` command once and return the parsed answer."""
    claude = shutil.which("claude")
    if not claude:
        raise ReviewError("The `claude` command was not found. Install Claude Code's "
                          "command-line version, then restart the site.")

    command = [
        claude, "-p",                       # answer one question, then exit
        "--output-format", "json",          # give us the result as JSON
        "--json-schema", json.dumps(schema.model_json_schema()),  # the answer's shape
        "--system-prompt", system,          # our reviewer instructions
        "--tools", "",                      # no tools: it only reads what we send
        "--no-session-persistence",         # don't save these chats in Claude Code's history
        "--effort", effort,
    ]
    if MODEL:
        command += ["--model", MODEL]

    try:
        # The code goes in through stdin, so long files aren't cut off.
        # Running in the temp folder stops Claude Code from loading settings
        # files (like CLAUDE.md) from this project.
        result = subprocess.run(command, input=prompt, capture_output=True, text=True,
                                encoding="utf-8", timeout=TIMEOUT_SECONDS,
                                cwd=tempfile.gettempdir())
    except subprocess.TimeoutExpired:
        raise ReviewError("Claude took too long. Try reviewing less code at once.")

    try:
        output = json.loads(result.stdout)
    except json.JSONDecodeError:
        detail = (result.stderr or result.stdout).strip()[:300]
        raise ReviewError("Claude Code did not answer. Make sure you are logged in "
                          f"(run `claude` in a terminal once). Details: {detail}")

    if output.get("is_error") or output.get("subtype") != "success":
        detail = str(output.get("result") or output.get("subtype"))[:300]
        raise ReviewError(f"Claude Code reported a problem: {detail}")

    try:
        return schema.model_validate(output.get("structured_output"))
    except ValidationError:
        raise ReviewError("Claude's answer could not be read. Please try again.")


def _run_ollama(prompt: str, schema, system: str):
    """Ask the free Ollama AI on this computer and return the parsed answer."""
    request_body = {
        "model": OLLAMA_MODEL,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": prompt}],
        "format": schema.model_json_schema(),   # the answer's shape
        "stream": False,                        # give us the whole answer at once
        "options": {"temperature": 0,           # same question -> (nearly) same answer
                    "num_ctx": 16384},          # room for longer files
    }
    try:
        response = requests.post(f"{OLLAMA_URL}/api/chat", json=request_body,
                                 timeout=TIMEOUT_SECONDS)
    except requests.ConnectionError:
        raise ReviewError("Ollama isn't running. Install it from ollama.com, open it, "
                          f"and run `ollama pull {OLLAMA_MODEL}` once.")
    except requests.Timeout:
        raise ReviewError("The AI took too long. Try reviewing less code at once.")

    if response.status_code == 404:
        raise ReviewError(f"The model {OLLAMA_MODEL} isn't downloaded yet. "
                          f"Run `ollama pull {OLLAMA_MODEL}` in a terminal, then try again.")
    if not response.ok:
        raise ReviewError(f"Ollama reported a problem: {response.text[:300]}")

    try:
        content = response.json()["message"]["content"]
        return schema.model_validate(json.loads(content))
    except (KeyError, ValueError, ValidationError):
        raise ReviewError("The AI's answer could not be read. Please try again "
                          "(small free models sometimes get the format wrong).")


def tidy_angles(review: Review) -> Review:
    """Make sure the review has exactly one entry for each of the 10 angles, in
    order, and that it agrees with the findings (an angle with a finding is
    always "issues_found")."""
    for f in review.findings:
        if f.angle not in ANGLE_NAMES:
            f.angle = 10 if f.category == "maintainability" else 1
    with_findings = {f.angle for f in review.findings}
    given = {a.angle: a for a in review.angles if a.angle in ANGLE_NAMES}
    tidy = []
    for n in ANGLE_NAMES:
        a = given.get(n) or AngleCheck(angle=n, status="no_issues",
                                       note="The AI didn't report on this angle.")
        if n in with_findings:
            a.status = "issues_found"
        elif a.status == "issues_found":
            a.status = "no_issues"   # it said "issues" but gave no finding for it
        tidy.append(a)
    review.angles = tidy
    return review


def _review(prompt: str, purpose: str, source: str, language: str = "",
            schema=Review, system: str = REVIEW_INSTRUCTIONS):
    # Learning layer: add lessons from past reviews, so fixes avoid known mistakes
    # and past false alarms aren't reported again without good reason.
    lessons = _lessons_text(None, language, for_review=True)
    if lessons:
        prompt = lessons + "\n\n" + prompt
    return tidy_angles(_ask_claude(prompt, schema, system=system, purpose=purpose, source=source))


# ---------- 1. Review pasted code ----------

def review_code(code: str, language: str, filename: str = "", previous: dict | None = None):
    """Review one file. With `previous` (the earlier review of the same file and
    what was done about each bug), it's a re-review: see re_review_code()."""
    earlier = clean_previous(previous)
    if earlier:
        return re_review_code(code, language, filename, earlier)
    prompt = (
        f"Review this {language or 'code'} module"
        + (f" ({filename})" if filename else "")
        + ". Leave `file` empty in each finding.\n\n"
        + _with_line_numbers(code)
    )
    return _review(prompt, purpose="Review code", source=filename or "Pasted code", language=language)


MAX_PREVIOUS = 60   # earlier bugs sent to a re-review


def clean_previous(previous) -> dict | None:
    """The earlier review sent by the browser, checked and trimmed, or None if
    there's nothing usable (then a normal, fresh review is done)."""
    if not isinstance(previous, dict) or not isinstance(previous.get("findings"), list):
        return None
    text = lambda v, n: " ".join(v.split())[:n] if isinstance(v, str) else ""
    bugs = []
    for f in previous["findings"][:MAX_PREVIOUS]:
        if not isinstance(f, dict) or not text(f.get("title"), 200):
            continue
        outcome = f.get("outcome") if f.get("outcome") in ("fixed", "not_needed", "open") else "open"
        bugs.append({"number": len(bugs) + 1, "title": text(f.get("title"), 200),
                     "severity": text(f.get("severity"), 20), "category": text(f.get("category"), 30),
                     "angle": f.get("angle") if isinstance(f.get("angle"), int) else 0,
                     "line": f.get("line") if isinstance(f.get("line"), int) else 0,
                     "explanation": text(f.get("explanation"), 400),
                     "outcome": outcome, "reason": text(f.get("reason"), 300)})
    if not bugs:
        return None
    round_no = previous.get("round") if isinstance(previous.get("round"), int) and previous["round"] > 0 else 1
    return {"round": round_no, "findings": bugs}


def re_review_code(code: str, language: str, filename: str, earlier: dict) -> dict:
    """Review a file again after fixes. The AI gets the earlier bug list with what
    was done about each one, checks that every fixed bug is really gone, skips the
    bugs a person marked "not needed", and reports only what's still wrong, what a
    fix broke, and real bugs the earlier review missed (each finding is labelled).
    A fix that turns out not to have worked is saved as a lesson (learning layer)."""
    marks = {"fixed": "FIXED", "open": "OPEN"}
    lines = []
    for b in earlier["findings"]:
        mark = marks.get(b["outcome"]) or f"NOT NEEDED, reason: {b['reason'] or 'not given'}"
        where = f" (line {b['line']})" if b["line"] else ""
        lines.append(f"{b['number']}. [{mark}] [{b['severity'] or '?'}] {b['title']}{where}: {b['explanation']}")
    prompt = (
        f"Re-review this {language or 'code'} module"
        + (f" ({filename})" if filename else "")
        + f" after fixes. This is round {earlier['round'] + 1}. Leave `file` empty in each finding.\n\n"
        f"EARLIER BUG LIST (round {earlier['round']}):\n" + "\n".join(lines)
        + "\n\nTHE CODE NOW (line numbers are only for reference):\n" + _with_line_numbers(code)
    )
    result = _review(prompt, purpose="Re-review code", source=filename or "Pasted code",
                     language=language, schema=ReReview, system=RE_REVIEW_INSTRUCTIONS)

    # One check per earlier FIXED bug, in order; any the AI skipped say so.
    given = {c.number: c for c in result.previous_checks}
    checks = []
    for b in earlier["findings"]:
        if b["outcome"] != "fixed":
            continue
        c = given.get(b["number"])
        checks.append({"number": b["number"], "title": b["title"],
                       "verdict": c.verdict if c else "not_checked",
                       "note": c.note if c else "The re-review didn't say."})
        if c and c.verdict == "still_there":
            _remember("fix_failed", b, "", "Re-review: the bug was still there after the fix. " + c.note,
                      language)
    out = result.model_dump()
    out.update(previous_checks=checks, round=earlier["round"] + 1,
               not_needed_skipped=sum(1 for b in earlier["findings"] if b["outcome"] == "not_needed"))
    return out


# ---------- 2. Review several files from a GitHub repo ----------

def review_repo_files(repo: str, files: dict[str, str]) -> Review:
    parts = [f"Review these files from the GitHub repository {repo}. "
             "Summarize what the project does, then report findings. "
             "Set `file` to the file path for every finding.\n"]
    for path, text in files.items():
        parts.append(f"\n===== FILE: {path} =====\n{_with_line_numbers(text)}")
    return _review("\n".join(parts), purpose="Review repository files", source=repo)


# ---------- 3. Review recent changes (commits) in a GitHub repo ----------

def review_changes(repo: str, commits_text: str) -> Review:
    prompt = (
        f"Below are the most recent commits of {repo} with their diffs "
        "(lines starting with + were added, - were removed).\n"
        "In `summary`, explain what changed overall. In `parts`, give one entry per "
        "commit (name = short commit id + title, purpose = what it changed).\n"
        "Then report defects that the CHANGES introduce or leave behind. "
        "For original_snippet, copy the added code as it is now (without the leading +). "
        "Set `file` to the file path for every finding.\n\n"
        + commits_text
    )
    return _review(prompt, purpose="Review recent changes", source=repo)


# ---------- Validating a suggested fix before applying it ----------

def finding_edits(finding: dict) -> list[tuple[str, str]]:
    """Every change a finding's fix makes: the main one, then any extra places."""
    edits = [(finding.get("original_snippet") or "", finding.get("suggested_fix") or "")]
    for e in finding.get("extra_edits") or []:
        if isinstance(e, dict):
            edits.append((e.get("find") or "", e.get("replace") or ""))
    return edits


def _line_of(code: str, index: int) -> int:
    return code.count("\n", 0, index) + 1


def _locate(code: str, find: str, near_line: int):
    """Find where `find` is in the code. Returns (start, end, replace_indent_fix) or
    an error message. Small differences in spaces at line ends or in indentation
    are forgiven, because AI models sometimes copy those slightly wrong."""
    # 1. Exact match.
    # A match counts only if it doesn't start part-way into a line's indentation
    # (that would mean the AI copied the indentation wrong).
    spots, i = [], code.find(find)
    while i != -1:
        before = code[code.rfind("\n", 0, i) + 1:i]
        if before == "" or before.strip():
            spots.append(i)
        i = code.find(find, i + 1)
    if len(spots) == 1:
        return spots[0], spots[0] + len(find), None
    if len(spots) > 1:
        if near_line:  # several matches: take the one closest to the reported line
            best = min(spots, key=lambda p: abs(_line_of(code, p) - near_line))
            return best, best + len(find), None
        return f"appears {len(spots)} times, so it's unclear which one to change"

    # 2. Match line by line, ignoring spaces at the start and end of each line.
    want = [l.strip() for l in find.strip("\n").splitlines()]
    if not want or not any(want):
        return "is empty"
    lines = code.splitlines(keepends=True)
    matches = [i for i in range(len(lines) - len(want) + 1)
               if all(lines[i + k].strip() == want[k] for k in range(len(want)))]
    if not matches:
        return "was not found in the code"
    if len(matches) > 1 and not near_line:
        return f"appears {len(matches)} times, so it's unclear which one to change"
    first = min(matches, key=lambda i: abs(i + 1 - near_line))
    start = sum(len(l) for l in lines[:first])
    block = "".join(lines[first:first + len(want)])
    end = start + len(block.rstrip("\r\n"))
    # How far the real code is indented compared with the AI's copy.
    first_find = next(l for l in find.strip("\n").splitlines() if l.strip())
    real_indent = lines[first][:len(lines[first]) - len(lines[first].lstrip())]
    find_indent = first_find[:len(first_find) - len(first_find.lstrip())]
    return start, end, (find_indent, real_indent)


def _reindent(text: str, indent_fix) -> str:
    if not indent_fix:
        return text
    old, new = indent_fix
    out = []
    for line in text.strip("\n").splitlines():
        if line.startswith(old):
            line = new + line[len(old):]
        elif line.strip():
            line = new + line.lstrip()
        out.append(line)
    return "\n".join(out)


def _make_unique(code: str, start: int, end: int) -> tuple[int, int]:
    """Grow [start, end) by whole lines until that text appears only once,
    so the browser can find it again exactly when the fix is applied."""
    while code.count(code[start:end]) > 1:
        new_start = code.rfind("\n", 0, max(start - 1, 0)) + 1 if start > 0 else 0
        new_end = code.find("\n", end + 1)
        new_end = len(code) if new_end == -1 else new_end
        if (new_start, new_end) == (start, end):
            break
        start, end = new_start, new_end
    return start, end


def apply_edits(code: str, finding: dict) -> tuple[str | None, str, list[dict]]:
    """Apply every change of a fix. Returns (new_code, message, exact_edits).
    exact_edits are the same changes, rewritten to match the code exactly
    (the browser uses them when you click "Apply fix")."""
    near = int(finding.get("line") or 0)
    exact = []
    for n, (find, replace) in enumerate(finding_edits(finding), 1):
        if not find.strip():
            if n == 1:
                return None, "The finding has no code snippet to replace.", []
            continue
        where = _locate(code, find, near)
        if isinstance(where, str):
            place = "The code to replace" if n == 1 else f"Change {n} of the fix"
            return None, f"{place} {where}.", []
        start, end, indent_fix = where
        replace = _reindent(replace, indent_fix)
        wide_start, wide_end = _make_unique(code, start, end)
        before, after = code[wide_start:start], code[end:wide_end]
        exact.append({"find": code[wide_start:wide_end], "replace": before + replace + after})
        code = code[:start] + replace + code[end:]
    places = f" ({len(exact)} places)" if len(exact) > 1 else ""
    return code, f"All changes fit the code{places}.", exact


def apply_fix(code: str, original: str, fixed: str) -> tuple[str | None, str]:
    """Swap one snippet for its fix. Returns (new_code, message)."""
    new_code, message, _ = apply_edits(code, {"original_snippet": original, "suggested_fix": fixed})
    return new_code, message


def syntax_check(code: str, language: str) -> tuple[bool | None, str]:
    """Check the code still parses. Returns (ok, message); ok=None means 'not checked'."""
    lang = (language or "").lower()
    if lang == "python":
        try:
            compile(code, "<reviewed code>", "exec")
            return True, "Python syntax is valid."
        except SyntaxError as e:
            return False, f"Python syntax error on line {e.lineno}: {e.msg}"
    if lang == "javascript" and shutil.which("node"):
        suffix = ".mjs" if ("import " in code or "export " in code) else ".js"
        with tempfile.NamedTemporaryFile("w", suffix=suffix, delete=False) as f:
            f.write(code)
        try:
            result = subprocess.run(["node", "--check", f.name], capture_output=True, text=True)
        finally:
            os.unlink(f.name)
        if result.returncode == 0:
            return True, "JavaScript syntax is valid."
        lines = result.stderr.splitlines()
        error = next((l for l in lines if "Error" in l), lines[0] if lines else "unknown error")
        return False, "JavaScript syntax error: " + error.strip()
    return None, f"No automatic syntax check for {language or 'this language'}."


MAX_ATTEMPTS = 3   # first fix + up to 2 automatic repairs


def _check_once(code: str, language: str, finding: dict, source: str) -> dict:
    """Run the 3 checks on one version of the fix."""
    checks = []

    # Check 1: can the fix be applied cleanly?
    new_code, message, exact = apply_edits(code, finding)
    checks.append({"name": "Fix can be applied", "ok": new_code is not None, "detail": message})
    if new_code is None:
        return {"valid": False, "checks": checks, "why": "It could not be applied: " + message}

    # Check 2: does the code still parse?
    ok, message = syntax_check(new_code, language)
    checks.append({"name": "Syntax check", "ok": ok, "detail": message})
    if ok is False:
        return {"valid": False, "checks": checks, "why": message}

    # Check 3: a second, independent look by the AI.
    prompt = (
        "A reviewer reported this problem and proposed a fix. Check it critically.\n"
        f"Problem: {finding.get('title')}\n{finding.get('explanation')}\n\n"
        f"ORIGINAL CODE:\n{_with_line_numbers(code)}\n\n"
        f"CODE AFTER THE FIX:\n{_with_line_numbers(new_code)}\n\n"
        "Answer verdict='valid' only if (1) the problem is real, (2) the fix solves it "
        "completely, everywhere it shows up, and (3) the fix does not break anything "
        "else or change unrelated behaviour. "
        "In new_problems, list only real regressions: inputs that worked before and "
        "break after the fix. Put minor suggestions in `reason`, not in new_problems."
    )
    result = _ask_claude(prompt, FixCheck, effort="medium", system=CHECK_INSTRUCTIONS,
                         purpose=f"Validate fix: {finding.get('title')}", source=source)
    detail = result.reason
    if result.new_problems:
        detail += " Problems this fix would cause: " + "; ".join(result.new_problems)
    if not result.problem_is_real:
        checks.append({"name": f"Second review by {ai_name()}", "ok": None,
                       "detail": "The problem isn't real, so no fix is needed. " + detail})
        return {"valid": False, "checks": checks, "not_a_bug": result.reason}
    ok = result.verdict == "valid" and not result.new_problems
    checks.append({"name": f"Second review by {ai_name()}", "ok": ok, "detail": detail})
    return {"valid": ok, "checks": checks, "why": detail,
            "new_code": new_code if ok else None, "exact": exact}


def improve_fix(code: str, finding: dict, why: str, source: str,
                approach: dict | None = None, history: list[str] | None = None,
                lessons: str = "") -> BetterFix:
    """Ask the AI for a new fix, using the learning skill's next approach.
    It is told exactly why the last attempt failed, every earlier failure
    (history), and the relevant lessons from past fixes."""
    tried = [f"Replace:\n{f}\nWith:\n{r}" for f, r in finding_edits(finding) if f.strip()]
    prompt = (
        f"Problem: {finding.get('title')}\n{finding.get('explanation')}\n\n"
        "The fix that was tried:\n" + "\n---\n".join(tried) + "\n\n"
        f"Why it failed the check:\n{why}\n\n"
    )
    if history and len(history) > 1:
        prompt += "Every attempt so far failed, for these reasons (don't repeat any of them):\n" \
                  + "\n".join(f"- {h}" for h in history) + "\n\n"
    if approach:
        prompt += (f"Use this approach ({approach['id']}, {approach['title']}): "
                   f"{approach.get('approach', '')}\n{approach.get('instructions', '')}\n\n")
    if lessons:
        prompt += lessons + "\n\n"
    prompt += (f"The code (line numbers are only for reference):\n{_with_line_numbers(code)}\n\n"
               "Write a better, complete fix.")
    label = f" ({approach['id']})" if approach else ""
    return _ask_claude(prompt, BetterFix, effort="high", system=FIX_INSTRUCTIONS,
                       purpose=f"Improve fix{label}: {finding.get('title')}", source=source)


def validate_fix(code: str, language: str, finding: dict, source: str = "") -> dict:
    """Check a suggested fix. If it fails, the learning layer tries the next
    approach from skills/learning-skill.md (smallest fix, then root-cause fix,
    then safe defensive fix), giving it every reason the earlier attempts failed,
    and checks again (up to MAX_ATTEMPTS times in total). Every result is saved
    as a lesson, so similar problems are fixed better next time.

    Returns valid, checks, new_code, and:
    - fix: the final fix (the browser saves it, so "Apply fix" uses the repaired one)
    - improved: notes on each automatic repair (with the approach used)
    - approach: the approach that passed (or the last one tried)
    - not_a_bug: the reason, if the second review found the problem isn't real"""
    approaches = learning.plan(_user(), finding, language)
    lessons = _lessons_text(finding, language)
    current = dict(finding)
    improved, failures = [], []
    approach = approaches[0]
    for attempt in range(1, MAX_ATTEMPTS + 1):
        approach = approaches[min(attempt - 1, len(approaches) - 1)]
        try:
            result = _check_once(code, language, current, source)
        except ReviewError as e:
            result = {"valid": False, "checks": [{"name": "Second review", "ok": False,
                                                  "detail": str(e)}], "why": None}
        if result.get("not_a_bug"):
            _remember("false_alarm", finding, approach["id"], result["not_a_bug"], language)
            break
        if result["valid"]:
            _remember("fix_worked", finding, approach["id"],
                      improved[-1]["change"] if improved else "The first, smallest fix passed every check.",
                      language)
            break
        if not result.get("why"):
            break   # the AI couldn't answer: not the fix's fault, so no lesson
        _remember("fix_failed", finding, approach["id"], result["why"], language)
        failures.append(f"{approach['title']}: {result['why']}")
        if attempt == MAX_ATTEMPTS:
            break
        upcoming = approaches[min(attempt, len(approaches) - 1)]
        try:
            better = improve_fix(code, current, result["why"], source,
                                 approach=upcoming, history=failures, lessons=lessons)
        except ReviewError:
            break
        improved.append({"attempt": attempt, "failed_because": result["why"], "change": better.note,
                         "approach": upcoming["title"], "approach_id": upcoming["id"]})
        current.update(original_snippet=better.original_snippet,
                       suggested_fix=better.suggested_fix,
                       extra_edits=[e.model_dump() for e in better.extra_edits])

    checks = list(result["checks"])
    if improved:
        tried = " → ".join([approaches[0]["title"]] + [i["approach"] for i in improved])
        checks.insert(0, {"name": "Fix improved automatically", "ok": True,
                          "detail": f"The first fix did not pass, so {ai_name()} rewrote it "
                                    f"{len(improved)} time(s) using the checker's feedback "
                                    f"(learning layer approaches: {tried}). "
                                    "Latest change: " + improved[-1]["change"]})
    fix = None
    if result["valid"]:
        # Save the fix in the exact form that matches the code, so it applies cleanly.
        first, *rest = result["exact"]
        fix = {"original_snippet": first["find"], "suggested_fix": first["replace"],
               "extra_edits": rest}
    elif improved:
        fix = {"original_snippet": current.get("original_snippet", ""),
               "suggested_fix": current.get("suggested_fix", ""),
               "extra_edits": current.get("extra_edits") or []}
    return {"valid": result["valid"], "checks": checks, "new_code": result.get("new_code"),
            "fix": fix, "improved": improved, "not_a_bug": result.get("not_a_bug"),
            "attempts": len(improved) + 1, "approach": approach["title"]}


# ---------- Writing a test that reproduces a bug ----------

TEST_INSTRUCTIONS = """You write small, safe Python tests that prove a bug exists.
The code under test is saved as module_under_test.py next to the test, so import it
with `import module_under_test as m` (or `from module_under_test import ...`).

Rules for test_code:
- Plain Python with `assert` statements. No pytest, no extra packages.
- It must FAIL (raise AssertionError) on the original buggy code and PASS once the
  bug is fixed. If the bug is a crash, catch that exception and turn it into an
  AssertionError with a clear message, e.g.
  try: m.average([])
  except ZeroDivisionError: raise AssertionError("average([]) crashes")
- Give every assert a short message that explains what went wrong.
- End by printing "TEST PASSED".
- Be SAFE: never delete or overwrite real files, never use the network, never run
  shell commands. If the code touches files, use a temporary folder
  (tempfile.mkdtemp()) or replace the dangerous function with a fake one
  (unittest.mock.patch) and check how it was called.
- For security bugs (SQL injection, eval, path traversal) show the unsafe behaviour
  safely, e.g. check what query text or path WOULD be used, with mocks.
- Keep it short: one focused test for this one bug.
If the bug can't be shown with a small automatic test (e.g. it needs a real server
or user input), set can_test=false, explain why in reason_if_not, and leave
test_code empty."""


def write_bug_test(code: str, finding: dict, source: str = "") -> BugTest:
    prompt = (
        f"Write a test that reproduces this bug.\n"
        f"Bug: {finding.get('title')}\n{finding.get('explanation')}\n"
        f"Buggy lines:\n{finding.get('original_snippet')}\n"
        f"Planned fix:\n{finding.get('suggested_fix')}\n"
        + "".join(f"Also changes:\n{f}\nto:\n{r}\n" for f, r in finding_edits(finding)[1:])
        + f"\nmodule_under_test.py:\n{_with_line_numbers(code)}"
    )
    return _ask_claude(prompt, BugTest, effort="medium", system=TEST_INSTRUCTIONS,
                       purpose=f"Write test: {finding.get('title')}", source=source)
