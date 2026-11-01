#!/usr/bin/env python3
"""
webmatch - tiny HTTPS server for audio fingerprint identification.

  python3 server.py [port]           # default 8443 (HTTPS, self-signed)

Endpoints:
  GET  /                 Shazam-style page
  GET  /afp_core.{js,wasm}  in-browser fingerprint module (if built)
  POST /match            audio blob  -> ffmpeg fingerprint -> afp_db lookup
  POST /matchfp          hash JSONL  -> afp_db lookup (no audio, no ffmpeg)
  POST /scan[?tempo=1]   mix audio   -> streaming NDJSON tracklist

HTTPS is required so browsers allow getUserMedia (mic); accept the self-signed
cert warning once.
"""
import http.server, ssl, subprocess, tempfile, os, json, re, sys

HOME   = os.path.expanduser("~")
HERE   = os.path.dirname(os.path.abspath(__file__))
FF     = os.environ.get("FFMPEG",      f"{HOME}/ffmpeg-src/ffmpeg")
AFP_DB = os.environ.get("AFP_DB",      f"{HOME}/audio_fingerprint/afp_db")
DB     = os.environ.get("AFP_MUSIC_DB",f"{HOME}/audio_fingerprint/music.db")
CERT   = os.environ.get("WEBMATCH_CERT", os.path.join(HERE, "cert.pem"))
KEY    = os.environ.get("WEBMATCH_KEY",  os.path.join(HERE, "key.pem"))
SCAN   = os.environ.get("AFP_SCAN",  f"{HOME}/audio_fingerprint/afp_scan.py")
PL_DB  = os.environ.get("AFP_PL_DB", f"{HOME}/audio_fingerprint/music_pl.db")
HOP    = round(1024 * 0.5) / 11025

PAGE = r"""<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>fingerprint</title>
<style>
 *{box-sizing:border-box}
 body{margin:0;min-height:100vh;font-family:system-ui,-apple-system,sans-serif;color:#fff;
   background:radial-gradient(circle at 50% 28%,#2aa5ff 0%,#0c63e4 46%,#06267a 100%);
   display:flex;flex-direction:column;align-items:center;justify-content:center;gap:20px;padding:34px}
 #brand{position:fixed;top:20px;font-weight:700;letter-spacing:.5px;font-size:19px;opacity:.9}
 .tapwrap{position:relative;display:grid;place-items:center;margin-top:8px}
 .btn{position:relative;width:210px;height:210px;border-radius:50%;border:0;cursor:pointer;z-index:2;
   background:rgba(255,255,255,.16);display:grid;place-items:center;box-shadow:0 12px 44px rgba(0,0,0,.28);transition:.15s}
 .btn:active{transform:scale(.96)}
 .btn svg{width:92px;height:92px;fill:none;stroke:#fff;stroke-width:5;opacity:.95}
 .ring{position:absolute;width:210px;height:210px;border-radius:50%;border:2px solid rgba(255,255,255,.45);animation:pulse 2.6s ease-out infinite}
 .ring:nth-child(2){animation-delay:.9s}.ring:nth-child(3){animation-delay:1.8s}
 @keyframes pulse{0%{transform:scale(1);opacity:.55}100%{transform:scale(1.75);opacity:0}}
 .rec .btn{background:rgba(255,72,72,.4)} .rec .ring{animation-duration:1.1s;border-color:rgba(255,120,120,.6)}
 #tap{font-size:21px;font-weight:600} #sub{opacity:.85;font-size:14px}
 #sub a{color:#fff;text-decoration:underline;cursor:pointer;margin:0 4px}
 #wlabel{opacity:.5;font-size:13px;cursor:pointer}
 #out{min-height:30px;width:min(560px,92vw);text-align:center}
 .card{background:rgba(255,255,255,.15);border-radius:18px;padding:18px 22px;backdrop-filter:blur(6px)}
 .title{font-size:23px;font-weight:700} .meta{opacity:.82;font-size:14px}
 .none{opacity:.85} .err{color:#ffd6d6} .spin{opacity:.85}
 #tl .row{padding:7px 2px;border-bottom:1px solid rgba(255,255,255,.16);text-align:left}
 body.hot:after{content:'drop to identify';position:fixed;inset:0;z-index:9;
   background:rgba(8,36,110,.9);display:grid;place-items:center;font-size:30px;font-weight:700}
</style></head><body>
<div id=brand>🔊 fingerprint</div>
<div class=tapwrap id=tw>
  <span class=ring></span><span class=ring></span><span class=ring></span>
  <button class=btn id=mic aria-label=listen>
    <svg viewBox="0 0 100 100"><circle cx=50 cy=50 r=11></circle><circle cx=50 cy=50 r=25></circle><circle cx=50 cy=50 r=39></circle></svg>
  </button>
</div>
<div id=tap>Tap to identify</div>
<div id=sub><a id=pick>drop or pick a file</a>·<a id=scanbtn>scan a mix</a></div>
<label id=wlabel><input type=checkbox id=wasmck disabled> fingerprint in browser</label>
<div id=out></div>
<input id=file type=file accept="audio/*,video/*" hidden>
<input id=mixfile type=file accept="audio/*,video/*" hidden>
<script>
const $=id=>document.getElementById(id);
const out=$('out'),tw=$('tw'),mic=$('mic'),file=$('file'),mixfile=$('mixfile'),
      wasmck=$('wasmck'),wlabel=$('wlabel'),tap=$('tap');
let afp=null;   // the pure-JS fingerprint() once /afp_core.js loads
function show(h){out.innerHTML=h}
function fmt(t){return Math.floor(t/60)+':'+String(Math.floor(t%60)).padStart(2,'0')}
function render(j){
  if(j.error) return show('<div class="card err">error: '+j.error+'</div>');
  if(j.match) show('<div class=card><div class=title>'+j.title+'</div>'+
    '<div class=meta>'+j.votes+' votes · at '+j.offset.toFixed(1)+'s</div></div>');
  else show('<div class="card none">no confident match</div>');
}
function encodeWav(s,sr){
  const b=new ArrayBuffer(44+s.length*2),v=new DataView(b);
  const w=(o,t)=>{for(let i=0;i<t.length;i++)v.setUint8(o+i,t.charCodeAt(i))};
  w(0,'RIFF');v.setUint32(4,36+s.length*2,true);w(8,'WAVE');w(12,'fmt ');
  v.setUint32(16,16,true);v.setUint16(20,1,true);v.setUint16(22,1,true);
  v.setUint32(24,sr,true);v.setUint32(28,sr*2,true);v.setUint16(32,2,true);v.setUint16(34,16,true);
  w(36,'data');v.setUint32(40,s.length*2,true);
  let o=44;for(let i=0;i<s.length;i++){let x=Math.max(-1,Math.min(1,s[i]));v.setInt16(o,x<0?x*0x8000:x*0x7fff,true);o+=2;}
  return new Blob([b],{type:'audio/wav'});
}
// decode + resample to 11025 mono; optionally cap seconds
async function toMono(blob,secs){
  const ac=new (window.AudioContext||window.webkitAudioContext)();
  const a=await ac.decodeAudioData(await blob.arrayBuffer()); ac.close();
  const off=new OfflineAudioContext(1,Math.ceil(a.duration*11025),11025);
  const s=off.createBufferSource(); s.buffer=a; s.connect(off.destination); s.start();
  let pcm=(await off.startRendering()).getChannelData(0);
  if(secs){const cap=Math.min(pcm.length,secs*11025); if(cap<pcm.length) pcm=pcm.subarray(0,cap);}
  return pcm;
}
// in-browser fingerprint (pure JS) → hash JSONL
async function fpBlob(blob){ return afp(await toMono(blob,25)); }
async function post(url,body){show('<span class=spin>identifying…</span>');
  try{const r=await fetch(url,{method:'POST',body});render(await r.json());}
  catch(e){show('<div class="card err">'+e+'</div>')}}
// identify any blob: WASM path (hashes only) if enabled, else upload audio
async function identify(blob){
  if(afp&&wasmck.checked){show('<span class=spin>fingerprinting in browser…</span>');
    try{return post('/matchfp',await fpBlob(blob));}catch(e){return show('<div class="card err">'+e+'</div>');}}
  return post('/match',blob);
}
async function matchFile(f){
  if(afp&&wasmck.checked) return identify(f);
  show('<span class=spin>decoding clip…</span>');
  let blob; try{blob=encodeWav(await toMono(f,25),11025);}catch(e){blob=f;}
  return post('/match',blob);
}
// mic
mic.onclick=async()=>{
  try{
    const stream=await navigator.mediaDevices.getUserMedia({audio:true});
    // beat-reactive visual: scale the circle to live bass energy
    const ac=new (window.AudioContext||window.webkitAudioContext)();
    const an=ac.createAnalyser(); an.fftSize=512; an.smoothingTimeConstant=0.55;
    ac.createMediaStreamSource(stream).connect(an);
    const freq=new Uint8Array(an.frequencyBinCount); let raf;
    (function viz(){
      an.getByteFrequencyData(freq);
      let e=0; for(let i=0;i<14;i++) e+=freq[i]; e=e/(14*255);        // 0..1 bass
      mic.style.transform='scale('+(1+e*0.55).toFixed(3)+')';
      mic.style.background='rgba(255,255,255,'+(0.16+e*0.32).toFixed(3)+')';
      raf=requestAnimationFrame(viz);
    })();
    const stopViz=()=>{cancelAnimationFrame(raf);ac.close().catch(()=>{});mic.style.transform='';mic.style.background='';};
    const rec=new MediaRecorder(stream),chunks=[];
    rec.ondataavailable=e=>chunks.push(e.data);
    rec.onstop=()=>{stopViz();identify(new Blob(chunks));stream.getTracks().forEach(t=>t.stop());
      tw.classList.remove('rec');tap.textContent='Tap to identify';};
    rec.start();tw.classList.add('rec');tap.textContent='Listening…';
    setTimeout(()=>rec.stop(),8000);
  }catch(e){show('<div class="card err">mic blocked: '+e+'</div>')}
};
// file pick + drag/drop
$('pick').onclick=()=>file.click();
file.onchange=e=>{if(e.target.files[0])matchFile(e.target.files[0])};
['dragenter','dragover'].forEach(ev=>document.addEventListener(ev,e=>{e.preventDefault();document.body.classList.add('hot')}));
['dragleave','drop'].forEach(ev=>document.addEventListener(ev,e=>{e.preventDefault();if(ev!=='dragleave'||e.clientX===0)document.body.classList.remove('hot')}));
document.addEventListener('drop',e=>{e.preventDefault();document.body.classList.remove('hot');if(e.dataTransfer.files[0])matchFile(e.dataTransfer.files[0])});
// mix scan (streaming)
$('scanbtn').onclick=()=>mixfile.click();
mixfile.onchange=async e=>{
  const f=e.target.files[0]; if(!f) return;
  show('<span class=spin>decoding mix…</span>');
  let blob; try{blob=encodeWav(await toMono(f),11025);}catch(err){return show('<div class="card err">'+err+'</div>')}
  out.innerHTML='<div class=card><div class=meta id=sm>scanning…</div><div id=tl style="margin-top:8px"></div></div>';
  const tl=$('tl'),sm=$('sm'); let count=0,dur=0;
  try{
    const r=await fetch('/scan',{method:'POST',body:blob});
    const rd=r.body.getReader(),dec=new TextDecoder(); let b='';
    for(;;){const {value,done}=await rd.read(); if(done)break;
      b+=dec.decode(value,{stream:true}); let nl;
      while((nl=b.indexOf('\n'))>=0){const line=b.slice(0,nl).trim(); b=b.slice(nl+1);
        if(!line)continue; let j; try{j=JSON.parse(line)}catch(_){continue}
        if(j.duration!=null){dur=j.duration;sm.textContent='scanning '+fmt(dur)+' mix… (live)';}
        else if(j.done){sm.textContent=count+' song'+(count==1?'':'s')+' in '+fmt(dur);}
        else if(j.title){count++;const tp=(j.tempo)?' <span class=meta>[tempo '+(j.tempo>0?'+':'')+j.tempo+'%]</span>':'';
          tl.insertAdjacentHTML('beforeend','<div class=row><span class=meta>'+fmt(j.start)+'</span> &nbsp; '+j.title+tp+'</div>');}
      }
    }
    if(!count)sm.textContent='no songs identified';
  }catch(err){sm.textContent='error: '+err}
};
// load the pure-JS fingerprint module → enable private (on-device) mode by default
(async()=>{try{const m=await import('/afp_core.js');afp=m.fingerprint;
  wasmck.disabled=false;wasmck.checked=true;wlabel.style.opacity=.85;wlabel.title='on-device fingerprinting ready';
  }catch(e){wlabel.title='fingerprint module failed to load';}})();
</script></body></html>"""

class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, code, body, ctype="application/json"):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        p = self.path.split("?")[0]
        if p in ("/", "/index.html"):
            return self._send(200, PAGE, "text/html; charset=utf-8")
        if p in ("/afp_core.js", "/afp_core.wasm"):
            fp = os.path.join(HERE, p.lstrip("/"))
            if os.path.exists(fp):
                ct = "application/wasm" if fp.endswith(".wasm") else "text/javascript"
                with open(fp, "rb") as f:
                    return self._send(200, f.read(), ct)
            return self._send(404, "{}")
        self._send(404, "{}")

    def do_POST(self):
        path = self.path.split("?")[0]
        if path not in ("/match", "/scan", "/matchfp"):
            return self._send(404, "{}")
        n = int(self.headers.get("Content-Length", 0))
        if not n or n > 300_000_000:
            return self._send(400, json.dumps({"error": "bad size"}))
        data = self.rfile.read(n)

        if path == "/matchfp":          # body is already fingerprint JSONL (no audio)
            jl2 = tempfile.NamedTemporaryFile(suffix=".jsonl", delete=False)
            jl2.write(data); jl2.close()
            try:
                out = subprocess.run([AFP_DB, "lookup", DB, jl2.name, str(HOP)],
                                     capture_output=True, text=True, timeout=120).stdout.strip()
            except Exception as e:
                return self._send(500, json.dumps({"error": str(e)}))
            finally:
                try: os.unlink(jl2.name)
                except OSError: pass
            m = re.search(r'track #\d+ "(.*?)"\s+votes=(\d+).*?offset=([\d.]+)s', out)
            if m and "no confident" not in out:
                return self._send(200, json.dumps({"match": True, "title": m.group(1),
                                                   "votes": int(m.group(2)), "offset": float(m.group(3))}))
            return self._send(200, json.dumps({"match": False, "raw": out}))

        src = tempfile.NamedTemporaryFile(suffix=".bin", delete=False); src.write(data); src.close()
        jl = src.name + ".jsonl"
        try:
            subprocess.run([FF, "-hide_banner", "-loglevel", "error", "-vn", "-i", src.name,
                            "-af", f"afingerprint=filename={jl}", "-f", "null", "/dev/null"],
                           check=True, timeout=300)
            if path == "/scan":
                cmd = ["python3", "-u", SCAN, DB, jl, "--stream", "--window", "20", "--step", "10"]
                if "tempo=1" in self.path and os.path.exists(PL_DB):
                    cmd += ["--tempo", PL_DB]
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.end_headers()
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)
                try:
                    for line in proc.stdout:
                        self.wfile.write(line.encode()); self.wfile.flush()
                finally:
                    proc.wait()
                return
            out = subprocess.run([AFP_DB, "lookup", DB, jl, str(HOP)],
                                 capture_output=True, text=True, timeout=120).stdout.strip()
        except Exception as e:
            return self._send(500, json.dumps({"error": str(e)}))
        finally:
            for pth in (src.name, jl):
                try: os.unlink(pth)
                except OSError: pass
        m = re.search(r'track #\d+ "(.*?)"\s+votes=(\d+).*?offset=([\d.]+)s', out)
        if m and "no confident" not in out:
            res = {"match": True, "title": m.group(1), "votes": int(m.group(2)), "offset": float(m.group(3))}
        else:
            res = {"match": False, "raw": out}
        self._send(200, json.dumps(res))

if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8443
    httpd = http.server.ThreadingHTTPServer(("0.0.0.0", port), H)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(CERT, KEY)
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    print(f"webmatch: https://0.0.0.0:{port}  (DB={DB})")
    httpd.serve_forever()
