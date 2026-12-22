"""Cover the names actually shipped upstream and authenticate the current Valve port."""
import importlib.util
import json
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('charcoal_zram_policy', ROOT / 'automation/resolve-latest-patches.py')
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)

class ZramSource(unittest.TestCase):
    def test_newest_official_format_resolves_with_legacy_names_in_tree(self):
        files = [
            'patches/0001-linux7.3-rc1-zram-ir-1.3.patch',
            'patches/0001-6.12.74-zram-ir-v1.4.patch',
            'patches/0001-7.1-rc1-zram-ir-v1.4.patch',
            'patches/0001-7.3-rc1-zram-ir-v1.4.patch',
            'patches/0001-7.3-rc1-unrelated-v1.5.patch',
        ]
        config = json.loads((ROOT / 'automation/patch-sources.json').read_text())
        base = next(s for s in config['components'] if s['name'] == 'zram_ir')
        override = json.loads((ROOT / 'automation/patch-source-overrides-7.2.json').read_text())['components']['zram_ir']
        cfg = dict(base, **override)
        tree = {'tree': [{'path': f, 'type': 'blob'} for f in files]}
        with mock.patch.object(m, 'repository_tree', return_value=('0'*40, tree)):
            candidates = m.upstream_candidates(cfg, '7.2.15', None)
        self.assertEqual(len(candidates), 4)
        newest = m.latest_project_candidates(candidates)
        self.assertEqual(len(newest), 3)
        best = m.nearest_candidate(newest, '7.2.15')
        self.assertEqual((best.project_version, best.kernel_version, best.path), ('1.4', (7,3), files[3]))
        self.assertIsNotNone(re.search(cfg['source_regex'], best.path))
        port = (ROOT / cfg['local_port']).read_text()
        self.assertIn('ZRAM_IR_VERSION "1.4"', port)
        self.assertIn('params->level = -1;', port)

if __name__ == '__main__':
    unittest.main()
