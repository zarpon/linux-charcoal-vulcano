#!/usr/bin/env python3
"""Adapt a structurally verified POC patch to the Valve/BORE scheduler layout.

The resolver locks the exact upstream POC source bytes, commit, path and SHA-256.
This adapter preserves that selected POC revision's functionality while relocating
only reviewed scheduler hunks when the post-BORE Valve tree changes their context.
Unreviewed source shapes are rejected instead of falling back to an older patch.
"""
from __future__ import annotations

import argparse
import hashlib
import re
import subprocess
from pathlib import Path

SECTION_HEADER = "diff --git a/kernel/sched/sched.h b/kernel/sched/sched.h\n"
FAIR_SECTION_HEADER = "diff --git a/kernel/sched/fair.c b/kernel/sched/fair.c\n"
LEGACY_ADDITIONS = "+#ifdef CONFIG_SCHED_POC_SELECTOR\n+\tunsigned int\t\tpoc_idle_committed;\n+#endif\n"
CURRENT_ADDITIONS = "+#ifdef CONFIG_SCHED_POC_SELECTOR\n+\tunsigned int\t\tpoc_idle_committed;\n+\tu64\t\t\tpoc_busy_bit;\t/* lazy commit: pre-shifted busy bit (0 = idle), lazy mode */\n+#endif\n"
# POC v3.1.0 (2026-12-24, Linux 7.3.10 testing; no 7.2 variant upstream)
# adds rq::poc_load next to the reviewed v3.0.x fields. Preserve all three.
V310_ADDITIONS = "+#ifdef CONFIG_SCHED_POC_SELECTOR\n+\tunsigned int\t\tpoc_idle_committed;\n+\tu64\t\t\tpoc_busy_bit;\t/* lazy commit: pre-shifted busy bit (0 = idle), lazy mode */\n+\tu8\t\t\tpoc_load;\n+#endif\n"
FIELD_BLOCK = LEGACY_ADDITIONS
SCHED_ANCHOR_RE = re.compile(r"(?m)^(#ifdef CONFIG_SMP\n\tunsigned int\t\tttwu_pending;\n#endif\n\tu64\t\t\tnr_switches;\n)")
NATIVE_SCHED_ANCHOR_RE = re.compile(r"(?m)^(#ifdef CONFIG_NO_HZ_COMMON\n(?:.*\n)*?\tcall_single_data_t\tnohz_csd;\n#endif /\* CONFIG_NO_HZ_COMMON \*/\n\n)(#ifdef CONFIG_UCLAMP_TASK\n)")
TTWU_CONTEXT_RE = re.compile(r"(?m)^[ \t]*unsigned int[ \t]+ttwu_pending;[ \t]*\n")
NATIVE_72_NOHZ_CONTEXT_RE = re.compile(r"(?m)^ [ \t]*call_single_data_t[ \t]+nohz_csd;[ \t]*\n^ #endif /\* CONFIG_NO_HZ_COMMON \*/[ \t]*\n")
NATIVE_72_UCLAMP_CONTEXT_RE = re.compile(r"(?m)^ #ifdef CONFIG_UCLAMP_TASK[ \t]*\n")
HUNK_RE = re.compile(r"^@@ -(?P<old_start>\d+)(?:,(?P<old_count>\d+))? \+(?P<new_start>\d+)(?:,(?P<new_count>\d+))? @@(?P<context>.*\n)$")
IDLE_SIBLING_DECLARATION = "static int select_idle_sibling(struct task_struct *p, int prev_cpu, int cpu);\n"
IDLE_SIBLING_SYNC_DECLARATION = "static int select_idle_sibling(struct task_struct *p, int prev_cpu, int cpu, int sync);\n"
PELT_INCLUDE = ' #include "pelt.h"\n'
VALVE_SMP_GUARD = " #ifdef CONFIG_SMP\n"
INCLUDE_SCHED_SECTION_HEADER = "diff --git a/include/linux/sched.h b/include/linux/sched.h\n"
CURRENT_POC_SYNC_ADDITIONS = (
    "+#ifdef CONFIG_SCHED_POC_SELECTOR\n"
    "+/* Learned WF_SYNC honesty of a waker, see kernel/sched/fair.c */\n"
    "+struct poc_sync {\n"
    "+\tu64\t\t\t\tmark;\t\t/* own exec at the pending sync wake + 1, 0 = none */\n"
    "+\tu8\t\t\t\thist;\t\t/* last 8 resolved sync wakes, bit = 1: a lie */\n"
    "+\tu8\t\t\t\texplore;\t/* waker's-CPU verdicts since the last exploration */\n"
    "+\tbool\t\t\t\ton_waker_cpu;\t/* pending wake put its wakee on our CPU */\n"
    "+\tbool\t\t\t\tnopreempt;\t/* as a wakee: must not preempt its waker */\n"
    "+};\n"
    "+#endif\n"
    "+\n"
)
CURRENT_POC_SLEEP_ADDITIONS = (
    "+#ifdef CONFIG_SCHED_POC_SELECTOR\n"
    "+\tif (flags & DEQUEUE_SLEEP)\n"
    "+\t\tpoc_sync_note_sleep(p);\n"
    "+#endif\n"
)
V300_WAKEE_WAITS_ADDITIONS = (
    "+#ifdef CONFIG_SCHED_POC_SELECTOR\n"
    "+\tif (poc_sync_wakee_waits(rq, curr, p, wake_flags))\n"
    "+\t\treturn;\n"
    "+#endif\n"
)
V300_NATIVE_WAKEUP_PREFIX = (
    " \tif (p->sched_class != &fair_sched_class)\n"
    " \t\treturn;\n"
    " \n"
)
V300_BORE_WAKEUP_PREFIX = (
    "\tif (p->sched_class != &fair_sched_class ||\n"
    "\t    donor->sched_class != &fair_sched_class)\n"
    "\t\treturn;\n"
    "\n"
)
V300_WAKEUP_SUFFIX = (
    "\tif (unlikely(se == pse))\n"
    "\t\treturn;\n"
    "\n"
)
V300_REQUIRED = (
    "Subject: [PATCH] 7.2-rc1-poc-selector-v3.0.0",
    "+\tu16\t\t\t\thist;\t\t/* last 16 resolved sync wakes, bit = 1: a lie */",
    "+\tu16\t\t\t\tchain;\t\t/* same 16, bit = 1: more sync wakes joined it */",
    "+\tu8\t\t\t\tlie_log2;\t/* log2 of how long a lie ran on, in ns, rounded up */",
    "+\tu8\t\t\t\ton_waker_cpu:1;",
    "+\tu8\t\t\t\tsampled:1;",
    "+\tu8\t\t\t\tjoined:1;",
    "+\tu8\t\t\t\texplore:4;",
    "+#define POC_SYNC_INIT\t((struct poc_sync){ .hist = 0xffff, .lie_log2 = 14 })",
    "+\tstruct poc_sync\t\t\tpoc_sync;",
    "+\tp->poc_sync = POC_SYNC_INIT;",
    "+\t\tpoc_sync_note_sleep(rq, p);",
    "+static int select_idle_sibling(struct task_struct *p, int prev_cpu, int cpu, int sync);",
)

V300_SUPPORTED_SUBJECTS = (
    V300_REQUIRED[0],
    "Subject: [PATCH] 7.2-rc1-poc-selector-v3.0.1",
    "Subject: [PATCH] 7.2-rc1-poc-selector-v3.0.2",
    "Subject: [PATCH] 7.3.10-poc-selector-v3.1.0",
)

# POC v3.0.2 moves the sleep observer from rq-aware to task-only, while
# retaining the reviewed wakeup overlap and the rest of the 3.0.x layout.
# Do not claim equivalence: record and verify the exact revision-specific hunk.
V302_SLEEP_MARKER = "+\t\tpoc_sync_note_sleep(p);"
V300_SLEEP_MARKER = V300_REQUIRED[-2]

BORE_TASK_STRUCT_ANCHOR = (
    "#endif /* CONFIG_SCHED_BORE */\n"
    "\n"
    "struct task_struct {\n"
    "#ifdef CONFIG_THREAD_INFO_IN_TASK\n"
)
BORE_DEQUEUE_ANCHOR = (
    "\tif (!p->se.sched_delayed)\n"
    "\t\tutil_est_dequeue(&rq->cfs, p);\n"
    "\n"
    "#ifdef CONFIG_SCHED_BORE\n"
)

class PortError(RuntimeError): pass

def sched_section(text):
    start=text.find(SECTION_HEADER)
    if start<0: raise PortError("POC patch does not contain kernel/sched/sched.h")
    end=text.find("\ndiff --git ",start+len(SECTION_HEADER))
    return text[start:len(text) if end<0 else end]

def section_bounds(text,header,description):
    start=text.find(header)
    if start<0: raise PortError(f"POC patch does not contain {description}")
    end=text.find("\ndiff --git ",start+len(header))
    return start,len(text) if end<0 else end

def next_hunk_end(text,hunk,section_end):
    n=text.find("\n@@ ",hunk+1,section_end)
    return section_end if n<0 else n+1

def increment_hunk_context(header):
    m=HUNK_RE.match(header)
    if not m: raise PortError("select_idle_sibling hunk header changed upstream")
    oc=int(m.group("old_count") or "1")+1; nc=int(m.group("new_count") or "1")+1
    return f"@@ -{m.group('old_start')},{oc} +{m.group('new_start')},{nc} @@{m.group('context')}"

def old_hunk_text(body):
    out=[]
    for line in body.splitlines(keepends=True):
        if line.startswith("+"): continue
        if line.startswith(("-"," ")): out.append(line[1:]); continue
        raise PortError("select_idle_sibling hunk has unsupported patch syntax")
    return "".join(out)

def reviewed_addition_hunk(text, section_header, additions, description):
    section_start, section_end = section_bounds(text, section_header, description)
    candidate = None
    hunk = text.find("@@ ", section_start, section_end)
    while hunk >= 0:
        header_end = text.find("\n", hunk, section_end)
        if header_end < 0:
            raise PortError(f"{description} hunk is malformed")
        header_end += 1
        hunk_end = next_hunk_end(text, hunk, section_end)
        body = text[header_end:hunk_end]
        if additions in body:
            if candidate is not None:
                raise PortError(f"multiple {description} hunks found upstream")
            candidate = (hunk, header_end, hunk_end, body)
        hunk = text.find("@@ ", hunk_end, section_end)
    if candidate is None:
        raise PortError(f"reviewed {description} hunk was not found")
    return candidate


def hunk_delta(header):
    match = HUNK_RE.match(header)
    if not match:
        raise PortError("reviewed hunk header changed upstream")
    return int(match.group("new_start")) - int(match.group("old_start"))


def unique_anchor_line(source, anchor, description):
    offset = source.find(anchor)
    if offset < 0:
        raise PortError(f"{description} anchor does not match Valve/BORE source")
    if source.find(anchor, offset + 1) >= 0:
        raise PortError(f"{description} anchor is ambiguous in Valve/BORE source")
    return source.count("\n", 0, offset) + 1


def adapt_native_72_include_overlap(text, include_source):
    hunk, header_end, hunk_end, body = reviewed_addition_hunk(
        text,
        INCLUDE_SCHED_SECTION_HEADER,
        CURRENT_POC_SYNC_ADDITIONS,
        "native 7.2 poc_sync",
    )
    if body.count("struct poc_sync") != 1 or body.count("nopreempt") != 1:
        raise PortError("native 7.2 poc_sync hunk changed upstream")

    old_start = unique_anchor_line(
        include_source, BORE_TASK_STRUCT_ANCHOR, "BORE task_struct"
    )
    delta = hunk_delta(text[hunk:header_end])
    added = CURRENT_POC_SYNC_ADDITIONS.count("\n")
    replacement = (
        f"@@ -{old_start},4 +{old_start + delta},{4 + added} @@\n"
        " #endif /* CONFIG_SCHED_BORE */\n"
        " \n"
        + CURRENT_POC_SYNC_ADDITIONS
        + " struct task_struct {\n"
        " #ifdef CONFIG_THREAD_INFO_IN_TASK\n"
    )
    return text[:hunk] + replacement + text[hunk_end:]


def adapt_native_72_fair_overlap(text, fair_source):
    hunk, header_end, hunk_end, body = reviewed_addition_hunk(
        text,
        FAIR_SECTION_HEADER,
        CURRENT_POC_SLEEP_ADDITIONS,
        "native 7.2 poc_sync_note_sleep",
    )
    if body.count("poc_sync_note_sleep(p);") != 1:
        raise PortError("native 7.2 poc_sync_note_sleep hunk changed upstream")

    old_start = unique_anchor_line(
        fair_source, BORE_DEQUEUE_ANCHOR, "BORE dequeue_task_fair"
    )
    delta = hunk_delta(text[hunk:header_end])
    added = CURRENT_POC_SLEEP_ADDITIONS.count("\n")
    replacement = (
        f"@@ -{old_start},4 +{old_start + delta},{4 + added} @@\n"
        " \tif (!p->se.sched_delayed)\n"
        " \t\tutil_est_dequeue(&rq->cfs, p);\n"
        " \n"
        + CURRENT_POC_SLEEP_ADDITIONS
        + " #ifdef CONFIG_SCHED_BORE\n"
    )
    return text[:hunk] + replacement + text[hunk_end:]


def patch_context(source):
    return "".join(f" {line}" for line in source.splitlines(keepends=True))


def adapt_native_72_v300_wakeup_overlap(text, fair_source):
    hunk, header_end, hunk_end, body = reviewed_addition_hunk(
        text,
        FAIR_SECTION_HEADER,
        V300_WAKEE_WAITS_ADDITIONS,
        "native 7.2 POC 3.0.0 wakee-waits",
    )
    expected = (
        V300_NATIVE_WAKEUP_PREFIX
        + V300_WAKEE_WAITS_ADDITIONS
        + patch_context(V300_WAKEUP_SUFFIX)
    ).removesuffix("\n")
    v310_expected = (
        " \t    donor->sched_class != &fair_sched_class)\n"
        " \t\treturn;\n"
        " \n"
        + V300_WAKEE_WAITS_ADDITIONS
        + patch_context(V300_WAKEUP_SUFFIX)
    ).removesuffix("\n")
    if body not in (expected, expected + "\n", v310_expected, v310_expected + "\n"):
        raise PortError("native 7.2 POC 3.0.0 wakee-waits hunk changed upstream")

    anchor = V300_BORE_WAKEUP_PREFIX + V300_WAKEUP_SUFFIX
    old_start = unique_anchor_line(
        fair_source, anchor, "BORE wakeup_preempt_fair class guard"
    )
    header = text[hunk:header_end]
    match = HUNK_RE.match(header)
    if not match:
        raise PortError("native 7.2 POC 3.0.0 wakee-waits header changed upstream")
    delta = hunk_delta(header)
    old_count = anchor.count("\n")
    added = V300_WAKEE_WAITS_ADDITIONS.count("\n")
    replacement = (
        f"@@ -{old_start},{old_count} +{old_start + delta},{old_count + added} @@"
        f"{match.group('context')}"
        + patch_context(V300_BORE_WAKEUP_PREFIX)
        + V300_WAKEE_WAITS_ADDITIONS
        + patch_context(V300_WAKEUP_SUFFIX)
    )
    return text[:hunk] + replacement + text[hunk_end:]


def rebase_hunk_header(header,body,source):
    m=HUNK_RE.match(header)
    if not m: raise PortError("select_idle_sibling hunk header changed upstream")
    old=old_hunk_text(body); off=source.find(old)
    if off<0: raise PortError("select_idle_sibling context does not match Valve/BORE fair.c")
    if source.find(old,off+1)>=0: raise PortError("select_idle_sibling context is ambiguous in Valve/BORE fair.c")
    line=source.count("\n",0,off)+1; old_start=int(m.group("old_start")); new_start=int(m.group("new_start"))
    return f"@@ -{line},{m.group('old_count') or '1'} +{line+new_start-old_start},{m.group('new_count') or '1'} @@{m.group('context')}"

def reviewed_idle_sibling_hunk(text):
    fs,fe=section_bounds(text,FAIR_SECTION_HEADER,"kernel/sched/fair.c"); candidate=None; h=text.find("@@ ",fs,fe)
    while h>=0:
        he=text.find("\n",h,fe)
        if he<0: raise PortError("select_idle_sibling hunk is malformed")
        he+=1; hend=next_hunk_end(text,h,fe); body=text[he:hend]
        if f"-{IDLE_SIBLING_DECLARATION}" in body and f"+{IDLE_SIBLING_SYNC_DECLARATION}" in body:
            if candidate is not None: raise PortError("multiple select_idle_sibling hunks found upstream")
            candidate=(h,he,hend,body)
        h=text.find("@@ ",hend,fe)
    if candidate is None: raise PortError("reviewed select_idle_sibling hunk was not found")
    return candidate

def validate_v300_shape(text):
    # The exact native POC 3.0.2 source keeps the reviewed BORE wakeup
    # overlap but changes the sleep hook to poc_sync_note_sleep(p).
    # Compare against the revision-specific markers; fail closed otherwise.
    subjects = [subject for subject in V300_SUPPORTED_SUBJECTS if text.count(subject) == 1]
    missing = [item for item in V300_REQUIRED[1:] if item != V300_SLEEP_MARKER and text.count(item) != 1]
    if len(subjects) != 1:
        missing.append("unique reviewed native POC 3.0.x subject")
    else:
        expected_sleep = V302_SLEEP_MARKER if subjects[0].endswith(("v3.0.2", "v3.1.0")) else V300_SLEEP_MARKER
        unexpected_sleep = V300_SLEEP_MARKER if expected_sleep == V302_SLEEP_MARKER else V302_SLEEP_MARKER
        if text.count(expected_sleep) != 1 or unexpected_sleep in text:
            missing.append("revision-specific POC sync sleep hook")
    if missing:
        raise PortError(
            "native 7.2 POC 3.0.x shape changed: "
            f"{len(missing)} required markers missing, mixed or non-unique"
        )
    if "+\tbool\t\t\t\tnopreempt;" in text:
        raise PortError("obsolete POC sync layout is mixed into native POC 3.0.x")


def native_patch_applies(tree_root, patch_path):
    if not (tree_root / ".git").exists():
        return False, "target is not a git worktree"
    for recount in (False, True):
        command = ["git", "-C", str(tree_root), "apply", "--check"]
        if recount:
            command.append("--recount")
        command.append(str(patch_path))
        result = subprocess.run(command, check=False, text=True, capture_output=True)
        if result.returncode:
            return False, result.stderr.strip() or result.stdout.strip()
    return True, ""


def adapt_idle_sibling_hunk(text,fair_source=None):
    h,he,hend,body=reviewed_idle_sibling_hunk(text)
    if body.count(PELT_INCLUDE)!=1: raise PortError("select_idle_sibling hunk no longer has one pelt.h anchor")
    if VALVE_SMP_GUARD in body: raise PortError("select_idle_sibling hunk already has a CONFIG_SMP guard")

    if fair_source is None:
        # Structural validation for reviewed legacy layouts.
        body2=body.replace(PELT_INCLUDE,PELT_INCLUDE+VALVE_SMP_GUARD)
        header=increment_hunk_context(text[h:he])
        return text[:h]+header+body2+text[hend:]

    # Native 7.2 Valve + BORE keeps the upstream declaration context intact.
    # Prefer the exact locked upstream hunk before attempting the reviewed
    # legacy Valve layout that contains an existing CONFIG_SMP guard.
    try:
        header=rebase_hunk_header(text[h:he],body,fair_source)
        body2=body
    except PortError as native_error:
        body2=body.replace(PELT_INCLUDE,PELT_INCLUDE+VALVE_SMP_GUARD)
        header=increment_hunk_context(text[h:he])
        try:
            header=rebase_hunk_header(header,body2,fair_source)
        except PortError:
            # Fail closed. Do not reduce the POC hunk to a context-free edit.
            raise native_error

    return text[:h]+header+body2+text[hend:]

def sched_hunk(sched_header,field_block=FIELD_BLOCK):
    if "poc_idle_committed" in sched_header: raise PortError("kernel/sched/sched.h already contains poc_idle_committed")
    if field_block in (CURRENT_ADDITIONS, V310_ADDITIONS):
        matches=list(NATIVE_SCHED_ANCHOR_RE.finditer(sched_header))
        if len(matches)!=1: raise PortError(f"expected one Valve 7.2 NO_HZ/UCLAMP anchor, found {len(matches)}")
        m=matches[0]; line=sched_header.count("\n",0,m.start())+1
        before=m.group(1); after=m.group(2); old_count=before.count("\n")+after.count("\n")
        # The native POC hunk keeps the blank line before the field block as
        # context and adds exactly one blank line after it.
        added=field_block.count("\n")+1
        return f"@@ -{line},{old_count} +{line},{old_count+added} @@ struct rq {{\n"+"".join(f" {x}" for x in before.splitlines(keepends=True))+field_block+"+\n"+"".join(f" {x}" for x in after.splitlines(keepends=True))
    matches=list(SCHED_ANCHOR_RE.finditer(sched_header))
    if len(matches)!=1: raise PortError(f"expected one Valve/BORE ttwu_pending anchor, found {len(matches)}")
    m=matches[0]; line=sched_header.count("\n",0,m.start())+1; lines=m.group(1).splitlines(keepends=True); added=field_block.count("\n")
    return f"@@ -{line},4 +{line},{4+added} @@ struct rq {{\n"+"".join(f" {x}" for x in lines[:2])+field_block+"".join(f" {x}" for x in lines[2:])

def insert_sched_hunk(text,header):
    s,e=section_bounds(text,SECTION_HEADER,"kernel/sched/sched.h"); first=text.find("@@ ",s,e)
    if first<0:
        marker="+++ b/kernel/sched/sched.h\n"
        marker_at=text.find(marker,s,e)
        if marker_at<0 or text.find(marker,marker_at+1,e)>=0:
            raise PortError("POC patch has no unambiguous kernel/sched/sched.h header")
        first=marker_at+len(marker)
    return text[:first]+header+text[first:]

def is_native_72_sched_context(body): return bool(NATIVE_72_NOHZ_CONTEXT_RE.search(body) and NATIVE_72_UCLAMP_CONTEXT_RE.search(body))

def reviewed_sched_field_hunk(text,s,e):
    candidate=None; h=text.find("@@ ",s,e)
    while h>=0:
        he=text.find("\n",h,e)
        if he<0: raise PortError("rq::poc_idle_committed hunk is malformed")
        hend=next_hunk_end(text,h,e); body=text[he+1:hend]
        if LEGACY_ADDITIONS in body or CURRENT_ADDITIONS in body or V310_ADDITIONS in body:
            if body.count("poc_idle_committed")!=1 or not (TTWU_CONTEXT_RE.search(body) or is_native_72_sched_context(body)): raise PortError("rq::poc_idle_committed hunk changed upstream")
            if candidate is not None: raise PortError("multiple rq::poc_idle_committed hunks found upstream")
            candidate=(h,hend,body)
        h=text.find("@@ ",hend,e)
    if candidate is None: raise PortError("reviewed rq::poc_idle_committed hunk was not found")
    return candidate

POC_V302_7310_SHA256 = "e3aff1dd092afaf014ac1691ad3e7b580fbfe68734a04139c0bfdda7ac5a0087"
POC_V302_72_SHA256 = "5c103adcd525c5552be9d665d96110d0da7fb26701ba2968cac74f612d420d15"
POC_V302_72_CONTEXT = (Path(__file__).resolve().parents[1] / "patches/upstream"
                       / "0001-7.2-rc1-poc-selector-v3.0.2.patch")


def changed_lines_by_file(text):
    """Compare all edited lines and file modes, ignoring only context and offsets."""
    result = {}
    for section in re.split(r"(?m)(?=^diff --git )", text)[1:]:
        lines = section.splitlines()
        name = lines[0]
        if name in result:
            raise PortError("duplicate POC file section")
        edits = tuple(line for line in lines[1:] if (
            line.startswith(("+", "-", "new file mode ", "deleted file mode ",
                             "old mode ", "new mode ", "rename "))
            and not line.startswith(("+++ ", "--- ", "-- "))))
        result[name] = edits
    return result


def reviewed_v302_valve_context(text):
    subject = "Subject: [PATCH] 7.3.10-poc-selector-v3.0.2"
    if subject not in text.splitlines():
        return text
    if hashlib.sha256(text.encode("utf-8")).hexdigest() != POC_V302_7310_SHA256:
        raise PortError("unreviewed POC v3.0.2 Linux 7.3.10 source")
    data = POC_V302_72_CONTEXT.read_bytes()
    if hashlib.sha256(data).hexdigest() != POC_V302_72_SHA256:
        raise PortError("reviewed POC v3.0.2 Valve context changed")
    # Same author's release; only Linux context was removed for the EOL 7.2
    # variant. Never replace or omit any upstream edit while rebasing.
    valve = data.decode("utf-8")
    if changed_lines_by_file(text) != changed_lines_by_file(valve):
        raise PortError("POC 7.2 context does not preserve the complete upstream edits")
    return valve


def adapt_v310_valve_contexts(text):
    """Rebase the two reviewed v3.1.0 hunks whose context differs on Valve 7.2.

    reweight_entity() counts nr_queued (not h_nr_queued) and
    build_sched_domains() attaches sd->shared unconditionally under
    SD_SHARE_LLC. Only context lines change; every upstream addition is
    preserved byte for byte. Fail closed if either shape drifts.
    """
    if "Subject: [PATCH] 7.3.10-poc-selector-v3.1.0" not in text:
        return text
    fair_old = (
        " \t\tif (!curr)\n"
        " \t\t\t__enqueue_entity(cfs_rq, se);\n"
        " \t\tcfs_rq->h_nr_queued++;\n"
        "+\t\tpoc_load_changed(rq_of(cfs_rq));\n"
    )
    fair_new = fair_old.replace("h_nr_queued", "nr_queued")
    topo_old = (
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
    topo_new = (
        "@@ -3175,5 +3175,8 @@ build_sched_domains(const struct cpumask *cpu_map, struct sched_domain_attr *att\n"
        " \t\tif (sd->flags & SD_SHARE_LLC) {\n"
        " \t\t\tinit_sched_domain_shared(&d, sd, SD_SHARE_LLC);\n"
        "+#ifdef CONFIG_SCHED_POC_SELECTOR\n"
        "+\t\t\tpoc_sd_shared_init(sd, cpumask_first(sched_domain_span(sd)));\n"
        "+#endif\n"
        " \n"
        " \t\t\t/*\n"
    )
    enqueue_old = (
        "@@ -8258,6 +8288,7 @@ enqueue_task_fair(struct rq *rq, struct task_struct *p, int flags)\n"
        " \t\tplace_entity(cfs_rq, se, flags | ENQUEUE_QUEUED);\n"
        " \t\t__enqueue_entity(cfs_rq, se);\n"
        " \t}\n"
        "+\tpoc_load_changed(rq);\n"
        " \n"
        " \tif (!rq_h_nr_queued && rq->cfs.h_nr_queued)\n"
        " \t\tdl_server_start(&rq->fair_server);\n"
    )
    # Valve 7.2 enqueue_task_fair() ends its entity loops before the same
    # dl_server check; keep the poc_load_changed(rq) call at that point.
    enqueue_new = (
        "@@ -8233,5 +8233,6 @@ enqueue_task_fair(struct rq *rq, struct task_struct *p, int flags)\n"
        " \t}\n"
        "+\tpoc_load_changed(rq);\n"
        " \n"
        " \tif (!rq_h_nr_queued && rq->cfs.h_nr_queued)\n"
        " \t\tdl_server_start(&rq->fair_server);\n"
        " \n"
    )
    dequeue_old = (
        "@@ -8379,6 +8410,7 @@ static bool __dequeue_task(struct rq *rq, struct task_struct *p, int flags)\n"
        " \t}\n"
        " \tif (se != cfs_rq->curr)\n"
        " \t\t__dequeue_entity(cfs_rq, se);\n"
        "+\tpoc_load_changed(rq);\n"
        " \n"
        " \tsub_nr_running(rq, 1);\n"
        " \n"
    )
    # Valve 7.2 __dequeue_task() ends its entity loops before
    # sub_nr_running(rq, h_nr_queued); keep the call at that point.
    dequeue_new = (
        "@@ -8353,5 +8353,6 @@ static bool __dequeue_task(struct rq *rq, struct task_struct *p, int flags)\n"
        " \t}\n"
        "+\tpoc_load_changed(rq);\n"
        " \n"
        " \tsub_nr_running(rq, h_nr_queued);\n"
        " \n"
        " \t/* balance early to pull high priority tasks */\n"
    )
    include_old = (
        "@@ -8407,6 +8439,10 @@ static bool __dequeue_task(struct rq *rq, struct task_struct *p, int flags)\n"
        " \treturn true;\n"
    )
    # Valve 7.2 __dequeue_task() still returns 1, not true.
    include_new = include_old.replace("return true;", "return 1;")
    curr_old = (
        "@@ -10136,6 +10267,10 @@ static void wakeup_preempt_fair(struct rq *rq, struct task_struct *p, int wake_f\n"
        " \tstruct sched_entity *nse, *se = &donor->se, *pse = &p->se;\n"
        " \tstruct cfs_rq *cfs_rq = &rq->cfs;\n"
    )
    # Valve 7.2 wakeup_preempt_fair() uses task_cfs_rq(donor).
    curr_new = curr_old.replace("= &rq->cfs;", "= task_cfs_rq(donor);")
    outweighs_old = (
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
    )
    # Valve 7.2 reaches resched_curr_lazy() via the preempt: label after
    # cancel_protect_slice()/clear_buddies(); keep the outweighs check there.
    outweighs_new = (
        "@@ -10264,8 +10264,14 @@ static void wakeup_preempt_fair(struct rq *rq, struct task_struct *p, int wake_flags)\n"
        " preempt:\n"
        " \tif (preempt_action == PREEMPT_WAKEUP_SHORT) {\n"
        " \t\tcancel_protect_slice(se);\n"
        " \t\tclear_buddies(cfs_rq, se);\n"
        " \t}\n"
        " \n"
        "+#ifdef CONFIG_SCHED_POC_SELECTOR\n"
        "+\tif (poc_outweighs(poc_task_weight(p), poc_task_weight(donor))) {\n"
        "+\t\tresched_curr(rq);\n"
        "+\t\treturn;\n"
        "+\t}\n"
        "+#endif\n"
        " \tresched_curr_lazy(rq);\n"
        " }\n"
    )
    # Linux 7.3 renamed sched_entity::load to h_load; Valve 7.2 keeps load.
    hload_old = "+\treturn p->se.h_load.weight;\n"
    hload_new = "+\treturn p->se.load.weight;\n"
    for old, new, name in ((fair_old, fair_new, "reweight_entity"),
                           (topo_old, topo_new, "build_sched_domains"),
                           (enqueue_old, enqueue_new, "enqueue_task_fair"),
                           (dequeue_old, dequeue_new, "__dequeue_task"),
                           (include_old, include_new, "poc_sync include"),
                           (curr_old, curr_new, "wakeup curr"),
                           (outweighs_old, outweighs_new, "poc_outweighs"),
                           (hload_old, hload_new, "poc_task_weight h_load")):
        if text.count(old) != 1:
            raise PortError(f"POC v3.1.0 {name} hunk changed upstream")
        text = text.replace(old, new, 1)
    if text.count("+\t\tweight += curr->h_load.weight;\n") != 1:
        raise PortError("POC v3.1.0 poc_rq_weight h_load hunk changed upstream")
    text = text.replace("+\t\tweight += curr->h_load.weight;\n",
                        "+\t\tweight += curr->load.weight;\n", 1)
    return text


def adapt_patch(text, fair_source=None, sched_header=None, include_source=None):
    text = adapt_v310_valve_contexts(reviewed_v302_valve_context(text))
    s,e=section_bounds(text,SECTION_HEADER,"kernel/sched/sched.h"); h,n,body=reviewed_sched_field_hunk(text,s,e)
    field=V310_ADDITIONS if V310_ADDITIONS in body else CURRENT_ADDITIONS if CURRENT_ADDITIONS in body else LEGACY_ADDITIONS

    # Preserve the locked native 7.2 POC revision. The 3.0.0 overlap is the
    # wakeup class guard; older reviewed layouts overlap the poc_sync type
    # insertion and DEQUEUE_SLEEP hook. Rebase only those exact hunks.
    if field in (CURRENT_ADDITIONS, V310_ADDITIONS) and is_native_72_sched_context(body):
        if any(subject in text for subject in V300_SUPPORTED_SUBJECTS):
            validate_v300_shape(text)
            if sched_header is None and fair_source is None and include_source is None:
                return text
            if fair_source is None:
                raise PortError("native 7.2 POC 3.0.x adaptation requires fair.c")
            return adapt_native_72_v300_wakeup_overlap(text, fair_source)

        adapted=text[:h]+text[n:]
        if "poc_idle_committed" in sched_section(adapted): raise PortError("rq::poc_idle_committed hunk remains in sched.h")

        reviewed_addition_hunk(
            text, INCLUDE_SCHED_SECTION_HEADER, CURRENT_POC_SYNC_ADDITIONS,
            "native 7.2 poc_sync"
        )
        reviewed_addition_hunk(
            text, FAIR_SECTION_HEADER, CURRENT_POC_SLEEP_ADDITIONS,
            "native 7.2 poc_sync_note_sleep"
        )
        if sched_header is None and fair_source is None and include_source is None:
            return text
        if sched_header is None or fair_source is None or include_source is None:
            raise PortError("native 7.2 adaptation requires sched.h, fair.c and include/linux/sched.h")

        # Keep the rq fields at the native NO_HZ/UCLAMP boundary selected by
        # POC 3.x. The existing native anchor port is fail-closed.
        adapted=insert_sched_hunk(adapted,sched_hunk(sched_header,field))
        adapted=adapt_native_72_include_overlap(adapted,include_source)
        adapted=adapt_native_72_fair_overlap(adapted,fair_source)
        return adapt_idle_sibling_hunk(adapted,fair_source)

    # Reviewed compatibility path for older POC layouts.
    adapted=text[:h]+text[n:]
    if "poc_idle_committed" in sched_section(adapted): raise PortError("rq::poc_idle_committed hunk remains in sched.h")
    if sched_header is not None: adapted=insert_sched_hunk(adapted,sched_hunk(sched_header,field))
    return adapt_idle_sibling_hunk(adapted,fair_source)

def main():
    p=argparse.ArgumentParser(); p.add_argument("--validate",action="store_true"); p.add_argument("patch",type=Path); p.add_argument("output",type=Path,nargs="?"); p.add_argument("sched_header",type=Path,nargs="?"); p.add_argument("fair_source",type=Path,nargs="?"); a=p.parse_args()
    if a.validate:
        if a.output or a.sched_header or a.fair_source: p.error("--validate accepts only the upstream patch path")
        try: adapt_patch(a.patch.read_text(encoding="utf-8"))
        except (UnicodeDecodeError,PortError) as exc: raise SystemExit(f"POC Valve port failed: {exc}") from exc
        print("POC Valve adapter accepted the current upstream hunk; the exact source bytes are recorded in patch-lock.json"); return
    if not a.output or not a.sched_header or not a.fair_source: p.error("output, sched_header and fair_source are required unless --validate is used")
    sched_path=a.sched_header.resolve()
    tree_root=sched_path.parents[2]
    include_path=tree_root/"include/linux/sched.h"
    try:
        patch_text=a.patch.read_text(encoding="utf-8")
        native_ok, native_error = native_patch_applies(tree_root, a.patch.resolve())
        if native_ok:
            a.output.write_text(patch_text, encoding="utf-8", newline="\n")
            print("Locked native POC patch applies cleanly after prior Valve/BORE patches; no port required")
            return

        include_source = (
            include_path.read_text(encoding="utf-8") if include_path.is_file() else None
        )
        out=adapt_patch(
            patch_text,
            a.fair_source.read_text(encoding="utf-8"),
            a.sched_header.read_text(encoding="utf-8"),
            include_source,
        )
    except (UnicodeDecodeError,OSError,PortError) as exc:
        detail = (
            f"; native check: {native_error}"
            if "native_error" in locals() and native_error
            else ""
        )
        raise SystemExit(f"POC Valve port failed: {exc}{detail}") from exc
    a.output.write_text(out,encoding="utf-8",newline="\n"); print("Prepared the locked upstream POC patch by porting only reviewed Valve/BORE overlap hunks")
if __name__=="__main__": main()
