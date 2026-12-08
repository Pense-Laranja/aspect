---
name: aspect-development
description: "Executes the Aspect development lifecycle under the Elephant & Goldfish principle: TDD-first deterministic tests, radical YAGNI minimalism, zero-builder-context verification grounded in ASPECT.md and deterministic validators, and short SHA-256 attestation receipts."
---

# Aspect Development Workflow (Elephant & Goldfish TDD + YAGNI)

1. **Elephant — Architecture & Blueprint (`aspect_architect`, `aspect_designer`)**: Define minimal module boundaries, `ASPECT.md`/`_aspect/` contracts, invariants, and target files. Apply **radical YAGNI**—build only what is required now.
2. **Elephant — TDD Red (`aspect_test_designer`, `aspect_coder`)**: Write failing **deterministic** tests **first** (no `time.Sleep`, no network, no wall-clock/RNG flakiness) and capture the Red failure baseline.
3. **Elephant — TDD Green & Refactor (`aspect_coder`)**: Write the minimal code to pass, delete dead/speculative code, and run:
   ```bash
   gofmt -l . && go vet ./... && go test -race ./...
   go run ./cmd/aspect validate _aspect/aspect.yaml  # if spec exists
   ```
4. **Elephant — Conformance Audit (`aspect_plan_director`)**: Verify plan adherence, tests-first coverage, deterministic execution, and zero stubs/TODOs.
5. **Goldfish Wall (Context Purge)**: Strip all builder plans, design rationales, and fix notes. Verifiers see **only** the diff, committed `ASPECT.md`/`aspect.md` + `_aspect/` specs, and deterministic validator results.
6. **Goldfish — Radically Adversarial Verification (`Model="flash"`)**:
   - Run `aspect-review` (`run_workflow` on `.agents/skills/aspect-review/scripts/review_workflow.py` with `run_validators=True`, `require_tests=True`).
   - Run cold Flash subagents (`test_evaluator`, `adversarial_reviewer`, `spec_keeper`, `quality_reviewer`, `security_reviewer`, `test_adequacy_reviewer`) passing only repo path, diff range, and spec paths.
7. **Remediation Loop**: For any `BLOCK` or `critical`/`high` finding, write a failing deterministic regression test first, fix the root cause, and re-run Step 6 cold.
8. **Deliver Short Summary**: Report only changed files, test/validator results, and `.review/<run-id>/attestation.md` (`receipt_sha256`).
