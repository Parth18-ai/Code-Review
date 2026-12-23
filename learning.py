"""The learning layer: tries a fix in different ways, and learns from past results.

It follows skills/learning-skill.md:
- Fix approaches ("### ITER-1 — Title" headings): attempt 1 uses ITER-1, the next
  attempt ITER-2, and so on. Lessons can change the order of the later attempts.
- Lessons: every fix result is saved per user in data/learning/<user>.jsonl
  (one JSON record per line), and the most relevant ones are added to the next
  review or fix prompt as hints.

Only short descriptions are saved (title, kind of problem, approach, reason),
never the code itself.
"""
import json
import re
import threading
import time
import uuid
from pathlib import Path

SKILL_FILE = Path(__file__).parent / "skills" / "learning-skill.md"
DATA_DIR = Path(__file__).parent / "data" / "learning"

MAX_STORED = 500          # lessons kept per user (the oldest are dropped)
MAX_IN_PROMPT = 5         # lessons added to one prompt
MAX_DETAIL = 300          # characters kept from a reason

HEADING = re.compile(r"^###\s+(ITER-\d+)\s+[—–-]\s+(.+?)\s*$")
FIELD = re.compile(r"^\*\*(Approach|Use when|Instructions):\*\*\s*(.*)$")

# Used if the skill file is missing or has no approaches, so fixing still works.
DEFAULT_APPROACHES = [
    {"id": "ITER-1", "title": "Smallest targeted fix",
     "approach": "Change only the lines that cause the problem.",
     "use_when": "The first attempt.",
     "instructions": "Fix only the reported problem with the smallest complete change."},
    {"id": "ITER-2", "title": "Root-cause fix",
     "approach": "Fix the problem where it starts, everywhere it shows up.",
     "use_when": "The smallest fix was incomplete.",
     "instructions": "Find the root cause and fix it there once, covering every place the "
                     "problem appears. Don't fail for the same reason as the earlier attempt."},
    {"id": "ITER-3", "title": "Safe defensive fix",
     "approach": "Use a conservative, proven pattern.",
     "use_when": "Both earlier approaches failed.",
     "instructions": "Validate inputs, guard edge cases, use safe standard tools and raise a "
                     "clear error instead of returning a wrong result."},
]

KINDS = {
    "fix_failed": "Fix failed",
    "fix_worked": "Fix worked",
    "false_alarm": "False alarm",
    "not_needed": "Not needed",
    "test_failed": "Test failed",
    "test_worked": "Test passed",
}
FAILED, WORKED, NOT_REAL = {"fix_failed", "test_failed"}, {"fix_worked", "test_worked"}, {"false_alarm", "not_needed"}

STOP_WORDS = set("""this that with from when then than they them there their what which
while where into over under after before about would could should does have been
being only also just your code line lines function value values file files using
used make makes made like more most some such very will""".split())

_lock = threading.Lock()


# ---------- the fix approaches (from the skill file) ----------

def load_approaches() -> list[dict]:
    """The ITER-n approaches from the learning skill, in order."""
    try:
        text = SKILL_FILE.read_text(encoding="utf-8")
    except OSError:
        return [dict(a) for a in DEFAULT_APPROACHES]
    approaches, current, field = [], None, None
    for line in text.splitlines():
        heading = HEADING.match(line)
        if heading:
            current = {"id": heading.group(1), "title": heading.group(2),
                       "approach": "", "use_when": "", "instructions": ""}
            approaches.append(current)
            field = None
        elif line.startswith("#"):
            current, field = None, None
        elif current is not None:
            match = FIELD.match(line.strip())
            if match:
                field = match.group(1).lower().replace(" ", "_")
                current[field] = match.group(2).strip()
            elif field and line.strip():
                current[field] += " " + line.strip()   # a field that goes on to the next line
            else:
                field = None
    approaches = [a for a in approaches if a["instructions"]]
    return approaches or [dict(a) for a in DEFAULT_APPROACHES]


def skill_text() -> str:
    try:
        return SKILL_FILE.read_text(encoding="utf-8")
    except OSError:
        return ""


# ---------- saving and reading lessons ----------

def _file(user: str) -> Path:
    safe = re.sub(r"[^a-z0-9_-]", "_", (user or "").lower()) or "_"
    return DATA_DIR / f"{safe}.jsonl"


def _words(text: str) -> list[str]:
    seen = []
    for w in re.findall(r"[a-z][a-z0-9_]{3,}", (text or "").lower()):
        if w not in STOP_WORDS and w not in seen:
            seen.append(w)
    return seen[:20]


def record(user: str, kind: str, finding: dict, approach: str = "", detail: str = "",
           language: str = "") -> dict | None:
    """Save one lesson. Returns it, or None if there is no user or the kind is unknown."""
    if not user or kind not in KINDS or not isinstance(finding, dict):
        return None
    title = str(finding.get("title") or "")[:160]
    lesson = {
        "id": uuid.uuid4().hex,   # unique, even for two lessons saved at the same moment
        "ts": time.time(), "time": time.strftime("%Y-%m-%d %H:%M"),
        "kind": kind, "title": title,
        "category": str(finding.get("category") or ""),
        "angle": finding.get("angle") if isinstance(finding.get("angle"), int) else 0,
        "language": (language or "").lower(),
        "approach": approach,
        "detail": " ".join(str(detail or "").split())[:MAX_DETAIL],
        "words": _words(title + " " + str(finding.get("explanation") or "")),
    }
    with _lock:
        lessons = _read(user)
        lessons.append(lesson)
        _write(user, lessons[-MAX_STORED:])
    return lesson


def _read(user: str) -> list[dict]:
    path = _file(user)
    if not path.is_file():
        return []
    lessons = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("kind") in KINDS:
            lessons.append(item)
    return lessons


def _write(user: str, lessons: list[dict]) -> None:
    path = _file(user)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(l, ensure_ascii=False) + "\n" for l in lessons), encoding="utf-8")
    tmp.replace(path)   # swap in the new file in one step, so a crash can't leave half a file


def lessons(user: str) -> list[dict]:
    """All of a user's lessons, newest first."""
    return list(reversed(_read(user))) if user else []


def forget(user: str, lesson_id: str) -> bool:
    """Delete one lesson. Returns True if it was there."""
    with _lock:
        items = _read(user)
        kept = [l for l in items if l.get("id") != lesson_id]
        if len(kept) == len(items):
            return False
        _write(user, kept)
    return True


def forget_all(user: str) -> None:
    with _lock:
        path = _file(user)
        if path.exists():
            path.unlink()


def stats(user: str) -> dict:
    items = _read(user)
    count = lambda kinds: sum(1 for l in items if l["kind"] in kinds)
    worked_by = {}
    for l in items:
        if l["kind"] in WORKED and l.get("approach"):
            worked_by[l["approach"]] = worked_by.get(l["approach"], 0) + 1
    return {"total": len(items), "failed": count(FAILED), "worked": count(WORKED),
            "false_alarms": count(NOT_REAL), "worked_by_approach": worked_by}


# ---------- using lessons ----------

def _similarity(lesson: dict, finding: dict, language: str) -> float:
    score = 0.0
    if finding.get("category") and lesson.get("category") == finding.get("category"):
        score += 2
    if finding.get("angle") and lesson.get("angle") == finding.get("angle"):
        score += 2
    if language and lesson.get("language") == language.lower():
        score += 1
    mine = set(_words(f"{finding.get('title', '')} {finding.get('explanation', '')}"))
    theirs = set(lesson.get("words") or [])
    if mine and theirs:
        score += 5 * len(mine & theirs) / len(mine | theirs)
    return score


def relevant(user: str, finding: dict | None = None, language: str = "",
             limit: int = MAX_IN_PROMPT) -> list[dict]:
    """The lessons most useful now: similar to the finding, or (for a new review,
    finding=None) recent mistakes and false alarms, in the same language first."""
    items = _read(user)
    if not items:
        return []
    picked, seen = [], set()
    if finding:
        scored = [(_similarity(l, finding, language), l["ts"], l) for l in items]
        scored = [s for s in scored if s[0] >= 3]          # only really similar ones
        scored.sort(key=lambda s: (s[0], s[1]), reverse=True)
        pool = [s[2] for s in scored]
    else:
        lang = (language or "").lower()
        pool = sorted((l for l in items if l["kind"] in FAILED | NOT_REAL),
                      key=lambda l: (l.get("language") == lang, l["ts"]), reverse=True)
    for l in pool:
        key = (l["kind"], l["title"].lower(), l.get("approach"))
        if key in seen:
            continue
        seen.add(key)
        picked.append(l)
        if len(picked) >= limit:
            break
    return picked


def prompt_block(items: list[dict], for_review: bool = False) -> str:
    """Lessons as text to add to a prompt ('' if there are none)."""
    if not items:
        return ""
    lines = []
    for l in items:
        tag = KINDS[l["kind"]] + (f", approach {l['approach']}" if l.get("approach") else "")
        lines.append(f"- [{tag}] {l['title']}" + (f": {l['detail']}" if l.get("detail") else ""))
    if for_review:
        head = ("LESSONS FROM PAST REVIEWS (hints, not rules; the code in front of you always wins). "
                "Write fixes that avoid the mistakes below, and report a finding like a past "
                "false alarm only if it is clearly real in this code:")
    else:
        head = ("LESSONS FROM PAST FIXES OF SIMILAR PROBLEMS (hints, not rules). Don't repeat a fix "
                "that failed for the same reason; prefer what worked:")
    return head + "\n" + "\n".join(lines)


def plan(user: str, finding: dict, language: str = "") -> list[dict]:
    """The approaches in the order to try them. Attempt 1 is always ITER-1 (the
    review's own smallest fix). The later ones are ordered by experience: an
    approach that worked for similar problems moves up, one that failed moves down."""
    approaches = load_approaches()
    first, rest = approaches[:1], approaches[1:]
    similar = relevant(user, finding, language, limit=20) if user else []
    def score(a):
        s = 0
        for l in similar:
            if l.get("approach") == a["id"]:
                s += 3 if l["kind"] in WORKED else -2 if l["kind"] in FAILED else 0
        return s
    rest = sorted(rest, key=score, reverse=True)   # stable: equal scores keep the file's order
    return first + rest
