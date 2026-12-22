#!/usr/bin/env python3
"""Exercise the exact release-selection Python embedded in install-charcoal.sh."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
import os

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "install-charcoal.sh"
REPOSITORY = "zarpon/linux-charcoal-vulcano"
DOWNLOAD_PREFIX = f"https://github.com/{REPOSITORY}/releases/download/"
TAG_PREFIX = "charcoal-"
ZIP_PREFIX = "linux-charcoal-"


def embedded_selector() -> str:
    source = INSTALLER.read_text(encoding="utf-8")
    function = re.search(
        r"^parse_release_metadata\(\) \{(?P<body>.*?)^\}\s*\n\s*verify_release_archive\(",
        source,
        flags=re.MULTILINE | re.DOTALL,
    )
    if function is None:
        raise AssertionError("installer release-selection function was not found")
    script = re.search(r"<<'PY'\n(?P<script>.*?)\nPY\s*$", function.group("body"), re.DOTALL)
    if script is None:
        raise AssertionError("installer's embedded release selector was not found")
    return script.group("script") + "\n"


def release(tag: str, *, prerelease: bool, draft: bool = False, zip_count: int = 1):
    assets = []
    for index in range(zip_count):
        name = f"{ZIP_PREFIX}7.2.1-r123{'-' + str(index) if index else ''}.zip"
        assets.append(
            {
                "name": name,
                "browser_download_url": f"{DOWNLOAD_PREFIX}{tag}/{name}",
            }
        )
    assets.append(
        {
            "name": "RELEASE-ZIP-SHA256SUM",
            "browser_download_url": f"{DOWNLOAD_PREFIX}{tag}/RELEASE-ZIP-SHA256SUM",
        }
    )
    return {
        "tag_name": tag,
        "draft": draft,
        "prerelease": prerelease,
        "assets": assets,
    }


class InstallerRecoveryTests(unittest.TestCase):
    def run_case(self, stage, tune=0, bootloader=0, packages=0, cache=1, installer=INSTALLER):
        with tempfile.TemporaryDirectory() as directory:
            rollback = Path(directory) / "rollback"
            rollback.mkdir()
            (rollback / "cached-kernel.pkg.tar.zst").touch()
            return subprocess.run(
                ["bash", "-c", r"""
source "$1"
WORKDIR=$2
ROLLBACK_READY=$4
run_privileged() {
  case "$1" in
    /usr/lib/gaming-swap/configure) echo MOCK_TUNE; return "$TUNE_RC" ;;
    pacman) echo MOCK_RESTORE; return "$PACMAN_RC" ;;
    *) echo 'Unexpected privileged call' >&2; return 99 ;;
  esac
}
_update_grub() { echo MOCK_BOOTLOADER; return "$GRUB_RC"; }
case "$3" in
  installed) finish_installed_kernel ;;
  failed) report_install_failure ;;
esac
""", "installer-test", str(installer), directory, stage, str(cache)],
                env={**os.environ, "TUNE_RC": str(tune), "GRUB_RC": str(bootloader),
                     "PACMAN_RC": str(packages)},
                capture_output=True, text=True, check=False,
            )

    def test_tuning_failure_does_not_skip_bootloader(self):
        result = self.run_case("installed", tune=1)
        self.assertEqual(result.returncode, 1)
        self.assertIn("MOCK_BOOTLOADER", result.stdout)
        self.assertIn("bootloader configuration was regenerated, but swap configuration failed", result.stderr)
        self.assertNotIn("MOCK_RESTORE", result.stdout)

    def test_bootloader_failure_explicitly_warns_against_reboot(self):
        for tune in (0, 1):
            with self.subTest(tune=tune):
                result = self.run_case("installed", tune=tune, bootloader=1)
                self.assertEqual(result.returncode, 1)
                self.assertIn("do not reboot", result.stderr)
                self.assertEqual("swap configuration and" in result.stderr, bool(tune))
                self.assertNotIn("MOCK_RESTORE", result.stdout)

    def test_successful_install_finish_remains_successful(self):
        result = self.run_case("installed")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("MOCK_TUNE", result.stdout)
        self.assertIn("MOCK_BOOTLOADER", result.stdout)

    def test_rollback_distinguishes_package_and_bootloader_outcomes(self):
        for bootloader in (0, 1):
            with self.subTest(bootloader=bootloader):
                result = self.run_case("failed", bootloader=bootloader)
                self.assertEqual(result.returncode, 1)
                self.assertIn("MOCK_RESTORE", result.stdout)
                self.assertIn("MOCK_BOOTLOADER", result.stdout)
                self.assertIn("previous kernel packages were restored", result.stderr)
                self.assertEqual("do not reboot" in result.stderr, bool(bootloader))

    def test_failed_package_restore_does_not_claim_recovery(self):
        for cache, packages in ((0, 0), (1, 1)):
            with self.subTest(cache=cache, packages=packages):
                result = self.run_case("failed", packages=packages, cache=cache)
                self.assertEqual(result.returncode, 1)
                self.assertNotIn("MOCK_BOOTLOADER", result.stdout)
                self.assertNotIn("packages were restored", result.stderr)
                self.assertIn("do not reboot", result.stderr)


class InstallerReleasePolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.selector = embedded_selector()
        compile(cls.selector, "installer-release-selector", "exec")

    def run_selector(self, releases: dict[str, object] | list[dict[str, object]]) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as directory:
            release_file = Path(directory) / "releases.json"
            release_file.write_text(json.dumps(releases), encoding="utf-8")
            return subprocess.run(
                [
                    sys.executable,
                    "-",
                    str(release_file),
                    REPOSITORY,
                    DOWNLOAD_PREFIX,
                    TAG_PREFIX,
                    ZIP_PREFIX,
                ],
                input=self.selector,
                text=True,
                capture_output=True,
                check=False,
            )

    def test_selects_latest_stable_72(self):
        result = self.run_selector(release("charcoal-7.2.7.valve2.cc1-r1", prerelease=False))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[0], "charcoal-7.2.7.valve2.cc1-r1")

    def test_selects_published_valve_nofrl_release(self):
        tag = "charcoal-7.2.15.valve1nofrl.cc2-r1082"
        archive = "linux-charcoal-72-7.2.15.valve1nofrl.cc2-r1082.zip"
        record = release(tag, prerelease=False)
        record["assets"][0] = {
            "name": archive,
            "browser_download_url": f"{DOWNLOAD_PREFIX}{tag}/{archive}",
        }
        result = self.run_selector(record)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            tag, archive, f"{DOWNLOAD_PREFIX}{tag}/{archive}",
            "RELEASE-ZIP-SHA256SUM", f"{DOWNLOAD_PREFIX}{tag}/RELEASE-ZIP-SHA256SUM",
        ])

    def test_accepts_dotted_valve_revisions(self):
        tag = "charcoal-7.2.15.valve1.2.cc2-r1082"
        result = self.run_selector(release(tag, prerelease=False))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_accepts_official_3910_stable_release(self):
        tag = "charcoal-7.2.15.valve.stable3.9.3.cc2-r1082"
        result = self.run_selector(release(tag, prerelease=False))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_refuses_unrecognized_or_malformed_valve_revisions(self):
        for revision in ("1preview", "1nofrl.2", ".1", "1..2", "1."):
            with self.subTest(revision=revision):
                tag = f"charcoal-7.2.15.valve{revision}.cc2-r1082"
                result = self.run_selector(release(tag, prerelease=False))
                self.assertNotEqual(result.returncode, 0)

    def test_accepts_future_stable_kernel_series(self):
        for kernel in ('7.3.1', '8.0.1'):
            tag = f'charcoal-{kernel}.valve1.cc1-r1004'
            result = self.run_selector(release(tag, prerelease=False))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines()[0], tag)

    def test_refuses_preview_drafts_old_series_and_list_responses(self):
        cases = [
            release("charcoal-7.2-preview-7.2.7-r1", prerelease=True),
            release("charcoal-7.2.7-r1", prerelease=True),
            release("charcoal-7.2.15.valve1nofrl.cc2-r1082", prerelease=True),
            release("charcoal-7.2.15.valve1nofrl.cc2-r1082", prerelease=False, draft=True),
            release("charcoal-7.2.7-r1", prerelease=False, draft=True),
            release("charcoal-7.2-preview-7.2.7-r1", prerelease=False),
            release("charcoal-6.18.53.valve1.cc1-r1", prerelease=False),
            [release("charcoal-7.2.7-r1", prerelease=False)],
        ]
        for case in cases:
            with self.subTest(case=case):
                self.assertNotEqual(self.run_selector(case).returncode, 0)

    def test_refuses_ambiguous_archives(self):
        result = self.run_selector(release("charcoal-7.2.7.valve2.cc1-r1", prerelease=False, zip_count=2))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("incomplete or ambiguous", result.stderr)

    def test_refuses_asset_from_another_repository(self):
        record = release("charcoal-7.2.7.valve2.cc1-r1", prerelease=False)
        record["assets"][0]["browser_download_url"] = "https://github.com/other/repo/releases/download/tag/kernel.zip"
        result = self.run_selector(record)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Refusing asset outside", result.stderr)

    def run_discovery(self, status, headers="", redirect=None, public_status=302, api_record=None):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            release_json = work / "fixture.json"
            release_json.write_text(json.dumps(api_record), encoding="utf-8")
            log = work / "requests"
            env = dict(os.environ, API_CODE=str(status), API_HEADERS=headers,
                       PUBLIC_CODE=str(public_status), PUBLIC_REDIRECT=redirect or "",
                       FIXTURE=str(release_json), REQUEST_LOG=str(log))
            result = subprocess.run(
                ["bash", "-c", r"""
source "$1"
WORKDIR=$2
curl() {
  local url=${!#} output="" headerfile=""
  while (( $# )); do
    case "$1" in
      --output) output=$2; shift ;;
      --dump-header) headerfile=$2; shift ;;
    esac
    shift
  done
  case "$url" in
    "$RELEASES_API")
      printf 'api\n' >> "$REQUEST_LOG"
      printf 'HTTP/2 %s\r\n%s\r\n' "$API_CODE" "$API_HEADERS" > "$headerfile"
      cp "$FIXTURE" "$output"
      printf '%s' "$API_CODE"
      ;;
    "$RELEASES_PAGE")
      printf 'public\n' >> "$REQUEST_LOG"
      printf '%s\t%s' "$PUBLIC_CODE" "$PUBLIC_REDIRECT"
      ;;
    *) return 99 ;;
  esac
}
fetch_release_metadata
""", "_", str(INSTALLER), directory],
                env=env, text=True, capture_output=True, check=False,
            )
            return result, log.read_text().splitlines()

    def test_api_success_does_not_query_public_page(self):
        tag = "charcoal-7.2.15.valve1nofrl.cc2-r1082"
        result, queries = self.run_discovery(200, api_record=release(tag, prerelease=False))
        self.assertEqual(queries, ["api"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[0], tag)

    def test_proven_throttling_uses_public_latest_once(self):
        tag = "charcoal-7.2.15.valve1nofrl.cc2-r1082"
        target = f"https://github.com/{REPOSITORY}/releases/tag/{tag}"
        for status, head in ((403, "X-RateLimit-Remaining: 0\r\n"),
                             (403, "retry-after: 90\r\n"), (429, "")):
            with self.subTest(status=status, headers=head):
                result, queries = self.run_discovery(status, head, target)
                self.assertEqual(queries, ["api", "public"])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), [
                    tag, "linux-charcoal-72-7.2.15.valve1nofrl.cc2-r1082.zip",
                    f"{DOWNLOAD_PREFIX}{tag}/linux-charcoal-72-7.2.15.valve1nofrl.cc2-r1082.zip",
                    "RELEASE-ZIP-SHA256SUM", f"{DOWNLOAD_PREFIX}{tag}/RELEASE-ZIP-SHA256SUM",
                ])

    def test_unexplained_forbidden_or_bad_api_data_has_no_fallback(self):
        for status, headers in ((403, ""), (403, "X-RateLimit-Remaining: 1"), (200, "")):
            with self.subTest(status=status):
                result, queries = self.run_discovery(status, headers)
                self.assertEqual(queries, ["api"])
                self.assertNotEqual(result.returncode, 0)

    def test_public_latest_refuses_wrong_repositories_previews_or_bad_status(self):
        tag = "charcoal-7.2.15.valve1nofrl.cc2-r1082"
        prefix = f"https://github.com/{REPOSITORY}/releases/tag/"
        for target, public_code in ((f"https://github.com/other/repo/releases/tag/{tag}", 302),
                                    (prefix + "charcoal-7.2-preview-7.2.15-r1082", 302),
                                    (prefix + tag + "?redirect=1", 302),
                                    (prefix + tag, 403)):
            with self.subTest(target=target, public_code=public_code):
                result, queries = self.run_discovery(429, redirect=target, public_status=public_code)
                self.assertEqual(queries, ["api", "public"])
                self.assertNotEqual(result.returncode, 0)

    def test_master_publishes_latest_and_development_has_no_automatic_trigger(self):
        workflow = (ROOT / ".github/workflows/push.yml").read_text()
        publish = workflow.split("      - name: Publish latest stable release", 1)[1]
        publish = publish.split("      - name: Verify stable release", 1)[0]
        self.assertEqual(publish.count("--prerelease=false"), 2)
        self.assertEqual(publish.count("--latest"), 2)
        self.assertIn("github.ref == 'refs/heads/master'", publish)
        self.assertIn("inputs.publish_release", publish)
        self.assertIn("releases/latest", workflow)
        manual = (ROOT / ".github/workflows/build-kernel-7.2.yml").read_text()
        triggers = manual.split("on:", 1)[1].split("permissions:", 1)[0]
        self.assertEqual(triggers.strip(), "workflow_dispatch:")
        self.assertNotIn("gh release create", manual)
        self.assertNotIn("gh release edit", manual)
        daily = (ROOT / ".github/workflows/daily-full-kernel-build.yml").read_text()
        self.assertNotIn("--ref kernel-7.2", daily)

    def test_readmes_describe_stable_latest_installer(self):
        for name in ("README.md", "README.pt-BR.md"):
            readme = (ROOT / name).read_text().lower()
            self.assertIn("prerelease = false", readme)
            self.assertIn("releases/latest", readme)


if __name__ == "__main__":
    unittest.main(verbosity=2)
