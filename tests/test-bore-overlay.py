#!/usr/bin/env python3
"""Protect BORE family coverage and the retained compatibility reference."""
import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

root = Path(__file__).resolve().parents[1]
manifest = json.loads((root / 'automation/patch-sources.json').read_text())
components = {item['name']: item for item in manifest['components']}
for name, target in (('bore', 'latest-bore.patch'), ('bore_sched_ext_coexistence', 'latest-bore-sched-ext-coexistence-fix.patch')):
    spec = components[name]
    assert spec['target'] == target
    assert spec['always_latest'] is True
    if name == 'bore':
        assert spec['port_for_kernel'] == '7.2.15'
        assert spec['local_port_project_version'] == '7.1.0r2'
        assert spec['local_port_upstream_sha256'] == (
            '8cf3a107a040c47692c2836e71c914268d352f091b13ba207ede575c8bd77315'
        )
        assert spec['local_port_overlays'] == []
        assert spec['local_port_fallback_for_native'] is False
    else:
        assert not spec.get('local_port'), 'retain the existing upstream coexistence helper'
    assert target in (root / 'PKGBUILD').read_text()
for variant in ('patch-source-overrides.json', 'patch-source-overrides-7.2.json'):
    overrides = json.loads((root / 'automation' / variant).read_text())['components']['bore']
    for key in ('port_for_kernel', 'local_port', 'local_port_project_version',
                'local_port_upstream_sha256', 'local_port_overlays',
                'local_port_fallback_for_native'):
        assert overrides[key] == components['bore'][key], (variant, key)
port = root / components['bore']['local_port']
assert hashlib.sha256(port.read_bytes()).hexdigest() == (
    'd52c7ba9bca340868576839ab8f7db5cafdcb6bfdf1583a2cb927b6a2b29f868'
)
port_text = port.read_text()
# The upstream r2 patch metadata advances; the upstream runtime version macro does not.
assert 'bore_prefetch_read' not in port_text
assert 'prefetcht0 %0' in port_text and 'prefetcht2 %0' in port_text
assert '__builtin_prefetch(addr, 0, 3)' in port_text
assert '__builtin_prefetch(addr, 0, 1)' in port_text
assert '#define SCHED_BORE_VERSION  "7.1.0"' in port_text
for marker in ('bore_run(task_of(curr), delta_exec)', 'bore_sleep(p, flags, rq_clock(rq))',
               'bore_wake(task_of(se))', 'bore_yield(curr)', 'bore_switched_to_fair(p)',
               'bore_futex_wait(true)', 'BORE_DEQUEUE_AWAKE', 'cgroup_task_frozen(p)',
               'proc_create_seq_private("bore"', 'bore_load_weight'):
    assert marker in port_text, marker
assert '+\tset_load_weight(p, true);' in port_text
subprocess.run(['git', 'apply', '--numstat', str(port)], cwd=root, check=True, capture_output=True)

coexist_port = root / 'patches/bore/bore-7.1.0-sched-ext-valve-7.2.15.patch'
assert hashlib.sha256(coexist_port.read_bytes()).hexdigest() == 'b5f2fc4f76c5ba432c3d301ea5e638154e03b3048c1c843ca60da8e233023761'
coexist_text = coexist_port.read_text()
assert '+#ifdef CONFIG_SCHED_BORE' in coexist_text
assert '+\tbore_load_weight(prio, &lw);' in coexist_text
assert '+\treweight_entity(cfs_rq, se, lw.weight);' in coexist_text
assert '+\tload->inv_weight = lw.inv_weight;' in coexist_text
assert 'sched_prio_to_weight[' not in coexist_text and 'sched_prio_to_wmult[' not in coexist_text
assert '+\tprio = clamp_t(int, prio, 0, BORE_MAX_PRIO);' in port_text
assert '+#define BORE_PRIO_EXT 7' in port_text and '+#define BORE_PRIO_EXT 0' in port_text
subprocess.run(['git', 'apply', '--numstat', str(coexist_port)], cwd=root, check=True, capture_output=True)
pkgbuild = (root / 'PKGBUILD').read_text()
assert 'cdf138cdb94fcb4e2988bd7d2873a51522fdb7212ec314fde202facaf8210b5c' in pkgbuild
assert 'git apply --check "$bore_sched_ext_port" || return 1' in pkgbuild

reference = root / '6.16.12-bore-6.8.0-final.patch'
subprocess.run(['git', 'apply', '--numstat', str(reference)], cwd=root, check=True, capture_output=True)
print('BORE and sched_ext family coverage and retained overlay syntax passed')

def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, root / 'automation' / path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


resolver = load_module('resolve_bore_test', 'resolve-latest-patches.py')
validator = load_module('validate_bore_test', 'validate-patch-lock.py')
assert resolver.looks_like_patch(port.read_bytes()), 'BORE port must pass the CI resolver format gate'
foreign_pin = components['bore']
assert resolver.fallback_metadata(foreign_pin, '7.2.15', '7.1.0') is None
assert resolver.fallback_metadata(foreign_pin, '7.2.16', '7.1.0r2') is None
assert resolver.fallback_metadata(foreign_pin, '7.2.15', '7.1.0r2') is None
assert resolver.fallback_metadata(
    {k: v for k, v in foreign_pin.items() if k != 'local_port_fallback_for_native'},
    '7.2.15', '7.1.0r2',
)['kind'] == 'local-port'

native = {
    'origin': 'upstream-native', 'selection': 'latest-native-series',
    'kernel_version': '7.2.15', 'project_version': '7.1.0r2',
    'target': foreign_pin['target'], 'size': 1, 'sha256': 'b' * 64,
    'commit': 'a' * 40, 'url': 'https://example.invalid/native.patch',
    'path': 'patches/stable/0001-linux7.2.15-bore-7.1.0r2.patch',
}
validator.validate_record('bore', foreign_pin, native, '7.2.15')
try:
    validator.validate_record('bore', foreign_pin, dict(native, fallback={'kind': 'local-port'}), '7.2.15')
except validator.ValidationError as exc:
    assert 'foreign-source local fallback' in str(exc)
else:
    raise AssertionError('native patch must not carry a foreign-source fallback')
