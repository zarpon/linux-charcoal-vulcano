#!/usr/bin/env python3
from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "automation/port-poc-selector.py"

UPSTREAM_PATCH = """From 0000000000000000000000000000000000000000 Mon Sep 17 00:00:00 2001
Subject: [PATCH] 6.18.3-poc-selector-v2.6.3

diff --git a/kernel/sched/sched.h b/kernel/sched/sched.h
--- a/kernel/sched/sched.h
+++ b/kernel/sched/sched.h
@@ -1135,6 +1135,9 @@ struct rq {
 #endif /* CONFIG_NO_HZ_COMMON */

\tunsigned int\t\tttwu_pending;
+#ifdef CONFIG_SCHED_POC_SELECTOR
+\tunsigned int\t\tpoc_idle_committed;
+#endif
 \tu64\t\t\tnr_switches;
@@ -2197,6 +2200,112 @@ static inline struct task_group *task_group(struct task_struct *p)

#endif /* !CONFIG_CGROUP_SCHED */

+#ifdef CONFIG_SCHED_POC_SELECTOR
+extern struct static_key_true poc_selector_active;
+#endif
diff --git a/kernel/sched/fair.c b/kernel/sched/fair.c
--- a/kernel/sched/fair.c
+++ b/kernel/sched/fair.c
@@ -1064,7 +1065,7 @@ static bool update_deadline(struct cfs_rq *cfs_rq, struct sched_entity *se)
\x20
 #include "pelt.h"
\x20
-static int select_idle_sibling(struct task_struct *p, int prev_cpu, int cpu);
+static int select_idle_sibling(struct task_struct *p, int prev_cpu, int cpu, int sync);
 static unsigned long task_h_load(struct task_struct *p);
 static unsigned long capacity_of(int cpu);
\x20
"""

FAIR_SOURCE = """
#include "pelt.h"
#ifdef CONFIG_SMP

static int select_idle_sibling(struct task_struct *p, int prev_cpu, int cpu);
static unsigned long task_h_load(struct task_struct *p);
static unsigned long capacity_of(int cpu);

"""

SCHED_HEADER = """#ifdef CONFIG_SMP
\tunsigned int\t\tttwu_pending;
#endif
\tu64\t\t\tnr_switches;
"""

spec = importlib.util.spec_from_file_location("port_poc_selector", SCRIPT)
module = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(module)


class PocPortTests(unittest.TestCase):
    def test_reviewed_patch_is_adapted_for_bore_layout(self) -> None:
        adapted = module.adapt_patch(UPSTREAM_PATCH, FAIR_SOURCE, SCHED_HEADER)
        adapted_sched = module.sched_section(adapted)
        self.assertEqual(adapted_sched.count("poc_idle_committed"), 1)
        self.assertIn("@@ -2197,6 +2200,112 @@", adapted_sched)
        self.assertIn(
            "@@ -1,8 +2,8 @@ static bool update_deadline",
            adapted,
        )
        self.assertIn(' #include "pelt.h"\n #ifdef CONFIG_SMP\n', adapted)
        self.assertIn(
            "+static int select_idle_sibling(struct task_struct *p, int prev_cpu, int cpu, int sync);",
            adapted,
        )
        self.assertIn("@@ -1,4 +1,7 @@ struct rq {", adapted)
        self.assertIn(module.FIELD_BLOCK, adapted)

    def test_adapter_rejects_an_unreviewed_patch(self) -> None:
        changed = UPSTREAM_PATCH.replace(
            "unsigned int\t\tpoc_idle_committed",
            "unsigned long\t\tpoc_idle_committed",
            1,
        )
        with self.assertRaises(module.PortError):
            module.adapt_patch(changed)

    def test_adapter_accepts_a_relocated_reviewed_sched_hunk(self) -> None:
        relocated = UPSTREAM_PATCH.replace(
            "@@ -1135,6 +1135,9 @@ struct rq {",
            "@@ -987,6 +987,9 @@ struct rq {",
        )
        adapted = module.adapt_patch(relocated, FAIR_SOURCE, SCHED_HEADER)
        self.assertIn("@@ -1,4 +1,7 @@ struct rq {", adapted)
        self.assertEqual(module.sched_section(adapted).count("poc_idle_committed"), 1)

    def test_adapter_rejects_ambiguous_kernel_anchor(self) -> None:
        with self.assertRaises(module.PortError):
            module.sched_hunk(SCHED_HEADER + SCHED_HEADER)

    def test_adapter_rejects_an_unreviewed_fair_hunk(self) -> None:
        changed = UPSTREAM_PATCH.replace(
            "static int select_idle_sibling(struct task_struct *p, int prev_cpu, int cpu, int sync);",
            "static int select_idle_sibling(struct task_struct *p, int prev_cpu, int cpu, bool sync);",
        )
        with self.assertRaises(module.PortError):
            module.adapt_patch(changed)

    def test_adapter_rejects_ambiguous_fair_context(self) -> None:
        with self.assertRaises(module.PortError):
            module.adapt_patch(UPSTREAM_PATCH, FAIR_SOURCE + FAIR_SOURCE)

    def test_adapter_rejects_a_previously_modified_kernel_header(self) -> None:
        with self.assertRaises(module.PortError):
            module.sched_hunk(SCHED_HEADER.replace("nr_switches", "poc_idle_committed"))

    def test_cli_generates_a_patch_without_mutating_the_kernel_header(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            upstream = root / "upstream.patch"
            output = root / "adapted.patch"
            sched_header = root / "sched.h"
            fair_source = root / "fair.c"
            upstream.write_text(UPSTREAM_PATCH, encoding="utf-8")
            sched_header.write_text(SCHED_HEADER, encoding="utf-8")
            fair_source.write_text(FAIR_SOURCE, encoding="utf-8")
            before = sched_header.read_bytes()

            subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPT),
                    str(upstream),
                    str(output),
                    str(sched_header),
                    str(fair_source),
                ],
                check=True,
                capture_output=True,
                text=True,
            )

            self.assertEqual(sched_header.read_bytes(), before)
            self.assertNotIn(b"\r\n", output.read_bytes())
            self.assertIn("poc_idle_committed", output.read_text(encoding="utf-8"))


    def test_native_72_rebases_bore_overlaps_without_dropping_poc_fields(self) -> None:
        native_patch = """diff --git a/include/linux/sched.h b/include/linux/sched.h
--- a/include/linux/sched.h
+++ b/include/linux/sched.h
@@ -823,6 +823,17 @@ struct kmap_ctrl {
 #endif
 };
 
+#ifdef CONFIG_SCHED_POC_SELECTOR
+/* Learned WF_SYNC honesty of a waker, see kernel/sched/fair.c */
+struct poc_sync {
+	u64				mark;		/* own exec at the pending sync wake + 1, 0 = none */
+	u8				hist;		/* last 8 resolved sync wakes, bit = 1: a lie */
+	u8				explore;	/* waker's-CPU verdicts since the last exploration */
+	bool				on_waker_cpu;	/* pending wake put its wakee on our CPU */
+	bool				nopreempt;	/* as a wakee: must not preempt its waker */
+};
+#endif
+
 struct task_struct {
 #ifdef CONFIG_THREAD_INFO_IN_TASK
 	/*
diff --git a/kernel/sched/fair.c b/kernel/sched/fair.c
--- a/kernel/sched/fair.c
+++ b/kernel/sched/fair.c
@@ -1262,7 +1263,7 @@ static bool update_deadline(struct cfs_rq *cfs_rq, struct sched_entity *se)
 
 #include "pelt.h"
 
-static int select_idle_sibling(struct task_struct *p, int prev_cpu, int cpu);
+static int select_idle_sibling(struct task_struct *p, int prev_cpu, int cpu, int sync);
 static unsigned long task_h_load(struct task_struct *p);
 static unsigned long capacity_of(int cpu);
 
@@ -8043,6 +8099,10 @@ static bool dequeue_task_fair(struct rq *rq, struct task_struct *p, int flags)
 	if (!p->se.sched_delayed)
 		util_est_dequeue(&rq->cfs, p);
 
+#ifdef CONFIG_SCHED_POC_SELECTOR
+	if (flags & DEQUEUE_SLEEP)
+		poc_sync_note_sleep(p);
+#endif
 	if (dequeue_entities(rq, &p->se, flags) < 0)
 		return false;
 
diff --git a/kernel/sched/sched.h b/kernel/sched/sched.h
--- a/kernel/sched/sched.h
+++ b/kernel/sched/sched.h
@@ -1177,6 +1177,11 @@ struct rq {
 	call_single_data_t	nohz_csd;
 #endif /* CONFIG_NO_HZ_COMMON */
 
+#ifdef CONFIG_SCHED_POC_SELECTOR
+	unsigned int		poc_idle_committed;
+	u64			poc_busy_bit;	/* lazy commit: pre-shifted busy bit (0 = idle), lazy mode */
+#endif
+
 #ifdef CONFIG_UCLAMP_TASK
 	struct uclamp_rq	uclamp[UCLAMP_CNT] ____cacheline_aligned;
"""
        include_source = """#ifdef CONFIG_SCHED_BORE
struct bore_ctx {
	bool stop_update;
};
#endif /* CONFIG_SCHED_BORE */

struct task_struct {
#ifdef CONFIG_THREAD_INFO_IN_TASK
	/*
"""
        fair_source = """
#include "pelt.h"

static int select_idle_sibling(struct task_struct *p, int prev_cpu, int cpu);
static unsigned long task_h_load(struct task_struct *p);
static unsigned long capacity_of(int cpu);

static bool dequeue_task_fair(struct rq *rq, struct task_struct *p, int flags)
{
	if (!p->se.sched_delayed)
		util_est_dequeue(&rq->cfs, p);

#ifdef CONFIG_SCHED_BORE
	struct cfs_rq *cfs_rq = cfs_rq_of(&p->se);
#endif /* CONFIG_SCHED_BORE */
	if (dequeue_entities(rq, &p->se, flags) < 0)
		return false;
}
"""
        sched_source = """struct rq {
#ifdef CONFIG_NO_HZ_COMMON
	unsigned int		nohz_tick_stopped;
	call_single_data_t	nohz_csd;
#endif /* CONFIG_NO_HZ_COMMON */

#ifdef CONFIG_UCLAMP_TASK
	struct uclamp_rq	uclamp[UCLAMP_CNT] ____cacheline_aligned;
"""
        adapted = module.adapt_patch(
            native_patch, fair_source, sched_source, include_source
        )
        self.assertIn("struct poc_sync", adapted)
        self.assertIn("poc_sync_note_sleep(p);", adapted)
        self.assertIn("poc_idle_committed", adapted)
        self.assertIn("poc_busy_bit", adapted)
        self.assertIn("#ifdef CONFIG_SCHED_BORE", adapted)
        self.assertIn("NO_HZ", adapted)
        native_decl = (
            '-static int select_idle_sibling(struct task_struct *p, int prev_cpu, int cpu);\n'
            '+static int select_idle_sibling(struct task_struct *p, int prev_cpu, int cpu, int sync);\n'
        )
        self.assertIn(native_decl, adapted)
        self.assertNotIn(' #include "pelt.h"\n #ifdef CONFIG_SMP\n', adapted)

    def test_v300_ports_only_wakeup_class_guard_overlap(self) -> None:
        before = (
            module.FAIR_SECTION_HEADER
            + "--- a/kernel/sched/fair.c\n+++ b/kernel/sched/fair.c\n"
            + "@@ -9781,6 +9871,10 @@ static void wakeup_preempt_fair\n"
        )
        body = (
            module.V300_NATIVE_WAKEUP_PREFIX
            + module.V300_WAKEE_WAITS_ADDITIONS
            + module.patch_context(module.V300_WAKEUP_SUFFIX)
        )
        after = "diff --git a/kernel/sched/idle.c b/kernel/sched/idle.c\n"
        patch = before + body + after
        source = module.V300_BORE_WAKEUP_PREFIX + module.V300_WAKEUP_SUFFIX
        adapted = module.adapt_native_72_v300_wakeup_overlap(patch, source)
        self.assertEqual(adapted.count(module.V300_WAKEE_WAITS_ADDITIONS), 1)
        self.assertIn(module.patch_context(module.V300_BORE_WAKEUP_PREFIX), adapted)
        self.assertTrue(adapted.endswith(after))
        with self.assertRaises(module.PortError):
            module.adapt_native_72_v300_wakeup_overlap(patch, source + source)
        with self.assertRaises(module.PortError):
            module.adapt_native_72_v300_wakeup_overlap(
                patch.replace("+\t\treturn;", "+\t\treturn false;"), source
            )


    def test_v301_native_hunk_uses_reviewed_v300_path(self) -> None:
        # 3.0.1 keeps the reviewed 3.0.0 native shape, not the 2.x layout.
        subject = "Subject: [PATCH] 7.2-rc1-poc-selector-v3.0.1\n"
        native_fair = (
            module.FAIR_SECTION_HEADER
            + "--- a/kernel/sched/fair.c\n+++ b/kernel/sched/fair.c\n"
            + "@@ -9781,6 +9884,10 @@ static void wakeup_preempt_fair\n"
            + module.V300_NATIVE_WAKEUP_PREFIX
            + module.V300_WAKEE_WAITS_ADDITIONS
            + module.patch_context(module.V300_WAKEUP_SUFFIX)
        )
        native_sched = (
            module.SECTION_HEADER
            + "--- a/kernel/sched/sched.h\n+++ b/kernel/sched/sched.h\n"
            + "@@ -1177,6 +1177,11 @@ struct rq {\n"
            + " \tcall_single_data_t\tnohz_csd;\n"
            + " #endif /* CONFIG_NO_HZ_COMMON */\n"
            + " \n"
            + module.CURRENT_ADDITIONS
            + "+\n"
            + " #ifdef CONFIG_UCLAMP_TASK\n"
            + " \tstruct uclamp_rq\tuclamp[UCLAMP_CNT];\n"
        )
        required_markers = (
            "diff --git a/kernel/sched/core.c b/kernel/sched/core.c\n"
            + "\n".join(module.V300_REQUIRED[1:]) + "\n"
        )
        upstream = subject + native_fair + native_sched + required_markers
        self.assertEqual(module.adapt_patch(upstream), upstream)
        bore_source = module.V300_BORE_WAKEUP_PREFIX + module.V300_WAKEUP_SUFFIX
        adapted = module.adapt_patch(upstream, fair_source=bore_source)
        self.assertIn(module.patch_context(module.V300_BORE_WAKEUP_PREFIX), adapted)
        self.assertEqual(adapted.count("poc_sync_wakee_waits(rq, curr, p, wake_flags)"), 1)
        self.assertIn("poc_idle_committed", adapted)
        for bad in (
            upstream.replace("v3.0.1", "v3.0.3", 1),
            upstream.replace("+\tu16\t\t\t\thist;", "+\tu32\t\t\t\thist;", 1),
        ):
            with self.assertRaises(module.PortError):
                module.adapt_patch(bad)


    def test_v302_accepts_reviewed_task_only_sync_hook(self) -> None:
        # Upstream 3.0.2 retains the full 3.0.x POC layout but replaces
        # poc_sync_note_sleep(rq, p) with poc_sync_note_sleep(p).
        subject = "Subject: [PATCH] 7.2-rc1-poc-selector-v3.0.2\n"
        fair = (
            module.FAIR_SECTION_HEADER
            + "--- a/kernel/sched/fair.c\n+++ b/kernel/sched/fair.c\n"
            + "@@ -9781,6 +9884,10 @@ static void wakeup_preempt_fair\n"
            + module.V300_NATIVE_WAKEUP_PREFIX
            + module.V300_WAKEE_WAITS_ADDITIONS
            + module.patch_context(module.V300_WAKEUP_SUFFIX)
        )
        sched = (
            module.SECTION_HEADER
            + "--- a/kernel/sched/sched.h\n+++ b/kernel/sched/sched.h\n"
            + "@@ -1177,6 +1177,11 @@ struct rq {\n"
            + " \tcall_single_data_t\tnohz_csd;\n"
            + " #endif /* CONFIG_NO_HZ_COMMON */\n"
            + " \n"
            + module.CURRENT_ADDITIONS
            + "+\n"
            + " #ifdef CONFIG_UCLAMP_TASK\n"
            + " \tstruct uclamp_rq\tuclamp[UCLAMP_CNT];\n"
        )
        markers = tuple(
            module.V302_SLEEP_MARKER if marker == module.V300_SLEEP_MARKER else marker
            for marker in module.V300_REQUIRED[1:]
        )
        patch = subject + fair + sched + "diff --git a/kernel/sched/core.c b/kernel/sched/core.c\n" + "\n".join(markers) + "\n"
        self.assertEqual(module.adapt_patch(patch), patch)
        bore_source = module.V300_BORE_WAKEUP_PREFIX + module.V300_WAKEUP_SUFFIX
        adapted = module.adapt_patch(patch, fair_source=bore_source)
        self.assertIn(module.patch_context(module.V300_BORE_WAKEUP_PREFIX), adapted)
        self.assertEqual(adapted.count("poc_sync_wakee_waits(rq, curr, p, wake_flags)"), 1)
        for corrupted in (
            patch.replace("v3.0.2", "v3.0.3", 1),
            patch.replace(module.V302_SLEEP_MARKER, module.V300_SLEEP_MARKER, 1),
            patch + module.V300_SLEEP_MARKER + "\n",
            patch.replace("+\tu16\t\t\t\thist;", "+\tu32\t\t\t\thist;", 1),
        ):
            with self.subTest(corrupted=corrupted[:85]):
                with self.assertRaises(module.PortError):
                    module.adapt_patch(corrupted)


    def test_v310_accepts_poc_load_and_bore_wakeup_context(self) -> None:
        # Upstream 3.1.0 (Linux 7.3.10 testing, no 7.2 variant) adds
        # rq::poc_load, carries the BORE donor wakeup context, and its
        # reweight/topology hunks need reviewed Valve 7.2 context.
        subject = "Subject: [PATCH] 7.3.10-poc-selector-v3.1.0\n"
        fair = (
            module.FAIR_SECTION_HEADER
            + "--- a/kernel/sched/fair.c\n+++ b/kernel/sched/fair.c\n"
            + "@@ -10144,6 +10279,10 @@ static void wakeup_preempt_fair\n"
            + " \t    donor->sched_class != &fair_sched_class)\n"
            + " \t\treturn;\n"
            + " \n"
            + module.V300_WAKEE_WAITS_ADDITIONS
            + module.patch_context(module.V300_WAKEUP_SUFFIX)
        )
        contexts = (
            "@@ -4959,6 +4988,7 @@ static void reweight_eevdf\n"
            " \t\tif (!curr)\n"
            " \t\t\t__enqueue_entity(cfs_rq, se);\n"
            " \t\tcfs_rq->h_nr_queued++;\n"
            "+\t\tpoc_load_changed(rq_of(cfs_rq));\n"
            " \t}\n"
            "@@ -8258,6 +8288,7 @@ enqueue_task_fair(struct rq *rq, struct task_struct *p, int flags)\n"
            " \t\tplace_entity(cfs_rq, se, flags | ENQUEUE_QUEUED);\n"
            " \t\t__enqueue_entity(cfs_rq, se);\n"
            " \t}\n"
            "+\tpoc_load_changed(rq);\n"
            " \n"
            " \tif (!rq_h_nr_queued && rq->cfs.h_nr_queued)\n"
            " \t\tdl_server_start(&rq->fair_server);\n"
            "@@ -8379,6 +8410,7 @@ static bool __dequeue_task(struct rq *rq, struct task_struct *p, int flags)\n"
            " \t}\n"
            " \tif (se != cfs_rq->curr)\n"
            " \t\t__dequeue_entity(cfs_rq, se);\n"
            "+\tpoc_load_changed(rq);\n"
            " \n"
            " \tsub_nr_running(rq, 1);\n"
            " \n"
            "@@ -8407,6 +8439,10 @@ static bool __dequeue_task(struct rq *rq, struct task_struct *p, int flags)\n"
            " \treturn true;\n"
            "@@ -10136,6 +10267,10 @@ static void wakeup_preempt_fair(struct rq *rq, struct task_struct *p, int wake_f\n"
            " \tstruct sched_entity *nse, *se = &donor->se, *pse = &p->se;\n"
            " \tstruct cfs_rq *cfs_rq = &rq->cfs;\n"
            "@@ -10270,6 +10409,12 @@ static void wakeup_preempt_fair(struct rq *rq, struct task_struct *p, int wake_f\n"
            " \tif (preempt_action == PREEMPT_WAKEUP_SHORT)\n"
            " \t\tset_short_buddy(cfs_rq, pse);\n"
            " \n"
            "+#ifdef CONFIG_SCHED_POC_SELECTOR\n"
            "+\tif (poc_outweighs(poc_task_weight(p), poc_task_weight(donor))) {\n"
            "+\t\tresched_curr(rq);\n"
            "+\t\treturn;\n"
            "+\t}\n"
            "+#endif\n"
            " \tresched_curr_lazy(rq);\n"
            " }\n"
            "+\treturn p->se.h_load.weight;\n"
            "+\t\tweight += curr->h_load.weight;\n"
            "diff --git a/kernel/sched/topology.c b/kernel/sched/topology.c\n"
            "@@ -3176,6 +3176,9 @@ build_sched_domains(const struct cpumask *cpu_map, struct sched_domain_attr *att\n"
            " \t\t\t */\n"
            " \t\t\tif (!sd->shared)\n"
            " \t\t\t\tinit_sched_domain_shared(&d, sd, SD_SHARE_LLC);\n"
            "+#ifdef CONFIG_SCHED_POC_SELECTOR\n"
            "+\t\t\tpoc_sd_shared_init(sd, cpumask_first(sched_domain_span(sd)));\n"
            "+#endif\n"
            " \n"
            " \t\t\t/*\n"
        )
        sched = (
            module.SECTION_HEADER
            + "--- a/kernel/sched/sched.h\n+++ b/kernel/sched/sched.h\n"
            + "@@ -1211,6 +1211,12 @@ struct rq {\n"
            + " \tcall_single_data_t\tnohz_csd;\n"
            + " #endif /* CONFIG_NO_HZ_COMMON */\n"
            + " \n"
            + module.V310_ADDITIONS
            + "+\n"
            + " #ifdef CONFIG_UCLAMP_TASK\n"
            + " \tstruct uclamp_rq\tuclamp[UCLAMP_CNT];\n"
        )
        markers = tuple(
            module.V302_SLEEP_MARKER if marker == module.V300_SLEEP_MARKER else marker
            for marker in module.V300_REQUIRED[1:]
        )
        patch = subject + fair + contexts + sched + "diff --git a/kernel/sched/core.c b/kernel/sched/core.c\n" + "\n".join(markers) + "\n"
        adapted_validate = module.adapt_patch(patch)
        self.assertIn("cfs_rq->nr_queued++;", adapted_validate)
        self.assertIn("if (sd->flags & SD_SHARE_LLC) {", adapted_validate)
        bore_source = module.V300_BORE_WAKEUP_PREFIX + module.V300_WAKEUP_SUFFIX
        adapted = module.adapt_patch(patch, fair_source=bore_source)
        self.assertIn(module.patch_context(module.V300_BORE_WAKEUP_PREFIX), adapted)
        self.assertIn("poc_load", adapted)
        for corrupted in (
            patch.replace("v3.1.0", "v3.1.1", 1),
            patch.replace("+\tu8\t\t\tpoc_load;", "+\tu16\t\t\tpoc_load;", 1),
        ):
            with self.subTest(corrupted=corrupted[:85]):
                with self.assertRaises(module.PortError):
                    module.adapt_patch(corrupted)


class PocV302ContextTests(unittest.TestCase):
    def test_new_context_requires_exact_source_and_preserves_edits(self):
        from unittest.mock import patch
        import hashlib
        valve = module.POC_V302_72_CONTEXT.read_text()
        upstream = valve.replace("7.2-rc1-poc-selector-v3.0.2", "7.3.10-poc-selector-v3.0.2")
        upstream = upstream.replace("@@ -816,6 +816,26 @@", "@@ -814,6 +814,26 @@")
        with self.assertRaisesRegex(module.PortError, "unreviewed POC"):
            module.reviewed_v302_valve_context(upstream)
        with patch.object(module, "POC_V302_7310_SHA256", hashlib.sha256(upstream.encode()).hexdigest()):
            self.assertEqual(module.reviewed_v302_valve_context(upstream), valve)
        changed = upstream.replace("+struct poc_sync {", "+struct poc_sync_changed {", 1)
        self.assertNotEqual(changed, upstream)
        with patch.object(module, "POC_V302_7310_SHA256", hashlib.sha256(changed.encode()).hexdigest()):
            with self.assertRaisesRegex(module.PortError, "complete upstream edits"):
                module.reviewed_v302_valve_context(changed)

if __name__ == "__main__":
    unittest.main()
