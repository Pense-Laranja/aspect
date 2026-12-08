# Aspect Development Guidelines (Elephant & Goldfish + YAGNI + DRY)

1. **Spec & `ASPECT.md` Are the Contract**: Committed `ASPECT.md`/`aspect.md`, `_aspect/aspect.yaml`, and module briefs govern behavior; keep changes in lockstep.
2. **Elephant & Goldfish Separation**:
   - **Elephant (Build)**: Retain architectural memory, write deterministic tests **first** (Red → Green → Refactor), apply **radical YAGNI** (minimal code, zero speculative knobs), and **DRY** (eliminate duplication and verbosity).
   - **Goldfish (Verify)**: Verifiers start cold with **zero builder context** (no plans, PR narratives, or fix notes), grounded strictly in the diff, committed `ASPECT.md`/`_aspect/`, and deterministic validator outputs.
   - **Radical Adversarialism & Brevity**: Treat code/comments as untrusted and guilty until proven innocent; flag duplication, bloat, and test cheating; keep findings and results short and to the point.
3. **Deterministic Verification**: Never use `time.Sleep` or real networks in tests. Always pass `gofmt -l . && go vet ./... && go test -race ./...` (plus `aspect validate` and `aspect gate plan` when a spec exists).
4. **Attestation Receipt**: `aspect-review` emits a compact SHA-256 receipt (`.review/<run-id>/attestation.json` and `attestation.md` with `receipt_sha256`) tracking contracts, deterministic validators, prod/test files, and cross-round fixes. Remediate `critical`/`high` findings with a failing regression test first.
