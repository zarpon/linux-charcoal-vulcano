#!/usr/bin/env python3
import errno
import json
import os
from pathlib import Path
import runpy
import shutil
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
TOOLS = Path(os.environ.get("NAP_TOOLS_TEST_SOURCE_DIR", ROOT / "nap-tools"))
N = runpy.run_path(str(TOOLS / "napctl-v7"))
GOOD = N["MODEL_MAGIC"] + N["COEFF"].pack(*([.125] * 1360))


class NapV7(unittest.TestCase):
    def test_file_family_integrity_and_cpu_ownership(self):
        payload = N["encode"](b"a" * 32, [(2, GOOD), (7, GOOD)])
        self.assertEqual(N["parse"](payload), (b"a" * 32, [(2, GOOD), (7, GOOD)]))
        for data in (b"NAPWGT01" + GOOD[8:], payload[:-1], payload[:-1] + bytes([payload[-1] ^ 1]),
                     N["encode"](b"a" * 32, [(2, GOOD), (2, GOOD)])):
            with self.subTest(data=data[:8]), self.assertRaises(ValueError):
                N["parse"](data)
        rotten = GOOD[:8] + struct.pack("<f", float("inf")) + GOOD[12:]
        with self.assertRaises(ValueError):
            N["coefficients"](rotten)

    def test_restore_offsets_and_signature(self):
        payload = N["encode"](b"b" * 32, [(1, GOOD), (3, GOOD)])
        with patch("os.pwrite", return_value=len(GOOD)) as write:
            with self.assertRaises(ValueError):
                N["restore"](42, payload, [1, 2], b"c" * 32, False)
            write.assert_not_called()
            self.assertEqual(N["restore"](42, payload, [1, 2], b"b" * 32, False), 1)
            write.assert_called_once_with(42, GOOD, len(GOOD))
        with patch("os.pwrite", return_value=1), self.assertRaises(OSError):
            N["write"](42, 0, GOOD)

    def test_does_not_hide_real_read_errors(self):
        with patch("os.pread", side_effect=[OSError(errno.ENODATA, ""), GOOD]):
            self.assertEqual(N["collect"](3, [0, 1]), [(1, GOOD)])
        with patch("os.pread", side_effect=OSError(errno.EIO, "")), self.assertRaises(OSError):
            N["collect"](3, [0, 1])
        with patch("os.pread", side_effect=[GOOD, OSError(errno.EAGAIN, "")]):
            with self.assertRaisesRegex(OSError, "CPU 1 still has a queued model"):
                N["collect"](3, [0, 1])

    def test_bad_or_foreign_current_does_not_replace_compatible_backup(self):
        machine = b"a" * 32
        backup = N["encode"](machine, [(1, GOOD)])
        for failure in ("oversized", "invalid", "foreign"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as d:
                current, previous = Path(d) / "state-v7", Path(d) / "state-v7.prev"
                previous.write_bytes(backup)
                if failure == "oversized":
                    with current.open("wb") as fd:
                        fd.truncate(N["MAX_FILE"] + 1)
                elif failure == "foreign":
                    current.write_bytes(N["encode"](b"b" * 32, [(0, GOOD)]))
                else:
                    current.write_bytes(b"bad state")
                N["save_snapshot"](current, previous, machine, [(2, GOOD)])
                self.assertEqual(N["parse"](current.read_bytes()), (machine, [(2, GOOD)]))
                self.assertEqual(previous.read_bytes(), backup)

    def test_save_rotates_compatible_state_and_propagates_read_failure(self):
        machine = b"a" * 32
        with tempfile.TemporaryDirectory() as d:
            current, previous = Path(d) / "state-v7", Path(d) / "state-v7.prev"
            before = N["encode"](machine, [(1, GOOD)])
            current.write_bytes(before)
            with patch.dict(N["save_snapshot"].__globals__,
                            {"get": Mock(side_effect=PermissionError("denied"))}):
                with self.assertRaises(PermissionError):
                    N["save_snapshot"](current, previous, machine, [(2, GOOD)])
            self.assertEqual(current.read_bytes(), before)
            self.assertFalse(previous.exists())
            N["save_snapshot"](current, previous, machine, [(2, GOOD)])
            self.assertEqual(previous.read_bytes(), before)
            self.assertEqual(N["parse"](current.read_bytes()), (machine, [(2, GOOD)]))

    def test_production_installs_modern_and_legacy_backends(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            k = root / "nap"
            k.mkdir()
            (k / "nap.c").write_text('#include "nap-state-v7.inc"\nnap_state_apply(d, ops, dev->cpu);\n')
            (k / "nap-state-v7.inc").write_bytes((ROOT / "patches/nap/nap-state-v7.inc").read_bytes())
            subprocess.run(["python3", str(TOOLS/"install-tools.py"), "--source-dir", str(TOOLS),
                            "--kernel-dir", str(k), "--destdir", str(root/"pkg")], check=True)
            pkg = root / "pkg"
            legacy = pkg / "usr/lib/nap/tools/napctl-legacy"
            self.assertEqual(legacy.read_bytes(), (TOOLS / "napctl").read_bytes())
            modern = pkg / "usr/lib/nap/tools/napctl"
            self.assertEqual(modern.read_bytes(), (TOOLS / "napctl-v7").read_bytes())
            viewer = pkg / "usr/share/nap/napviz.html"
            self.assertNotIn("/* NAPV7_CORE */", viewer.read_text())
            self.assertTrue(viewer.with_name("napviz-legacy.html").is_file())
            for entry in ("nap-state.service", "nap-state-save.service", "nap-state-save.timer"):
                unit = (pkg / "usr/lib/systemd/system" / entry).read_text()
                self.assertIn("ConditionPathExists=|/dev/nap-model-state", unit)
                self.assertIn("ConditionPathExists=|/sys/devices/system/cpu/nap/weights", unit)

    @unittest.skipUnless(shutil.which("node"), "node unavailable")
    def test_viewer_reads_same_bytes_and_checks_integrity(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "fixture"
            path.write_bytes(N["encode"](b"x" * 32, [(7, GOOD)]))
            subprocess.run(["node", "-e", """
const [m,p]=process.argv.slice(1);const n=require(m), fs=require('node:fs');
(async()=>{const data=fs.readFileSync(p);const [[cpu,w]]=await n.decode(data);
 if(cpu!==7||w.some(x=>x!==.125))throw Error('record/order');
 if(n.forward(w,Array(16).fill(0),'linear').some(x=>Math.abs(x-Math.exp(.125))>1e-6))throw Error('linear');
 data[data.length-1]^=1;
 try{await n.decode(data);}catch(e){if(e.message==='Export checksum failed')return;throw e;}
 throw Error('corrupt state accepted');
})().catch(e=>{console.error(e);process.exit(1)});
""", str(TOOLS/"napviz-v7.js"), str(path)], check=True)

    @unittest.skipUnless(os.getenv("NAP_V7_KERNEL_SOURCE") and shutil.which("cc") and shutil.which("node"),
                         "exact NAP source, C compiler and node are required")
    def test_viewer_matches_upstream_scalar_kernel(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            c = root/"ref.c"
            c.write_text("""
#include <stdio.h>
#define NAP_VL 1
#define NAP_SYM(n) test_ ## n
#include "nap_fpu_impl.h"
int main(void) {
  struct nap_model m;
  nap_fpu_setup();
  test_init(&m, 1);
  fwrite(m.W1,1,sizeof(m.W1),stdout);
  float x[16], h[16], c[32], e[32];
  for(int j=0;j<16;j++) x[j]=(float)(j-8)/16.0f;
  for(int i=0;i<16;i++) for(int j=0;j<32;j++) {
    m.W2[i][j]=(float)((i*7+j*3)%19-9)/64.0f;
    m.Wl[i][j]=(float)((i*3+j*5)%23-11)/32.0f;
  }
  for(int j=0;j<32;j++){m.b2[j]=(float)(j-17)/64.0f;m.bl[j]=(float)(j-13)/32.0f;}
  forward(&m,x,h,c,e); fwrite(e,1,sizeof(e),stdout);
  forward_lin(&m,x,c,e); fwrite(e,1,sizeof(e),stdout);
}
""")
            binary=root/"ref"
            subprocess.run(["cc", "-O2", "-ffp-contract=off", "-ffunction-sections", "-fdata-sections",
                            "-Wl,--gc-sections", "-I", os.environ["NAP_V7_KERNEL_SOURCE"],
                            str(c), str(Path(os.environ["NAP_V7_KERNEL_SOURCE"]) / "nap_fpu.c"),
                            "-o", str(binary)], check=True)
            reference = list(struct.unpack("<320f", subprocess.check_output([str(binary)])))
            actual = json.loads(subprocess.check_output(["node", "-e", """
const n=require(process.argv[1]),w=n.defaultModel(), x=Array.from({length:16},(_,j)=>(j-8)/16);
for(let i=0;i<16;i++)for(let j=0;j<32;j++){
 w[272+i*32+j]=((i*7+j*3)%19-9)/64;w[816+i*32+j]=((i*3+j*5)%23-11)/32;
}
for(let j=0;j<32;j++){w[784+j]=(j-17)/64;w[1328+j]=(j-13)/32;}
console.log(JSON.stringify([...w.slice(0,256),...n.forward(w,x),...n.forward(w,x,'linear')]));
""",str(TOOLS/"napviz-v7.js")]))
            self.assertEqual(reference[:256],actual[:256])
            self.assertLess(max(abs(a-b) for a,b in zip(reference[256:],actual[256:])), 2e-6)


if __name__ == "__main__":
    unittest.main()
