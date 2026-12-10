#!/usr/bin/env python3
"""Adapt the current upstream NAP source to post-7.2 kernel APIs."""
from __future__ import annotations

import re
import sys
from pathlib import Path


REWRITES = (
    (
        "this_cpu_read(irq_stat.apic_timer_irqs)",
        "this_cpu_read(irq_stat.counts[IRQ_COUNT_APIC_TIMER])",
        1,
        "APIC timer counter",
    ),
    (
        "this_cpu_read(irq_stat.irq_resched_count)",
        "this_cpu_read(irq_stat.counts[IRQ_COUNT_RESCHEDULE])",
        1,
        "reschedule counter",
    ),
    (
        "this_cpu_read(irq_stat.irq_call_count)",
        "this_cpu_read(irq_stat.counts[IRQ_COUNT_CALL_FUNCTION])",
        1,
        "call-function counter",
    ),
    (
        "struct bin_attribute *attr, char *buf,",
        "const struct bin_attribute *attr, char *buf,",
        2,
        "binary-attribute callback constness",
    ),
    (
        "static struct bin_attribute *nap_bin_attrs[] = {",
        "static const struct bin_attribute * const nap_bin_attrs[] = {",
        1,
        "binary-attribute group constness",
    ),
)


def native_sysfs_const_contract(text: str) -> bool:
    """Recognize upstream NAP 0.6.0's complete version-guarded sysfs API."""
    return (
        text.count("#if LINUX_VERSION_CODE >= KERNEL_VERSION(6, 16, 0)") == 1
        and text.count("#define NAP_BIN_ATTR_CONST const") == 1
        and text.count("#define NAP_BIN_ATTR_CONST\n") == 1
        and text.count("NAP_BIN_ATTR_CONST struct bin_attribute *attr,") == 2
        and text.count("NAP_BIN_ATTR_CONST nap_bin_attrs[] = {") == 1
    )



def native_nap_065_irq_contract(text: str) -> bool:
    """Recognize the complete NAP 0.6.5 two-counter IRQ sampling contract."""
    lines = "\n".join(line.strip() for line in text.splitlines())
    guarded_timer = "\n".join((
        "#if LINUX_VERSION_CODE >= KERNEL_VERSION(7, 2, 0)",
        "/* 7.2 folded the per-class irq_stat fields into counts[] */",
        "*loc = this_cpu_read(irq_stat.counts[IRQ_COUNT_APIC_TIMER]);",
        "#else",
        "*loc = this_cpu_read(irq_stat.apic_timer_irqs);",
        "#endif",
    ))
    return (
        text.count("static void nap_irq_counts(u32 *dev, u32 *loc)") == 1
        and text.count("*dev = (u32)this_cpu_read(kstat.irqs_sum);") == 1
        and lines.count(guarded_timer) == 1
        and "irq_stat.irq_resched_count" not in text
        and "irq_stat.irq_call_count" not in text
        and "IRQ_COUNT_RESCHEDULE" not in text
        and "IRQ_COUNT_CALL_FUNCTION" not in text
    )

def native_nap_070_contract(text: str) -> bool:
    """Recognize NAP 0.7's total IRQ counter and guarded tables/latency API."""
    lines = "\n".join(line.strip() for line in text.splitlines())
    components = (
        'static u32 nap_irqs(void)\n{\nreturn (u32)this_cpu_read(kstat.irqs_sum);\n}',
        '#if LINUX_VERSION_CODE >= KERNEL_VERSION(6, 16, 0)\n'
        '#define NAP_BIN_CONST const\n#else\n#define NAP_BIN_CONST\n#endif',
        'static NAP_BIN_CONST struct bin_attribute bin_attr_tables =\n'
        '__BIN_ATTR(tables, 0600, tables_read, tables_write, NAP_LK * NAP_TAB_BYTES);',
        'static NAP_BIN_CONST struct bin_attribute bin_attr_latency =\n'
        '__BIN_ATTR(latency, 0444, latency_read, NULL, 0);',
        'static NAP_BIN_CONST struct bin_attribute *NAP_BIN_CONST nap_bin_attrs[] = {\n'
        '&bin_attr_tables,\n&bin_attr_latency,\nNULL,\n};',
        'static const struct attribute_group nap_attr_group = {\n'
        '.attrs = nap_attrs,\n.bin_attrs = nap_bin_attrs,\n};',
    )
    callback = (
        r"(?m)^static ssize_t {}\(struct file \*f, struct kobject \*kobj,\n"
        r"NAP_BIN_CONST struct bin_attribute \*a, char \*buf,\nloff_t off, size_t count\)$"
    )
    return (
        all(lines.count(part) == 1 for part in components)
        and text.count('this_cpu_read(kstat.irqs_sum)') == 1
        and all(len(re.findall(callback.format(name), lines)) == 1
                for name in ('tables_read', 'tables_write', 'latency_read'))
        and not any(re.search(r"(?<!const )" + re.escape(old), text) or new in text
                    for old, new, _, _ in REWRITES)
    )


def rewrite(path: Path) -> bool:
    text = path.read_text(encoding="utf-8")
    if native_nap_070_contract(text):
        return False
    changed = False
    for old, new, expected, label in REWRITES:
        pattern = re.compile(r"(?<!const )" + re.escape(old))
        old_count = len(pattern.findall(text))
        new_count = text.count(new)
        if old_count == expected and new_count == 0:
            text = pattern.sub(new, text)
            changed = True
        elif old_count == 0 and new_count == expected:
            continue
        elif (
            label in {"APIC timer counter", "reschedule counter", "call-function counter"}
            and old_count == expected
            and new_count == expected
            and "#if LINUX_VERSION_CODE >= KERNEL_VERSION(7, 2, 0)" in text
            and text.index(new) < text.index(old)
            and re.search(r"(?m)^#else\s*$", text[text.index(new):text.index(old)])
        ):
            # NAP 0.6.0 intentionally keeps pre-7.2 and 7.2+ IRQ branches.
            # Do not rewrite the legacy branch or weaken the fail-closed checks.
            continue
        elif (
            label in {"reschedule counter", "call-function counter"}
            and old_count == 0
            and new_count == 0
            and native_nap_065_irq_contract(text)
        ):
            # NAP 0.6.5 intentionally samples only total and APIC timer IRQs.
            continue
        elif (
            label in {"binary-attribute callback constness", "binary-attribute group constness"}
            and old_count == 0
            and new_count == 0
            and native_sysfs_const_contract(text)
        ):
            # Upstream NAP 0.6.0 already guards sysfs constness by kernel version.
            continue
        else:
            raise SystemExit(
                f"{label}: expected {expected} old or new anchors, "
                f"found old={old_count} new={new_count}"
            )
    path.write_text(text, encoding="utf-8")
    return changed


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: fix-nap-kernel-api.py <drivers/cpuidle/governors/nap/nap.c>")
    changed = rewrite(Path(sys.argv[1]))
    print(f"NAP kernel API compatibility changed={changed}")


if __name__ == "__main__":
    main()
