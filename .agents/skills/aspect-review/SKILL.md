---
name: aspect-review
description: "Run Aspect review gates in Antigravity under the Elephant & Goldfish principle on Flash credits via run_workflow, without GEMINI_API_KEY. Enforces zero builder context, committed ASPECT.md/aspect.md grounding, deterministic validators, radical adversarial + YAGNI review, and SHA-256 attestation receipts."
---

# Aspect Review Gates (Goldfish Flash Workflow)

Runs `.claude/review/gates.yaml` on Antigravity `flash` credits with zero builder context:
1. **Prepare**: `aspect review prepare -json` resolves diffs, committed spec excerpts, and cache/carry into `.review/<run-id>/`.
2. **Ground & Validate**: Reads committed non-symlink `ASPECT.md`/`aspect.md` from `head`, runs deterministic validators (`run_validators` / `validators`), and classifies prod vs test changes (`require_tests`).
3. **Dispatch (Goldfish Wall)**: Strips `### Pull request` narrative, attaches `ASPECT.md`/`aspect.md` + validator telemetry (`<= 185,000` bytes), and runs `aspect_gate_reviewer` on `flash` in parallel batches.
4. **Finalize & Attest**: Runs `aspect review finalize`, fails closed (`BLOCK`, exit `1`) on failed blocking validators or missing prod tests without publishing `PASS`, and writes short `attestation.json` + `attestation.md` with `receipt_sha256`.

## Usage

```python
run_workflow(
    ScriptPath="/path/to/.agents/skills/aspect-review/scripts/review_workflow.py",
    Description="Run Goldfish Aspect review gates on Flash",
    Args={"repo": "/abs/path/to/repo", "base": "origin/main", "head": "HEAD", "run_validators": True, "require_tests": True},
)
```

### Supported `Args`

| Key | Default | Description |
|---|---|---|
| `repo` | `WORKSPACES[0]` / `cwd` | Repository root with `.claude/review/gates.yaml`. |
| `base` / `head` | `"origin/main"` / `"HEAD"` | Diff range (`merge-base(base, head)..head`). |
| `pr` / `publish` | `""` / `false` | PR override and deferred sticky PR comment publishing. |
| `force` / `agent` | `false` / `""` | Bypass cache/carry, or run one isolated agent (`.review/agent-<ts>`). |
| `engine` / `max_concurrency` | `""` / `4` | Engine label override; concurrent Flash batch size (`>= 1`). |
| `aspect_bin` / `allow_repo_exec` | `""` / `false` | Explicit CLI path; opt-in repo-local CLI and code validators in `"auto"`. |
| `run_dir` | `""` | Existing `.review/<run-id>` directory to dispatch and finalize. |
| `run_validators` | `"auto"` | `"auto"` (`gofmt`, `aspect validate/drift`), `true` (+ `go vet`, `go test -race`), or `false`/`"off"`. |
| `validators` | `[]` | Explicit `{"name", "argv", "expect_empty_stdout", "blocking"}` checks (`shell=False`). |
| `require_tests` | `false` | Escalates to `BLOCK` (exit `1`) if production files change without test files. |

## Merge Rules

- **`PASS` / `WARN` / `OVERRIDDEN` (`EXIT_CODE: 0`)**: Cleared; cite `RUN_ID`, `RECEIPT_SHA256`, and `attestation.md`.
- **`BLOCK` (`EXIT_CODE: 1`)**: Fix blocking findings (`file:line`), failed validators, or missing tests with deterministic regression tests first, then re-run.
- **`ERROR` (`EXIT_CODE: 2`)**: Non-passing; inspect `<run-dir>/*.error.txt` and re-run.
