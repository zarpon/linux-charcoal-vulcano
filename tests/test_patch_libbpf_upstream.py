from __future__ import annotations

import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("libbpf_upstream_fix", ROOT / "automation/apply-libbpf-upstream-fix.py")
fix = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fix)
OLD = '''int elf_open(const char *binary_path, struct elf_fd *elf_fd)
{
\tint fd, ret;
\tElf *elf;

\tif (elf_version(EV_CURRENT) == EV_NONE) {
\t\tpr_warn("elf: failed to init libelf for %s\\n", binary_path);
\t\treturn -LIBBPF_ERRNO__LIBELF;
\t}
\tfd = open(binary_path, O_RDONLY);
\tif (fd < 0)
\t\treturn -errno;
\telf = elf_begin(fd, ELF_C_READ_MMAP, NULL);
\telf_fd->fd = fd;
\telf_fd->elf = elf;
\treturn 0;
}
'''
INIT = "\telf_fd->elf = NULL;\n\telf_fd->fd = -1;\n\n"
CURRENT = OLD.replace("\tif (elf_version", INIT + "\tif (elf_version", 1)
# The hunk is from GitHub's official commit API; this fixture's mail envelope
# is synthetic. Its digest is never represented as the upstream raw-mail hash.
PATCH = f"From {fix.UPSTREAM_COMMIT} Mon Sep 17 00:00:00 2001\nSubject: API-diff regression fixture\n\n" + fix.CANONICAL_DIFF


class LibbpfUpstreamTests(unittest.TestCase):
    def prepare(self, root: Path, source: str = CURRENT) -> tuple[Path, Path, dict]:
        tree = root / "kernel"
        (tree / fix.SOURCE).parent.mkdir(parents=True)
        (tree / fix.SOURCE).write_text(source)
        subprocess.run(["git", "init", "-q", str(tree)], check=True)
        subprocess.run(["git", "-C", str(tree), "add", "."], check=True)
        subprocess.run(["git", "-C", str(tree), "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "fixture"], check=True)
        patch = root / "v4.patch"
        patch.write_text(PATCH)
        lock = {"kernel": {"commit": fix.git(tree, "rev-parse", "HEAD")},
                "components": {"libbpf_uninitialized": {"sha256": fix.digest(patch.read_bytes()), "upstream_commit": fix.UPSTREAM_COMMIT}}}
        return tree, patch, lock

    def test_integrated_source_preserves_every_byte_and_records_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            tree, patch, lock = self.prepare(Path(directory))
            before = (tree / fix.SOURCE).read_bytes()
            report = fix.apply_fix(tree, patch, lock)
            self.assertEqual(report["status"], "already-integrated")
            self.assertEqual((tree / fix.SOURCE).read_bytes(), before)
            self.assertEqual(report["source_sha256_before"], report["verified_files"][str(fix.SOURCE)])
            self.assertEqual(report["kernel_commit"], lock["kernel"]["commit"])
            self.assertEqual(lock["components"]["libbpf_uninitialized"]["application"], report)
            self.assertEqual(lock["components"]["libbpf_uninitialized"]["project_version"], "v4")

    def test_clean_predecessor_gets_canonical_fix_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            tree, patch, lock = self.prepare(Path(directory), OLD)
            self.assertEqual(fix.apply_fix(tree, patch, lock)["status"], "applied")
            self.assertEqual((tree / fix.SOURCE).read_text(), CURRENT)
            self.assertEqual(fix.apply_fix(tree, patch, lock)["status"], "already-integrated")

    def test_auxiliary_lock_record_is_supported_without_ambiguity(self):
        with tempfile.TemporaryDirectory() as directory:
            tree, patch, lock = self.prepare(Path(directory))
            lock['auxiliary_components'] = lock.pop('components')
            fix.apply_fix(tree, patch, lock)
            self.assertEqual(lock['auxiliary_components']['libbpf_uninitialized']['application']['status'], 'already-integrated')
            lock['components'] = json.loads(json.dumps(lock['auxiliary_components']))
            with self.assertRaisesRegex(fix.LibbpfError, 'exactly one'):
                fix.apply_fix(tree, patch, lock)

    def test_missing_or_incorrect_or_late_initialization_fails(self):
        cases = [CURRENT.replace("\telf_fd->elf = NULL;\n", ""),
                 CURRENT.replace("\telf_fd->fd = -1;\n", ""),
                 CURRENT.replace("elf_fd->fd = -1", "elf_fd->fd = 0"),
                 CURRENT.replace("elf_fd->elf = NULL", "elf_fd->elf = other"),
                 CURRENT.replace(INIT, "\tif (abort) return -1;\n" + INIT),
                 OLD.replace("\treturn 0;", INIT + "\treturn 0;")]
        for source in cases:
            with self.subTest(source=source), self.assertRaises(fix.LibbpfError):
                fix.source_state(source.encode())

    def test_comments_and_strings_do_not_count_as_initialization(self):
        for decoy in ("/* " + INIT + " */\n", 'const char *decoy = "elf_fd->elf = NULL; elf_fd->fd = -1;";\n'):
            source = CURRENT.replace(INIT, decoy)
            with self.subTest(decoy=decoy):
                try:
                    self.assertNotEqual(fix.source_state(source.encode()), "already-integrated")
                except fix.LibbpfError:
                    pass
        for source in ("/*\n" + CURRENT + "*/", json.dumps(CURRENT), "// decoy \\\n" + CURRENT):
            with self.subTest(source=source), self.assertRaises(fix.LibbpfError):
                fix.source_state(source.encode())

    def test_disabled_conditional_or_duplicate_definition_fails(self):
        for source in ("#if 0\n" + CURRENT + "#endif\n",
                       CURRENT.replace(INIT, "#if 0\n" + INIT + "#endif\n"),
                       CURRENT + CURRENT,
                       "#define elf_fd ignored\n" + CURRENT):
            with self.subTest(source=source), self.assertRaises(fix.LibbpfError):
                fix.source_state(source.encode())

    def test_legacy_suppression_is_rejected(self):
        source = CURRENT + '#if !defined(__clang__)\n#pragma GCC diagnostic ignored "-Wmaybe-uninitialized"\n#endif\n'
        with self.assertRaisesRegex(fix.LibbpfError, "obsolete"):
            fix.source_state(source.encode())

    def test_canonical_patch_allows_git_index_and_mail_trailer(self):
        text = PATCH.replace("--- a/tools", "index 123abc..456def 100644\n--- a/tools") + "-- \n2.45.2\n\n"
        self.assertEqual(fix.authenticate_patch(text.encode()), fix.digest(text.encode()))

    def test_patch_identity_is_checked_even_for_integrated_source(self):
        corruptions = [PATCH.replace(fix.UPSTREAM_COMMIT, "0" * 40, 1),
                       PATCH.replace("+\telf_fd->fd = -1;", "+\telf_fd->fd = 0;"),
                       PATCH + "diff --git a/unrelated b/unrelated\n",
                       PATCH.replace("--- a/tools/lib/bpf/elf.c", "--- a/unrelated"),
                       PATCH + "@@ -1 +1 @@\n-old\n+new\n"]
        with tempfile.TemporaryDirectory() as directory:
            tree, patch, lock = self.prepare(Path(directory))
            for content in corruptions:
                with self.subTest(content=content), self.assertRaises(fix.LibbpfError):
                    patch.write_text(content)
                    fix.apply_fix(tree, patch)
            self.assertEqual((tree / fix.SOURCE).read_text(), CURRENT)

    def test_build_lock_must_match_patch_revision_and_kernel(self):
        with tempfile.TemporaryDirectory() as directory:
            tree, patch, lock = self.prepare(Path(directory))
            for field, value in (("sha256", "0" * 64), ("upstream_commit", "0" * 40), ("commit", "v2")):
                modified = json.loads(json.dumps(lock))
                modified["components"]["libbpf_uninitialized"][field] = value
                with self.subTest(field=field), self.assertRaises(fix.LibbpfError):
                    fix.apply_fix(tree, patch, modified)
            lock["kernel"]["commit"] = "0" * 40
            with self.assertRaises(fix.LibbpfError):
                fix.apply_fix(tree, patch, lock)

    def test_failed_post_apply_validation_rolls_back_source(self):
        with tempfile.TemporaryDirectory() as directory:
            tree, patch, lock = self.prepare(Path(directory), OLD)
            with mock.patch.object(fix, "source_state", side_effect=["needs-application", fix.LibbpfError("post-apply failure")]):
                with self.assertRaisesRegex(fix.LibbpfError, "post-apply"):
                    fix.apply_fix(tree, patch, lock)
            self.assertEqual((tree / fix.SOURCE).read_text(), OLD)
            self.assertNotIn("application", lock["components"]["libbpf_uninitialized"])

    def test_report_failure_rolls_back_applied_source_and_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tree, patch, lock = self.prepare(root, OLD)
            lock_file = root / 'lock.json'
            lock_file.write_text(json.dumps(lock))
            original_lock = lock_file.read_bytes()
            result_file = root / 'result.json'
            argv = ['helper', '--source-dir', str(tree), '--patch', str(patch),
                    '--lock', str(lock_file), '--result', str(result_file)]
            with mock.patch('sys.argv', argv), mock.patch.object(fix, 'write_json', side_effect=OSError('write failed')):
                with self.assertRaisesRegex(SystemExit, 'write failed'):
                    fix.main()
            self.assertEqual((tree / fix.SOURCE).read_text(), OLD)
            self.assertEqual(lock_file.read_bytes(), original_lock)
            self.assertFalse(result_file.exists())



if __name__ == "__main__":
    unittest.main()
