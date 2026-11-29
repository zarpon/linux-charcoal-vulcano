#!/usr/bin/env python3
"""Validate or apply the upstream libbpf v4 fix, preserving integrated source."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path

UPSTREAM_COMMIT = "fab45b962749184e1a1a57c7c583782b78fad539"
UPSTREAM_URL = f"https://github.com/torvalds/linux/commit/{UPSTREAM_COMMIT}.patch"
SOURCE = Path("tools/lib/bpf/elf.c")
# Exact diff returned by the official commit API. Mail headers and Git's index
# line are not part of this identity; the downloaded mail's full hash is logged.
CANONICAL_DIFF = '''diff --git a/tools/lib/bpf/elf.c b/tools/lib/bpf/elf.c
--- a/tools/lib/bpf/elf.c
+++ b/tools/lib/bpf/elf.c
@@ -28,6 +28,9 @@ int elf_open(const char *binary_path, struct elf_fd *elf_fd)
 \tint fd, ret;
 \tElf *elf;
\x20
+\telf_fd->elf = NULL;
+\telf_fd->fd = -1;
+
 \tif (elf_version(EV_CURRENT) == EV_NONE) {
 \t\tpr_warn("elf: failed to init libelf for %s\\n", binary_path);
 \t\treturn -LIBBPF_ERRNO__LIBELF;
'''
CANONICAL_DIFF_SHA256 = "3676dd809e3bf1bc574af16883daf3f683e008b149e65478b0f6bf59e7e35234"


class LibbpfError(RuntimeError):
    pass


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def authenticate_patch(data: bytes) -> str:
    text = data.decode("utf-8")
    if not text.startswith(f"From {UPSTREAM_COMMIT} ") or "\r" in text or "\0" in text:
        raise LibbpfError("libbpf patch is not the canonical upstream v4 commit")
    if digest(CANONICAL_DIFF.encode()) != CANONICAL_DIFF_SHA256:
        raise LibbpfError("embedded upstream diff identity is inconsistent")
    markers = list(re.finditer(r"^diff --git ", text, re.MULTILINE))
    if len(markers) != 1:
        raise LibbpfError("libbpf v4 must change exactly one file")
    prelude, diff = text[:markers[0].start()], text[markers[0].start():]
    if re.search(r"^(?:--- (?:a/|/dev/null)|\+\+\+ (?:b/|/dev/null)|@@|GIT binary patch)", prelude, re.MULTILINE):
        raise LibbpfError("unexpected diff before the upstream libbpf patch")
    diff = re.sub(r"^index [0-9a-f]+\.\.[0-9a-f]+ 100644\n", "", diff, count=1, flags=re.MULTILINE)
    if not diff.startswith(CANONICAL_DIFF):
        raise LibbpfError("libbpf patch differs from the authenticated upstream v4 diff")
    tail = diff[len(CANONICAL_DIFF):]
    if tail.strip() and not re.fullmatch(r"\n?-- \n[^\n]*\n*", tail):
        raise LibbpfError("unexpected changes after the upstream libbpf v4 hunk")
    return digest(data)


def mask_noncode(text: str) -> str:
    """Keep offsets/newlines while excluding C comments and quoted literals."""
    out = list(text)
    pos = 0
    while pos < len(text):
        start = pos
        if text.startswith("//", pos):
            end = text.find("\n", pos)
            pos = len(text) if end < 0 else end
        elif text.startswith("/*", pos):
            end = text.find("*/", pos + 2)
            if end < 0:
                raise LibbpfError("unterminated C comment")
            pos = end + 2
        elif text[pos] in "\"'":
            quote = text[pos]
            pos += 1
            while pos < len(text):
                if text[pos] == "\\":
                    pos += 2
                elif text[pos] == quote:
                    pos += 1
                    break
                elif text[pos] == "\n":
                    raise LibbpfError("unterminated C literal")
                else:
                    pos += 1
            else:
                raise LibbpfError("unterminated C literal")
        else:
            pos += 1
            continue
        for index in range(start, min(pos, len(text))):
            if text[index] != "\n":
                out[index] = " "
    return "".join(out)


def source_state(data: bytes) -> str:
    text = data.decode("utf-8")
    if "\\\n" in text or "\r" in text:
        raise LibbpfError("unreviewed C line splicing in libbpf source")
    code = mask_noncode(text)
    # A stale suppression must never be mistaken for the replacement fix.
    for match in re.finditer(r'^\s*#\s*pragma\s+GCC\s+diagnostic\s+ignored\s+"-Wmaybe-uninitialized"', text, re.MULTILINE):
        if "#" in code[match.start():match.end()]:
            raise LibbpfError("obsolete libbpf warning suppression is present; use clean upstream source")
    signature = r"\bint\s+elf_open\s*\(\s*const\s+char\s*\*\s*binary_path\s*,\s*struct\s+elf_fd\s*\*\s*elf_fd\s*\)\s*\{"
    matches = list(re.finditer(signature, code))
    if len(matches) != 1:
        raise LibbpfError("expected one unambiguous upstream elf_open definition")
    match = matches[0]
    depth = 0
    for directive in re.finditer(r"^\s*#\s*(\w+)([^\n]*)", code[:match.start()], re.MULTILINE):
        word, rest = directive.groups()
        if word in {"if", "ifdef", "ifndef"}:
            depth += 1
        elif word == "endif":
            depth -= 1
        elif word in {"define", "undef"} and re.match(r"\s*(?:elf_open|elf_fd|elf|fd|NULL|Elf|int|if|elf_version|EV_CURRENT|EV_NONE)\b", rest):
            raise LibbpfError("macro changes the reviewed elf_open semantics")
        if depth < 0:
            raise LibbpfError("unbalanced preprocessor condition")
    if depth:
        raise LibbpfError("elf_open is conditionally compiled; review is required")
    start = match.end()
    braces = 1
    end = start
    while end < len(code) and braces:
        braces += (code[end] == "{") - (code[end] == "}")
        end += 1
    if braces:
        raise LibbpfError("elf_open has an incomplete body")
    body = code[start:end - 1]
    if "#" in body or "\\\n" in body:
        raise LibbpfError("elf_open contains unreviewed preprocessor structure")
    compact = re.sub(r"\s+", "", body)
    declarations = "intfd,ret;Elf*elf;"
    guard = "if(elf_version(EV_CURRENT)==EV_NONE){"
    initialization = "elf_fd->elf=NULL;elf_fd->fd=-1;"
    if compact.startswith(declarations + initialization + guard):
        return "already-integrated"
    if compact.startswith(declarations + guard) and not re.search(r"elf_fd->(?:elf=NULL|fd=-1);", compact):
        return "needs-application"
    raise LibbpfError("elf_open does not match the reviewed v4 initialization or its clean predecessor")


def git(tree: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(tree), *args], text=True, capture_output=True)
    if result.returncode:
        raise LibbpfError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def apply_fix(tree: Path, patch: Path, lock: dict | None = None) -> dict:
    patch_sha = authenticate_patch(patch.read_bytes())
    kernel_commit = git(tree, "rev-parse", "--verify", "HEAD^{commit}")
    if not re.fullmatch(r"[0-9a-f]{40}", kernel_commit):
        raise LibbpfError("invalid source kernel commit")
    if lock is not None:
        records = [lock[bucket]["libbpf_uninitialized"]
                   for bucket in ("components", "auxiliary_components")
                   if isinstance(lock.get(bucket), dict) and "libbpf_uninitialized" in lock[bucket]]
        if len(records) != 1 or not isinstance(records[0], dict):
            raise LibbpfError("build lock must contain exactly one libbpf component")
        component = records[0]
        if component.get("sha256") != patch_sha:
            raise LibbpfError("libbpf patch hash does not match the build lock")
        for field in ("commit", "upstream_commit"):
            if component.get(field) and component[field] != UPSTREAM_COMMIT:
                raise LibbpfError("libbpf lock points to a different upstream revision")
        if lock.get("kernel", {}).get("commit") not in (None, "", kernel_commit):
            raise LibbpfError("libbpf source kernel commit does not match the build lock")
    source = tree / SOURCE
    if source.is_symlink() or not source.is_file():
        raise LibbpfError("libbpf source must be a regular file")
    before = source.read_bytes()
    state = source_state(before)
    if state == "needs-application":
        try:
            git(tree, "apply", "--check", str(patch.resolve()))
            git(tree, "apply", str(patch.resolve()))
            if source_state(source.read_bytes()) != "already-integrated":
                raise LibbpfError("upstream libbpf fix did not establish the required initialization")
            git(tree, "diff", "--check", "--", str(SOURCE))
        except Exception:
            source.write_bytes(before)
            raise
        state = "applied"
    after = source.read_bytes()
    if state == "already-integrated" and before != after:
        raise LibbpfError("already-integrated libbpf source was unexpectedly modified")
    report = {
        "component": "libbpf_uninitialized", "status": state,
        "project_version": "v4", "upstream_commit": UPSTREAM_COMMIT,
        "upstream_url": UPSTREAM_URL, "supersedes": "v2 GCC diagnostic suppression",
        "kernel_commit": kernel_commit, "patch_sha256": patch_sha,
        "canonical_diff_sha256": CANONICAL_DIFF_SHA256,
        "source_sha256_before": digest(before),
        "verified_files": {str(SOURCE): digest(after)},
    }
    if lock is not None:
        component.update({"project_version": "v4", "latest_upstream_version": "v4",
                          "upstream_commit": UPSTREAM_COMMIT, "application": report})
    return report


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    try:
        temporary.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", type=Path, required=True)
    parser.add_argument("--patch", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument("--lock", type=Path)
    args = parser.parse_args()
    source = args.source_dir / SOURCE
    original = None
    lock_bytes = None
    try:
        if not source.is_symlink():
            original = source.read_bytes()
        lock_bytes = args.lock.read_bytes() if args.lock else None
        lock = json.loads(lock_bytes) if lock_bytes is not None else None
        report = apply_fix(args.source_dir, args.patch, lock)
        write_json(args.result, report)
        if args.lock:
            write_json(args.lock, lock)
    except (OSError, ValueError, LibbpfError) as exc:
        if original is not None and source.read_bytes() != original:
            source.write_bytes(original)
        if args.lock and lock_bytes is not None and args.lock.read_bytes() != lock_bytes:
            args.lock.write_bytes(lock_bytes)
        args.result.unlink(missing_ok=True)
        raise SystemExit(f"libbpf upstream validation failed: {exc}") from exc
    print(f"libbpf v4 {UPSTREAM_COMMIT}: {report['status']}; upstream initialization verified")


if __name__ == "__main__":
    main()
