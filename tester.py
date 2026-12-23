"""Runs a bug test twice: on the original code (it should FAIL, proving the bug
is real) and on the fixed code (it should PASS, proving the fix works).

Note: this really runs the code on your computer. It runs in a new temporary
folder, with a time limit, and the test is told to avoid files and the network,
but only use it on code you trust.
"""
import os
import subprocess
import sys
import tempfile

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

    if reproduced and fixed:
        verdict = "Bug reproduced on the original code, and the fix makes the test pass."
    elif not reproduced:
        verdict = ("The test passed on the original code, so it did NOT reproduce the bug. "
                   "Either the bug isn't real or the test is too weak; try again or test by hand.")
    else:
        verdict = "The bug was reproduced, but the test still fails after the fix: the fix doesn't work."

    return {"available": True, "explanation": test.explanation, "test_code": test.test_code,
            "before": before, "after": after, "reproduced": reproduced, "fixed": fixed,
            "success": reproduced and fixed, "verdict": verdict}
