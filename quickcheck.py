"""Free quick check: finds common mistakes WITHOUT any AI.

It uses two free tools that run on your own computer:
- pylint: finds bugs and risky code (e.g. a shared default list, a bare `except:`).
- bandit: finds security problems (e.g. SQL injection, eval, hard-coded passwords).

They are instant and use none of your Claude limit, but they only give short
warnings: no plain-English explanation and no suggested fix. Use them as a
first pass, then use "Review code" for the bugs that matter.
"""
import json
import os
import subprocess
import sys
import tempfile

TIME_LIMIT_SECONDS = 60

# pylint: skip style ("C") and refactoring ("R") messages, which are about how the
# code looks, not about bugs. But keep "file opened without `with`" (R1732).
PYLINT_ARGS = ["--output-format=json", "--score=n", "--disable=C,R",
               "--enable=consider-using-with"]

PYLINT_SEVERITY = {"fatal": "high", "error": "high", "warning": "medium",
                   "refactor": "low", "convention": "low", "info": "low"}


def _run(args: list[str], folder: str) -> str:
    result = subprocess.run([sys.executable, "-m", *args], capture_output=True, text=True,
                            encoding="utf-8", timeout=TIME_LIMIT_SECONDS, cwd=folder,
                            stdin=subprocess.DEVNULL)
    return result.stdout


def _pylint(path: str, folder: str) -> list[dict]:
    issues = []
    for m in json.loads(_run(["pylint", *PYLINT_ARGS, path], folder) or "[]"):
        issues.append({"tool": "pylint", "line": m.get("line") or 0,
                       "severity": PYLINT_SEVERITY.get(m.get("type"), "low"),
                       "code": f'{m.get("message-id")} {m.get("symbol")}',
                       "message": m.get("message", "")})
    return issues


def _bandit(path: str, folder: str) -> list[dict]:
    data = json.loads(_run(["bandit", "-f", "json", "-q", path], folder) or "{}")
    issues = []
    for r in data.get("results", []):
        issues.append({"tool": "bandit", "line": r.get("line_number") or 0,
                       "severity": (r.get("issue_severity") or "low").lower(),
                       "code": f'{r.get("test_id")} {r.get("test_name")}',
                       "message": r.get("issue_text", "")})
    return issues


def quick_check(code: str, language: str) -> dict:
    """Run pylint and bandit on the code. Returns the list of warnings."""
    if (language or "").lower() != "python":
        return {"available": False,
                "message": "The free quick check only works for Python code."}

    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "code_to_check.py")
        with open(path, "w", encoding="utf-8") as f:
            f.write(code)
        try:
            issues = _pylint(path, folder) + _bandit(path, folder)
        except subprocess.TimeoutExpired:
            return {"available": False, "message": "The quick check took too long."}
        except (json.JSONDecodeError, OSError) as e:
            return {"available": False,
                    "message": "The quick check couldn't run. Did you run "
                               f"`pip install -r requirements.txt`? ({e})"}

    order = {"high": 0, "medium": 1, "low": 2}
    issues.sort(key=lambda i: (i["line"], order.get(i["severity"], 3)))
    return {"available": True, "issues": issues}
