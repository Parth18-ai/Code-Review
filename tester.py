"""Runs a bug test twice: on the original code (it should FAIL, proving the bug
is real) and on the fixed code (it should PASS, proving the fix works).

Learning layer: if the bug is reproduced but the fix doesn't make the test pass,
the next approaches from skills/learning-skill.md are tried automatically (each
one told why the earlier ones failed), and the same test is run again on each
new fix. Every result is saved as a lesson.

Note: this really runs the code on your computer. It runs in a new temporary
folder, with a time limit, and the test is told to avoid files and the network,
but only use it on code you trust.
"""
import os
import subprocess
import sys
import tempfile

import learning
import reviewer

TIME_LIMIT_SECONDS = 20
MAX_OUTPUT_CHARS = 3000


def _run(module_code: str, test_code: str) -> dict:
    """Run the test against one version of the code. Returns passed + output."""
    with tempfile.TemporaryDirectory() as folder:
        with open(os.path.join(folder, "module_under_test.py"), "w", encoding="utf-8") as f:
            f.write(module_code)
        with open(os.path.join(folder, "test_bug.py"), "w", encoding="utf-8") as f:
            f.write(test_code)
        try:
            # -E and -s: ignore Python settings from the environment and user packages.
            result = subprocess.run(
                [sys.executable, "-E", "-s", "test_bug.py"], cwd=folder,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=TIME_LIMIT_SECONDS, stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            return {"passed": False, "output": f"Stopped: the test ran longer than "
                                               f"{TIME_LIMIT_SECONDS} seconds."}
    output = (result.stdout + result.stderr).strip()
    # Hide the temporary folder's path so the output is easier to read.
    output = output.replace(folder + os.sep, "").replace(folder, "")
    if len(output) > MAX_OUTPUT_CHARS:
        output = output[:MAX_OUTPUT_CHARS] + "\n... (output cut short)"
    return {"passed": result.returncode == 0, "output": output or "(no output)"}


def test_finding(code: str, language: str, finding: dict, source: str = "") -> dict:
    """Write a test for the bug, then run it before and after the fix."""
    if (language or "").lower() != "python":
        return {"available": False,
                "message": "Automatic tests only work for Python. For other languages, "
                           "test the fix by hand and write down what you did."}

    fixed_code, message, _ = reviewer.apply_edits(code, finding)
    if fixed_code is None:
        return {"available": False, "message": "Can't test: " + message}

    test = reviewer.write_bug_test(code, finding, source)  # may raise ReviewError
    if not test.can_test or not test.test_code.strip():
        return {"available": False,
                "message": "Claude couldn't write an automatic test for this bug: "
                           + (test.reason_if_not or "no reason given")}

    before = _run(code, test.test_code)
    after = _run(fixed_code, test.test_code)
    reproduced = not before["passed"]
    fixed = after["passed"]
    improved, fix = [], None

    if reproduced and fixed:
        reviewer._remember("test_worked", finding, "", "The fix made the bug test pass.", language)
    elif reproduced:
        reviewer._remember("test_failed", finding, "", "The bug test still failed after the fix.", language)
        after, fix, improved = _repair(code, language, finding, source, test.test_code, after)
        fixed = after["passed"]

    if reproduced and fixed and improved:
        verdict = (f"Bug reproduced. The first fix didn't make the test pass, so the learning layer "
                   f"tried the “{improved[-1]['approach']}” approach, and the test now passes.")
    elif reproduced and fixed:
        verdict = "Bug reproduced on the original code, and the fix makes the test pass."
    elif not reproduced:
        verdict = ("The test passed on the original code, so it did NOT reproduce the bug. "
                   "Either the bug isn't real or the test is too weak; try again or test by hand.")
    elif improved:
        verdict = (f"The bug was reproduced, but the test still fails: the learning layer tried "
                   f"{len(improved) + 1} different fixes and none made the test pass.")
    else:
        verdict = "The bug was reproduced, but the test still fails after the fix: the fix doesn't work."

    return {"available": True, "explanation": test.explanation, "test_code": test.test_code,
            "before": before, "after": after, "reproduced": reproduced, "fixed": fixed,
            "success": reproduced and fixed, "verdict": verdict,
            "fix": fix, "improved": improved}


def _repair(code: str, language: str, finding: dict, source: str, test_code: str,
            after: dict) -> tuple[dict, dict | None, list[dict]]:
    """The fix didn't make the test pass: try the learning skill's other approaches,
    one after another, until the same test passes. Returns (after, fix, improved):
    the last test run, the fix that passed (or None) and notes on each attempt."""
    approaches = learning.plan(reviewer._user(), finding, language)[1:reviewer.MAX_ATTEMPTS]
    lessons = reviewer._lessons_text(finding, language)
    current = dict(finding)
    why = "The bug test still fails after the fix. Test output:\n" + after["output"][:1500]
    failures = ["First fix: the bug test still failed"]
    improved = []
    for approach in approaches:
        try:
            better = reviewer.improve_fix(code, current, why, source, approach=approach,
                                          history=failures, lessons=lessons)
        except reviewer.ReviewError:
            break
        current = dict(current, original_snippet=better.original_snippet,
                       suggested_fix=better.suggested_fix,
                       extra_edits=[e.model_dump() for e in better.extra_edits])
        note = {"approach": approach["title"], "approach_id": approach["id"], "change": better.note}
        new_code, message, exact = reviewer.apply_edits(code, current)
        if new_code is None:
            why = "The new fix could not be applied: " + message
        else:
            ok, message = reviewer.syntax_check(new_code, language)
            if ok is False:
                why = message
            else:
                after = _run(new_code, test_code)
                if after["passed"]:
                    note["result"] = "The test passes."
                    improved.append(note)
                    reviewer._remember("test_worked", finding, approach["id"], better.note, language)
                    first, *rest = exact
                    return after, {"original_snippet": first["find"], "suggested_fix": first["replace"],
                                   "extra_edits": rest}, improved
                why = "The bug test still fails with this fix. Test output:\n" + after["output"][:1500]
        note["result"] = why.splitlines()[0]
        improved.append(note)
        failures.append(f"{approach['title']}: {why.splitlines()[0]}")
        reviewer._remember("test_failed", finding, approach["id"], why, language)
    return after, None, improved
