/* NAP 0.7 state viewer: feature vectors are the kernel's normalized inputs. */
"use strict";
const record = 5448, floats = 1360;
const magic = bytes => String.fromCharCode(...bytes.subarray(0, 8));
function decodeRecord(bytes) {
  if (bytes.length !== record || magic(bytes) !== "NAPMOD07") throw Error("Invalid 0.7 coefficient record");
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  return Array.from({length:floats}, (_, i) => {
    const v=view.getFloat32(8+4*i,true);
    if (!Number.isFinite(v)||Math.abs(v)>1024) throw Error("Invalid coefficient");
    return v;
  });
}
async function decode(bytes) {
  if (magic(bytes)==="NAPMOD07") return [[null,decodeRecord(bytes)]];
  if (bytes.length<76 || magic(bytes)!=="NAPSET07") throw Error("Expected a NAP 0.7 export (not a 0.6 model)");
  const view=new DataView(bytes.buffer,bytes.byteOffset,bytes.byteLength), n=view.getUint32(8,true);
  if (!n || n>8192 || bytes.length!==44+n*(4+record)+32) throw Error("Truncated or invalid export");
  const sum=new Uint8Array(await globalThis.crypto.subtle.digest("SHA-256", bytes.subarray(0,-32)));
  if (!sum.every((v,i)=>v===bytes[bytes.length-32+i])) throw Error("Export checksum failed");
  const cpus=new Set();
  return Array.from({length:n},(_,i)=>{
    const p=44+i*(4+record), cpu=view.getUint32(p,true);
    if(cpus.has(cpu)) throw Error("Duplicate CPU in export");
    cpus.add(cpu);
    return [cpu,decodeRecord(bytes.subarray(p+4,p+4+record))];
  });
}
const f=Math.fround;
function defaultModel(cpu=0){
  let seed=(Math.imul(cpu,2654435761)+1)>>>0;
  return Array.from({length:floats},(_,i)=>{
    if(i>=256)return 0;
    let v=0;
    for(let j=0;j<3;j++){
      let s=seed||0x9e3779b9;
      s^=s<<13;s^=s>>>17;s^=s<<5;seed=s>>>0;
      v=f(v+f((seed>>>8)*(2/16777216)-1));
    }
    return f(v*.25);
  });
}
function forward(w, x, mode="nn"){
  if(w.length!==floats||x.length!==16||x.some(v=>!Number.isFinite(v)))throw Error("Expected 16 finite input features");
  const dot=(n,bias,cell)=>{let a=bias;for(let i=0;i<n;i++)a=f(a+f(cell(i)));return a;};
  const h=Array.from({length:16},(_,j)=>f(Math.tanh(Math.max(-9,Math.min(9,dot(16,w[256+j],i=>x[i]*w[i*16+j]))))));
  return Array.from({length:32},(_,o)=>{
    const c= mode==="linear" ? dot(16,w[1328+o],i=>x[i]*w[816+i*32+o])
                            : dot(16,w[784+o],i=>h[i]*w[272+i*32+o]);
    return f(Math.exp(Math.max(-8,Math.min(8,c))));
  });
}
if(typeof module!=="undefined")module.exports={decodeRecord,decode,defaultModel,forward};
