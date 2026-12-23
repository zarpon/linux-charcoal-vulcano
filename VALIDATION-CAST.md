# Complete CAST 0.3.0 Valve port — 2026-11-29

## Problem and scope

A Steam Deck was reported to reboot when opening ChatGPT in Desktop Mode.
Review found a concrete integration defect in the previous CAST port:
`lru_reparent_memcg()` did not call `lru_cast_reparent()`.

The previous adapter used the official CAST 0.3.0 patch for Linux 6.18.62,
checked equality of the 58 new CAST files, and applied the bridge with GNU
patch fuzz. Linux 6.18 does not have the objcg-based LRU reparent integration
needed on Valve 7.2. Equality of the new files therefore did not establish
completeness of the integration with the host kernel.

CAST 0.3.0 keeps private `cold` and `wait[]` lists in each lruvec. During memcg
offlining, the missing hook left those lists in the child while the stock LRU
lists and accounting moved to the parent. Later freeing the child could leave
folios linked to freed list heads. The hook also arranges retagging of the
folios. This is a potential list corruption/use-after-free defect.

The new hook is inside `mm/swap.c:lru_reparent_memcg()`, before `for_each_lru()`.
Valve's `memcg_reparent_objcgs()` already holds both child and parent lruvec
locks through `reparent_locks()`, satisfying the CAST hook's locking contract.

**The user's reboot has not been reproduced or diagnosed from device logs.**
The defect is a plausible cause, but a successful build or this code review
cannot identify the cause of a particular device reboot.

## Authenticated source and complete port

| Item | Identity |
| --- | --- |
| CAST version | 0.3.0, latest upstream at review time |
| Upstream repository | `firelzrd/lru_cast` |
| Upstream commit | `c2aed944f2b7ca9fdf6ab549eccdf5b5f4f64812` |
| Selected upstream patch | `patches/0001-7.3-rc7-lru_cast-v0.3.0.patch` |
| Upstream SHA256 | `962359849dfbe6a7a67120cbeb2137d583e3d620b3e40f0bf4f4f161fc17010c` |
| Target | `evlaV/linux-integration`, tag `7.2.7-valve2` |
| Target commit | `31504582a07316ae0e8a8fb3b8fdc39d94842816` |
| Complete port | `patches/ports/0001-7.2.7-valve2-lru_cast-v0.3.0.patch` |
| Port SHA256 | `052162dc586891fbaac441b205761b675a120bffef3fc00fa52f2a22598ea6eb` |

The complete original upstream patch is included under `patches/upstream/`.
The JSON manifest next to the port records all provenance and the SHA256 of
every affected source file before and after application.

There is no native 7.2 variant of CAST 0.3.0. Its official 6.18.62 variant
provides the implementation for the pre-7.3 swap I/O API. The last native
7.2.13 / CAST 0.2.11 patch was consulted for host contexts and hook placement;
no old CAST implementation was retained. Both reference commits and hashes
are recorded in the manifest.

The result contains **83 complete file diffs: 58 new CAST files and 25 host
integration files**. Every new CAST file is byte-identical to upstream 0.3.0.
All integration additions/removals from the same-version pre-7.3 implementation
are retained, plus the missing memcg reparent hook. Differences in context
preserve the Valve scheduler donor, `leafops`, lruvec locking, MGLRU switching,
multi-entry PTE notifiers, shadow accounting and the `swap_iocb` API.

## Build enforcement

The adapter still tries the selected latest upstream patch first. Its small,
reviewed context adaptations remain available. If a full Valve port is needed:

1. Require the reviewed upstream SHA256 and exact Valve commit.
2. Authenticate the bundled original and complete port.
3. Compare all 58 CAST core files with the selected upstream source.
4. Verify the complete file inventory and every existing file's preimage hash
   and mode; require every new file to be absent.
5. Require strict `git apply --check`; never use fuzz or apply rejected hunks.
6. After application, verify all 83 postimages and modes, the reparent hook in
   its function, and `git apply --reverse --check`.

An altered or incomplete prepared patch cannot fall through to the generic
upstream path during post-application validation. Generic output must be the
complete selected source or an exact, reviewed context adaptation. A newer
source that does not apply directly requires a new reviewed port; an older
native release does not replace it.

`PKGBUILD` and the shared patch applicator run the integration check. The
machine-readable report is `logs/cast-port-validation.json`, alongside the
existing patch lock. CAST remains enabled by default; no runtime tuning,
swappiness policy or unrelated patch family is changed.

## Validation performed

- Applied the full patch to a fresh checkout of the exact Valve commit with
  `git apply --check` and `git apply`, without fuzz or recount.
- Verified all 83 postimage hashes and modes, the 58 upstream core files, and
  reverse application. `git diff --check` and `bash -n PKGBUILD` passed.
- Independently reviewed the complete integration delta and reparent locks.
- Passed the complete local automation gate: **308 Python test executions**
  across the regression files and their nested suites, plus the shell suites.
  This includes 22 complete-port tests and 7 shared-applicator tests.
- Compiled **31 CAST objects**, including SSE2/AVX2/AVX512 assembly, and all
  **16 affected host C objects** with GCC 14.2.0 and `CONFIG_LRU_CAST=y`.
- Compiled the same **16 host objects with `CONFIG_LRU_CAST=n`** to verify
  stub compatibility.
- Verified that enabled `mm/swap.o` references `lru_cast_reparent`, that
  `control.o` defines it, and that disabled `mm/swap.o` has no CAST reference.

The local configuration enabled MEMCG, SWAP, SPARSEMEM, LRU_GEN, transparent
huge pages, ZSWAP and DEBUG_LIST. NUMA and LRU_GEN_ENABLED were disabled.
The original core is preserved: with NUMA disabled, GCC reports the upstream
unused `pgdat` variable in `policy/balance.c`. An initial defconfig build with
WERROR enabled stopped at that warning; the successful validation uses
WERROR disabled, matching the existing Charcoal configuration.

### Isolated runtime regression

Built and linked a complete `bzImage` from the Valve source plus this CAST
port, then booted it under QEMU 10 TCG with 2 vCPUs, 768 MiB RAM and 256 MiB
of disposable swap. The VM had no network or shared host filesystems.
CAST reported `enabled=1`; cgroup v2 memory accounting and DEBUG_LIST were
active. No kernel source was changed for this validation.

The workload in `tests/vm/cast-reparent-smoke.c` requires both a VM-only
sentinel and `cast_vm_smoke=1` on the kernel command line. It completed:

- 64 child cgroups with 16 MiB of mapped tmpfs still charged after process exit;
- removal of each empty child while those pages survived, followed by 16 MiB
  of explicit `memory.reclaim`, refault and data verification;
- 128 MiB of memory pressure every four cycles;
- removal of the parent with surviving cache, followed by more pressure and
  data verification after reparenting to the root cgroup.

All 64 reclaim operations completed. There were no OOM events, OOM kills,
BUGs, Oopses, WARNINGs or list-corruption reports. Counters recorded 3,856,747
pages scanned and 1,121,629 reclaimed. The VM printed `CAST_VM_SMOKE_PASS`
and powered down normally after 51.89 seconds. The result and artifact hashes
are in `tests/vm/cast-reparent-result-20261129.json`.

The Valve x86 defconfig initially lacked a DRM_EXEC provider for its TTM
references. Selecting DRM_QXL, which selects DRM_EXEC, completed the VM link;
this configuration-only adjustment did not change the memory profile or
source code. The VM had no graphics device. This is a memory-lifecycle
regression test; the full Charcoal patch stack is compiled by the PR's Clang
workflow, and the physical Steam Deck/ChatGPT scenario remains untested.

## Device evidence still needed for causal diagnosis

The Steam Deck's previous-boot kernel journal and, if available, pstore data
would distinguish a memory-corruption panic from GPU reset, watchdog, power
or another failure. This change does not claim to have inspected device logs
or installed a replacement kernel. The isolated regression above exercises the affected
memcg lifecycle, but hardware testing and the previous-boot logs are still
needed to connect this defect to the reported reboot.

## SteamOS 3.9 stable refresh: CAST 0.3.2 and BORE 7.1.0r2

For `7.2.15-valve-stable3.9-3` (Valve commit
`113d0e79f3b2c19a79e76f2ac100b84e88067821`), use the latest reviewed
[CAST 0.3.2 manifest](patches/ports/lru-cast-v0.3.2-valve-7.2.15-stable39.json).
The upstream CAST 7.3.10 patch changes only the prefetch header and version
header relative to 0.3.1. Both complete files are carried byte for byte.
The 25 integration files, including the memcg reparent hook and the
present-PTE guard, remain identical to the 0.3.1 stable port. The full
83-file preimage/postimage check remains mandatory.

BORE 7.1.0r2 retains the Valve scheduler context and priority clamp. Its
native x86-64 prefetch implementation supersedes the earlier local Clang
prefetch workaround; other architectures retain literal builtin locality
hints. The unchanged coexistence shim still applies after BORE. Selection
records the upstream revision `7.1.0r2`, while the upstream C version macro
remains `7.1.0`.

The three patches were applied in order to a clean checkout of the exact
Valve commit with strict context checks. This validates integration,
not a full compilation or a hardware boot.
