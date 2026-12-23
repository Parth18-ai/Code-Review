"""A code review website (a small Flask app).

Run it with:  python app.py   then open http://127.0.0.1:5000
"""
import io
import json
import os
import re
import secrets
import time
import zipfile
from datetime import datetime
from functools import wraps
from pathlib import Path

from flask import (Flask, has_request_context, jsonify, redirect, render_template, request,
                   send_file, session, url_for)
from markupsafe import escape

import compliance
import github_scan
import learning
import report
import reviewer
import tester
import users

# ======== The tool's name: change it here and it changes everywhere ========
# (login page, page header, browser tab and the PDF report)
APP_NAME = "ReviewPilot"

# ======== Which AI does the reviewing? =====================================
#   "claude" = Claude, through Claude Code (best; uses your Claude plan's limit)
#   "ollama" = a FREE AI that runs on your own computer (needs Ollama installed,
#              see README). Free and unlimited, but its answers are weaker.
AI = "claude"
OLLAMA_MODEL = "qwen2.5-coder:7b"   # the free model Ollama uses
# ==========================================================================

reviewer.AI = AI
reviewer.OLLAMA_MODEL = OLLAMA_MODEL

app = Flask(__name__)
PROMPT_LOG_DIR = Path(__file__).parent / "data" / "prompt_logs"
COMPLIANCE_DIR = Path(__file__).parent / "data" / "compliance"


def _secret_key() -> str:
    """The key that signs login cookies. Kept in data/ so logins survive restarts."""
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    key_file = Path(__file__).parent / "data" / "secret_key"
    if not key_file.exists():
        key_file.parent.mkdir(exist_ok=True)
        key_file.write_text(secrets.token_hex(32))
    return key_file.read_text().strip()


app.config.update(
    SECRET_KEY=_secret_key(),
    SESSION_COOKIE_HTTPONLY=True,   # JavaScript on the page can't read the cookie
    SESSION_COOKIE_SAMESITE="Lax",  # other websites can't send requests as you
    MAX_CONTENT_LENGTH=10 * 1024 * 1024,  # refuse requests bigger than 10 MB
)

MAX_CODE_CHARS = 200_000

# Very simple protection against password guessing: at most 5 failed logins
# per username in 5 minutes.
failed_logins: dict[str, list[float]] = {}


def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if "user" not in session:
            if request.path.startswith("/api/"):
                return jsonify(error="Please log in first."), 401
            return redirect(url_for("login_page"))
        return view(*args, **kwargs)
    return wrapper


def json_body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def text_field(data: dict, key: str) -> str:
    """A text value from the request, or "" if it is missing or isn't text
    (e.g. a number), so a strange request gets an error message instead of a crash."""
    value = data.get(key, "")
    return value if isinstance(value, str) else ""


@app.context_processor
def add_app_name():
    """Makes {{ app_name }} and {{ ai_name }} available in every HTML page."""
    return {"app_name": APP_NAME, "ai_name": reviewer.ai_name(), "ai_is_free": AI == "ollama",
            "angle_names_json": json.dumps(reviewer.ANGLE_NAMES), "login_id": _login_id()}


def _login_id() -> str:
    """A new id for every login. The pages use it to start "Your report" and the
    editors empty after a fresh login. A login from before this change gets one now."""
    if "user" not in session:
        return ""
    if "login_id" not in session:
        session["login_id"] = secrets.token_hex(8)
    return session["login_id"]


# ---------------- Prompt log ----------------
# Every request to Claude is saved in data/prompt_logs/<username>.jsonl
# (one JSON record per line), so the work can be shown later.

def _prompt_log_file(username: str) -> Path:
    return PROMPT_LOG_DIR / f"{username.lower()}.jsonl"


def save_prompt(record: dict) -> None:
    if "user" not in session:
        return
    PROMPT_LOG_DIR.mkdir(parents=True, exist_ok=True)
    with open(_prompt_log_file(session["user"]), "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


reviewer.prompt_logger = save_prompt


def _logged_in_user() -> str:
    """The logged-in user's name, for the learning layer ('' outside a request)."""
    return session.get("user", "") if has_request_context() else ""


reviewer.current_user = _logged_in_user


def read_prompt_log(username: str, since: float = 0) -> list[dict]:
    path = _prompt_log_file(username)
    if not path.exists():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if record.get("ts", 0) >= since:
            records.append(record)
    return records


def _since() -> float:
    try:
        return float(request.args.get("since") or json_body().get("started_at") or 0)
    except (TypeError, ValueError):
        return 0


# ---------------- Pages ----------------

@app.get("/")
def home():
    # The first page is the login page; logged-in users go to the review area.
    return redirect(url_for("review_page" if "user" in session else "login_page"))


@app.get("/login")
def login_page():
    if "user" in session:
        return redirect(url_for("review_page"))
    return render_template("login.html")


@app.get("/review")
@login_required
def review_page():
    """Page 1: paste code and review it."""
    return render_template("index.html", username=session["user"], page="paste")


@app.get("/github")
@login_required
def github_page():
    """Page 2: scan a GitHub repo, with its own editor for the repo's files."""
    return render_template("github.html", username=session["user"], page="github")


# ---------------- Compliance check (the skill files in skills/) ----------------
# Each check is saved as data/compliance/<username>/<id>.json and shown on its
# own page, /compliance/<id>.

def _compliance_folder(user: str) -> Path:
    return COMPLIANCE_DIR / re.sub(r"[^A-Za-z0-9_-]", "_", user)


@app.post("/api/compliance")
@login_required
def compliance_check():
    """Run the main skill file (and the skill files it links to) on the code."""
    data = json_body()
    code = data.get("code", "")
    if not code.strip():
        return jsonify(error="Paste some code first."), 400
    if len(code) > MAX_CODE_CHARS:
        return jsonify(error="That code is too long. Check one module at a time."), 400
    filename = (data.get("filename") or "").strip()
    try:
        result = compliance.run_check(code, data.get("language", ""), filename)
    except (compliance.SkillError, reviewer.ReviewError) as e:
        return jsonify(error=str(e)), 502
    check_id = secrets.token_hex(8)
    record = {"id": check_id, "created": time.strftime("%Y-%m-%d %H:%M:%S"),
              "filename": filename or "Pasted code", "language": data.get("language", ""),
              "code": code, "ai": reviewer.ai_name(), **result}
    folder = _compliance_folder(session["user"])
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{check_id}.json").write_text(json.dumps(record), encoding="utf-8")
    return jsonify(id=check_id, url=url_for("compliance_page", check_id=check_id))


@app.get("/compliance")
@login_required
def compliance_list():
    """All your compliance checks, newest first."""
    checks = []
    folder = _compliance_folder(session["user"])
    for path in sorted(folder.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            r = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        checks.append({k: r.get(k) for k in ("id", "created", "filename", "counts")})
    return render_template("compliance_list.html", username=session["user"], checks=checks,
                           repo_checks=_list_repo_checks(session["user"]))


@app.get("/compliance/<check_id>")
@login_required
def compliance_page(check_id):
    """The results of one compliance check (a new page)."""
    if not re.fullmatch(r"[0-9a-f]{16}", check_id):
        return redirect(url_for("compliance_list"))
    path = _compliance_folder(session["user"]) / f"{check_id}.json"
    if not path.is_file():
        return redirect(url_for("compliance_list"))
    record = json.loads(path.read_text(encoding="utf-8"))
    return render_template("compliance.html", username=session["user"], r=record)


# ---- Compliance check of a whole GitHub repo ----
# The page runs the normal one-file check (/api/compliance) on every scanned file,
# a few at a time, then saves a "repo check" that lists those checks. Repo checks
# live in data/compliance/<username>/repos/<id>.json and get their own page.

CHECK_ID = re.compile(r"[0-9a-f]{16}")


def _repo_checks_folder(user: str) -> Path:
    return _compliance_folder(user) / "repos"


def _load_check(user: str, check_id: str) -> dict | None:
    if not isinstance(check_id, str) or not CHECK_ID.fullmatch(check_id):
        return None
    path = _compliance_folder(user) / f"{check_id}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _repo_check_summary(user: str, group: dict) -> dict:
    """Combine the repo check's file checks: totals, one row per file, and the rules
    that are broken in the most files."""
    files, totals, broken, skills = [], dict.fromkeys(
        ("non_compliant", "compliant", "not_applicable", "not_reported"), 0), {}, []
    for check_id in group.get("check_ids", []):
        r = _load_check(user, check_id)
        if not r:
            continue
        skills = skills or r.get("skills", [])
        counts = r.get("counts", {})
        for key in totals:
            totals[key] += counts.get(key, 0)
        files.append({"id": r["id"], "filename": r.get("filename", ""), "counts": counts})
        for res in r.get("results", []):
            if res.get("status") == "non_compliant":
                rule = broken.setdefault(res["id"], {"id": res["id"], "title": res.get("title", ""),
                                                     "skill": res.get("skill", ""),
                                                     "group": res.get("group", ""), "files": []})
                rule["files"].append({"id": r["id"], "filename": r.get("filename", "")})
    files.sort(key=lambda f: (-f["counts"].get("non_compliant", 0), f["filename"]))
    rules = sorted(broken.values(), key=lambda x: (-len(x["files"]), x["id"]))
    return {"files": files, "totals": totals, "rules": rules, "skills": skills,
            "clean_files": sum(1 for f in files if not f["counts"].get("non_compliant"))}


def _list_repo_checks(user: str) -> list[dict]:
    groups = []
    folder = _repo_checks_folder(user)
    for path in sorted(folder.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            g = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        groups.append({k: g.get(k) for k in ("id", "created", "repo", "branch", "check_ids", "failed", "totals")})
    return groups


@app.post("/api/compliance/repo")
@login_required
def compliance_repo_save():
    """Save a repo check: the file checks the page just ran on a scanned repo."""
    data = json_body()
    repo = text_field(data, "repo").strip()
    check_ids = data.get("check_ids")
    failed = data.get("failed") or []
    if not repo or not isinstance(check_ids, list) or not isinstance(failed, list):
        return jsonify(error="Missing repo or file checks."), 400
    user = session["user"]
    ids = [c for c in dict.fromkeys(check_ids) if _load_check(user, c)]   # only your own, real checks
    if not ids:
        return jsonify(error="None of the files could be checked, so there is nothing to save."), 400
    group = {"id": secrets.token_hex(8), "created": time.strftime("%Y-%m-%d %H:%M:%S"),
             "repo": repo[:200], "branch": text_field(data, "branch")[:200],
             "commit": text_field(data, "commit")[:64], "check_ids": ids,
             "failed": [{"path": str(f.get("path", ""))[:300], "error": str(f.get("error", ""))[:300]}
                        for f in failed[:200] if isinstance(f, dict)]}
    group["totals"] = _repo_check_summary(user, group)["totals"]
    folder = _repo_checks_folder(user)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{group['id']}.json").write_text(json.dumps(group), encoding="utf-8")
    return jsonify(id=group["id"], url=url_for("compliance_repo_page", group_id=group["id"]))


@app.get("/compliance/repo/<group_id>")
@login_required
def compliance_repo_page(group_id):
    """The combined results of a repo check."""
    if not CHECK_ID.fullmatch(group_id):
        return redirect(url_for("compliance_list"))
    path = _repo_checks_folder(session["user"]) / f"{group_id}.json"
    if not path.is_file():
        return redirect(url_for("compliance_list"))
    group = json.loads(path.read_text(encoding="utf-8"))
    return render_template("compliance_repo.html", username=session["user"], g=group,
                           s=_repo_check_summary(session["user"], group))


LEARNING_SKILL = learning.SKILL_FILE.name   # "learning-skill.md", linked from the main skill


@app.get("/skills/<name>")
@login_required
def view_skill(name):
    """Show one skill file (only the skill files that are in use), with its links
    to the other skill files clickable, so the main skill's tag opens the linked file.
    The learning skill is linked from the main skill but is not a compliance skill,
    so it is shown here without being loaded as compliance rules."""
    try:
        skills = compliance.load_skills()
        if name == LEARNING_SKILL:
            text = learning.skill_text()
            if not text:
                raise compliance.SkillError(f"Skill file not found: skills/{name}")
        else:
            text = compliance.skill_text(name)
    except compliance.SkillError as e:
        return str(e), 404, {"Content-Type": "text/plain; charset=utf-8"}
    if request.args.get("raw"):
        return text, 200, {"Content-Type": "text/plain; charset=utf-8"}
    tabs = [{"name": s["name"], "title": s["title"]} for s in skills]
    if learning.skill_text():
        tabs.append({"name": LEARNING_SKILL, "title": "Learning layer"})
    names = {t["name"] for t in tabs}

    def link(match: re.Match) -> str:
        label, target = match.group(1), match.group(2)
        if re.fullmatch(r"#[a-z0-9-]+", target):        # a tagged section in this file
            return f'<a class="skill-link" href="{target}">{label}</a>'
        if target in names:
            return f'<a class="skill-link" href="{url_for("view_skill", name=target)}">{label}</a>'
        if target.startswith(("https://", "http://")):
            return f'<a href="{target}" target="_blank" rel="noopener">{label}</a>'
        return match.group(0)

    def anchor(match: re.Match) -> str:
        """Give each "## Section" heading an id (GitHub style), so #section links jump to it."""
        slug = re.sub(r"[^a-z0-9 -]", "", match.group(1).lower()).strip().replace(" ", "-")
        return f'<span class="skill-anchor" id="{slug}"></span>{match.group(0)}'

    # Escape the whole file first, then turn its [label](target) links into real links.
    html = re.sub(r"\[([^\]\n]+)\]\(([^)\s]+)\)", link, str(escape(text)))
    html = re.sub(r"(?m)^## (.+)$", anchor, html)
    return render_template("skill.html", username=session["user"], name=name, skill_html=html,
                           skills=tabs)


# ---------------- Login / sign up ----------------

@app.post("/api/register")
def register():
    data = json_body()
    username, password = text_field(data, "username"), text_field(data, "password")
    error = users.validate_new_user(username, password) or users.create_user(username, password)
    if error:
        return jsonify(error=error), 400
    session.clear()
    session["user"] = username
    session["login_id"] = secrets.token_hex(8)
    return jsonify(ok=True)


@app.post("/api/login")
def login():
    data = json_body()
    username, password = text_field(data, "username"), text_field(data, "password")
    key = username.lower()
    now = time.time()
    recent = [t for t in failed_logins.get(key, []) if now - t < 300]
    if len(recent) >= 5:
        return jsonify(error="Too many failed attempts. Try again in a few minutes."), 429

    name = users.check_login(username, password)
    if not name:
        failed_logins[key] = recent + [now]
        return jsonify(error="Wrong username or password."), 401
    failed_logins.pop(key, None)
    session.clear()
    session["user"] = name
    session["login_id"] = secrets.token_hex(8)   # a fresh login: the pages start empty
    return jsonify(ok=True)


@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify(ok=True)


# ---------------- Code review ----------------

@app.post("/api/review")
@login_required
def review():
    data = json_body()
    code = data.get("code", "")
    if not code.strip():
        return jsonify(error="Paste some code first."), 400
    if len(code) > MAX_CODE_CHARS:
        return jsonify(error="That code is too long. Review one module at a time."), 400
    try:
        # "previous": the earlier review of this file and what was done about each
        # bug. With it, this is a re-review (only what's still wrong or new).
        result = reviewer.review_code(code, data.get("language", ""), data.get("filename", ""),
                                      previous=data.get("previous"))
    except reviewer.ReviewError as e:
        return jsonify(error=str(e)), 502
    return jsonify(result if isinstance(result, dict) else result.model_dump())


@app.post("/api/validate")
@login_required
def validate():
    """Check one suggested fix before the user applies it."""
    data = json_body()
    finding = data.get("finding")
    if not data.get("code") or not isinstance(finding, dict):
        return jsonify(error="Missing code or finding."), 400
    return jsonify(reviewer.validate_fix(data["code"], data.get("language", ""), finding,
                                         data.get("source", "")))


@app.post("/api/test")
@login_required
def run_test():
    """Write a test for one bug and run it on the code before and after the fix."""
    data = json_body()
    finding = data.get("finding")
    if not data.get("code") or not isinstance(finding, dict):
        return jsonify(error="Missing code or finding."), 400
    try:
        result = tester.test_finding(data["code"], data.get("language", ""), finding,
                                     data.get("source", ""))
    except reviewer.ReviewError as e:
        return jsonify(error=str(e)), 502
    return jsonify(result)


# ---------------- Learning layer (skills/learning-skill.md) ----------------

@app.get("/learning")
@login_required
def learning_page():
    """What the learning layer has learned: the fix approaches and every lesson."""
    return render_template("learning.html", username=session["user"],
                           approaches=learning.load_approaches(),
                           lessons=learning.lessons(session["user"]),
                           stats=learning.stats(session["user"]), kinds=learning.KINDS,
                           skill_text=learning.skill_text())


@app.post("/api/learning/feedback")
@login_required
def learning_feedback():
    """You explained why a finding needs no fix: remember it as a lesson."""
    data = json_body()
    finding, reason = data.get("finding"), text_field(data, "reason").strip()
    if not isinstance(finding, dict) or not reason:
        return jsonify(error="Missing finding or reason."), 400
    learning.record(session["user"], "not_needed", finding, "", reason, text_field(data, "language"))
    return jsonify(ok=True)


@app.post("/api/learning/forget")
@login_required
def learning_forget():
    """Delete one lesson, or every lesson with {"all": true}."""
    data = json_body()
    if data.get("all") is True:
        learning.forget_all(session["user"])
        return jsonify(ok=True)
    if not learning.forget(session["user"], text_field(data, "id")):
        return jsonify(error="That lesson was not found."), 404
    return jsonify(ok=True)


@app.post("/api/github/scan")
@login_required
def github_scan_repo():
    data = json_body()
    try:
        repo = github_scan.parse_repo(data.get("repo", ""))
        branch = data.get("branch", "")
        # `commit` is the exact version that was reviewed: fixes are later checked
        # against that same version, even if the repo changes in the meantime.
        if data.get("mode") == "changes":
            branch, commit, diff_text, commits = github_scan.read_recent_changes(
                repo, branch, int(data.get("commits") or 5))
            result = reviewer.review_changes(repo, diff_text)
            extra = {"commits": commits, "commit": commit}
        else:
            branch, commit, files, total = github_scan.read_repo_code(repo, branch, data.get("folder", ""))
            result = reviewer.review_repo_files(repo, files)
            # Send the files' code back too, so validating and fixing them later
            # needs no more GitHub requests (GitHub allows ~60 an hour without a token).
            extra = {"files_reviewed": list(files), "files_found": total, "commit": commit,
                     "file_contents": files}
    except (github_scan.GitHubError, reviewer.ReviewError) as e:
        return jsonify(error=str(e)), 502
    except ValueError:
        return jsonify(error="Number of commits must be a number."), 400
    return jsonify(repo=repo, branch=branch, **extra, **result.model_dump())


@app.post("/api/github/file")
@login_required
def github_file():
    """Load one file from the repo into the editor, so its fixes can be validated."""
    data = json_body()
    try:
        repo = github_scan.parse_repo(data.get("repo", ""))
        text = github_scan.read_file(repo, data.get("path", ""), data.get("branch", ""))
    except github_scan.GitHubError as e:
        return jsonify(error=str(e)), 502
    return jsonify(code=text)


# ---------------- PDF report ----------------

@app.post("/api/report")
@login_required
def download_report():
    """Build one PDF covering every file in the report and send it as a download."""
    data = json_body()
    entries = data.get("entries")
    if not isinstance(entries, list) or not entries:
        return jsonify(error="Review at least one file first, then download the report."), 400
    for entry in entries:
        for key in ("original_code", "code"):
            if len(entry.get(key) or "") > MAX_CODE_CHARS:
                entry[key] = ""
        for f in (entry.get("files") or {}).values():   # GitHub scan: one copy per file
            if isinstance(f, dict):
                for key in ("original_code", "code"):
                    if len(f.get(key) or "") > MAX_CODE_CHARS:
                        f[key] = ""
    prompts = read_prompt_log(session["user"], _since())
    try:
        pdf = report.build_pdf(entries, prompts, session["user"], APP_NAME, reviewer.ai_name())
    except Exception:
        app.logger.exception("PDF report failed")
        return jsonify(error="Could not create the PDF report."), 500

    # File name like: bug-buddy-report_2026-12-14.pdf
    name = re.sub(r"[^A-Za-z0-9]+", "-", APP_NAME).strip("-").lower() or "code-review"
    filename = f"{name}-report_{datetime.now():%Y-%m-%d}.pdf"
    return send_file(io.BytesIO(pdf), mimetype="application/pdf",
                     as_attachment=True, download_name=filename)


@app.post("/api/fixed-files")
@login_required
def download_fixed_files():
    """A zip of the repo files that have fixes applied, in the same folders as in the repo."""
    data = json_body()
    files = data.get("files")
    if not isinstance(files, dict) or not files:
        return jsonify(error="No fixed files to download."), 400
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        names = []
        for path, code in files.items():
            # Keep the repo's folders, but never allow paths like ../../ or C:\
            parts = [p for p in str(path).replace("\\", "/").split("/") if p not in ("", ".", "..")]
            if not parts or not isinstance(code, str) or len(code) > MAX_CODE_CHARS:
                continue
            name = "/".join(parts).replace(":", "_")
            z.writestr(name, code)
            names.append(name)
        z.writestr("FIXED-FILES.txt",
                   f"Fixed files from {data.get('repo') or 'the repo'} ({datetime.now():%Y-%m-%d %H:%M}).\n"
                   "Copy each file over the old one in your repo, then commit and push.\n\n"
                   + "\n".join(names) + "\n")
    repo_name = re.sub(r"[^A-Za-z0-9]+", "-", str(data.get("repo") or "repo").split("/")[-1]).strip("-") or "repo"
    buffer.seek(0)
    return send_file(buffer, mimetype="application/zip", as_attachment=True,
                     download_name=f"{repo_name}-fixed_{datetime.now():%Y-%m-%d}.zip")


@app.get("/api/prompt-log")
@login_required
def download_prompt_log():
    """The full prompt log (every prompt sent to the AI and its answer) as a text file."""
    records = read_prompt_log(session["user"], _since())
    text = report.prompt_log_markdown(records, session["user"], APP_NAME, reviewer.ai_name())
    return send_file(io.BytesIO(text.encode("utf-8")), mimetype="text/markdown",
                     as_attachment=True,
                     download_name=f"prompt-log_{datetime.now():%Y-%m-%d}.md")


if __name__ == "__main__":
    import shutil
    print(f"AI used for reviews: {reviewer.ai_name()}  (change AI in app.py)")
    if AI == "claude" and not shutil.which("claude"):
        print("Note: the `claude` command was not found. Install Claude Code's "
              "command-line version, or reviews will fail.")
    # debug=False: debug mode lets anyone who can reach the page run code.
    app.run(host="127.0.0.1", port=5000, debug=False)
