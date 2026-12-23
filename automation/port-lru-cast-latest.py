#!/usr/bin/env python3
"""Prepare current CAST bytes, trying the unmodified patch before any port.

A complete, authenticated Valve port is used only for its reviewed source
and target. Every integration preimage and postimage is checked, in addition
to the 58 unchanged upstream core files. No fuzzy or partial application.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path


def check(tree: Path, patch: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(['git', '-C', str(tree), 'apply', '--check', str(patch.resolve())],
                          text=True, capture_output=True)


def adapt_reviewed_contexts(patch: str, tree: Path) -> tuple[str, list[str]]:
    sections = re.split(r'(?=^diff --git )', patch, flags=re.M)
    adaptations: list[str] = []

    folio_path = tree / 'mm/folio.c'
    folio = folio_path.read_text(encoding='utf-8') if folio_path.is_file() else ''
    folio_anchor = ' #include <linux/buffer_head.h>\n'
    folio_added = '+#include <linux/lru_cast.h>\n'
    folio_old = folio_anchor + folio_added
    folio_new = folio_anchor + ' #include <linux/kvm_types.h>\n' + folio_added

    sched_path = tree / 'kernel/sched/core.c'
    sched = sched_path.read_text(encoding='utf-8') if sched_path.is_file() else ''
    sched_old = (' \tpsi_account_irqtime(rq, curr, NULL);\n'
                 '+\t/* a task that runs on without switching still sets young bits */\n'
                 '+\tlru_cast_use_mm(rq->curr->mm);\n')
    sched_new = (' \tpsi_account_irqtime(rq, donor, NULL);\n'
                 '+\t/* a task that runs on without switching still sets young bits */\n'
                 '+\tlru_cast_use_mm(rq->curr->mm);\n')

    for index, section in enumerate(sections):
        if section.startswith('diff --git a/mm/folio.c b/mm/folio.c\n'):
            if '#include <linux/kvm_types.h>' in folio and section.count(folio_old) == 1:
                sections[index] = section.replace(folio_old, folio_new, 1)
                adaptations.append('folio-kvm-types-include')
            elif '#include <linux/kvm_types.h>' not in folio and section.count(folio_new) == 1:
                sections[index] = section.replace(folio_new, folio_old, 1)
                adaptations.append('folio-without-kvm-types-include')
        elif section.startswith('diff --git a/kernel/sched/core.c b/kernel/sched/core.c\n'):
            if 'psi_account_irqtime(rq, donor, NULL);' in sched and section.count(sched_old) == 1:
                sections[index] = section.replace(sched_old, sched_new, 1)
                adaptations.append('valve-sched-tick-donor-context')

    return ''.join(sections), adaptations


ROOT = Path(__file__).resolve().parents[1]
VALVE_MANIFEST = ROOT / 'patches/ports/lru-cast-v0.3.0-valve-7.2.7.json'
VALVE_STABLE_MANIFEST = ROOT / 'patches/ports/lru-cast-v0.3.2-valve-7.2.15-stable39.json'
VALVE_NOFRL_MANIFEST = ROOT / 'patches/ports/lru-cast-v0.3.0-valve-7.2.15-nofrl.json'


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def patch_sections(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for section in re.split(r'(?=^diff --git )', text, flags=re.M):
        match = re.match(r'diff --git a/(\S+) b/(\S+)\n', section)
        if not match:
            continue
        name = match[1]
        if name != match[2] or name in result:
            raise RuntimeError('CAST patch has renamed or duplicate paths: ' + name)
        result[name] = section
    return result


def cast_core_additions(text: str) -> dict[str, str]:
    return {
        name: '\n'.join(line[1:] for line in section.splitlines()
                        if line.startswith('+') and not line.startswith('+++'))
        for name, section in patch_sections(text).items()
        if name == 'include/linux/lru_cast.h' or name.startswith('mm/lru_cast/')
    }


def load_manifest(path: Path | None = None) -> dict:
    record = json.loads((path or VALVE_MANIFEST).read_text(encoding='utf-8'))
    if record['schema'] != 1:
        raise RuntimeError('unknown CAST port manifest schema')
    return record


def reviewed_targets() -> dict[str, dict]:
    records = [load_manifest(path) for path in (VALVE_MANIFEST, VALVE_NOFRL_MANIFEST)]
    records.append(load_manifest(VALVE_STABLE_MANIFEST))
    by_commit = {record['target']['commit']: record for record in records}
    if len(by_commit) != len(records):
        raise RuntimeError('ambiguous CAST port target')
    return by_commit


def load_port(record: dict, source: bytes | None = None) -> bytes:
    spec = record['port']
    port = (ROOT / spec['path']).read_bytes()
    context = spec.get('context')
    if context == 'valve-stable-cast-032':
        if source is None or digest(source) != record['upstream']['sha256']:
            raise RuntimeError('unreviewed CAST upstream source SHA for SteamOS stable')
        base = load_port(load_manifest(VALVE_NOFRL_MANIFEST))
        if digest(base) != spec['base_sha256']:
            raise RuntimeError('unauthenticated CAST Valve base port')
        text = base.decode('utf-8')
        upstream = patch_sections(source.decode('utf-8'))
        # These are complete upstream files, not selective hunks.
        for name in ('mm/lru_cast/core/prefetch.h', 'mm/lru_cast/policy/ring.c',
                     'mm/lru_cast/version.h'):
            old = patch_sections(text)[name]
            text = text.replace(old, upstream[name], 1)
        old = patch_sections(text)['mm/rmap.c']
        new = old.replace('@@ -981,6 +981,9 ', '@@ -981,6 +981,10 ').replace(
            '+\t\t} else if (lru_cast_enabled() && pvmw.pte) {',
            '+\t\t} else if (lru_cast_enabled() && pvmw.pte &&\n'
            '+\t\t\t   pte_present(ptep_get(pvmw.pte))) {')
        text = text.replace(old, new, 1)
        port = ('From: CAST upstream and Charcoal Valve port\n'
                'Subject: [PATCH] Port LRU CAST 0.3.2 to SteamOS stable 7.2.15\n\n'
                + text[text.index('diff --git '):]).encode('utf-8')
    elif context is not None:
        if (context != 'valve-sched-tick-curr'
                or digest(port) != spec.get('base_sha256')):
            raise RuntimeError('unknown CAST Valve context or unauthenticated base port')
        sections = patch_sections(port.decode('utf-8'))
        section = sections['kernel/sched/core.c']
        old = (b' \tpsi_account_irqtime(rq, donor, NULL);\n'
               b'+\t/* a task that runs on without switching still sets young bits */\n'
               b'+\tlru_cast_use_mm(rq->curr->mm);\n')
        if section.encode().count(old) != 1 or port.count(old) != 1:
            raise RuntimeError('ambiguous CAST Valve scheduler context')
        # Valve restored accounting to curr. Change only a context line; the
        # two CAST additions and all other integrated hunks are unchanged.
        port = port.replace(old, old.replace(b'donor, NULL', b'curr, NULL'), 1)
    if digest(port) != spec['sha256']:
        raise RuntimeError('authenticated complete CAST Valve port changed')
    return port


def verify_files(tree: Path, record: dict, *, applied: bool) -> None:
    field = 'after_sha256' if applied else 'before_sha256'
    for name, expected in record['files'].items():
        path = tree / name
        value = expected[field]
        if value is None:
            if path.exists():
                raise RuntimeError('CAST new file already exists: ' + name)
        elif not path.is_file() or digest(path.read_bytes()) != value:
            phase = 'postimage' if applied else 'preimage'
            raise RuntimeError('CAST Valve ' + phase + ' changed: ' + name)
        if value is not None:
            mode = '100755' if path.stat().st_mode & 0o111 else '100644'
            if mode != expected['mode']:
                raise RuntimeError('CAST file mode changed: ' + name)


def validate_reparent_hook(tree: Path) -> None:
    """A 7.1+ memcg must move CAST's cold/wait lists before freeing its lruvec."""
    for name in ('mm/swap.c', 'mm/folio.c'):
        path = tree / name
        if not path.is_file():
            continue
        text = re.sub(r'/\*.*?\*/|//[^\n]*', '', path.read_text(), flags=re.S)
        match = re.search(r'\bvoid\s+lru_reparent_memcg\s*\([^;]*?\)\s*\{', text)
        if not match:
            continue
        start, depth, end = match.end(), 1, match.end()
        while depth and end < len(text):
            depth += (text[end] == '{') - (text[end] == '}')
            end += 1
        body = text[start:end - 1]
        call = 'lru_cast_reparent(child_lruvec, parent_lruvec);'
        transfer = 'for_each_lru(lru)'
        if depth or body.count(call) != 1 or transfer not in body:
            raise RuntimeError('CAST memcg reparent hook missing or ambiguous in ' + name)
        if body.index(call) > body.index(transfer):
            raise RuntimeError('CAST memcg reparent hook must precede common LRU transfer')
        return
    # Pre-7.1 kernels do not have the objcg-based LRU reparent API.
    makefile = tree / 'Makefile'
    if makefile.is_file():
        version = dict(re.findall(r'^(VERSION|PATCHLEVEL)\s*=\s*(\d+)\s*$',
                                  makefile.read_text(), flags=re.M))
        if version and (int(version['VERSION']), int(version['PATCHLEVEL'])) >= (7, 1):
            raise RuntimeError('CAST memcg reparent API missing on a 7.1+ kernel')


def reviewed_valve_cast_port(source: bytes, tree: Path, output: Path) -> str:
    actual_head = subprocess.run(
        ['git', '-C', str(tree), 'rev-parse', 'HEAD'], check=True,
        capture_output=True, text=True,
    ).stdout.strip()
    record = reviewed_targets().get(actual_head)
    if record is None:
        raise RuntimeError('Valve kernel tree commit changed; re-review required')
    if digest(source) != record['upstream']['sha256']:
        raise RuntimeError('unreviewed CAST upstream source SHA; refresh the complete Valve port')
    bundled_path = record['upstream'].get('bundled_path')
    if bundled_path and (ROOT / bundled_path).read_bytes() != source:
        raise RuntimeError('bundled full CAST upstream source changed')
    port = load_port(record, source)
    original_core = cast_core_additions(source.decode('utf-8'))
    port_core = cast_core_additions(port.decode('utf-8'))
    if len(original_core) != record['port']['core_files'] or original_core != port_core:
        raise RuntimeError('CAST Valve port changed upstream core files')
    sections = patch_sections(port.decode('utf-8'))
    if set(sections) != set(record['files']):
        raise RuntimeError('CAST Valve port has missing or unexpected integration files')
    if len(sections) - len(port_core) != record['port']['integration_files']:
        raise RuntimeError('CAST Valve integration file count changed')
    verify_files(tree, record, applied=False)
    output.write_bytes(port)
    result = check(tree, output)
    if result.returncode:
        raise RuntimeError('complete CAST Valve port does not apply strictly: ' + result.stderr)
    version, flavor = record['target']['tag'].split('-', 1)
    target = f'{version}-nofrl' if flavor.endswith('nofrl') else version
    if flavor.startswith('valve-stable'):
        target = f'{version}-{flavor}'
    return f"reviewed-valve-{target}-cast-{record['project_version']}-strict"


def prepare(source: Path, output: Path, tree: Path) -> str:
    data = source.read_bytes()
    output.write_bytes(data)
    direct = check(tree, output)
    if direct.returncode == 0:
        return 'upstream-unmodified'
    try:
        adapted, adaptations = adapt_reviewed_contexts(data.decode('utf-8'), tree)
        if adaptations:
            output.write_text(adapted, encoding='utf-8', newline='\n')
            result = subprocess.run(
                ['git', '-C', str(tree), 'apply', '--recount', '--check', str(output.resolve())],
                text=True, capture_output=True,
            )
            if result.returncode == 0:
                return 'ported-' + '+'.join(adaptations)
            detail = result.stderr
        else:
            detail = direct.stderr
        if (tree / '.git').exists() and (tree / 'Makefile').is_file():
            return reviewed_valve_cast_port(data, tree, output)
        raise RuntimeError('latest CAST requires a reviewed kernel API port; refusing older release: ' + detail)
    except (RuntimeError, OSError, subprocess.CalledProcessError):
        output.unlink(missing_ok=True)
        raise


def verify_applied(source: Path, output: Path, tree: Path) -> int:
    validate_reparent_hook(tree)
    records = reviewed_targets()
    source_data = source.read_bytes()
    output_data = output.read_bytes()
    kernel_head = subprocess.run(
        ['git', '-C', str(tree), 'rev-parse', 'HEAD'],
        capture_output=True, text=True,
    ).stdout.strip()
    count = 0
    record = records.get(kernel_head)
    source_sha, output_sha = digest(source_data), digest(output_data)
    locked_target = record is not None and source_sha == record['upstream']['sha256']
    known_port = any(output_sha == candidate['port']['sha256'] for candidate in records.values())
    if locked_target or known_port:
        if not locked_target or output_sha != record['port']['sha256']:
            raise RuntimeError('CAST reviewed source/target requires the complete authenticated port')
        verify_files(tree, record, applied=True)
        count = len(record['files'])
    elif output_data != source_data:
        adapted, adaptations = adapt_reviewed_contexts(source_data.decode('utf-8'), tree)
        if not adaptations or output_data != adapted.encode('utf-8'):
            raise RuntimeError('CAST output is neither complete upstream nor a reviewed adaptation')
    result = subprocess.run(
        ['git', '-C', str(tree), 'apply', '--recount', '--reverse', '--check', str(output.resolve())],
        text=True, capture_output=True,
    )
    if result.returncode:
        raise RuntimeError('CAST applied source does not match the complete patch: ' + result.stderr)
    return count


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--verify-applied', action='store_true')
    parser.add_argument('source', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('tree', type=Path)
    args = parser.parse_args()
    if not args.verify_applied and args.source.resolve() == args.output.resolve():
        parser.error('output must differ from locked upstream source')
    if args.verify_applied:
        count = verify_applied(args.source, args.output, args.tree)
        report = {
            'schema': 1,
            'source_sha256': digest(args.source.read_bytes()),
            'prepared_sha256': digest(args.output.read_bytes()),
            'verified_file_postimages': count,
            'memcg_reparent_check': 'passed',
            'reverse_apply_check': 'passed',
        }
        (ROOT / 'logs').mkdir(exist_ok=True)
        (ROOT / 'logs/cast-port-validation.json').write_text(json.dumps(report, indent=2) + '\n')
        print('CAST applied integration verified: ' + json.dumps(report, sort_keys=True))
    else:
        result = prepare(args.source, args.output, args.tree)
        for path in (args.source, args.output):
            print(f'{digest(path.read_bytes())}  {path}')
        print(f'CAST preparation: {result}')


if __name__ == '__main__':
    main()
