#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import importlib.util
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "automation/audit-latest-patch-versions.py"
SPEC = importlib.util.spec_from_file_location("audit_latest_patch_versions", SCRIPT)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class LatestReleaseNativeSeriesAuditTests(unittest.TestCase):
    @staticmethod
    def candidates(version: str = "1.1") -> list[object]:
        return [
            MODULE.resolver.Candidate(
                f"patches/testing/0001-linux6.18.22-demo-{version}.patch",
                "a" * 40,
                "https://example.invalid/native.patch",
                2, (6, 18, 22), version,
            ),
            MODULE.resolver.Candidate(
                f"patches/testing/0001-linux7.3-rc1-demo-{version}.patch",
                "b" * 40,
                "https://example.invalid/foreign.patch",
                0, (7, 3), version,
            ),
        ]

    @staticmethod
    def native_record() -> dict[str, str]:
        return {
            "origin": "upstream-native",
            "selection": "latest-native-series",
            "path": "patches/testing/0001-linux6.18.22-demo-1.1.patch",
            "commit": "a" * 40,
            "project_version": "1.1",
            "latest_upstream_project_version": "1.1",
        }

    def test_latest_version_11_uses_618_variant_not_73_variant(self) -> None:
        for name in ("nap", "lru_cast", "poc_selector", "reflex"):
            with self.subTest(name=name), mock.patch.object(
                MODULE.resolver,
                "upstream_candidates",
                return_value=self.candidates(),
            ):
                self.assertEqual(
                    MODULE.audit_component(
                        name, {"name": name, "repository": "example/demo"},
                        self.native_record(), "6.18.53", None,
                    ), [],
                )

    def test_rejects_port_of_73_when_same_release_has_618_native(self) -> None:
        record = {
            **self.native_record(),
            "selection": "latest-release-adaptive-port",
            "origin": "adaptive-port",
            "path": "patches/testing/0001-linux7.3-rc1-demo-1.1.patch",
            "commit": "b" * 40,
        }
        with mock.patch.object(
            MODULE.resolver, "upstream_candidates", return_value=self.candidates(),
        ):
            failures = MODULE.audit_component(
                "demo", {"name": "demo", "repository": "example/demo"},
                record, "6.18.53", None,
            )
        self.assertTrue(any("native" in str(f).lower() for f in failures))

    def test_newer_foreign_release_requires_port_when_no_native_same_version(self) -> None:
        older_native, newer_foreign = self.candidates()
        newer_foreign = MODULE.resolver.Candidate(
            "patches/testing/0001-linux7.3-demo-1.2.patch",
            "c" * 40, "https://example.invalid/newer.patch",
            0, (7, 3), "1.2",
        )
        record = {
            "origin": "adaptive-port",
            "selection": "latest-release-adaptive-port",
            "adapter": "demo-reviewed-port",
            "path": newer_foreign.path,
            "commit": newer_foreign.sha,
            "project_version": "1.2",
            "latest_upstream_project_version": "1.2",
        }
        spec = {
            "name": "demo", "repository": "example/demo",
            "adaptive_port": "demo-reviewed-port",
        }
        with mock.patch.object(
            MODULE.resolver, "upstream_candidates",
            return_value=[older_native, newer_foreign],
        ):
            self.assertEqual(
                MODULE.audit_component("demo", spec, record, "6.18.53", None), [],
            )

    def test_old_native_cast_is_rejected_when_newer_r2_exists(self) -> None:
        native = MODULE.resolver.Candidate(
            "patches/testing/0001-linux6.18.22-lru_cast-0.12.0.patch",
            "a" * 40, "https://example.invalid/native.patch",
            2, (6, 18, 22), "0.12.0",
        )
        foreign = MODULE.resolver.Candidate(
            "patches/testing/0001-linux7.3-rc1-lru_cast-0.12.0r2.patch",
            "b" * 40, "https://example.invalid/foreign.patch",
            0, (7, 3), "0.12.0r2",
        )
        record = {
            "origin": "upstream-native",
            "selection": "latest-native-series",
            "path": native.path,
            "commit": native.sha,
            "project_version": "0.12.0",
            "latest_upstream_project_version": "0.12.0r2",
        }
        with mock.patch.object(
            MODULE.resolver, "upstream_candidates", return_value=[foreign, native],
        ):
            self.assertTrue(
                MODULE.audit_component(
                    "lru_cast", {"name": "lru_cast", "repository": "firelzrd/lru_cast"},
                    record, "6.18.53", None,
                ),
            )

    def test_missing_latest_upstream_metadata_fails_closed(self) -> None:
        record = self.native_record()
        record.pop("latest_upstream_project_version")
        with mock.patch.object(
            MODULE.resolver, "upstream_candidates", return_value=self.candidates(),
        ):
            failures = MODULE.audit_component(
                "demo", {"name": "demo", "repository": "example/demo"},
                record, "6.18.53", None,
            )
        self.assertTrue(any("latest version metadata" in f for f in failures))


class MovedKernelAgnosticSourceAuditTests(unittest.TestCase):
    data = b"--- a/net/example.c\n+++ b/net/example.c\n@@ -1 +1 @@\n-old\n+new\n"
    path = "patches/example.patch"
    old_sha = "a" * 40
    new_sha = "b" * 40
    spec = {"name": "example", "repository": "example/upstream"}

    def audit(self, current=None, old=None, *, path=None, changes=None, failure=None):
        record = {
            "origin": "upstream-kernel-agnostic",
            "selection": "latest-kernel-agnostic",
            "repository": self.spec["repository"],
            "commit": self.old_sha,
            "path": self.path,
            "sha256": hashlib.sha256(self.data).hexdigest(),
        }
        record.update(changes or {})
        snapshot = record.copy()
        candidate_path = path or self.path
        url = f"https://raw.githubusercontent.com/example/upstream/{self.new_sha}/{candidate_path}"
        expected = MODULE.resolver.Candidate(candidate_path, self.new_sha, url, 0, None, None)
        response = [
            self.data if old is None else old,
            self.data if current is None else current,
        ]
        with mock.patch.object(MODULE.resolver, "upstream_candidates", return_value=[expected]), \
                mock.patch.object(MODULE.resolver, "request_bytes",
                                  side_effect=failure if failure else response) as download:
            failures = MODULE.audit_component("example", self.spec, record, "7.2.15", "token")
        self.assertEqual(record, snapshot, "audit must preserve the locked commit")
        return failures, download.call_args_list

    def test_advanced_commit_with_identical_bytes_passes(self):
        errors, calls = self.audit()
        self.assertEqual(errors, [])
        self.assertEqual(calls, [
            mock.call(f"https://raw.githubusercontent.com/example/upstream/{self.old_sha}/{self.path}", "token"),
            mock.call(f"https://raw.githubusercontent.com/example/upstream/{self.new_sha}/{self.path}", "token"),
        ])

    def test_changed_bytes_fail(self):
        errors, _ = self.audit(current=self.data.replace(b"+new", b"+different"))
        self.assertIn("newest source bytes differ", errors[0])

    def test_digest_is_not_trusted_without_old_bytes(self):
        modified = self.data.replace(b"+new", b"+different")
        errors, _ = self.audit(old=modified, current=modified)
        self.assertIn("recorded SHA-256", errors[0])

    def test_changed_paths_and_unproven_origin_fail_before_download(self):
        for kwargs in ({"path": "patches/replacement.patch"},
                       {"changes": {"repository": "untrusted/upstream"}},
                       {"changes": {"commit": "main"}},
                       {"changes": {"sha256": None}}):
            with self.subTest(kwargs=kwargs):
                errors, calls = self.audit(**kwargs)
                self.assertTrue(errors)
                self.assertEqual(calls, [])

    def test_download_error_fails_closed(self):
        errors, calls = self.audit(failure=MODULE.resolver.ResolveError("unavailable"))
        self.assertIn("unable to prove source equivalence", errors[0])
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
