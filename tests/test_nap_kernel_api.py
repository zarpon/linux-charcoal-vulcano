#!/usr/bin/env python3
from __future__ import annotations

import runpy
from unittest.mock import patch
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "automation/fix-nap-kernel-api.py"

FIXTURE = """static u32 nap_irq_total(u32 *dev, u32 *loc, u32 *res, u32 *cal)
{
        *loc = this_cpu_read(irq_stat.apic_timer_irqs);
        *res = this_cpu_read(irq_stat.irq_resched_count);
        *cal = this_cpu_read(irq_stat.irq_call_count);
}
static ssize_t weights_read(struct file *file, struct kobject *kobj,
                            struct bin_attribute *attr, char *buf,
                            loff_t off, size_t count) { }
static ssize_t weights_write(struct file *file, struct kobject *kobj,
                             struct bin_attribute *attr, char *buf,
                             loff_t off, size_t count) { }
static struct bin_attribute *nap_bin_attrs[] = {
        &bin_attr_weights,
        NULL,
};
"""


NAP_070 = """static u32 nap_irqs(void)
{
    return (u32)this_cpu_read(kstat.irqs_sum);
}
#if LINUX_VERSION_CODE >= KERNEL_VERSION(6, 16, 0)
#define NAP_BIN_CONST const
#else
#define NAP_BIN_CONST
#endif
""" + "".join(
    f"static ssize_t {name}(struct file *f, struct kobject *kobj,\n"
    "    NAP_BIN_CONST struct bin_attribute *a, char *buf,\n"
    "    loff_t off, size_t count)\n{\n    return 0;\n}\n"
    for name in ("tables_read", "tables_write", "latency_read")
) + """static NAP_BIN_CONST struct bin_attribute bin_attr_tables =
    __BIN_ATTR(tables, 0600, tables_read, tables_write, NAP_LK * NAP_TAB_BYTES);
static NAP_BIN_CONST struct bin_attribute bin_attr_latency =
    __BIN_ATTR(latency, 0444, latency_read, NULL, 0);
static NAP_BIN_CONST struct bin_attribute *NAP_BIN_CONST nap_bin_attrs[] = {
    &bin_attr_tables,
    &bin_attr_latency,
    NULL,
};
static const struct attribute_group nap_attr_group = {
    .attrs = nap_attrs,
    .bin_attrs = nap_bin_attrs,
};
"""


class NapKernelApiTests(unittest.TestCase):
    def test_accepts_native_nap_070_without_rewriting_source(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "nap.c"
            raw = NAP_070.encode()
            source.write_bytes(raw)
            result = subprocess.run(
                [sys.executable, str(SCRIPT), str(source)], check=True, capture_output=True
            )
            self.assertIn(b"changed=False", result.stdout)
            self.assertEqual(raw, source.read_bytes())

    def test_rejects_incomplete_nap_070_contracts_without_mutation(self) -> None:
        variants = (
            NAP_070.replace("this_cpu_read(kstat.irqs_sum)", "0"),
            NAP_070.replace("KERNEL_VERSION(6, 16, 0)", "KERNEL_VERSION(7, 5, 0)"),
            NAP_070.replace("NAP_BIN_CONST struct bin_attribute *a", "struct bin_attribute *a", 1),
            NAP_070.replace("&bin_attr_latency,", ""),
            NAP_070.replace("tables_read, tables_write,", "tables_read, NULL,"),
            NAP_070 + "this_cpu_read(irq_stat.apic_timer_irqs);\n",
        )
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "nap.c"
            for n, variant in enumerate(variants):
                with self.subTest(variant=n):
                    raw = variant.encode()
                    source.write_bytes(raw)
                    result = subprocess.run(
                        [sys.executable, str(SCRIPT), str(source)], capture_output=True
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(raw, source.read_bytes())

    def test_ports_all_renamed_apis_idempotently(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "nap.c"
            source.write_text(FIXTURE, encoding="utf-8")
            subprocess.run([sys.executable, str(SCRIPT), str(source)], check=True)
            first = source.read_text(encoding="utf-8")
            subprocess.run([sys.executable, str(SCRIPT), str(source)], check=True)
            second = source.read_text(encoding="utf-8")
        self.assertEqual(first, second)
        self.assertIn("irq_stat.counts[IRQ_COUNT_APIC_TIMER]", first)
        self.assertIn("irq_stat.counts[IRQ_COUNT_RESCHEDULE]", first)
        self.assertIn("irq_stat.counts[IRQ_COUNT_CALL_FUNCTION]", first)
        self.assertEqual(first.count("const struct bin_attribute *attr"), 2)
        self.assertIn(
            "static const struct bin_attribute * const nap_bin_attrs[]", first
        )

    def test_fails_closed_on_partial_port(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "nap.c"
            source.write_text(
                FIXTURE.replace(
                    "this_cpu_read(irq_stat.irq_call_count)", "unsupported_call_counter()"
                ),
                encoding="utf-8",
            )
            result = subprocess.run(
                [sys.executable, str(SCRIPT), str(source)],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        self.assertNotEqual(result.returncode, 0)


    def test_preserves_version_guarded_upstream_060_irq_paths(self) -> None:
        original = (
            "        *loc = this_cpu_read(irq_stat.apic_timer_irqs);\\n"
            "        *res = this_cpu_read(irq_stat.irq_resched_count);\\n"
            "        *cal = this_cpu_read(irq_stat.irq_call_count);\\n"
        ).replace("\\n", "\n")
        guarded = (
            "#if LINUX_VERSION_CODE >= KERNEL_VERSION(7, 2, 0)\n"
            "        *loc = this_cpu_read(irq_stat.counts[IRQ_COUNT_APIC_TIMER]);\n"
            "#ifdef CONFIG_SMP\n"
            "        *res = this_cpu_read(irq_stat.counts[IRQ_COUNT_RESCHEDULE]);\n"
            "        *cal = this_cpu_read(irq_stat.counts[IRQ_COUNT_CALL_FUNCTION]);\n"
            "#else\n"
            "        *res = *cal = 0;\n"
            "#endif\n"
            "#else\n"
            + original
            + "#endif\n"
        )
        assert original in FIXTURE
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "nap.c"
            source.write_text(FIXTURE.replace(original, guarded), encoding="utf-8")
            subprocess.run([sys.executable, str(SCRIPT), str(source)], check=True)
            first = source.read_text(encoding="utf-8")
            subprocess.run([sys.executable, str(SCRIPT), str(source)], check=True)
            self.assertEqual(first, source.read_text(encoding="utf-8"))
            self.assertIn(guarded, first)
            self.assertEqual(first.count("const struct bin_attribute *attr"), 2)

    def test_dual_counters_without_version_guard_fail_closed(self) -> None:
        duplicate = FIXTURE.replace(
            "        *loc = this_cpu_read(irq_stat.apic_timer_irqs);",
            "        *loc = this_cpu_read(irq_stat.counts[IRQ_COUNT_APIC_TIMER]);\\n"
            "        *loc = this_cpu_read(irq_stat.apic_timer_irqs);".replace("\\n", "\n"),
        )
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "nap.c"
            source.write_text(duplicate, encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(SCRIPT), str(source)], capture_output=True
            )
        self.assertNotEqual(result.returncode, 0)


    def test_accepts_nap_060_version_guarded_sysfs_contract(self) -> None:
        guarded = (
            "#if LINUX_VERSION_CODE >= KERNEL_VERSION(6, 16, 0)\n"
            "#define NAP_BIN_ATTR_CONST const\n"
            "#else\n"
            "#define NAP_BIN_ATTR_CONST\n"
            "#endif\n"
            + FIXTURE.replace(
                "struct bin_attribute *attr, char *buf,",
                "NAP_BIN_ATTR_CONST struct bin_attribute *attr,\n                            char *buf,",
            ).replace(
                "static struct bin_attribute *nap_bin_attrs[] = {",
                "static NAP_BIN_ATTR_CONST struct bin_attribute *\n"
                "NAP_BIN_ATTR_CONST nap_bin_attrs[] = {",
            )
        )
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "nap.c"
            source.write_text(guarded, encoding="utf-8")
            subprocess.run([sys.executable, str(SCRIPT), str(source)], check=True)
            first = source.read_text(encoding="utf-8")
            subprocess.run([sys.executable, str(SCRIPT), str(source)], check=True)
            self.assertEqual(first, source.read_text(encoding="utf-8"))
            self.assertIn("NAP_BIN_ATTR_CONST nap_bin_attrs[] = {", first)
            self.assertEqual(first.count("NAP_BIN_ATTR_CONST struct bin_attribute *attr,"), 2)
            source.write_text(
                guarded.replace("#define NAP_BIN_ATTR_CONST const", "#define NAP_BIN_ATTR_CONST invalid"),
                encoding="utf-8",
            )
            result = subprocess.run([sys.executable, str(SCRIPT), str(source)], capture_output=True)
            self.assertNotEqual(result.returncode, 0)



    def test_accepts_nap_065_compact_irq_and_sysfs_contract(self) -> None:
        upstream = (
            '#define CPUIDLE_NAP_VERSION "0.6.5"\n'
            "static void nap_irq_counts(u32 *dev, u32 *loc)\n"
            "{\n"
            "\t*dev = (u32)this_cpu_read(kstat.irqs_sum);\n"
            "#ifdef CONFIG_X86\n"
            "#if LINUX_VERSION_CODE >= KERNEL_VERSION(7, 2, 0)\n"
            "\t/* 7.2 folded the per-class irq_stat fields into counts[] */\n"
            "\t*loc = this_cpu_read(irq_stat.counts[IRQ_COUNT_APIC_TIMER]);\n"
            "#else\n"
            "\t*loc = this_cpu_read(irq_stat.apic_timer_irqs);\n"
            "#endif\n"
            "#else\n\t*loc = 0;\n#endif\n}\n"
            "#if LINUX_VERSION_CODE >= KERNEL_VERSION(6, 16, 0)\n"
            "#define NAP_BIN_ATTR_CONST const\n"
            "#else\n#define NAP_BIN_ATTR_CONST\n#endif\n"
            "static ssize_t weights_read(struct file *file, struct kobject *kobj,\n"
            "\tNAP_BIN_ATTR_CONST struct bin_attribute *attr,\n"
            "\tchar *buf) { }\n"
            "static ssize_t weights_write(struct file *file, struct kobject *kobj,\n"
            "\tNAP_BIN_ATTR_CONST struct bin_attribute *attr,\n"
            "\tchar *buf) { }\n"
            "static NAP_BIN_ATTR_CONST struct bin_attribute *\n"
            "NAP_BIN_ATTR_CONST nap_bin_attrs[] = { NULL };\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "nap.c"
            source.write_text(upstream, encoding="utf-8")
            subprocess.run([sys.executable, str(SCRIPT), str(source)], check=True)
            self.assertEqual(source.read_text(encoding="utf-8"), upstream)
            subprocess.run([sys.executable, str(SCRIPT), str(source)], check=True)
            self.assertEqual(source.read_text(encoding="utf-8"), upstream)
            source.write_text(
                upstream.replace(
                    "#if LINUX_VERSION_CODE >= KERNEL_VERSION(7, 2, 0)",
                    "#if 1",
                ),
                encoding="utf-8",
            )
            invalid = subprocess.run(
                [sys.executable, str(SCRIPT), str(source)], capture_output=True
            )
            self.assertNotEqual(invalid.returncode, 0)



class NapSimdPort(unittest.TestCase):
    def test_071_keeps_matching_native_simd_without_rewrite(self):
        review = runpy.run_path(str(SCRIPT.with_name("port-nap-state.py")))["review_simd"]
        g = review.__globals__
        blob = b"simulated upstream native SIMD"
        with self.assertRaisesRegex(SystemExit, "unreviewed 0.7.1 vector"):
            review(g["SOURCE_071_SHA"], blob)
        with self.assertRaisesRegex(SystemExit, "unknown source"):
            review("unknown", blob)
        with patch.object(g["hashlib"], "sha256") as sha, patch.dict(
            g, {"portable_simd": lambda _: self.fail("native path was rewritten")}
        ):
            sha.return_value.hexdigest.return_value = g["SIMD_SHA"]
            with self.assertRaisesRegex(SystemExit, "unreviewed 0.7.1 vector"):
                review(g["SOURCE_071_SHA"], blob)
            sha.return_value.hexdigest.return_value = g["SIMD_071_SHA"]
            self.assertIsNone(review(g["SOURCE_071_SHA"], blob))

    def test_masks_and_avx2_builtin_with_rejection_of_unknown_sources(self):
        p = SCRIPT.with_name("port-nap-state.py")
        portable = runpy.run_path(str(p))["portable_simd"]
        samples = {
            "__builtin_shuffle(v, z, (vi){ 4, 4, 0, 1 });":
                "__builtin_shufflevector(v, z, 4, 4, 0, 1);",
            "__builtin_shuffle(v, (vi){ 4, 5, 6, 7,\n 4, 5, 6, 7 });":
                "__builtin_shufflevector(v, v, 4, 5, 6, 7,\n 4, 5, 6, 7);",
        }
        text = '#include "nap.h"\n' + "\n".join(samples) * 6
        text += "\nreturn __builtin_ia32_gathersiv8sf((vf){ }, base, idx, mask, 4);\n"
        with self.assertRaisesRegex(SystemExit, "unreviewed vector"):
            portable(text.encode())
        with patch.object(portable.__globals__["hashlib"], "sha256") as sha:
            sha.return_value.hexdigest.return_value = portable.__globals__["SIMD_SHA"]
            result = portable(text.encode())
            for expected in samples.values():
                self.assertEqual(result.count(expected), 6)
            self.assertIn("#define NAP_GATHER8 __builtin_ia32_gatherd_ps256", result)
            self.assertIn("#define NAP_GATHER8 __builtin_ia32_gathersiv8sf", result)
            self.assertIn("return NAP_GATHER8((vf){ }, base, idx, mask, 4);", result)
            with self.assertRaisesRegex(SystemExit, "unexpected shuffle"):
                portable(text.replace(next(iter(samples)), "", 1).encode())


if __name__ == "__main__":
    unittest.main()
