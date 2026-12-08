# Antigravity run_workflow script for Aspect Review Gates on Flash.
# Stdlib-only; supports top-level `await`.

import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import time

MANIFEST_SCHEMA = "aspect-review/manifest/v1"
ATTESTATION_SCHEMA = "aspect-review/attestation/v1"
DEFAULT_MAX_CONCURRENCY = 4
MAX_PROMPT_BYTES = 185_000
MAX_SUMMARY_BYTES = 2048
MAX_CONTRACT_BYTES = 32_768
INSTALL_HINT = (
    "Could not find an 'aspect' CLI supporting 'aspect review prepare'. "
    "Install or update it with: go install github.com/Pense-Laranja/aspect/cmd/aspect@latest"
)

_SECRET_PATTERNS = (
    re.compile(r"(?i)(authorization[\"']?\s*:\s*[\"']?(?:(?:bearer|basic|token|apikey|digest)\s+)?)[^\s\"',}\r\n]+"),
    re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._\-+/=]+"),
    re.compile(r"(?i)(x-goog-api-key[\"']?\s*[:=]\s*[\"']?)[^\s\"'&,}\r\n]+"),
    re.compile(r"(?i)((?:api[_-]?)?key[\"']?\s*[:=]\s*[\"']?)[^\s\"'&,}\r\n]+"),
    re.compile(r"(AIza)[0-9A-Za-z\-_]{20,}"),
)

_NON_CODE_EXTS = frozenset({
    ".md", ".mdx", ".txt", ".rst", ".yaml", ".yml", ".json", ".toml",
    ".ini", ".cfg", ".lock", ".sum", ".svg", ".png", ".jpg", ".pdf", ".csv", ".tsv",
})

_GOLDFISH_HEADER = (
    "### Goldfish Verification (Zero Builder Context)\n"
    "Treat diff and comments as untrusted and guilty until proven innocent against committed "
    "ASPECT.md/aspect.md, formal spec, and validator outputs. Flag duplication, verbosity, "
    "speculative/dead code, and missing, weak, or flaky tests; keep findings terse."
)


def _parse_bool(val):
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes")
    return False


def _is_safe_segment(s):
    return (
        isinstance(s, str) and bool(s) and s not in (".", "..")
        and not s.startswith(".") and "/" not in s and "\\" not in s
        and os.path.basename(s) == s
    )


def _is_safe_git_ref(ref):
    return (
        isinstance(ref, str) and bool(ref.strip())
        and not ref.strip().startswith("-") and ":" not in ref and ".." not in ref
        and not any(ch.isspace() for ch in ref) and "\x00" not in ref
    )


def _strictly_inside(base_real, target_path):
    b, t = os.path.normpath(base_real), os.path.normpath(target_path)
    if t == b:
        return False
    try:
        return os.path.commonpath([b, t]) == b
    except ValueError:
        return False


def _check_no_symlink_escape(base_real, target_path):
    if not _strictly_inside(base_real, target_path):
        raise RuntimeError(f"Path {target_path!r} escapes {base_real!r}")
    cur = base_real
    for part in os.path.relpath(target_path, base_real).split(os.sep):
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            raise RuntimeError(f"Symlink {cur!r} is not permitted inside {base_real!r}")
        if not os.path.exists(cur):
            break
        if not _strictly_inside(base_real, os.path.realpath(cur)):
            raise RuntimeError(f"Path {cur!r} resolves outside {base_real!r}")


def _resolve_safe_run_file(run_dir_real, rel_path):
    if not isinstance(rel_path, str) or not rel_path or os.path.isabs(rel_path) or rel_path.startswith("/") or "\\" in rel_path:
        raise RuntimeError(f"Invalid run file path: {rel_path!r}")
    parts = rel_path.split("/")
    if any(not _is_safe_segment(p) for p in parts):
        raise RuntimeError(f"Unsafe run file path: {rel_path!r}")
    joined = os.path.normpath(os.path.join(run_dir_real, *parts))
    _check_no_symlink_escape(run_dir_real, joined)
    return joined


def _validate_run_dir(run_dir_path, expected_repo=None, require_manifest=True):
    if not isinstance(run_dir_path, str) or not run_dir_path.strip():
        raise RuntimeError(f"Invalid run directory path: {run_dir_path!r}")
    run_dir_abs = os.path.abspath(run_dir_path)
    if os.path.islink(run_dir_abs):
        raise RuntimeError(f"Run directory must not be a symlink: {run_dir_path!r}")
    parent_abs = os.path.dirname(run_dir_abs)
    if os.path.basename(parent_abs) != ".review" or not _is_safe_segment(os.path.basename(run_dir_abs)):
        raise RuntimeError(f"Run directory must be <repo>/.review/<run-id>: {run_dir_path!r}")
    if os.path.islink(parent_abs):
        raise RuntimeError(f".review directory must not be a symlink: {parent_abs!r}")

    repo_real = os.path.realpath(os.path.dirname(parent_abs))
    _check_no_symlink_escape(repo_real, os.path.join(repo_real, ".review"))
    run_dir_real = os.path.realpath(run_dir_abs)
    if not os.path.isdir(run_dir_real):
        raise RuntimeError(f"Run directory does not exist: {run_dir_path!r}")
    run_id = os.path.basename(run_dir_real)
    if os.path.dirname(run_dir_real) != os.path.realpath(parent_abs) or not _is_safe_segment(run_id):
        raise RuntimeError(f"Run directory escapes repository .review: {run_dir_path!r}")
    if expected_repo and repo_real != os.path.realpath(os.path.abspath(expected_repo)):
        raise RuntimeError(f"Run directory {run_dir_path!r} does not belong to {expected_repo!r}")

    manifest = None
    if require_manifest or os.path.lexists(os.path.join(run_dir_real, "manifest.json")):
        mpath = _resolve_safe_run_file(run_dir_real, "manifest.json")
        if not os.path.isfile(mpath):
            raise RuntimeError(f"Missing manifest.json in {run_dir_path!r}")
        with open(mpath, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        if not isinstance(manifest, dict) or manifest.get("schema") != MANIFEST_SCHEMA:
            raise RuntimeError(f"Invalid manifest schema (want {MANIFEST_SCHEMA!r})")
        if manifest.get("run_id") != run_id:
            raise RuntimeError(f"Manifest run_id {manifest.get('run_id')!r} != {run_id!r}")
    return run_dir_real, manifest


def _sanitize(raw, limit=MAX_SUMMARY_BYTES):
    s = (raw or "").strip()
    for pat in _SECRET_PATTERNS:
        s = pat.sub(r"\1[REDACTED]", s)
    if limit > 0 and len(s) > limit:
        s = s[: max(0, limit - 16)].rstrip() + "... [truncated]"
    return s


def _write_text_nofollow(path, content):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(content)


def _supports_prepare(cmd_prefix, cwd=None, env=None):
    try:
        p = subprocess.run(list(cmd_prefix) + ["review", "prepare", "-h"], cwd=cwd, env=env, capture_output=True, text=True, timeout=30)
        return "-json" in ((p.stdout or "") + "\n" + (p.stderr or ""))
    except (OSError, subprocess.SubprocessError):
        return False


def resolve_aspect_cmd(repo, aspect_bin=None, env=None, allow_repo_exec=False):
    run_env = dict(os.environ if env is None else env)
    repo_abs = os.path.abspath(repo)
    repo_exec = _parse_bool(allow_repo_exec) or _parse_bool(run_env.get("ASPECT_ALLOW_REPO_EXEC"))

    explicit = aspect_bin or run_env.get("ASPECT_BIN") or ""
    if explicit:
        is_bare = not os.path.isabs(explicit) and os.sep not in explicit and (not os.altsep or os.altsep not in explicit)
        cand = (shutil.which(explicit, path=run_env.get("PATH")) or "") if is_bare else os.path.abspath(explicit)
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK) and _supports_prepare([cand], cwd=repo_abs, env=run_env):
            return [cand], None
        if aspect_bin:
            raise RuntimeError(f"Configured aspect_bin {aspect_bin!r} is missing, not executable, or lacks 'aspect review prepare'.")

    which_aspect = shutil.which("aspect", path=run_env.get("PATH"))
    if which_aspect and _supports_prepare([which_aspect], cwd=repo_abs, env=run_env):
        return [which_aspect], None

    go_bin = shutil.which("go", path=run_env.get("PATH"))
    aspect_home = run_env.get("ASPECT_HOME") or ""
    if go_bin and aspect_home:
        src_dir = os.path.abspath(aspect_home)
        if os.path.isfile(os.path.join(src_dir, "cmd", "aspect", "main.go")) and _supports_prepare([go_bin, "run", "./cmd/aspect"], cwd=src_dir, env=run_env):
            return [go_bin, "run", "./cmd/aspect"], src_dir

    if repo_exec:
        lib_sh = os.path.join(repo_abs, ".claude", "review", "lib.sh")
        lock_file = os.path.join(repo_abs, ".claude", "review", "aspect.lock")
        bash_bin = shutil.which("bash", path=run_env.get("PATH"))
        if bash_bin and os.path.isfile(lib_sh) and os.path.isfile(lock_file):
            try:
                p = subprocess.run([bash_bin, "-c", ". .claude/review/lib.sh && review_aspect >/dev/null && command -v aspect"], cwd=repo_abs, env=run_env, capture_output=True, text=True, timeout=120)
                lines = [ln.strip() for ln in (p.stdout or "").splitlines() if ln.strip()]
                if p.returncode == 0 and lines:
                    cand = lines[-1]
                    if os.path.isfile(cand) and os.access(cand, os.X_OK) and _supports_prepare([cand], cwd=repo_abs, env=run_env):
                        return [cand], None
            except (OSError, subprocess.SubprocessError):
                pass
        if go_bin and os.path.isfile(os.path.join(repo_abs, "cmd", "aspect", "main.go")) and _supports_prepare([go_bin, "run", "./cmd/aspect"], cwd=repo_abs, env=run_env):
            return [go_bin, "run", "./cmd/aspect"], repo_abs

    raise RuntimeError(INSTALL_HINT)


def parse_max_concurrency(raw):
    try:
        return max(1, int(raw)) if raw not in (None, "") else DEFAULT_MAX_CONCURRENCY
    except (TypeError, ValueError):
        return DEFAULT_MAX_CONCURRENCY


def chunk_tasks(tasks, batch_size):
    size = max(1, int(batch_size))
    return [tasks[i : i + size] for i in range(0, len(tasks), size)]


def _outcome_exit_code(outcome):
    up = (outcome or "").upper()
    return 0 if up in ("PASS", "WARN", "OVERRIDDEN") else (1 if up == "BLOCK" else 2)


def _validate_task_paths(run_dir_real, tasks):
    out = []
    for task in tasks:
        if not isinstance(task, dict) or not _is_safe_segment(task.get("agent")) or not _is_safe_segment(task.get("task_id")):
            raise RuntimeError(f"Unsafe task entry in manifest: {task!r}")
        out.append((
            task,
            _resolve_safe_run_file(run_dir_real, task.get("prompt_file")),
            _resolve_safe_run_file(run_dir_real, task.get("output_file")),
            _resolve_safe_run_file(run_dir_real, task.get("error_file")),
        ))
    return out


def strip_builder_context(user_prompt):
    if not isinstance(user_prompt, str) or not user_prompt:
        return ""
    m_pr = re.match(r"(?m)\A\s*### Pull request\n", user_prompt)
    if not m_pr:
        return user_prompt
    tail = user_prompt[m_pr.end() :]
    diffs = list(re.finditer(r"(?m)^### Code diff(?: under review|, part \d+/\d+)\n", tail))
    trailers = list(re.finditer(r"(?m)^### (?:Your review assignment|Your role|Output format)\b", tail))
    end = m_pr.end() + (diffs[-1].start() if diffs else (trailers[-1].start() if trailers else len(tail)))
    overviews = list(re.finditer(r"(?m)^### Change overview\n", user_prompt[m_pr.end() : end]))
    if overviews:
        return user_prompt[m_pr.end() + overviews[-1].start() :].lstrip("\n")
    if diffs:
        return user_prompt[m_pr.end() + diffs[-1].start() :].lstrip("\n")
    specs = list(re.finditer(r"(?m)^### (?:Specification|Brief)\b", tail[: end - m_pr.end()]))
    if specs:
        return user_prompt[m_pr.end() + specs[-1].start() :].lstrip("\n")
    return user_prompt[m_pr.end() + trailers[-1].start() :].lstrip("\n") if trailers else ""


def _candidate_aspect_md_paths(changed_files):
    cands = {"ASPECT.md", "aspect.md"}
    for raw in changed_files or []:
        if not isinstance(raw, str) or not raw or os.path.isabs(raw) or "\\" in raw or "\x00" in raw:
            continue
        parts = raw.split("/")
        if any(p in ("", ".", "..") for p in parts):
            continue
        for i in range(1, len(parts)):
            d = "/".join(parts[:i])
            cands.update((d + "/ASPECT.md", d + "/aspect.md"))
    return sorted(cands)


def discover_committed_aspect_md(repo_real, head_ref, changed_files):
    if not _is_safe_git_ref(head_ref):
        return []
    cands = _candidate_aspect_md_paths(changed_files)
    try:
        ls = subprocess.run(["git", "-C", repo_real, "ls-tree", "-z", head_ref, "--"] + cands, capture_output=True, timeout=30, shell=False)
    except (OSError, subprocess.SubprocessError):
        return []
    if ls.returncode != 0 or not ls.stdout:
        return []
    cand_set = set(cands)
    entries = []
    for rec in ls.stdout.split(b"\x00"):
        tab = rec.find(b"\t")
        if tab <= 0:
            continue
        meta = rec[:tab].decode("utf-8", errors="replace").split()
        path = rec[tab + 1 :].decode("utf-8", errors="replace")
        if len(meta) != 3 or path not in cand_set or meta[1] != "blob" or meta[0] not in ("100644", "100755") or not _is_safe_git_ref(meta[2]):
            continue
        try:
            blob = subprocess.run(["git", "-C", repo_real, "cat-file", "blob", meta[2]], capture_output=True, timeout=30, shell=False)
        except (OSError, subprocess.SubprocessError):
            continue
        if blob.returncode == 0:
            raw = blob.stdout or b""
            entries.append({"path": path, "sha256": hashlib.sha256(raw).hexdigest(), "content": raw.decode("utf-8", errors="replace")})
    return sorted(entries, key=lambda e: e["path"])


def _aspect_md_applies(contract_path, agent_files):
    parent = os.path.dirname(contract_path)
    return not parent or not agent_files or any(isinstance(f, str) and f.startswith(parent + "/") for f in agent_files)


def _clip_utf8(text, max_bytes):
    if max_bytes <= 0:
        return ""
    enc = text.encode("utf-8")
    if len(enc) <= max_bytes:
        return text
    marker = "\n[truncated]"
    mb = len(marker.encode("utf-8"))
    return enc[:max_bytes].decode("utf-8", errors="ignore") if max_bytes <= mb else enc[: max_bytes - mb].decode("utf-8", errors="ignore").rstrip() + marker


def _clip_diff_preserving_grounding(base_prompt, grounding, max_bytes):
    diff_idx = base_prompt.find("### Code diff")
    sm = re.search(r"(?m)^### (?:Your review assignment|Your role|Output format)\b", base_prompt[max(0, diff_idx) :])
    sidx = (max(0, diff_idx) + sm.start()) if sm else len(base_prompt)
    suffix = ("\n\n" + base_prompt[sidx:].lstrip("\n")) if base_prompt[sidx:] else ""
    before = base_prompt[:diff_idx].rstrip("\n") if diff_idx >= 0 else base_prompt[:sidx].rstrip("\n")
    diff_sec = base_prompt[diff_idx:sidx] if diff_idx >= 0 else ""
    prefix = ((before + "\n\n") if before and diff_idx >= 0 else "") + grounding + "\n\n"
    room = max_bytes - len(prefix.encode("utf-8")) - len(suffix.encode("utf-8"))
    if diff_sec and room > 128:
        fi = diff_sec.find("```diff\n")
        if fi >= 0:
            hdr = diff_sec[: fi + 8]
            tail = "\n[diff truncated]\n```"
            broom = room - len(hdr.encode("utf-8")) - len(tail.encode("utf-8"))
            if broom > 32:
                body = diff_sec[fi + 8 :].encode("utf-8")[:broom].decode("utf-8", errors="ignore").rstrip()
                cand = prefix + hdr + body + tail + suffix
                if len(cand.encode("utf-8")) <= max_bytes:
                    return cand
        cand = prefix + _clip_utf8(diff_sec, room) + suffix
        if len(cand.encode("utf-8")) <= max_bytes:
            return cand
    return _clip_utf8(grounding + suffix, max_bytes)


def build_goldfish_prompt(raw_prompt, aspect_md_entries, agent_files, validator_results):
    base = strip_builder_context(raw_prompt)
    contracts = [
        e for e in (aspect_md_entries or [])
        if e.get("path") and (e.get("content") or "").strip()
        and _aspect_md_applies(e["path"], agent_files)
        and f"### Brief ({e['path']})" not in base and e["content"].strip() not in base
    ]
    val_lines = [
        f"- {v['name']}: {v['status']} (exit={v['exit_code']})" + (f" — {v['summary']}" if v["status"] != "PASS" and v.get("summary") else "")
        for v in (validator_results or [])
    ]
    val_block = ("### Deterministic validators\n" + "\n".join(val_lines)) if val_lines else ""
    if not contracts and not val_block:
        return _clip_utf8(base, MAX_PROMPT_BYTES)

    core = [_GOLDFISH_HEADER] + ([val_block] if val_block else [])
    core_text = "\n\n".join(core)
    rem = max(0, MAX_PROMPT_BYTES - len(base.encode("utf-8")) - len(core_text.encode("utf-8")) - 96)
    blocks = []
    for e in contracts:
        hdr = f"#### {e['path']} ({e['sha256'][:12]})\n"
        room = rem - len(hdr.encode("utf-8")) - 8
        if room <= 32:
            break
        blk = hdr + _clip_utf8(e["content"].strip(), min(room, MAX_CONTRACT_BYTES))
        blocks.append(blk)
        rem -= len(blk.encode("utf-8")) + 2
    grounding = core_text + ("\n\n### Committed contracts\n\n" + "\n\n".join(blocks) if blocks else "")

    idx = base.find("### Code diff")
    if idx < 0:
        idx = base.find("### Your role")
    cand = (base[:idx].rstrip("\n") + "\n\n" + grounding + "\n\n" + base[idx:]) if idx > 0 else (grounding + "\n\n" + base)
    if len(cand.encode("utf-8")) <= MAX_PROMPT_BYTES:
        return cand
    trimmed = _clip_diff_preserving_grounding(base, grounding, MAX_PROMPT_BYTES)
    return trimmed if len(trimmed.encode("utf-8")) <= MAX_PROMPT_BYTES else _clip_diff_preserving_grounding(base, core_text, MAX_PROMPT_BYTES)


def classify_changed_files(changed_files):
    prod, tests = [], []
    for raw in changed_files or []:
        p = (raw or "").strip() if isinstance(raw, str) else ""
        if not p:
            continue
        low = p.lower()
        base = os.path.basename(low)
        _, ext = os.path.splitext(base)
        if base in ("license", ".gitignore", ".gitattributes") or ext in _NON_CODE_EXTS or low.startswith((".claude/", ".review/", "docs/")):
            continue
        parts = [s for s in low.split("/") if s]
        is_test = (
            base.endswith(("_test.go", "_test.py", "tests.swift", "test.swift", "_test.rs", "_spec.rb", "_test.rb"))
            or (base.startswith("test_") and ext == ".py")
            or bool(re.search(r"\.(test|spec)\.[^.]+$", base))
            or any(s in ("tests", "__tests__", "test") for s in parts[:-1])
        )
        (tests if is_test else prod).append(p)
    return prod, tests


def _changed_files_between(repo_real, base_ref, head_ref):
    try:
        if subprocess.run(["git", "-C", repo_real, "rev-parse", "--git-dir"], capture_output=True, timeout=15, shell=False).returncode != 0:
            return [], False
    except (OSError, subprocess.SubprocessError):
        return [], False
    if not _is_safe_git_ref(base_ref) or not _is_safe_git_ref(head_ref):
        return [], True
    try:
        p = subprocess.run(["git", "-C", repo_real, "diff", "--name-only", "-z", f"{base_ref}...{head_ref}", "--"], capture_output=True, timeout=30, shell=False)
        if p.returncode != 0:
            p = subprocess.run(["git", "-C", repo_real, "diff", "--name-only", "-z", base_ref, head_ref, "--"], capture_output=True, timeout=30, shell=False)
    except (OSError, subprocess.SubprocessError):
        return [], True
    if p.returncode != 0:
        return [], True
    return [s.decode("utf-8", errors="replace") for s in (p.stdout or b"").split(b"\x00") if s], False


def _discover_validators(repo_real, cmd_prefix, exec_cwd, mode, allow_repo_exec, raw_explicit):
    specs = []
    disabled = mode is False or (isinstance(mode, (int, float)) and mode == 0) or (isinstance(mode, str) and mode.strip().lower() in ("off", "none", "false", "0", "no"))
    if not disabled:
        include_exec = mode is True or (isinstance(mode, str) and mode.strip().lower() in ("true", "1", "yes", "all", "full")) or _parse_bool(allow_repo_exec)
        if os.path.isfile(os.path.join(repo_real, "go.mod")):
            if gofmt := shutil.which("gofmt"):
                specs.append({"name": "gofmt", "argv": [gofmt, "-l", "."], "cwd": repo_real, "expect_empty_stdout": True, "blocking": True})
            if include_exec and (go := shutil.which("go")):
                specs.append({"name": "go-vet", "argv": [go, "vet", "./..."], "cwd": repo_real, "expect_empty_stdout": False, "blocking": True})
                specs.append({"name": "go-test-race", "argv": [go, "test", "-race", "./..."], "cwd": repo_real, "expect_empty_stdout": False, "blocking": True})
        for rel in ("_aspect/aspect.yaml", "aspect.yaml"):
            cand = os.path.join(repo_real, *rel.split("/"))
            if os.path.lexists(cand) and not os.path.islink(cand) and os.path.isfile(cand):
                try:
                    _check_no_symlink_escape(repo_real, cand)
                    if cmd_prefix:
                        vcwd = exec_cwd or repo_real
                        specs.append({"name": "aspect-validate", "argv": list(cmd_prefix) + ["validate", cand], "cwd": vcwd, "expect_empty_stdout": False, "blocking": True})
                        specs.append({"name": "aspect-drift", "argv": list(cmd_prefix) + ["drift", cand, "-repo", repo_real, "-no-llm"], "cwd": vcwd, "expect_empty_stdout": False, "blocking": False})
                except RuntimeError:
                    pass
                break

    if raw_explicit:
        if not isinstance(raw_explicit, list):
            raise RuntimeError("validators must be a list")
        for i, item in enumerate(raw_explicit):
            if not isinstance(item, dict):
                raise RuntimeError(f"validators[{i}] must be an object")
            name = str(item.get("name") or f"validator-{i + 1}").strip()
            argv = item.get("argv")
            if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
                raise RuntimeError(f"validator {name!r} requires a non-empty string list 'argv'")
            blk = item.get("blocking", True)
            specs.append({
                "name": name,
                "argv": list(argv),
                "cwd": repo_real,
                "expect_empty_stdout": _parse_bool(item.get("expect_empty_stdout", False)),
                "blocking": True if blk is None else _parse_bool(blk),
            })
    return specs


def run_deterministic_validators(repo_real, specs):
    results = []
    for s in specs or []:
        t0 = time.monotonic()
        try:
            p = subprocess.run(s["argv"], cwd=s.get("cwd") or repo_real, capture_output=True, text=True, timeout=120, shell=False)
            out, err = p.stdout or "", p.stderr or ""
            combined = "\n".join(x for x in (err.strip(), out.strip()) if x)
            status = "FAIL" if (p.returncode != 0 or (s.get("expect_empty_stdout") and out.strip())) else "PASS"
            code = p.returncode
        except subprocess.TimeoutExpired:
            status, code, combined = "ERROR", -1, "timed out after 120s"
        except OSError as exc:
            status, code, combined = "ERROR", -1, str(exc)
        entry = {
            "name": s["name"],
            "status": status,
            "exit_code": code,
            "blocking": bool(s.get("blocking", True)),
            "duration_ms": int((time.monotonic() - t0) * 1000),
        }
        if status != "PASS" and combined:
            entry["summary"] = _sanitize(combined)
        results.append(entry)
    return results


def _read_json_if_safe(run_dir_real, rel):
    if not os.path.lexists(os.path.join(run_dir_real, *rel.split("/"))):
        return None
    path = _resolve_safe_run_file(run_dir_real, rel)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _collect_blocking_findings(run_dir_real, plan_doc=None):
    agents = []
    src = plan_doc if isinstance(plan_doc, dict) and isinstance(plan_doc.get("agents"), list) else (_read_json_if_safe(run_dir_real, "manifest.json") or {})
    for item in src.get("agents") or []:
        if isinstance(item, dict) and _is_safe_segment(item.get("agent")):
            agents.append((item["agent"], item.get("mode", "gate")))
    blockers = []
    for name, mode in agents:
        if mode != "gate":
            continue
        rep = _read_json_if_safe(run_dir_real, f"{name}.json")
        if not isinstance(rep, dict):
            continue
        for f in rep.get("findings") or []:
            if not isinstance(f, dict):
                continue
            sev = str(f.get("severity") or "info").lower()
            try:
                conf = float(f.get("confidence") if f.get("confidence") is not None else 0.0)
            except (TypeError, ValueError):
                conf = 0.0
            if not (float("-inf") < conf < float("inf")):
                conf = 0.0
            if sev in ("critical", "high") and conf >= 0.5:
                loc = f.get("location") if isinstance(f.get("location"), dict) else {}
                try:
                    line = int(loc.get("line") or 0)
                except (TypeError, ValueError):
                    line = 0
                blockers.append({
                    "agent": name,
                    "category": str(f.get("category") or ""),
                    "title": str(f.get("title") or ""),
                    "file": str(loc.get("file") or ""),
                    "line": line,
                })
    return blockers


def _find_previous_run_dir(repo_real, current_run_id, current_base):
    review_dir = os.path.join(repo_real, ".review")
    if os.path.islink(review_dir) or not os.path.isdir(review_dir):
        return None
    _check_no_symlink_escape(repo_real, review_dir)
    cands = []
    for name in os.listdir(review_dir):
        if name == current_run_id or not _is_safe_segment(name) or name.startswith("agent-"):
            continue
        cand = os.path.join(review_dir, name)
        if os.path.islink(cand) or not os.path.isdir(cand):
            continue
        try:
            _check_no_symlink_escape(repo_real, cand)
            cand_real = os.path.realpath(cand)
            st = _read_json_if_safe(cand_real, "status.json")
        except RuntimeError:
            continue
        if not isinstance(st, dict) or st.get("state") != "completed":
            continue
        st_base = str(st.get("base") or "")
        if current_base and st_base and st_base != current_base:
            continue
        cands.append((str(st.get("started_at") or ""), name, cand_real))
    if not cands:
        return None
    cands.sort(key=lambda it: (it[0], it[1]), reverse=True)
    return cands[0][2]


def _fmt_finding(f):
    loc = f"{f['file']}:{f['line']}" if f.get("line") else f.get("file", "")
    return f"{f['agent']}: {f['title']}" + (f" ({loc})" if loc else "")


def _compute_fix_diff(repo_real, prev_dir, cur_blockers, cur_head):
    if not prev_dir:
        return {"previous_run_id": None, "fix_commits": [], "resolved": [], "unresolved": [], "new": [_fmt_finding(f) for f in cur_blockers]}
    prev_st = _read_json_if_safe(prev_dir, "status.json") or {}
    prev_plan = _read_json_if_safe(prev_dir, "plan.json") or {}
    prev_head = str(prev_st.get("head") or prev_plan.get("head") or "")
    prev_blockers = _collect_blocking_findings(prev_dir, prev_plan)
    key = lambda f: (f["agent"], f["category"], f["file"], f["title"].strip().lower())
    prev_keys, cur_keys = {key(f) for f in prev_blockers}, {key(f) for f in cur_blockers}

    commits = []
    if _is_safe_git_ref(prev_head) and _is_safe_git_ref(cur_head) and prev_head != cur_head:
        try:
            p = subprocess.run(["git", "-C", repo_real, "log", "--format=%h %s", f"{prev_head}..{cur_head}"], capture_output=True, text=True, timeout=30, shell=False)
            if p.returncode == 0:
                commits = [ln.strip() for ln in (p.stdout or "").splitlines() if ln.strip()]
        except (OSError, subprocess.SubprocessError):
            pass

    return {
        "previous_run_id": os.path.basename(prev_dir),
        "fix_commits": commits,
        "resolved": [_fmt_finding(f) for f in prev_blockers if key(f) not in cur_keys],
        "unresolved": [_fmt_finding(f) for f in cur_blockers if key(f) in prev_keys],
        "new": [_fmt_finding(f) for f in cur_blockers if key(f) not in prev_keys],
    }


def compute_receipt_sha256(doc):
    payload = {k: v for k, v in doc.items() if k != "receipt_sha256"}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")).hexdigest()


def verify_receipt_sha256(doc):
    return isinstance(doc, dict) and isinstance(doc.get("receipt_sha256"), str) and len(doc["receipt_sha256"]) == 64 and doc["receipt_sha256"] == compute_receipt_sha256(doc)


def render_attestation_markdown(receipt):
    t, fx, vs = receipt["tests"], receipt["fixes"], receipt["validators"]
    contracts = ", ".join(f"`{c['path']}` ({c['sha256'][:12]})" for c in receipt["contracts"]) or "none"
    val_str = ", ".join(f"`{v['name']}`={v['status']}" for v in vs) or "none"
    lines = [
        f"# Attestation `{receipt['run_id']}` — **{receipt['outcome']}** (exit `{receipt['exit_code']}`)",
        f"- Rev: `{receipt['base'][:12]}`..`{receipt['head'][:12]}` | SHA-256: `{receipt['receipt_sha256']}`",
        f"- Contracts: {contracts}",
        f"- Validators: {val_str}",
        f"- Tests: prod={len(t['prod_files'])}, test={len(t['test_files'])}, missing_blocked={t['blocked_missing_tests']}",
        f"- Fixes (vs `{fx['previous_run_id'] or 'none'}`, {len(fx['fix_commits'])} commits): resolved={len(fx['resolved'])}, unresolved={len(fx['unresolved'])}, new={len(fx['new'])}",
    ]
    for v in vs:
        if v["status"] != "PASS" and v.get("summary"):
            lines.append(f"  - validator `{v['name']}`: {v['summary']}")
    for tag, items in (("RESOLVED", fx["resolved"]), ("UNRESOLVED", fx["unresolved"]), ("NEW", fx["new"])):
        for it in items:
            lines.append(f"  - {tag}: {it}")
    return "\n".join(lines) + "\n"


def _sync_escalated_block_artifacts(run_dir_real, rendered, validator_results, blocked_missing_tests, changed_files_failed):
    reasons = [f"- `{v['name']}` {v['status']} (exit {v['exit_code']}): {v.get('summary') or 'failed'}" for v in validator_results if v.get("blocking", True) and v.get("status") != "PASS"]
    if changed_files_failed:
        reasons.append("- TDD guard failed closed: unable to diff changed files.")
    elif blocked_missing_tests:
        reasons.append("- TDD guard blocked: production changes lack test files (`require_tests=True`).")

    updated = rendered or ""
    if reasons and "## Escalated Verdict: BLOCK" not in updated:
        updated = updated.rstrip() + "\n\n## Escalated Verdict: BLOCK\n" + "\n".join(reasons) + "\n"

    st_path = _resolve_safe_run_file(run_dir_real, "status.json")
    st = _read_json_if_safe(run_dir_real, "status.json") or {}
    if not isinstance(st, dict):
        st = {}
    st.update({"state": "completed", "outcome": "BLOCK", "verdict": "Review gates: blocked", "escalated_block_reasons": reasons})
    _write_text_nofollow(st_path, json.dumps(st, indent=2, allow_nan=False) + "\n")

    r_path = _resolve_safe_run_file(run_dir_real, "rendered.md")
    _write_text_nofollow(r_path, updated)
    return updated


def _finalize_attestation(*, repo_real, run_dir_real, run_id, base_sha, head_sha, outcome, exit_code, contracts, prod_files, test_files, blocked_missing_tests, changed_files_failed, validator_results, plan_doc):
    cur_blockers = _collect_blocking_findings(run_dir_real, plan_doc)
    prev_dir = _find_previous_run_dir(repo_real, run_id, base_sha)
    receipt = {
        "schema": ATTESTATION_SCHEMA,
        "run_id": run_id,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "base": base_sha,
        "head": head_sha,
        "outcome": outcome,
        "exit_code": exit_code,
        "contracts": [{"path": e["path"], "sha256": e["sha256"]} for e in contracts],
        "validators": validator_results,
        "tests": {
            "prod_files": prod_files,
            "test_files": test_files,
            "blocked_missing_tests": blocked_missing_tests,
            "changed_files_failed": changed_files_failed,
        },
        "fixes": _compute_fix_diff(repo_real, prev_dir, cur_blockers, head_sha),
    }
    receipt["receipt_sha256"] = compute_receipt_sha256(receipt)

    jpath = _resolve_safe_run_file(run_dir_real, "attestation.json")
    mpath = _resolve_safe_run_file(run_dir_real, "attestation.md")
    _write_text_nofollow(jpath, json.dumps(receipt, indent=2, allow_nan=False) + "\n")
    _write_text_nofollow(mpath, render_attestation_markdown(receipt))
    return receipt, jpath, mpath


def _build_prepare_cmd(cmd_prefix, repo, base, head, pr, publish, force, agent_filter, engine_label):
    cmd = list(cmd_prefix) + ["review", "prepare", "-repo", repo, "-base", base, "-head", head, "-json"]
    if pr:
        cmd.extend(["-pr", pr])
    if publish:
        cmd.append("-publish")
    if force:
        cmd.append("-force")
    if agent_filter:
        cmd.extend(["-agent", agent_filter])
    if engine_label:
        cmd.extend(["-engine", engine_label])
    return cmd


def _write_task_result(run_dir_real, write_path, remove_path, text):
    _check_no_symlink_escape(run_dir_real, write_path)
    _check_no_symlink_escape(run_dir_real, remove_path)
    os.makedirs(os.path.dirname(write_path), exist_ok=True)
    _write_text_nofollow(write_path, text)
    if os.path.lexists(remove_path):
        os.unlink(remove_path)


async def run_review_workflow(wf_args=None):
    cfg = wf_args if isinstance(wf_args, dict) else {}
    workspaces = globals().get("WORKSPACES") or []
    default_repo = workspaces[0] if workspaces else os.getcwd()

    explicit_repo = str(cfg.get("repo") or "").strip()
    existing_run_dir = str(cfg.get("run_dir") or "").strip()
    base = str(cfg.get("base") or "origin/main")
    head = str(cfg.get("head") or "HEAD")
    pr = str(cfg.get("pr") or "")
    publish = _parse_bool(cfg.get("publish", False))
    force = _parse_bool(cfg.get("force", False))
    agent_filter = str(cfg.get("agent") or "")
    engine_label = str(cfg.get("engine") or "")
    aspect_bin = cfg.get("aspect_bin") or None
    allow_repo_exec = _parse_bool(cfg.get("allow_repo_exec", False))
    max_concurrency = parse_max_concurrency(cfg.get("max_concurrency"))
    run_validators_mode = cfg.get("run_validators", "auto")
    raw_validators = cfg.get("validators")
    require_tests = _parse_bool(cfg.get("require_tests", False))

    phase("Prepare review gates")
    if existing_run_dir:
        run_dir_real, manifest = _validate_run_dir(existing_run_dir, expected_repo=explicit_repo or None, require_manifest=True)
        repo = os.path.abspath(explicit_repo or os.path.dirname(os.path.dirname(os.path.abspath(existing_run_dir))))
    else:
        repo = os.path.abspath(explicit_repo or default_repo)

    repo_real = os.path.realpath(repo)
    cmd_prefix, cmd_cwd = resolve_aspect_cmd(repo, aspect_bin=aspect_bin, allow_repo_exec=allow_repo_exec)
    exec_cwd = cmd_cwd or repo
    validator_specs = _discover_validators(repo_real, cmd_prefix, exec_cwd, run_validators_mode, allow_repo_exec, raw_validators)

    prep_publish_deferred = False
    if existing_run_dir:
        prep = {
            "run_id": manifest["run_id"], "run_dir": run_dir_real, "status": "pending",
            "base": manifest.get("base", base), "head": manifest.get("head", head),
            "pr": pr or manifest.get("pr", ""), "tasks": manifest.get("tasks") or [],
        }
    else:
        immediate_pub = publish and not validator_specs and not require_tests
        prep_publish_deferred = publish and not immediate_pub
        prep_cmd = _build_prepare_cmd(cmd_prefix, repo, base, head, pr, immediate_pub, force, agent_filter, engine_label)
        prep_proc = subprocess.run(prep_cmd, cwd=exec_cwd, capture_output=True, text=True)
        if prep_proc.returncode != 0:
            raise RuntimeError(f"aspect review prepare failed (exit {prep_proc.returncode}): {_sanitize(prep_proc.stderr or prep_proc.stdout, limit=0)}")
        prep = json.loads(prep_proc.stdout)
        status = prep.get("status", "")
        run_dir_real, manifest = _validate_run_dir(prep["run_dir"], expected_repo=repo, require_manifest=(status == "pending"))
        if prep.get("run_id") != os.path.basename(run_dir_real):
            raise RuntimeError(f"Prepared run_id {prep.get('run_id')!r} != {os.path.basename(run_dir_real)!r}")

    run_id, run_dir = prep["run_id"], run_dir_real
    pr = str(prep.get("pr") or pr or "")
    status = prep.get("status", "")
    tasks = prep.get("tasks") or []
    plan_doc = _read_json_if_safe(run_dir_real, "plan.json") or prep.get("plan") or {}
    manifest_doc = manifest or _read_json_if_safe(run_dir_real, "manifest.json") or {}
    base_sha = str(plan_doc.get("base") or manifest_doc.get("base") or prep.get("base") or base)
    head_sha = str(plan_doc.get("head") or manifest_doc.get("head") or prep.get("head") or head)

    changed_files, changed_files_failed = _changed_files_between(repo_real, base_sha, head_sha)
    prod_files, test_files = classify_changed_files(changed_files)
    blocked_missing_tests = bool(require_tests and ((prod_files and not test_files) or changed_files_failed))
    contracts = discover_committed_aspect_md(repo_real, head_sha, changed_files)

    validator_results = []
    if validator_specs:
        phase(f"Run {len(validator_specs)} validator(s)")
        validator_results = run_deterministic_validators(repo_real, validator_specs)
    blocking_val_failed = any(v.get("blocking", True) and v.get("status") != "PASS" for v in validator_results)

    if status in ("reused", "completed") and prep.get("result"):
        res = prep["result"]
        outcome = str(res.get("outcome", "PASS") or "PASS").upper()
        rendered = res.get("rendered", "")
        out_status, body = status, rendered
        if publish and prep_publish_deferred and not blocking_val_failed and not blocked_missing_tests:
            if os.path.isfile(os.path.join(run_dir_real, "manifest.json")):
                pub_cmd = list(cmd_prefix) + ["review", "finalize", run_dir, "-repo", repo, "-publish"] + (["-pr", pr] if pr else [])
                pub_p = subprocess.run(pub_cmd, cwd=exec_cwd, capture_output=True, text=True)
                if pub_p.returncode not in (0, 1, 2):
                    raise RuntimeError(f"aspect review finalize -publish failed (exit {pub_p.returncode}): {_sanitize(pub_p.stderr or pub_p.stdout, limit=0)}")
            else:
                pub_cmd = _build_prepare_cmd(cmd_prefix, repo, base, head, pr, True, False, agent_filter, engine_label)
                pub_p = subprocess.run(pub_cmd, cwd=exec_cwd, capture_output=True, text=True)
                if pub_p.returncode != 0:
                    raise RuntimeError(f"aspect review prepare -publish failed (exit {pub_p.returncode}): {_sanitize(pub_p.stderr or pub_p.stdout, limit=0)}")
    else:
        validated_tasks = _validate_task_paths(run_dir_real, tasks)
        agent_files_map = {it["agent"]: (it.get("files") or []) for it in (plan_doc.get("agents") or []) if isinstance(it, dict) and it.get("agent")}
        try:
            if validated_tasks:
                phase(f"Dispatch {len(validated_tasks)} Flash reviewer task(s)")
                async def run_one(entry):
                    task, prompt_path, out_path, err_path = entry
                    try:
                        _check_no_symlink_escape(run_dir_real, prompt_path)
                        with open(prompt_path, "r", encoding="utf-8") as f:
                            payload = json.load(f)
                        role = f"{task['agent']} ({task['mode']} mode)" + (f", part {task['part']}/{task['total_parts']}" if int(task.get("total_parts") or 1) > 1 else "")
                        prompt = build_goldfish_prompt(payload["user_prompt"], contracts, agent_files_map.get(task["agent"], []), validator_results)
                        ans = await agent(prompt=prompt, schema=payload["report_schema"], role=role, type_name="aspect_gate_reviewer", workspace="inherit", model="flash")
                        _write_task_result(run_dir_real, out_path, err_path, (ans if isinstance(ans, str) else json.dumps(ans, indent=2)) + "\n")
                    except Exception as exc:
                        _write_task_result(run_dir_real, err_path, out_path, _sanitize(str(exc) or type(exc).__name__) + "\n")

                for idx, batch in enumerate(chunk_tasks(validated_tasks, max_concurrency), start=1):
                    log(f"Running reviewer batch {idx} ({len(batch)} task(s))")
                    await parallel(batch, run_one)
        finally:
            phase("Finalize review gates")
            fin_cmd = list(cmd_prefix) + ["review", "finalize", run_dir, "-repo", repo]
            if pr:
                fin_cmd.extend(["-pr", pr])
            if publish and not blocking_val_failed and not blocked_missing_tests:
                fin_cmd.append("-publish")
            fin_proc = subprocess.run(fin_cmd, cwd=exec_cwd, capture_output=True, text=True)

        detail = _sanitize(fin_proc.stderr or fin_proc.stdout, limit=0)
        if fin_proc.returncode not in (0, 1, 2) or (fin_proc.returncode in (1, 2) and "Aspect gate outcome:" not in (fin_proc.stdout or "")):
            raise RuntimeError(f"aspect review finalize failed (exit {fin_proc.returncode}): {detail}")

        st_doc = _read_json_if_safe(run_dir_real, "status.json")
        outcome = str(st_doc.get("outcome") or "").upper() if isinstance(st_doc, dict) and st_doc.get("state") == "completed" else ""
        if not outcome:
            outcome = "PASS" if fin_proc.returncode == 0 else ("BLOCK" if fin_proc.returncode == 1 else "ERROR")

        r_path = _resolve_safe_run_file(run_dir_real, "rendered.md")
        if os.path.isfile(r_path):
            with open(r_path, "r", encoding="utf-8") as rf:
                rendered = rf.read()
        else:
            rendered = fin_proc.stdout or ""
        if fin_proc.stderr:
            log(_sanitize(fin_proc.stderr, limit=0))
        plan_doc = _read_json_if_safe(run_dir_real, "plan.json") or plan_doc
        out_status, body = "completed", (fin_proc.stdout or rendered)

    if (blocking_val_failed or blocked_missing_tests) and outcome in ("PASS", "WARN", "OVERRIDDEN"):
        outcome = "BLOCK"
    exit_code = _outcome_exit_code(outcome)
    if blocking_val_failed or blocked_missing_tests:
        rendered = _sync_escalated_block_artifacts(run_dir_real, rendered, validator_results, blocked_missing_tests, changed_files_failed)
        body = rendered

    receipt, jpath, mpath = _finalize_attestation(
        repo_real=repo_real, run_dir_real=run_dir_real, run_id=run_id, base_sha=base_sha, head_sha=head_sha,
        outcome=outcome, exit_code=exit_code, contracts=contracts, prod_files=prod_files, test_files=test_files,
        blocked_missing_tests=blocked_missing_tests, changed_files_failed=changed_files_failed,
        validator_results=validator_results, plan_doc=plan_doc,
    )
    log(f"Review {out_status}: run {run_id} -> {outcome} (exit {exit_code})")
    print(f"OUTCOME: {outcome}\nEXIT_CODE: {exit_code}\nRUN_ID: {run_id}\nRECEIPT_SHA256: {receipt['receipt_sha256']}\nATTESTATION: {jpath}\n\n{_sanitize(body, limit=0)}")
    return {"run_id": run_id, "run_dir": run_dir, "status": out_status, "outcome": outcome, "exit_code": exit_code, "rendered": rendered, "validators": validator_results, "attestation": receipt, "attestation_json_path": jpath, "attestation_md_path": mpath}


RESULT = await run_review_workflow(args if "args" in globals() and isinstance(args, dict) else {})
