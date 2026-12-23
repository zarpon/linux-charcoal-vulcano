import copy
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    'charcoal_cast_port', ROOT / 'automation/port-lru-cast-latest.py')
cast_port = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = cast_port
SPEC.loader.exec_module(cast_port)


VALVE_CORE = '''void sched_tick(void)
{
\tstruct rq *rq = cpu_rq(cpu);
\tstruct task_struct *curr, *donor;
\tcurr = rq->curr;
\tdonor = rq->donor;

\tpsi_account_irqtime(rq, donor, NULL);

\tupdate_rq_clock(rq);
}
'''

UPSTREAM_PATCH = '''diff --git a/kernel/sched/core.c b/kernel/sched/core.c
--- a/kernel/sched/core.c
+++ b/kernel/sched/core.c
@@ -8,6 +8,8 @@ void sched_tick(void)
 \tdonor = rq->donor;
 
 \tpsi_account_irqtime(rq, curr, NULL);
+\t/* a task that runs on without switching still sets young bits */
+\tlru_cast_use_mm(rq->curr->mm);
 
 \tupdate_rq_clock(rq);
 }
'''

# Full function from evlaV/linux-integration@31504582a07316ae0e8a8fb3b8fdc39d94842816.
# Keeping the real scope catches a hook placed in a neighbouring function or comment.
VALVE_REPARENT = '''void lru_reparent_memcg(struct mem_cgroup *memcg, struct mem_cgroup *parent, int nid)
{
\tenum lru_list lru;
\tstruct lruvec *child_lruvec, *parent_lruvec;

\tchild_lruvec = mem_cgroup_lruvec(memcg, NODE_DATA(nid));
\tparent_lruvec = mem_cgroup_lruvec(parent, NODE_DATA(nid));
\tparent_lruvec->anon_cost += child_lruvec->anon_cost;
\tparent_lruvec->file_cost += child_lruvec->file_cost;

\tfor_each_lru(lru)
\t\tlruvec_reparent_lru(child_lruvec, parent_lruvec, lru, nid);
}
'''
REPARENT_CALL = '\tlru_cast_reparent(child_lruvec, parent_lruvec);\n'
REPARENT_TRANSFER = '\tfor_each_lru(lru)\n'


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def git(tree, *args):
    return subprocess.run(
        ['git', '-C', str(tree), *args], check=True,
        capture_output=True, text=True,
    ).stdout


def write_context_preimages(tree, patch_text):
    """Use every real hunk, filling unmodified gaps without downloading Linux.

    This fixture runs the complete shipped patch through real git apply. Hashes
    describe this isolated fixture, not a substitute for the manifest's Valve
    snapshot. The actual cgroup function is retained to exercise its scope too.
    """
    for section in re.split(r'(?=^diff --git )', patch_text, flags=re.M):
        match = re.match(r'diff --git a/(\S+) b/(\S+)\n', section)
        if not match or 'new file mode ' in section:
            continue
        rows = {}
        old_line = None
        for line in section.splitlines(keepends=True):
            header = re.match(r'@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@', line)
            if header:
                old_line = int(header[1]) - 1
            elif old_line is not None and line[0] in ' -':
                rows[old_line] = line[1:]
                old_line += 1
        if match[1] == 'mm/swap.c':
            function = VALVE_REPARENT.splitlines(keepends=True)
            anchor = '\tparent_lruvec = mem_cgroup_lruvec(parent, NODE_DATA(nid));\n'
            start = next(i for i, line in rows.items() if line == anchor) - function.index(anchor)
            for i, line in enumerate(function, start):
                if i in rows and rows[i] != line:
                    raise AssertionError('Valve reparent fixture no longer matches the port')
                rows[i] = line
        path = tree / match[1]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(''.join(rows.get(i, '/* unchanged fixture line */\n')
                                for i in range(max(rows) + 1)))
        path.chmod(0o644)


class CastValveContextPortTests(unittest.TestCase):
    def test_valve_donor_context_is_reviewed_and_applies(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'kernel/sched').mkdir(parents=True)
            (root / 'kernel/sched/core.c').write_text(VALVE_CORE)
            source = root / 'cast.patch'
            output = root / 'cast-prepared.patch'
            source.write_text(UPSTREAM_PATCH)

            result = cast_port.prepare(source, output, root)

            self.assertEqual(result, 'ported-valve-sched-tick-donor-context')
            git(root, 'apply', '--recount', str(output))
            applied = (root / 'kernel/sched/core.c').read_text()
            self.assertIn('psi_account_irqtime(rq, donor, NULL);', applied)
            self.assertEqual(applied.count('lru_cast_use_mm(rq->curr->mm);'), 1)

    def test_unknown_sched_context_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'kernel/sched').mkdir(parents=True)
            (root / 'kernel/sched/core.c').write_text(
                VALVE_CORE.replace('donor, NULL', 'other, NULL'))
            source = root / 'cast.patch'
            output = root / 'cast-prepared.patch'
            source.write_text(UPSTREAM_PATCH)

            with self.assertRaisesRegex(RuntimeError, 'reviewed kernel API port'):
                cast_port.prepare(source, output, root)
            self.assertFalse(output.exists())


class CastCompletePortTests(unittest.TestCase):
    """Exercise the actual 83-file artifact, including adversarial mutations."""

    @classmethod
    def setUpClass(cls):
        cls.shipped_record = cast_port.load_manifest()
        cls.upstream = (ROOT / cls.shipped_record['upstream']['bundled_path']).read_bytes()
        cls.port = (ROOT / cls.shipped_record['port']['path']).read_bytes()

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.artifacts = self.root / 'artifacts'
        self.tree = self.root / 'kernel'
        self.tree.mkdir()
        self.record = copy.deepcopy(self.shipped_record)
        self.source = self.artifacts / self.record['upstream']['bundled_path']
        self.port_path = self.artifacts / self.record['port']['path']
        self.manifest = self.artifacts / 'manifest.json'
        self.output = self.root / 'prepared.patch'
        for path, data in ((self.source, self.upstream), (self.port_path, self.port)):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        write_context_preimages(self.tree, self.port.decode())
        (self.tree / 'Makefile').write_text('VERSION = 7\nPATCHLEVEL = 2\nSUBLEVEL = 7\n')
        git(self.tree, 'init', '--quiet')
        git(self.tree, 'add', '.')
        git(self.tree, '-c', 'user.name=CAST fixture', '-c', 'user.email=cast-fixture@example.invalid',
            '-c', 'commit.gpgsign=false', 'commit', '--quiet', '-m', 'Synthetic hunk preimages')
        self.record['target']['commit'] = git(self.tree, 'rev-parse', 'HEAD').strip()
        for name, expected in self.record['files'].items():
            if expected['before_sha256'] is not None:
                expected['before_sha256'] = sha256((self.tree / name).read_bytes())
        git(self.tree, 'apply', str(self.port_path))
        for name, expected in self.record['files'].items():
            data = (self.tree / name).read_bytes()
            if expected['before_sha256'] is None:
                # New files have no omitted context: require the shipped hashes.
                self.assertEqual(sha256(data), expected['after_sha256'], name)
            expected['after_sha256'] = sha256(data)
        git(self.tree, 'apply', '--reverse', str(self.port_path))
        self.save_manifest()
        root_patch = mock.patch.object(cast_port, 'ROOT', self.artifacts)
        manifest_patch = mock.patch.object(cast_port, 'VALVE_MANIFEST', self.manifest)
        root_patch.start()
        manifest_patch.start()
        self.addCleanup(root_patch.stop)
        self.addCleanup(manifest_patch.stop)

    def save_manifest(self):
        self.manifest.write_text(json.dumps(self.record))

    def replace_port(self, data, *, authenticate=False):
        self.port_path.write_bytes(data)
        if authenticate:
            self.record['port']['sha256'] = sha256(data)
            self.save_manifest()

    def prepare(self):
        return cast_port.prepare(self.source, self.output, self.tree)

    def apply(self):
        self.prepare()
        git(self.tree, 'apply', str(self.output))

    def verify_applied(self):
        return cast_port.verify_applied(self.source, self.output, self.tree)

    def test_full_port_applies_strictly_and_verifies_all_83_files(self):
        result = self.prepare()
        self.assertEqual(result, 'reviewed-valve-7.2.7-cast-0.3.0-strict')
        self.assertEqual(self.output.read_bytes(), self.port)
        stats = git(self.tree, 'apply', '--numstat', str(self.output)).splitlines()
        self.assertEqual(len(stats), 83)
        git(self.tree, 'apply', str(self.output))
        self.assertEqual(self.verify_applied(), 83)
        core = {name: text.encode() + b'\n' for name, text in
                cast_port.cast_core_additions(self.upstream.decode()).items()}
        self.assertEqual(len(core), 58)
        self.assertEqual(len(self.record['files'].keys() - core.keys()), 25)
        for name, data in core.items():
            self.assertEqual((self.tree / name).read_bytes(), data, name)

    def test_source_sha_change_is_rejected_without_prepared_output(self):
        self.source.write_bytes(self.upstream + b'\nUnreviewed source\n')
        with self.assertRaisesRegex(RuntimeError, 'upstream source SHA'):
            self.prepare()
        self.assertFalse(self.output.exists())

    def test_port_bytes_must_match_manifest_even_if_patch_still_applies(self):
        self.replace_port(self.port.replace(b'complete LRU CAST', b'changed LRU CAST', 1))
        with self.assertRaisesRegex(RuntimeError, 'authenticated complete CAST Valve port changed'):
            self.prepare()

    def test_authenticated_core_change_is_rejected(self):
        changed = self.port.replace(b'+#define LRU_CAST_VERSION\t"0.3.0"',
                                    b'+#define LRU_CAST_VERSION\t"0.3.1"', 1)
        self.assertNotEqual(changed, self.port)
        self.replace_port(changed, authenticate=True)
        with self.assertRaisesRegex(RuntimeError, 'changed upstream core files'):
            self.prepare()

    def test_authenticated_missing_integration_file_is_rejected(self):
        section = cast_port.patch_sections(self.port.decode())['mm/memcontrol.c'].encode()
        self.replace_port(self.port.replace(section, b'', 1), authenticate=True)
        with self.assertRaisesRegex(RuntimeError, 'missing or unexpected integration files'):
            self.prepare()

    def test_authenticated_duplicate_integration_file_is_rejected(self):
        section = cast_port.patch_sections(self.port.decode())['mm/swap.c'].encode()
        self.replace_port(self.port + section, authenticate=True)
        with self.assertRaisesRegex(RuntimeError, 'renamed or duplicate paths'):
            self.prepare()

    def test_preimage_content_drift_outside_patch_hunks_is_rejected(self):
        path = self.tree / 'mm/memory.c'
        path.write_bytes(path.read_bytes().replace(
            b'/* unchanged fixture line */', b'/* target API drift */', 1))
        # Context application alone cannot detect unrelated target drift.
        git(self.tree, 'apply', '--check', str(self.port_path))
        with self.assertRaisesRegex(RuntimeError, 'preimage changed: mm/memory.c'):
            self.prepare()
        self.assertFalse(self.output.exists())

    def test_existing_core_file_blocks_partial_reapplication(self):
        path = self.tree / 'mm/lru_cast/version.h'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('left over from a partial application\n')
        with self.assertRaisesRegex(RuntimeError, 'new file already exists: mm/lru_cast/version.h'):
            self.prepare()

    def test_preimage_mode_drift_is_rejected(self):
        (self.tree / 'mm/swap.c').chmod(0o755)
        with self.assertRaisesRegex(RuntimeError, 'file mode changed: mm/swap.c'):
            self.prepare()

    def test_postimage_content_drift_outside_hunks_is_rejected(self):
        self.apply()
        path = self.tree / 'mm/memory.c'
        path.write_bytes(path.read_bytes().replace(
            b'/* unchanged fixture line */', b'/* unexpected post-apply change */', 1))
        git(self.tree, 'apply', '--reverse', '--check', str(self.output))
        with self.assertRaisesRegex(RuntimeError, 'postimage changed: mm/memory.c'):
            self.verify_applied()

    def test_postimage_mode_drift_is_rejected(self):
        self.apply()
        (self.tree / 'mm/lru_cast/check-layers.sh').chmod(0o644)
        with self.assertRaisesRegex(RuntimeError, 'file mode changed: mm/lru_cast/check-layers.sh'):
            self.verify_applied()

    def test_removing_reparent_from_applied_port_is_rejected(self):
        self.apply()
        path = self.tree / 'mm/swap.c'
        original = path.read_text()
        self.assertEqual(original.count(REPARENT_CALL), 1)
        path.write_text(original.replace(REPARENT_CALL, '', 1))
        with self.assertRaisesRegex(RuntimeError, 'reparent hook missing'):
            self.verify_applied()

    def test_truncated_prepared_patch_cannot_escape_full_verification(self):
        self.apply()
        section = cast_port.patch_sections(self.output.read_text())['mm/lru_cast/version.h']
        self.output.write_text(self.output.read_text().replace(section, '', 1))
        (self.tree / 'mm/lru_cast/version.h').unlink()
        # The old verifier incorrectly accepted this as a generic 82-file patch.
        git(self.tree, 'apply', '--reverse', '--check', str(self.output))
        with self.assertRaisesRegex(RuntimeError, 'requires the complete authenticated port'):
            self.verify_applied()

    def test_applied_verification_rejects_different_source(self):
        self.apply()
        self.source.write_bytes(self.upstream + b'\nUnreviewed source\n')
        with self.assertRaisesRegex(RuntimeError, 'requires the complete authenticated port'):
            self.verify_applied()


class CastNofrlPortTests(unittest.TestCase):
    def test_distinct_exact_target_selects_context_without_changing_cast_hunks(self):
        records = cast_port.reviewed_targets()
        self.assertEqual({r['target']['tag'] for r in records.values()},
                         {'7.2.7-valve2', '7.2.15-valve1nofrl', '7.2.15-valve-stable3.9-3'})
        historical, nofrl, stable = records.values()
        before, after = map(cast_port.load_port, (historical, nofrl))
        self.assertEqual(stable['project_version'], '0.3.2')
        self.assertEqual(stable['port']['base_sha256'], cast_port.digest(after))
        with self.assertRaisesRegex(RuntimeError, 'unreviewed CAST upstream source SHA'):
            cast_port.load_port(stable, b'wrong upstream source')
        self.assertEqual(set(stable['files']), set(nofrl['files']))
        changed = {f for f in stable['files']
                   if stable['files'][f]['after_sha256'] != nofrl['files'][f]['after_sha256']}
        self.assertEqual(changed, {'mm/lru_cast/core/prefetch.h', 'mm/lru_cast/policy/ring.c',
                                   'mm/lru_cast/version.h', 'mm/rmap.c'})
        self.assertEqual(stable['upstream']['sha256'],
                         '2e72018c79844bf169608928e5d6e159ab2b8f9ea49c6218d60be3d1ff9f3ecd')
        old_context = b" \tpsi_account_irqtime(rq, donor, NULL);\n"
        new_context = b" \tpsi_account_irqtime(rq, curr, NULL);\n"
        self.assertEqual(before.count(old_context), 1)
        self.assertEqual(after, before.replace(old_context, new_context, 1))
        self.assertEqual(len(cast_port.patch_sections(after.decode())), 83)

    def test_nofrl_adapter_authenticates_base_before_context_change(self):
        record = cast_port.load_manifest(cast_port.VALVE_NOFRL_MANIFEST)
        record['port']['base_sha256'] = '0' * 64
        with self.assertRaisesRegex(RuntimeError, 'unauthenticated base port'):
            cast_port.load_port(record)


class CastReparentScopeTests(unittest.TestCase):
    def validate(self, text, name='mm/swap.c'):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / name
            path.parent.mkdir(parents=True)
            path.write_text(text)
            cast_port.validate_reparent_hook(root)

    def test_native_valve_function_without_cast_hook_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, 'reparent hook missing'):
            self.validate(VALVE_REPARENT)

    def test_hook_before_common_transfer_is_accepted(self):
        text = VALVE_REPARENT.replace(REPARENT_TRANSFER, REPARENT_CALL + REPARENT_TRANSFER)
        for name in ('mm/swap.c', 'mm/folio.c'):
            with self.subTest(name=name):
                self.validate(text, name)

    def test_hook_after_common_transfer_is_rejected(self):
        text = VALVE_REPARENT.replace('\n}\n', '\n' + REPARENT_CALL + '}\n')
        with self.assertRaisesRegex(RuntimeError, 'must precede common LRU transfer'):
            self.validate(text)

    def test_hook_in_neighbouring_function_does_not_satisfy_validation(self):
        other = 'void unrelated(void)\n{\n' + REPARENT_CALL + '}\n'
        with self.assertRaisesRegex(RuntimeError, 'reparent hook missing'):
            self.validate(other + VALVE_REPARENT)

    def test_hook_in_comment_does_not_satisfy_validation(self):
        for comment in ('/* ' + REPARENT_CALL.strip() + ' */\n',
                        '// ' + REPARENT_CALL.strip() + '\n'):
            with self.subTest(comment=comment):
                text = VALVE_REPARENT.replace(REPARENT_TRANSFER, comment + REPARENT_TRANSFER)
                with self.assertRaisesRegex(RuntimeError, 'reparent hook missing'):
                    self.validate(text)

    def test_duplicate_calls_are_rejected(self):
        text = VALVE_REPARENT.replace(REPARENT_TRANSFER, REPARENT_CALL * 2 + REPARENT_TRANSFER)
        with self.assertRaisesRegex(RuntimeError, 'reparent hook missing or ambiguous'):
            self.validate(text)


if __name__ == '__main__':
    unittest.main()
