#!/usr/bin/env python3
"""Restore TurboDecky's persistence contract on the reviewed new NAP model."""
import hashlib
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE_SHA = "16446d4cb41b5d68f8e55ed15201eee4a0429d56bc04507a6c58adaaba7cd13e"
SOURCE_071_SHA = "d25898757a74a8b8abeb741d3988fe194011fb81281c63b8b5987725ae102f33"
HEADER_SHA = "5d9dd132bac5404190c42cbbcc5bd648b97b25e10ddea1031dd7d4593a58aceb"


SIMD_SHA = "45b4a78840c374c220f513cbc028ab5e4b00b5fe44ce86b1f138a4e7412870f5"
# NAP 0.7.1 has native GCC/Clang shuffles and gather. Keep those bytes
# untouched; the 0.7.0 compiler adapter is only valid for its original pair.
SIMD_071_SHA = "d38f9372e666b3dba33f4a396790b8025152abac65e96db7182add5d2e10d0bd"
SHUFFLE = re.compile(r"__builtin_shuffle\(v,\s*(?:(z),\s*)?\(vi\)\{([\d,\s]+)\}\)")


def portable_simd(data):
    """Preserve all lane selections with the builtin shared by Clang and GCC."""
    if hashlib.sha256(data).hexdigest() != SIMD_SHA:
        raise SystemExit("NAP SIMD: unreviewed vector implementation")
    text = data.decode()
    result, count = SHUFFLE.subn(
        lambda match: "__builtin_shufflevector(v, "
        + (match.group(1) or "v") + ","
        + match.group(2).rstrip() + ")",
        text,
    )
    if count != 12 or "__builtin_shuffle(" in result:
        raise SystemExit("NAP SIMD: unexpected shuffle sites")
    gather = "__builtin_ia32_gathersiv8sf("
    if result.count(gather) != 1:
        raise SystemExit("NAP SIMD: unexpected AVX2 gather site")
    # The signatures agree, but Clang spells this AVX2 builtin differently.
    result = insert(result, '#include "nap.h"\n',
                    '#ifdef __clang__\n'
                    '#define NAP_GATHER8 __builtin_ia32_gatherd_ps256\n'
                    '#else\n'
                    '#define NAP_GATHER8 __builtin_ia32_gathersiv8sf\n'
                    '#endif\n', after=True)
    return result.replace(gather, "NAP_GATHER8(", 1)


def review_simd(source_sha, data):
    """Require an exact matched source/SIMD pair before attaching persistence."""
    if source_sha == SOURCE_SHA:
        return portable_simd(data)
    if source_sha == SOURCE_071_SHA:
        if hashlib.sha256(data).hexdigest() != SIMD_071_SHA:
            raise SystemExit("NAP SIMD: unreviewed 0.7.1 vector implementation")
        return None  # No downstream compiler rewrite on native 0.7.1.
    raise SystemExit("NAP state: unknown source contract; review persistence and viewer before packaging")


def insert(text, anchor, addition, *, after=False):
    if text.count(anchor) != 1:
        raise SystemExit(f"NAP state port: ambiguous anchor {anchor!r}")
    return text.replace(anchor, anchor + addition if after else addition + anchor, 1)


def port(path):
    source = path / "nap.c"
    data = source.read_bytes()
    if b"NAPWGT01" in data and b"weights_cpu" in data:
        print("NAP state: existing upstream ABI retained")
        return
    source_sha = hashlib.sha256(data).hexdigest()
    if source_sha not in (SOURCE_SHA, SOURCE_071_SHA):
        raise SystemExit("NAP state: unknown source contract; review persistence and viewer before packaging")
    if hashlib.sha256((path / "nap.h").read_bytes()).hexdigest() != HEADER_SHA:
        raise SystemExit("NAP state: model layout differs from the reviewed source")
    simd = path / "nap_fpu_impl.h"
    simd_code = review_simd(source_sha, simd.read_bytes())
    code = data.decode()
    code = insert(code, '#include "nap.h"\n',
                  '#include <linux/capability.h>\n#include <linux/fs.h>\n'
                  '#include <linux/miscdevice.h>\n#include <linux/uaccess.h>\n'
                  '#include <linux/unaligned.h>\n')
    code = insert(code, 'struct nap_cpu {\n', '''/* NAP 0.7's persistent correction coefficients, on the wire as LE floats. */
struct nap_state_record {
	u8 magic[8];
	__le32 w1[NAP_NF * NAP_HID], b1[NAP_HID];
	__le32 w2[NAP_HID * NAP_NO], b2[NAP_NO];
	__le32 wl[NAP_NF * NAP_NO], bl[NAP_NO];
};
static_assert(sizeof(struct nap_state_record) == 5448);

''')
    code = insert(code, 'struct nap_model m;\n',
                  '\tstruct nap_state_record saved;\n\tbool state_pending;\n', after=True)
    code = insert(code, 'static struct nap_cpu **nap_cpus;\n',
                  '\n#include "nap-state-v7.inc"\n', after=True)
    anchor = '\tkernel_fpu_begin();\n\tif (d->have_end)\n'
    if code.count(anchor) != 1:
        raise SystemExit("NAP state: unexpected FPU update path")
    code = code.replace(anchor, '\tkernel_fpu_begin();\n\tif (d->state_pending)\n'
                        '\t\tnap_state_apply(d, ops, dev->cpu);\n\tif (d->have_end)\n', 1)
    code = insert(code, '\tpr_info("%s v%s by %s registered', '\tnap_state_ready = true;\n')
    inc = (ROOT / "patches/nap/nap-state-v7.inc").read_bytes()
    (path / "nap-state-v7.inc").write_bytes(inc)
    if simd_code is not None:
        simd.write_text(simd_code)
    source.write_text(code)
    print("NAP state: versioned 0.7 model persistence attached")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: port-nap-state.py <NAP source directory>")
    port(Path(sys.argv[1]))
