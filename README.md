# ReviewPilot

A small Flask website that uses Claude to review code, reproduce bugs with
tests, apply validated fixes, and document everything in one report.

**To rename the tool**, change `APP_NAME` near the top of `app.py`. The new name
shows on the login page, the page header, the browser tab and the PDF report.

## What it does

1. **Login page.** Sign up or log in with a username and password. Passwords are stored as hashes, never as plain text.
2. **The 10 review angles.** Every review checks the code from 10 angles, one by one:
   1. Data correctness, 2. Concurrency and transactions, 3. Storage and crash safety, 4. Distributed systems, 5. Security, 6. Resources and reliability, 7. Performance, 8. API and compatibility, 9. Tests, 10. Maintainability and docs.
   The results page and the PDF show a table with one row per angle ("Issues found", "No issues" or "Not applicable", plus what was checked), and every finding says which angle found it. The list of angles is `ANGLES` in `reviewer.py`.
3. **📑 Compliance check (skill files).** On the Paste code or GitHub page, click **📑 Compliance check**. The tool runs the skill files in `skills/` on your code and opens the results on a **new page**:
   - `skills/main-skill.md`: the **one skill file**. It explains why we wrote our own (after assessing the public "skill-code-review-full-on-uses-python" skill) and how to run the check, then has two parts: **Main rules** (MAIN-01 to MAIN-10) and **Additional standards** (13 STD rules from PEP 8, PEP 257, PEP 484, OWASP Top 10 and CWE). The Additional standards section is tagged right under the title as a clickable link ([Additional standards](skills/main-skill.md#additional-standards)): click it (in the tool at `/skills/main-skill.md`, on GitHub or in VS Code's Markdown preview) to jump to that section. Right under it, the main skill also links the **learning skill** ([Learning layer](skills/learning-skill.md)); clicking it opens that file (in the tool it opens as a second tab). It's a plain link, so the compliance check still uses only the main skill's rules.
   - The results page shows every rule in three columns (**Non-compliant / Compliant / Not applicable**), each card with its ID, which part of the skill it comes from (Main rules or Additional standards), and **where in your code** it breaks the rule, as links like `Line 26`. **Click Details or a line link** to see the review point and that code in a popup, with the lines highlighted.
   - **📑 Compliance checks** (top of every page) lists all your past checks. To read the skill file, open `/skills/main-skill.md` in the tool.
   - To add your own rules, edit `skills/main-skill.md`: each rule is a heading like `### MAIN-11 — Title` with `**Rule:**`, `**Check:**` and `**Reference:**` lines, under `## Main rules` or `## Additional standards` (a new `## Section` heading starts a new tagged part).
4. **Paste code → Review code.** Claude explains what the module does, lists its main parts, and reports defects, each with a suggested fix.
5. **For each finding:**
   - **Validate fix:** three checks: the fix fits the code; the fixed code still parses (Python always; JavaScript when Node.js is installed); a second, independent Claude review.
     - **Automatic repair:** if a check fails (for example the second review says "this only fixes half of it"), Claude rewrites the fix using that exact feedback and it is checked again, up to 3 tries in total. The card then shows the repaired fix, and the report lists each repair.
     - **Fixes in several places:** a fix can change more than one place (e.g. an import at the top plus a line in a function). The card shows "Change 1 of 2", "Change 2 of 2"...
     - **False alarms:** if the second review finds the problem can't actually happen, the finding is marked "No fix needed" with the reason (this counts as "documented why a fix is not warranted"). Click Undo if you disagree.
   - **Reproduce bug (run test):** Claude writes a small Python test. The site **runs** it on the original code (it should fail: bug reproduced) and on the fixed code (it should pass: fix verified). Python only. This really runs your code on your computer, in a temporary folder with a 20-second limit, so only use it on code you trust.
   - **Apply fix:** only appears after validation passes.
   - **Fix not needed…:** mark a false alarm or a finding not worth fixing, and write why.
   - **🔁 Re-review (round 2, 3…):** after applying fixes, click **Review code** again on the same file. Instead of starting from zero, the tool sends the earlier bug list with what was done about each bug (fixed / not needed + reason / still open). The AI checks that every fixed bug is really gone (✔ Fixed / ✘ Still there), doesn't raise "not needed" bugs again, and reports only bugs that are **Still there**, problems **Caused by a fix**, and real bugs **Missed earlier** (each finding has that label). The earlier round stays in the report, the new one is listed as "(round 2)", and the PDF shows both rounds with the fix-check table. A fix that turns out to be still there is saved as a "fix failed" lesson. **Review from scratch instead** does a normal, full review.
6. **GitHub repo page** (its own page: click "🐙 GitHub repo" at the top). Paste a repo link and review the repo's code (up to 20 files) or its recent commits. The findings are grouped into **one section per file**, and you can validate, test and apply fixes right there (the tool downloads each file's code when it first needs it). **Open in editor** shows a file, with the fixes applied so far, in this page's **own** editor ("File from the repo"), separate from the Paste code page. The tool only reads from GitHub and never changes your repo.
   - **Validate all / Apply all valid fixes:** each file section has these two buttons, and a yellow **All files** bar at the top does the same for every file at once. Validate all sends one request to the AI per fix (a few at a time). Apply all only applies fixes that passed, one at a time. If an earlier fix already changed the same lines, the later one is checked again against the new code (and repaired if needed) before it is applied.
   - **Getting the fixed code out:** each file section has **📋 Copy fixed code** (the whole fixed file, ready to paste over the old one) and **⬇ Download fixed file**. On a GitHub scan, the All files bar also has **⬇ Download all fixed files (zip)**: every fixed file, in the same folders as in the repo, to copy over the old ones and commit.
7. **🧠 Learning layer** (`skills/learning-skill.md`, the **Learning** page at the top). The tool learns from past mistakes, so you don't have to ask for a new fix again and again:
   - **Iterations:** a fix is tried with up to 3 different approaches, one after another: **ITER-1 Smallest targeted fix** → **ITER-2 Root-cause fix** → **ITER-3 Safe defensive fix**. If one fails a check (Validate fix) or still fails the bug test (Reproduce bug), the next approach is tried automatically, and it is told every reason the earlier attempts failed.
   - **Lessons:** every result is saved per user in `data/learning/<username>.jsonl`: fixes that failed (and why), fixes that worked (and with which approach), false alarms, and your "Fix not needed" reasons. Only short descriptions are saved, never your code.
   - **Using the lessons:** new reviews get the most relevant lessons as hints (avoid known mistakes; report past false alarms only if they're clearly real), repairs get lessons from similar problems, and an approach that worked for similar problems before is tried before the others.
   - The **Learning** page shows the approaches, what has been learned, and every lesson, with **Forget** (one) and **Forget all lessons**.
   - To change the approaches, edit `skills/learning-skill.md`: each is a heading like `### ITER-2 — Title` with `**Approach:**`, `**Use when:**` and `**Instructions:**` lines (the instructions are sent to the AI).
8. **Your report** (the bar at the top). Every review is added to it, and it's saved in your browser, so it survives a page reload.
   - **Download PDF report:** one PDF covering all files: overview, understanding of each file, every finding with its decision, the validation checks, the test evidence, before/after diffs, the full before and after code, and a prompt log summary.
   - **Prompt log:** a Markdown file with every prompt sent to Claude and every answer.
   - **Start new report:** clears the list (the prompt log in the new report starts from then).

## Producing the Week 1 deliverables

| Deliverable | How |
|---|---|
| Review report | **Download PDF report** |
| Before/after code | In the PDF: a diff per file, plus Appendix A with the full code before and after |
| Test evidence | Click **Reproduce bug (run test)** on the findings you fix; the PDF includes the test and its output before and after |
| Prompt log | **Prompt log** button (full), plus Appendix B in the PDF (summary) |

To meet "review at least 3 files; at least 2 validated fixes or explain why not":
review 3 files, then on at least 2 findings click **Validate fix**, **Reproduce bug**
and **Apply fix** (or use **Fix not needed…** with a reason). The report bar shows
your progress.

## Run it (no API key needed)

The site asks the Claude Code program on your computer (the `claude` command),
using the account you're logged in to Claude Code with. Usage counts against your
Claude plan. Run it on your own computer, for yourself only: if you put the
site online for other people, switch to a Claude API key.

1. Check the `claude` command works in a terminal: `claude --version`.
   If it isn't found, install Claude Code's command-line version, then run
   `claude` once and log in.
2. Then:

```bash
python -m venv .venv
.venv\Scripts\activate          # Mac/Linux: source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Open http://127.0.0.1:5000

Optional settings:
- `CLAUDE_MODEL=sonnet` (or `opus`) picks a model; otherwise Claude Code's default is used.
- `GITHUB_TOKEN` raises GitHub's limit from about 60 to 5,000 requests an hour, and lets the site read your private repos.
  Without a token, **"The code in the repo"** downloads the repo as one zip file, which does **not** count toward the 60-an-hour limit, so it keeps working even when the limit is used up. **"Recent changes"** needs GitHub's API: about 2 + (number of commits) requests per scan. The 60 an hour is shared by everyone on the same internet connection (college or office Wi-Fi, a mobile hotspot), so it can run out even if you didn't use it. Validating, applying and downloading fixes use none.
  If you see "GitHub's limit … is used up" (GitHub error 429), wait the minutes it says, or add a token:
  1. github.com → your picture → **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**.
  2. Give it a name, choose **Public repositories (read-only)** (or pick your private repos with **Contents: Read-only**), and click **Generate token**. Copy it.
  3. In the terminal where you start the site: `set GITHUB_TOKEN=your_token` (PowerShell: `$env:GITHUB_TOKEN="your_token"`; Mac/Linux: `export GITHUB_TOKEN=your_token`), then `python app.py`.
  Never put the token in your code or upload it to GitHub.

## Free option: use Ollama instead of Claude

Don't want to use your Claude plan's limit? Switch the AI to **Ollama**, a free AI
that runs on your own computer. It's free and unlimited, but its answers are
weaker than Claude's (more missed bugs and wrong fixes, which Validate fix will
catch more often). It needs a reasonably strong computer: 8 GB RAM minimum, 16 GB better.
Note: your task asks you to *use Claude*, so keep Claude for the work you hand in.

1. Download and install Ollama from https://ollama.com, then open it.
2. In a terminal, download the free model once (about 5 GB):
   ```bash
   ollama pull qwen2.5-coder:7b
   ```
   On a weaker computer, use `qwen2.5-coder:3b` instead (smaller, faster, weaker).
3. In `app.py`, change `AI = "claude"` to `AI = "ollama"`
   (and `OLLAMA_MODEL` if you pulled a different model).
4. Restart the site with `python app.py`. The label at the top of the page shows
   which AI is in use, and the report and prompt log name it too.

To go back to Claude, set `AI = "claude"` again and restart.

## Files

| File | What it does |
|---|---|
| `app.py` | The web server: pages, login, API routes, prompt log. `APP_NAME` and `AI` are set here |
| `users.py` | Saves accounts in `data/users.json` |
| `reviewer.py` | Sends prompts to the AI (Claude through the `claude` command, or Ollama): reviews, fix checks, bug tests |
| `compliance.py` | Loads the skill file and runs it on your code |
| `skills/` | The skill files: `main-skill.md` (compliance: main rules + tagged Additional standards section) and `learning-skill.md` (the learning layer's fix approaches and lesson rules) |
| `learning.py` | The learning layer: reads the fix approaches, saves lessons per user, picks the relevant ones and the order to try the approaches |
| `tester.py` | Runs a bug test on the code before and after a fix (and tries the next approach if the fix fails the test) |
| `github_scan.py` | Reads files and recent commits from GitHub |
| `report.py` | Builds the PDF report and the prompt log file |
| `templates/` | The pages (HTML): `login.html`; `base.html` (shared header + report bar); `index.html` (Paste code page); `github.html` (GitHub repo page) |
| `static/` | Page styling (CSS) and browser code (JavaScript) |

The prompt log is stored in `data/prompt_logs/<username>.jsonl`, and the learning layer's lessons in `data/learning/<username>.jsonl`.
