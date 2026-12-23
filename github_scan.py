"""Reads code and recent commits from a public GitHub repository.

Reading the code: without a token, the whole repo is downloaded as ONE zip file
(like the green "Code -> Download ZIP" button), and single files come from
raw.githubusercontent.com. Neither counts toward GitHub's 60-requests-an-hour
API limit, so scanning code works even when that limit is used up.

Reading recent commits needs GitHub's API (about 60 requests an hour per
internet connection without a token). Set GITHUB_TOKEN (a personal access
token) to raise that to 5,000 an hour and to read private repos.
"""
import io
import os
import re
import time
import zipfile

import requests
from urllib.parse import quote

API = "https://api.github.com"
RAW = "https://raw.githubusercontent.com"
CODELOAD = "https://codeload.github.com"

CODE_EXTENSIONS = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".go", ".rb", ".php", ".cs",
    ".c", ".h", ".cpp", ".hpp", ".rs", ".kt", ".swift", ".scala", ".sh", ".sql",
}
SKIP_FOLDERS = ("node_modules/", "vendor/", "dist/", "build/", ".venv/", "venv/",
                "__pycache__/", "migrations/", ".git/")

MAX_FILES = 20             # most files we send in one review
MAX_FILE_BYTES = 40_000    # skip files bigger than this
MAX_TOTAL_BYTES = 300_000  # stop adding files after this much code
MAX_DIFF_CHARS = 150_000   # stop adding commit diffs after this much text


class GitHubError(Exception):
    """A problem we can show to the user as a friendly message."""


def parse_repo(url_or_name: str) -> str:
    """Turn 'https://github.com/owner/repo' or 'owner/repo' into 'owner/repo'."""
    text = (url_or_name or "").strip()
    link = re.match(r"(?:https?://)?(?:www\.)?github\.com/", text, re.IGNORECASE)
    if link:
        text = text[link.end():]
    parts = [p for p in text.split("/") if p]
    # A link may go on after owner/repo (e.g. /tree/main or /blob/main/app.py):
    # only the first two parts name the repo. Plain text must be just owner/repo.
    if len(parts) < 2 or (not link and len(parts) > 2):
        raise GitHubError("Enter a repo like https://github.com/owner/repo or owner/repo")
    owner, repo = parts[0], parts[1].removesuffix(".git")
    if not (re.fullmatch(r"[\w.-]+", owner) and re.fullmatch(r"[\w.-]+", repo)):
        raise GitHubError("Enter a repo like https://github.com/owner/repo or owner/repo")
    return f"{owner}/{repo}"


def _rate_limit_message(r, has_token: bool) -> str:
    """A friendly 'too many requests' message that says how long to wait."""
    wait = None
    if (r.headers.get("Retry-After") or "").isdigit():
        wait = int(r.headers["Retry-After"])
    elif (r.headers.get("X-RateLimit-Reset") or "").isdigit():
        wait = int(r.headers["X-RateLimit-Reset"]) - int(time.time())
    when = (f"Try again in about {max(1, round(wait / 60))} minute(s)" if wait and wait > 0
            else "Try again in a few minutes")
    if has_token:
        return f"GitHub says too many requests (even with your token). {when}."
    return (f"GitHub's limit for reading commits without a token is used up (about 60 requests "
            f"an hour, shared by everyone on your internet connection). {when}, or choose "
            f"\"The code in the repo\" (it doesn't use this limit), or set GITHUB_TOKEN to get "
            f"5,000 an hour (see README).")


def _get(path: str, accept: str = "application/vnd.github+json", **params):
    headers = {"Accept": accept}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        r = requests.get(API + path, headers=headers, params=params, timeout=20)
    except requests.RequestException:
        raise GitHubError("Could not reach GitHub. Check your internet connection.")
    if r.status_code == 404:
        raise GitHubError("Repository, branch or file not found (or it is private).")
    if r.status_code == 429 or (r.status_code == 403 and r.headers.get("X-RateLimit-Remaining") == "0"):
        raise GitHubError(_rate_limit_message(r, bool(token)))
    if not r.ok:
        raise GitHubError(f"GitHub error {r.status_code}.")
    return r


def _branch(repo: str, branch: str) -> str:
    return branch.strip() or _get(f"/repos/{repo}").json()["default_branch"]


def _head_commit(repo: str, branch: str) -> str:
    """The exact commit the branch points to right now (its full SHA)."""
    return _get(f"/repos/{repo}/commits/{quote(branch, safe='')}").json()["sha"]


def _wanted(path: str, size: int, folder: str) -> bool:
    """Is this a code file we are willing to read?"""
    if size > MAX_FILE_BYTES:
        return False
    if folder and not path.startswith(folder + "/"):
        return False
    if any(f"/{skip}" in f"/{path}" for skip in SKIP_FOLDERS):
        return False
    return os.path.splitext(path)[1].lower() in CODE_EXTENSIONS


def _download(url: str, what: str):
    """Download from GitHub's file servers (not the rate-limited API)."""
    try:
        r = requests.get(url, timeout=60)
    except requests.RequestException:
        raise GitHubError("Could not reach GitHub. Check your internet connection.")
    if r.status_code == 404:
        raise GitHubError(f"{what} not found. Check the link and branch. Private repos "
                          "need GITHUB_TOKEN (see README).")
    if r.status_code == 429:
        raise GitHubError("GitHub says too many downloads right now. Try again in a few minutes.")
    if not r.ok:
        raise GitHubError(f"GitHub error {r.status_code}.")
    return r


def _read_zip(repo: str, branch: str, folder: str) -> tuple[str, str, dict[str, str], int]:
    """Download the repo as one zip and read its code files from it.
    Returns (branch, commit, {path: text}, total_files_found)."""
    ref = f"refs/heads/{quote(branch)}" if branch else "HEAD"
    r = _download(f"{CODELOAD}/{repo}/zip/{ref}", "Repository or branch")
    try:
        archive = zipfile.ZipFile(io.BytesIO(r.content))
    except zipfile.BadZipFile:
        raise GitHubError("GitHub sent something that isn't a zip file. Try again.")
    # GitHub writes the exact commit id into the zip, so fixes are checked
    # against this version even if the repo changes later.
    comment = archive.comment.decode("ascii", "ignore").strip()
    commit = comment if re.fullmatch(r"[0-9a-f]{40}", comment) else ""
    found = []
    for info in archive.infolist():
        if info.is_dir() or "/" not in info.filename:
            continue
        path = info.filename.split("/", 1)[1]   # drop the "repo-branch/" folder
        if _wanted(path, info.file_size, folder):
            found.append((path, info))
    if not found:
        raise GitHubError("No code files found (check the branch and folder).")
    found.sort(key=lambda x: x[0])
    contents, total = {}, 0
    for path, info in found:
        if len(contents) >= MAX_FILES or total + info.file_size > MAX_TOTAL_BYTES:
            break
        contents[path] = archive.read(info).decode("utf-8", "replace")
        total += info.file_size
    return branch or "HEAD", commit, contents, len(found)


def list_code_files(repo: str, branch: str = "", folder: str = "") -> tuple[str, str, list[dict]]:
    """Return (branch, commit, files) where files are code files we are willing to read.
    Everything is read from that one commit, so later changes to the repo don't mix in."""
    branch = _branch(repo, branch)
    commit = _head_commit(repo, branch)
    tree = _get(f"/repos/{repo}/git/trees/{commit}", recursive="1").json()
    folder = folder.strip().strip("/")
    files = []
    for item in tree.get("tree", []):
        if item["type"] == "blob" and _wanted(item["path"], item.get("size", 0), folder):
            files.append({"path": item["path"], "size": item.get("size", 0)})
    return branch, commit, files


def read_file(repo: str, path: str, branch: str) -> str:
    if not os.environ.get("GITHUB_TOKEN"):
        # No token: use GitHub's file server, which isn't part of the API limit.
        r = _download(f"{RAW}/{repo}/{quote(branch or 'HEAD')}/{quote(path)}", "File")
        r.encoding = "utf-8"
        return r.text
    # The "raw" Accept header makes GitHub send the file's text directly.
    return _get(f"/repos/{repo}/contents/{quote(path)}", accept="application/vnd.github.raw", ref=branch).text


def read_repo_code(repo: str, branch: str = "", folder: str = "") -> tuple[str, str, dict[str, str], int]:
    """Read up to MAX_FILES code files.
    Returns (branch, commit, {path: text}, total_files_found)."""
    if not os.environ.get("GITHUB_TOKEN"):
        return _read_zip(repo, branch.strip(), folder.strip().strip("/"))
    branch, commit, files = list_code_files(repo, branch, folder)
    if not files:
        raise GitHubError("No code files found (check the branch and folder).")
    contents, total = {}, 0
    for f in files:
        if len(contents) >= MAX_FILES or total + f["size"] > MAX_TOTAL_BYTES:
            break
        contents[f["path"]] = read_file(repo, f["path"], commit)
        total += f["size"]
    return branch, commit, contents, len(files)


def read_recent_changes(repo: str, branch: str = "", count: int = 5) -> tuple[str, str, str, list[dict]]:
    """Return (branch, newest commit's SHA, text of the last `count` commits with diffs, commit list)."""
    branch = _branch(repo, branch)
    commits = _get(f"/repos/{repo}/commits", sha=branch, per_page=max(1, min(count, 10))).json()
    if not commits:
        raise GitHubError("This branch has no commits.")
    chunks, summary, size = [], [], 0
    for c in commits:
        detail = _get(f"/repos/{repo}/commits/{c['sha']}").json()
        title = detail["commit"]["message"].splitlines()[0]
        summary.append({"sha": c["sha"][:7], "title": title,
                        "author": detail["commit"]["author"]["name"],
                        "date": detail["commit"]["author"]["date"]})
        chunk = [f"\n##### COMMIT {c['sha'][:7]}: {title}"]
        for f in detail.get("files", []):
            patch = f.get("patch")  # GitHub leaves this out for binary/huge files
            chunk.append(f"--- {f['filename']} ({f['status']})\n{patch or '(diff not available)'}")
        text = "\n".join(chunk)
        if size + len(text) > MAX_DIFF_CHARS:
            chunks.append("\n(older commits left out: too much text)")
            break
        chunks.append(text)
        size += len(text)
    return branch, commits[0]["sha"], "\n".join(chunks), summary
