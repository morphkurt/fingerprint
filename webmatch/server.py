#!/usr/bin/env python3
"""
webmatch - tiny HTTPS server: drag-drop a file or capture the mic, fingerprint
it with the custom FFmpeg af_afingerprint filter, and identify it against the
SQLite DB via afp_db.

  python3 server.py [port]           # default 8443 (HTTPS, self-signed)

Env: FFMPEG, AFP_DB, AFP_MUSIC_DB, WEBMATCH_CERT, WEBMATCH_KEY
HTTPS is required so browsers allow getUserMedia (mic); accept the self-signed
cert warning once.
"""
import http.server, ssl, subprocess, tempfile, os, json, re, sys

HOME   = os.path.expanduser("~")
FF     = os.environ.get("FFMPEG",      f"{HOME}/ffmpeg-src/ffmpeg")
AFP_DB = os.environ.get("AFP_DB",      f"{HOME}/audio_fingerprint/afp_db")
DB     = os.environ.get("AFP_MUSIC_DB",f"{HOME}/audio_fingerprint/music.db")
CERT   = os.environ.get("WEBMATCH_CERT", os.path.join(os.path.dirname(os.path.abspath(__file__)), "cert.pem"))
KEY    = os.environ.get("WEBMATCH_KEY",  os.path.join(os.path.dirname(os.path.abspath(__file__)), "key.pem"))
SCAN   = os.environ.get("AFP_SCAN",  f"{HOME}/audio_fingerprint/afp_scan.py")
PL_DB  = os.environ.get("AFP_PL_DB", f"{HOME}/audio_fingerprint/music_pl.db")
HOP    = round(1024 * 0.5) / 11025      # seconds per STFT hop

PAGE = r"""<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>audio fingerprint</title>
<style>
 :root{color-scheme:dark}
 body{margin:0;font:16px/1.5 system-ui,sans-serif;background:#0d1117;color:#e6edf3;
      display:flex;flex-direction:column;align-items:center;gap:24px;padding:40px 16px}
 h1{font-weight:600;margin:0}
 #drop{width:min(520px,92vw);height:220px;border:2px dashed #30363d;border-radius:16px;
       display:flex;flex-direction:column;align-items:center;justify-content:center;gap:10px;
       color:#8b949e;cursor:pointer;transition:.15s}
 #drop.hot{border-color:#2f81f7;background:#11203a;color:#e6edf3}
 button{font:inherit;padding:12px 22px;border-radius:999px;border:0;cursor:pointer;
        background:#2f81f7;color:#fff}
 button.rec{background:#da3633}
 #out{min-height:64px;width:min(520px,92vw);text-align:center;font-size:18px}
 .title{font-size:22px;font-weight:600;color:#3fb950}
 .meta{color:#8b949e;font-size:14px}
 .none{color:#d29922}
 .err{color:#f85149}
 .spin{color:#8b949e}
</style></head><body>
<h1>🎵 audio fingerprint</h1>
<div id=drop>
  <div style="font-size:40px">⬇︎</div>
  <div>drag &amp; drop an audio file — or click to pick</div>
  <input id=file type=file accept="audio/*,video/*" hidden>
</div>
<div style="display:flex;gap:12px;flex-wrap:wrap;justify-content:center">
  <button id=mic>🎤 Listen (8s)</button>
  <button id=scan style="background:#8957e5">🎛️ Identify a mix</button>
</div>
<input id=mixfile type=file accept="audio/*,video/*" hidden>
<div id=out></div>
<script>
const out=document.getElementById('out'), drop=document.getElementById('drop'),
      file=document.getElementById('file'), mic=document.getElementById('mic');
const CLIP_SEC=25;
function show(h){out.innerHTML=h}

// Decode a file in the browser and return just the first CLIP_SEC seconds as a
// small mono 16-bit WAV. Keeps the upload tiny regardless of source size/format.
async function fileToClip(f){
  const ac=new (window.AudioContext||window.webkitAudioContext)();
  const audio=await ac.decodeAudioData(await f.arrayBuffer());
  const sr=audio.sampleRate, n=Math.min(audio.length,Math.floor(CLIP_SEC*sr)), ch=audio.numberOfChannels;
  const mono=new Float32Array(n);
  for(let c=0;c<ch;c++){const d=audio.getChannelData(c);for(let i=0;i<n;i++)mono[i]+=d[i]/ch;}
  ac.close();
  return encodeWav(mono,sr);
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
function render(j){
  if(j.error) return show('<span class=err>error: '+j.error+'</span>');
  if(j.match) show('<div class=title>'+j.title+'</div><div class=meta>'+
      j.votes+' votes · at '+j.offset.toFixed(1)+'s in the track</div>');
  else show('<span class=none>no confident match</span>'+
      (j.raw?'<div class=meta>'+j.raw+'</div>':''));
}
async function post(blob){
  show('<span class=spin>identifying…</span>');
  try{const r=await fetch('/match',{method:'POST',body:blob});render(await r.json());}
  catch(e){show('<span class=err>'+e+'</span>')}
}
async function matchFile(f){
  show('<span class=spin>decoding clip…</span>');
  let blob;
  try{blob=await fileToClip(f);}catch(e){blob=f;}   // fallback: raw file if decode fails
  await post(blob);
}
drop.onclick=()=>file.click();
file.onchange=e=>{if(e.target.files[0])matchFile(e.target.files[0])};
['dragenter','dragover'].forEach(ev=>drop.addEventListener(ev,e=>{e.preventDefault();drop.classList.add('hot')}));
['dragleave','drop'].forEach(ev=>drop.addEventListener(ev,e=>{e.preventDefault();drop.classList.remove('hot')}));
drop.addEventListener('drop',e=>{if(e.dataTransfer.files[0])matchFile(e.dataTransfer.files[0])});
mic.onclick=async()=>{
  try{
    const stream=await navigator.mediaDevices.getUserMedia({audio:true});
    const rec=new MediaRecorder(stream), chunks=[];
    rec.ondataavailable=e=>chunks.push(e.data);
    rec.onstop=()=>{post(new Blob(chunks));stream.getTracks().forEach(t=>t.stop());
                    mic.textContent='🎤 Listen (8s)';mic.classList.remove('rec')};
    rec.start();mic.textContent='● recording…';mic.classList.add('rec');
    setTimeout(()=>rec.stop(),8000);
  }catch(e){show('<span class=err>mic blocked: '+e+' (needs https/secure context)</span>')}
};

// --- mix scan: decode the WHOLE file to a compact mono 11025 WAV, POST to /scan ---
const scan=document.getElementById('scan'), mixfile=document.getElementById('mixfile');
async function fileToMonoWav(f,sr){
  const ac=new (window.AudioContext||window.webkitAudioContext)();
  const audio=await ac.decodeAudioData(await f.arrayBuffer()); ac.close();
  const off=new OfflineAudioContext(1,Math.ceil(audio.duration*sr),sr);
  const s=off.createBufferSource(); s.buffer=audio; s.connect(off.destination); s.start();
  const r=await off.startRendering();
  return encodeWav(r.getChannelData(0),sr);
}
function fmt(t){return Math.floor(t/60)+':'+String(Math.floor(t%60)).padStart(2,'0')}
scan.onclick=()=>mixfile.click();
mixfile.onchange=async e=>{
  const f=e.target.files[0]; if(!f) return;
  show('<span class=spin>decoding mix…</span>');
  let blob; try{blob=await fileToMonoWav(f,11025);}catch(err){return show('<span class=err>decode failed: '+err+'</span>')}
  out.innerHTML='<div class=meta id=sm>scanning…</div><div id=tl style="text-align:left;margin-top:10px"></div>';
  const tl=document.getElementById('tl'), sm=document.getElementById('sm');
  let count=0,dur=0;
  try{
    const r=await fetch('/scan',{method:'POST',body:blob});
    const rd=r.body.getReader(), dec=new TextDecoder(); let buf='';
    for(;;){
      const {value,done}=await rd.read(); if(done) break;
      buf+=dec.decode(value,{stream:true}); let nl;
      while((nl=buf.indexOf('\n'))>=0){
        const line=buf.slice(0,nl).trim(); buf=buf.slice(nl+1);
        if(!line) continue; let j; try{j=JSON.parse(line)}catch(_){continue}
        if(j.duration!=null){dur=j.duration; sm.textContent='scanning '+fmt(dur)+' mix… (songs appear live)';}
        else if(j.done){sm.textContent=count+' song'+(count==1?'':'s')+' in '+fmt(dur);}
        else if(j.title){count++;
          const tp=(j.tempo!=null&&j.tempo!==0)?' <span class=meta>[tempo '+(j.tempo>0?'+':'')+j.tempo+'%]</span>':'';
          tl.insertAdjacentHTML('beforeend','<div style="padding:5px 0;border-bottom:1px solid #21262d">'+
            '<span class=meta>'+fmt(j.start)+'</span> &nbsp; '+j.title+tp+'</div>');
        }
      }
    }
    if(!count) sm.textContent='no songs identified';
  }catch(err){sm.textContent='error: '+err}
};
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
        if self.path in ("/", "/index.html"):
            self._send(200, PAGE, "text/html; charset=utf-8")
        else:
            self._send(404, "{}")

    def do_POST(self):
        path = self.path.split("?")[0]
        if path not in ("/match", "/scan", "/matchfp"):
            return self._send(404, "{}")
        n = int(self.headers.get("Content-Length", 0))
        if not n or n > 300_000_000:
            return self._send(400, json.dumps({"error": "bad size"}))
        data = self.rfile.read(n)

        # /matchfp: body is already fingerprint JSONL (hashes from the browser
        # WASM core) — no audio, no ffmpeg, just the index lookup.
        if path == "/matchfp":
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
                # tempo fallback is slow (per-window tmatch) — opt in via /scan?tempo=1
                if "tempo=1" in self.path and os.path.exists(PL_DB):
                    cmd += ["--tempo", PL_DB]
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.end_headers()
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)
                try:
                    for line in proc.stdout:        # relay each song the moment it's found
                        self.wfile.write(line.encode()); self.wfile.flush()
                finally:
                    proc.wait()
                return
            out = subprocess.run([AFP_DB, "lookup", DB, jl, str(HOP)],
                                 capture_output=True, text=True, timeout=120).stdout.strip()
        except Exception as e:
            return self._send(500, json.dumps({"error": str(e)}))
        finally:
            for p in (src.name, jl):
                try: os.unlink(p)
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
