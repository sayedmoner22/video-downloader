# -*- coding: utf-8 -*-
"""
Video Downloader - web app powered by yt-dlp.
Run locally:  python app.py   ->  http://localhost:8000
Run on a host: PORT is read from the environment, binds 0.0.0.0
"""
import os
import re
import sys
import time
import uuid
import shutil
import threading
import traceback
from pathlib import Path

from flask import Flask, request, jsonify, send_file, render_template_string

BASE_DIR = Path(__file__).resolve().parent
DOWNLOAD_DIR = BASE_DIR / "downloads"
DOWNLOAD_DIR.mkdir(exist_ok=True)

MAX_FILE_AGE = 6 * 3600          # حذف الملفات القديمة بعد 6 ساعات
MAX_CONCURRENT = 3               # أقصى عدد تنزيلات في نفس الوقت
QUALITIES = {"best", "1080", "720", "mp3"}

# على الاستضافة المجانية ممكن تحدد سقف للجودة (مثال: QUALITY_CAP=720)
QUALITY_CAP = os.environ.get("QUALITY_CAP", "").strip()
if QUALITY_CAP not in ("", "480", "720", "1080"):
    QUALITY_CAP = ""

app = Flask(__name__)
app.config["JSON_AS_ASCII"] = False


@app.after_request
def _no_store(resp):
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp

_jobs = {}
_lock = threading.Lock()
_slots = threading.BoundedSemaphore(MAX_CONCURRENT)


# ---------------------------------------------------------------- ffmpeg ----
def find_ffmpeg():
    """يدور على ffmpeg: PATH، أو جنب التطبيق، أو النسخة اللي بتيجي مع imageio-ffmpeg."""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    for candidate in (
        BASE_DIR / "ffmpeg" / "bin" / "ffmpeg.exe",
        BASE_DIR / "ffmpeg" / "bin" / "ffmpeg",
        BASE_DIR / "ffmpeg.exe",
        BASE_DIR / "ffmpeg",
    ):
        if candidate.exists():
            return str(candidate)
    try:  # النسخة المحمولة اللي بتتنصب مع المكتبات (مفيدة على السيرفرات)
        import imageio_ffmpeg
        bundled = imageio_ffmpeg.get_ffmpeg_exe()
        if bundled and os.path.exists(bundled):
            return bundled
    except Exception:
        pass
    return None


FFMPEG = find_ffmpeg()


# ---------------------------------------------------------------- errors ----
def arabic_error(raw):
    """يحوّل أخطاء yt-dlp لأقرب رسالة عربية مفهومة."""
    m = (raw or "").lower()

    if "sign in to confirm" in m or "not a bot" in m or "cookies" in m:
        return ("المنصة رفضت الطلب لأنها شاكّة إنه بوت. ده بيحصل كتير لما التطبيق "
                "شغال على سيرفر. جرّب لينك تاني، أو شغّل التطبيق على جهازك.")
    if "login required" in m or "private" in m or "members-only" in m or "subscribers only" in m:
        return "المحتوى ده خاص أو محتاج تسجيل دخول، فمش ممكن تنزيله من غير حساب."
    if "age" in m and ("confirm" in m or "restricted" in m):
        return "الفيديو ده مقيّد بشرط سن، والمنصة رافضة تسمح بالتنزيل من غير حساب."
    if "unsupported url" in m or "is not a valid url" in m or "no suitable" in m:
        return "اللينك ده مش مدعوم. تأكد إنه لينك فيديو كامل من منصة معروفة."
    if "video unavailable" in m or "has been removed" in m or "404" in m or "does not exist" in m:
        return "الفيديو مش موجود أو اتشال من المنصة. راجع اللينك."
    if "geo" in m and "block" in m:
        return "الفيديو محجوب جغرافياً من مكان السيرفر ده."
    if "http error 403" in m or "forbidden" in m:
        return "المنصة رفضت التنزيل (403). غالباً اللينك محتاج تسجيل دخول أو انتهت صلاحيته."
    if "http error 429" in m or "too many requests" in m:
        return "المنصة حدّت عدد الطلبات (429). استنى شوية وجرّب تاني."
    if "requested format is not available" in m:
        return "الجودة اللي اخترتها مش متاحة للفيديو ده. جرّب «أفضل جودة متاحة»."
    if "ffmpeg" in m:
        return ("محتاج ffmpeg عشان يدمج الصوت مع الصورة أو يحوّل MP3. "
                "اتبع خطوات تركيبه في ملف README.")
    if "timed out" in m or "timeout" in m or "connection" in m or "network" in m:
        return "مشكلة في الاتصال بالمنصة. جرّب تاني بعد شوية."
    if "urlopen error" in m or "failed to resolve" in m:
        return "مش قادر أوصل للمنصة. اتأكد إن النت شغال."

    short = re.sub(r"\s+", " ", (raw or "")).strip()
    if len(short) > 220:
        short = short[:220] + "..."
    return "التنزيل فشل. تفاصيل الخطأ: " + (short or "خطأ غير معروف")


# ----------------------------------------------------------------- utils ----
def valid_url(url):
    return isinstance(url, str) and re.match(r"^https?://\S+$", url.strip()) is not None


def build_format(quality):
    if quality == "mp3":
        return "bestaudio/best"
    if quality == "best" and QUALITY_CAP:
        quality = QUALITY_CAP
    if quality in ("1080", "720", "480"):
        cap = quality
        return ("bestvideo[height<={c}][ext=mp4]+bestaudio[ext=m4a]/"
                "bestvideo[height<={c}]+bestaudio/"
                "best[height<={c}]/"
                "bestvideo[ext=mp4]+bestaudio[ext=m4a]/"
                "bestvideo+bestaudio/"
                "best").format(c=cap)
    return "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best"


def base_opts():
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "nocheckcertificate": True,
        "retries": 3,
        "fragment_retries": 3,
        "concurrent_fragment_downloads": 4,
        "windowsfilenames": True,
        "socket_timeout": 30,
        "restrictfilenames": False,
        "cachedir": False,
    }
    if FFMPEG:
        opts["ffmpeg_location"] = FFMPEG
    return opts


def cleanup_old_files():
    now = time.time()
    for entry in DOWNLOAD_DIR.iterdir():
        try:
            if entry.is_dir() and now - entry.stat().st_mtime > MAX_FILE_AGE:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            pass
    with _lock:
        for jid, job in list(_jobs.items()):
            if now - job.get("created", now) > MAX_FILE_AGE:
                _jobs.pop(jid, None)


def set_job(job_id, **kw):
    with _lock:
        job = _jobs.get(job_id)
        if job is not None:
            job.update(kw)


def get_job(job_id):
    with _lock:
        job = _jobs.get(job_id)
        return dict(job) if job else None


# ------------------------------------------------------------- downloader ---
def run_job(job_id, url, quality):
    import yt_dlp

    workdir = DOWNLOAD_DIR / job_id
    workdir.mkdir(parents=True, exist_ok=True)
    set_job(job_id, status="extracting", percent=0, message="بيقرأ بيانات الفيديو...")

    def hook(d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            done = d.get("downloaded_bytes") or 0
            pct = round(done * 100.0 / total, 1) if total else 0
            set_job(job_id, status="downloading", percent=pct,
                    message="بينزّل...",
                    speed=d.get("speed"), eta=d.get("eta"))
        elif d.get("status") == "finished":
            set_job(job_id, status="processing", percent=100,
                    message="بيدمج الصوت والصورة..." if quality != "mp3" else "بيحوّل لـ MP3...")

    try:
        opts = base_opts()
        opts.update({
            "format": build_format(quality),
            "outtmpl": str(workdir / "%(title).120B [%(id)s].%(ext)s"),
            "progress_hooks": [hook],
        })
        if quality == "mp3":
            opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }]
        else:
            opts["merge_output_format"] = "mp4"

        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)

        if isinstance(info, dict) and info.get("entries"):
            info = info["entries"][0]

        files = [p for p in workdir.iterdir() if p.is_file()]
        if not files:
            raise RuntimeError("مفيش ملف اتخزن بعد التنزيل.")
        if quality != "mp3":
            videos = [p for p in files
                      if p.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov", ".m4v")]
            if videos:
                files = videos
        target = max(files, key=lambda p: p.stat().st_mtime)

        title = (info.get("title") if isinstance(info, dict) else None) or target.stem
        duration = info.get("duration") if isinstance(info, dict) else None
        set_job(job_id, status="done", percent=100,
                message="خلص التنزيل.",
                filepath=str(target),
                filename=target.name,
                title=title,
                duration=duration,
                size=target.stat().st_size,
                finished=time.time())
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write("job %s failed: %s\n%s\n" % (job_id, exc, traceback.format_exc()))
        set_job(job_id, status="error", error=arabic_error(str(exc)))
    finally:
        _slots.release()


HTML = r"""<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>تنزيل فيديوهات</title>
<style>
  :root{
    --bg:#0f1115; --card:#171a21; --card2:#1e222b; --line:#2a2f3a;
    --txt:#eef1f6; --dim:#9aa3b2; --accent:#3ea6ff; --ok:#33c37d; --err:#ff6b6b;
  }
  *{box-sizing:border-box}
  body{
    margin:0; min-height:100vh; background:radial-gradient(1200px 600px at 50% -10%,#1b2330 0%,var(--bg) 60%);
    color:var(--txt); font-family:"Segoe UI","Tahoma",system-ui,-apple-system,sans-serif;
    display:flex; align-items:flex-start; justify-content:center; padding:28px 16px 60px;
  }
  .wrap{width:100%; max-width:640px}
  h1{font-size:26px; margin:0 0 6px; text-align:center; letter-spacing:-.3px}
  .sub{color:var(--dim); font-size:14px; text-align:center; margin:0 0 22px}
  .card{background:var(--card); border:1px solid var(--line); border-radius:16px; padding:18px}
  label{display:block; font-size:13px; color:var(--dim); margin:0 0 7px}
  input[type=url], select{
    width:100%; padding:13px 14px; border-radius:11px; border:1px solid var(--line);
    background:var(--card2); color:var(--txt); font-size:15px; font-family:inherit; outline:none;
  }
  input[type=url]:focus, select:focus{border-color:var(--accent)}
  input[type=url]{direction:ltr; text-align:left}
  .row{margin-bottom:14px}
  button{
    width:100%; padding:14px; border:0; border-radius:11px; background:var(--accent); color:#08121c;
    font-size:16px; font-weight:700; font-family:inherit; cursor:pointer; transition:filter .15s;
  }
  button:hover:not(:disabled){filter:brightness(1.08)}
  button:disabled{opacity:.55; cursor:not-allowed}
  .status{margin-top:16px; display:none}
  .status.show{display:block}
  .bar{height:9px; background:var(--card2); border-radius:99px; overflow:hidden; margin:10px 0 8px}
  .bar>i{display:block; height:100%; width:0; background:linear-gradient(90deg,#3ea6ff,#6ed3a0); transition:width .35s}
  .line{display:flex; justify-content:space-between; font-size:13px; color:var(--dim); gap:10px}
  .msg{font-size:14px; color:var(--txt)}
  .err{background:#2a1618; border:1px solid #5a2427; color:#ffb4b4; padding:12px 14px; border-radius:11px; font-size:14px; line-height:1.7; margin-top:16px; display:none}
  .err.show{display:block}
  .ok{margin-top:16px; background:#13251c; border:1px solid #24503a; border-radius:12px; padding:14px; display:none}
  .ok.show{display:block}
  .ok .t{font-size:14px; margin-bottom:10px; line-height:1.6; word-break:break-word}
  .ok a{display:inline-block; background:var(--ok); color:#06170f; text-decoration:none; font-weight:700;
        padding:11px 18px; border-radius:10px; font-size:15px}
  .meta{color:var(--dim); font-size:12.5px; margin-top:8px}
  .warn{margin-top:14px; background:#241f12; border:1px solid #4d3d16; color:#f0d58a; font-size:13px;
        padding:11px 13px; border-radius:11px; line-height:1.7}
  .foot{color:var(--dim); font-size:12px; text-align:center; margin-top:18px; line-height:1.8}
</style>
</head>
<body>
<div class="wrap">
  <h1>تنزيل فيديوهات</h1>
  <p class="sub">حط اللينك، اختار الجودة، ونزّل بأعلى جودة متاحة.</p>

  <div class="card">
    <div class="row">
      <label for="url">لينك الفيديو</label>
      <input id="url" type="url" placeholder="https://www.youtube.com/watch?v=..." autocomplete="off" spellcheck="false">
    </div>
    <div class="row">
      <label for="quality">الجودة</label>
      <select id="quality">
        <option value="best" selected>أفضل جودة متاحة{% if cap %} (حتى {{ cap }}p){% endif %}</option>
        {% if not cap or cap == '1080' %}<option value="1080">1080p</option>{% endif %}
        {% if not cap or cap in ('1080','720') %}<option value="720">720p</option>{% endif %}
        <option value="mp3">صوت فقط (MP3)</option>
      </select>
    </div>
    <button id="go">تنزيل</button>

    <div id="status" class="status">
      <div class="msg" id="msg">بيبدأ...</div>
      <div class="bar"><i id="bar"></i></div>
      <div class="line"><span id="pct">0%</span><span id="extra"></span></div>
    </div>

    <div id="err" class="err"></div>

    <div id="ok" class="ok">
      <div class="t" id="oktitle"></div>
      <a id="oklink" href="#">تنزيل الملف</a>
      <div class="meta" id="okmeta"></div>
    </div>

    {% if not ffmpeg_ok %}
    <div class="warn">ffmpeg مش متثبت على الجهاز، فالجودات 1080p/720p وتحويل MP3 مش هيشتغلوا. راجع README لخطوات التركيب.</div>
    {% endif %}
  </div>

  <p class="foot">بيشتغل مع ريديت، ساوند كلاود، فيسبوك، ديلي موشن وغيرهم.<br>
  استخدمه للمحتوى اللي من حقك تنزّله.</p>
</div>

<script>
const $ = id => document.getElementById(id);
const goBtn = $('go'), urlIn = $('url'), qSel = $('quality');
const statusBox = $('status'), errBox = $('err'), okBox = $('ok');
let timer = null;

function reset(){
  clearInterval(timer);
  statusBox.classList.remove('show');
  errBox.classList.remove('show');
  okBox.classList.remove('show');
  $('oktitle').textContent = '';
  $('okmeta').textContent = '';
  const oldLink = $('oklink');
  if(oldLink){ oldLink.removeAttribute('href'); oldLink.href = '#'; }
  $('bar').style.width = '0%';
  $('pct').textContent = '0%';
  $('extra').textContent = '';
}

function showError(text){
  clearInterval(timer);
  statusBox.classList.remove('show');
  errBox.textContent = text;
  errBox.classList.add('show');
  goBtn.disabled = false;
  goBtn.textContent = 'تنزيل';
}

function fmtSize(b){
  if(!b) return '';
  const mb = b / 1048576;
  return mb >= 1 ? mb.toFixed(1) + ' ميجا' : (b/1024).toFixed(0) + ' كيلو';
}
function fmtDur(s){
  if(!s) return '';
  s = Math.round(s);
  const m = Math.floor(s/60), sec = s%60;
  return m ? m + ' دقيقة ' + sec + ' ثانية' : sec + ' ثانية';
}

async function poll(jobId){
  try{
    const r = await fetch('/api/status/' + jobId);
    const d = await r.json();
    if(!r.ok){ return showError(d.error || 'حصل خطأ.'); }

    if(d.status === 'error'){ return showError(d.error || 'التنزيل فشل.'); }

    statusBox.classList.add('show');
    $('msg').textContent = d.message || '';
    const pct = d.percent || 0;
    $('bar').style.width = Math.min(pct, 100) + '%';
    $('pct').textContent = d.status === 'processing' ? '99%' : pct.toFixed(0) + '%';

    if(d.status === 'done'){
      clearInterval(timer);
      statusBox.classList.remove('show');
      goBtn.disabled = false;
      goBtn.textContent = 'تنزيل تاني';
      $('oktitle').textContent = d.title ? '✓ ' + d.title : '✓ الفيديو جاهز';
      $('oklink').href = d.file_url;
      const bits = [];
      if(d.size) bits.push(fmtSize(d.size));
      if(d.duration) bits.push('المدة: ' + fmtDur(d.duration));
      $('okmeta').textContent = bits.join(' • ');
      okBox.classList.add('show');
    }
  }catch(e){ showError('مش قادر أوصل للتطبيق. اتأكد إنه شغال.'); }
}

async function start(){
  const url = urlIn.value.trim();
  if(!url){ return showError('الصق لينك الفيديو الأول.'); }
  reset();
  goBtn.disabled = true;
  goBtn.textContent = 'بيشتغل...';
  statusBox.classList.add('show');
  $('msg').textContent = 'بيبدأ...';

  try{
    const r = await fetch('/api/download', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({url: url, quality: qSel.value})
    });
    const d = await r.json();
    if(!r.ok){ return showError(d.error || 'حصل خطأ.'); }
    timer = setInterval(() => poll(d.job_id), 800);
    poll(d.job_id);
  }catch(e){ showError('مش قادر أوصل للتطبيق. اتأكد إنه شغال.'); }
}

goBtn.addEventListener('click', start);
urlIn.addEventListener('keydown', e => { if(e.key === 'Enter') start(); });
</script>
</body>
</html>
"""


# ----------------------------------------------------------------- routes ---
@app.route("/")
def index():
    return render_template_string(HTML, ffmpeg_ok=bool(FFMPEG), cap=QUALITY_CAP)


@app.route("/healthz")
def healthz():
    return jsonify(ok=True, ffmpeg=bool(FFMPEG))


@app.route("/api/download", methods=["POST"])
def api_download():
    cleanup_old_files()
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    quality = (data.get("quality") or "best").strip()

    if not valid_url(url):
        return jsonify(error="اللينك مش صحيح. الصق لينك فيديو كامل يبدأ بـ http أو https."), 400
    if quality not in QUALITIES:
        quality = "best"
    if quality != "best" and not FFMPEG:
        return jsonify(error="اختيار الجودة ده أو تحويل MP3 محتاج ffmpeg. "
                             "ركّب ffmpeg زي ما مكتوب في README، أو اختار «أفضل جودة متاحة»."), 400
    if not _slots.acquire(blocking=False):
"""
Video Downloader - web app powered by yt-dlp.
Run locally:  python app.py   ->  http://localhost:8000
Run on a host: PORT is read from the environment, binds 0.0.0.0
"""
import os
import re
import sys
import time
import uuid
import shutil
import threading
import traceback
from pathlib import Path

from flask import Flask, request, jsonify, send_file, render_template_string

BASE_DIR = Path(__file__).resolve().parent
DOWNLOAD_DIR = BASE_DIR / "downloads"
DOWNLOAD_DIR.mkdir(exist_ok=True)

MAX_FILE_AGE = 6 * 3600          # حذف الملفات القديمة بعد 6 ساعات
MAX_CONCURRENT = 3               # أقصى عدد تنزيلات في نفس الوقت
QUALITIES = {"best", "1080", "720", "mp3"}

# على الاستضافة المجانية ممكن تحدد سقف للجودة (مثال: QUALITY_CAP=720)
QUALITY_CAP = os.environ.get("QUALITY_CAP", "").strip()
if QUALITY_CAP not in ("", "480", "720", "1080"):
    QUALITY_CAP = ""

app = Flask(__name__)
app.config["JSON_AS_ASCII"] = False


@app.after_request
def _no_store(resp):
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp

_jobs = {}
_lock = threading.Lock()
_slots = threading.BoundedSemaphore(MAX_CONCURRENT)


# ---------------------------------------------------------------- ffmpeg ----
def find_ffmpeg():
    """يدور على ffmpeg: PATH، أو جنب التطبيق، أو النسخة اللي بتيجي مع imageio-ffmpeg."""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    for candidate in (
        BASE_DIR / "ffmpeg" / "bin" / "ffmpeg.exe",
        BASE_DIR / "ffmpeg" / "bin" / "ffmpeg",
        BASE_DIR / "ffmpeg.exe",
        BASE_DIR / "ffmpeg",
    ):
        if candidate.exists():
            return str(candidate)
    try:  # النسخة المحمولة اللي بتتنصب مع المكتبات (مفيدة على السيرفرات)
        import imageio_ffmpeg
        bundled = imageio_ffmpeg.get_ffmpeg_exe()
        if bundled and os.path.exists(bundled):
            return bundled
    except Exception:
        pass
    return None


FFMPEG = find_ffmpeg()


# ---------------------------------------------------------------- errors ----
def arabic_error(raw):
    """يحوّل أخطاء yt-dlp لأقرب رسالة عربية مفهومة."""
    m = (raw or "").lower()

    if "sign in to confirm" in m or "not a bot" in m or "cookies" in m:
        return ("المنصة رفضت الطلب لأنها شاكّة إنه بوت. ده بيحصل كتير لما التطبيق "
                "شغال على سيرفر. جرّب لينك تاني، أو شغّل التطبيق على جهازك.")
    if "login required" in m or "private" in m or "members-only" in m or "subscribers only" in m:
        return "المحتوى ده خاص أو محتاج تسجيل دخول، فمش ممكن تنزيله من غير حساب."
    if "age" in m and ("confirm" in m or "restricted" in m):
        return "الفيديو ده مقيّد بشرط سن، والمنصة رافضة تسمح بالتنزيل من غير حساب."
    if "unsupported url" in m or "is not a valid url" in m or "no suitable" in m:
        return "اللينك ده مش مدعوم. تأكد إنه لينك فيديو كامل من منصة معروفة."
    if "video unavailable" in m or "has been removed" in m or "404" in m or "does not exist" in m:
        return "الفيديو مش موجود أو اتشال من المنصة. راجع اللينك."
    if "geo" in m and "block" in m:
        return "الفيديو محجوب جغرافياً من مكان السيرفر ده."
    if "http error 403" in m or "forbidden" in m:
        return "المنصة رفضت التنزيل (403). غالباً اللينك محتاج تسجيل دخول أو انتهت صلاحيته."
    if "http error 429" in m or "too many requests" in m:
        return "المنصة حدّت عدد الطلبات (429). استنى شوية وجرّب تاني."
    if "requested format is not available" in m:
        return "الجودة اللي اخترتها مش متاحة للفيديو ده. جرّب «أفضل جودة متاحة»."
    if "ffmpeg" in m:
        return ("محتاج ffmpeg عشان يدمج الصوت مع الصورة أو يحوّل MP3. "
                "اتبع خطوات تركيبه في ملف README.")
    if "timed out" in m or "timeout" in m or "connection" in m or "network" in m:
        return "مشكلة في الاتصال بالمنصة. جرّب تاني بعد شوية."
    if "urlopen error" in m or "failed to resolve" in m:
        return "مش قادر أوصل للمنصة. اتأكد إن النت شغال."

    short = re.sub(r"\s+", " ", (raw or "")).strip()
    if len(short) > 220:
        short = short[:220] + "..."
    return "التنزيل فشل. تفاصيل الخطأ: " + (short or "خطأ غير معروف")


# ----------------------------------------------------------------- utils ----
def valid_url(url):
    return isinstance(url, str) and re.match(r"^https?://\S+$", url.strip()) is not None


def build_format(quality):
    if quality == "mp3":
        return "bestaudio/best"
    if quality == "best" and QUALITY_CAP:
        quality = QUALITY_CAP
    if quality in ("1080", "720", "480"):
        cap = quality
        return ("bestvideo[height<={c}][ext=mp4]+bestaudio[ext=m4a]/"
                "bestvideo[height<={c}]+bestaudio/"
                "best[height<={c}]/"
                "bestvideo[ext=mp4]+bestaudio[ext=m4a]/"
                "bestvideo+bestaudio/"
                "best").format(c=cap)
    return "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best"


def base_opts():
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "nocheckcertificate": True,
        "retries": 3,
        "fragment_retries": 3,
        "concurrent_fragment_downloads": 4,
        "windowsfilenames": True,
        "socket_timeout": 30,
        "restrictfilenames": False,
        "cachedir": False,
    }
    if FFMPEG:
        opts["ffmpeg_location"] = FFMPEG
    return opts


def cleanup_old_files():
    now = time.time()
    for entry in DOWNLOAD_DIR.iterdir():
        try:
            if entry.is_dir() and now - entry.stat().st_mtime > MAX_FILE_AGE:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            pass
    with _lock:
        for jid, job in list(_jobs.items()):
            if now - job.get("created", now) > MAX_FILE_AGE:
                _jobs.pop(jid, None)


def set_job(job_id, **kw):
    with _lock:
        job = _jobs.get(job_id)
        if job is not None:
            job.update(kw)


def get_job(job_id):
    with _lock:
        job = _jobs.get(job_id)
        return dict(job) if job else None


# ------------------------------------------------------------- downloader ---
def run_job(job_id, url, quality):
    import yt_dlp

    workdir = DOWNLOAD_DIR / job_id
    workdir.mkdir(parents=True, exist_ok=True)
    set_job(job_id, status="extracting", percent=0, message="بيقرأ بيانات الفيديو...")

    def hook(d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            done = d.get("downloaded_bytes") or 0
            pct = round(done * 100.0 / total, 1) if total else 0
            set_job(job_id, status="downloading", percent=pct,
                    message="بينزّل...",
                    speed=d.get("speed"), eta=d.get("eta"))
        elif d.get("status") == "finished":
            set_job(job_id, status="processing", percent=100,
                    message="بيدمج الصوت والصورة..." if quality != "mp3" else "بيحوّل لـ MP3...")

    try:
        opts = base_opts()
        opts.update({
            "format": build_format(quality),
            "outtmpl": str(workdir / "%(title).120B [%(id)s].%(ext)s"),
            "progress_hooks": [hook],
        })
        if quality == "mp3":
            opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }]
        else:
            opts["merge_output_format"] = "mp4"

        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)

        if isinstance(info, dict) and info.get("entries"):
            info = info["entries"][0]

        files = [p for p in workdir.iterdir() if p.is_file()]
        if not files:
            raise RuntimeError("مفيش ملف اتخزن بعد التنزيل.")
        if quality != "mp3":
            videos = [p for p in files
                      if p.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov", ".m4v")]
            if videos:
                files = videos
        target = max(files, key=lambda p: p.stat().st_mtime)

        title = (info.get("title") if isinstance(info, dict) else None) or target.stem
        duration = info.get("duration") if isinstance(info, dict) else None
        set_job(job_id, status="done", percent=100,
                message="خلص التنزيل.",
                filepath=str(target),
                filename=target.name,
                title=title,
                duration=duration,
                size=target.stat().st_size,
                finished=time.time())
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write("job %s failed: %s\n%s\n" % (job_id, exc, traceback.format_exc()))
        set_job(job_id, status="error", error=arabic_error(str(exc)))
    finally:
        _slots.release()


HTML = r"""<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>تنزيل فيديوهات</title>
<style>
  :root{
    --bg:#0f1115; --card:#171a21; --card2:#1e222b; --line:#2a2f3a;
    --txt:#eef1f6; --dim:#9aa3b2; --accent:#3ea6ff; --ok:#33c37d; --err:#ff6b6b;
  }
  *{box-sizing:border-box}
  body{
    margin:0; min-height:100vh; background:radial-gradient(1200px 600px at 50% -10%,#1b2330 0%,var(--bg) 60%);
    color:var(--txt); font-family:"Segoe UI","Tahoma",system-ui,-apple-system,sans-serif;
    display:flex; align-items:flex-start; justify-content:center; padding:28px 16px 60px;
  }
  .wrap{width:100%; max-width:640px}
  h1{font-size:26px; margin:0 0 6px; text-align:center; letter-spacing:-.3px}
  .sub{color:var(--dim); font-size:14px; text-align:center; margin:0 0 22px}
  .card{background:var(--card); border:1px solid var(--line); border-radius:16px; padding:18px}
  label{display:block; font-size:13px; color:var(--dim); margin:0 0 7px}
  input[type=url], select{
    width:100%; padding:13px 14px; border-radius:11px; border:1px solid var(--line);
    background:var(--card2); color:var(--txt); font-size:15px; font-family:inherit; outline:none;
  }
  input[type=url]:focus, select:focus{border-color:var(--accent)}
  input[type=url]{direction:ltr; text-align:left}
  .row{margin-bottom:14px}
  button{
    width:100%; padding:14px; border:0; border-radius:11px; background:var(--accent); color:#08121c;
    font-size:16px; font-weight:700; font-family:inherit; cursor:pointer; transition:filter .15s;
  }
  button:hover:not(:disabled){filter:brightness(1.08)}
  button:disabled{opacity:.55; cursor:not-allowed}
  .status{margin-top:16px; display:none}
  .status.show{display:block}
  .bar{height:9px; background:var(--card2); border-radius:99px; overflow:hidden; margin:10px 0 8px}
  .bar>i{display:block; height:100%; width:0; background:linear-gradient(90deg,#3ea6ff,#6ed3a0); transition:width .35s}
  .line{display:flex; justify-content:space-between; font-size:13px; color:var(--dim); gap:10px}
  .msg{font-size:14px; color:var(--txt)}
  .err{background:#2a1618; border:1px solid #5a2427; color:#ffb4b4; padding:12px 14px; border-radius:11px; font-size:14px; line-height:1.7; margin-top:16px; display:none}
  .err.show{display:block}
  .ok{margin-top:16px; background:#13251c; border:1px solid #24503a; border-radius:12px; padding:14px; display:none}
  .ok.show{display:block}
  .ok .t{font-size:14px; margin-bottom:10px; line-height:1.6; word-break:break-word}
  .ok a{display:inline-block; background:var(--ok); color:#06170f; text-decoration:none; font-weight:700;
        padding:11px 18px; border-radius:10px; font-size:15px}
  .meta{color:var(--dim); font-size:12.5px; margin-top:8px}
  .warn{margin-top:14px; background:#241f12; border:1px solid #4d3d16; color:#f0d58a; font-size:13px;
        padding:11px 13px; border-radius:11px; line-height:1.7}
  .foot{color:var(--dim); font-size:12px; text-align:center; margin-top:18px; line-height:1.8}
</style>
</head>
<body>
<div class="wrap">
  <h1>تنزيل فيديوهات</h1>
  <p class="sub">حط اللينك، اختار الجودة، ونزّل بأعلى جودة متاحة.</p>

  <div class="card">
    <div class="row">
      <label for="url">لينك الفيديو</label>
      <input id="url" type="url" placeholder="https://www.youtube.com/watch?v=..." autocomplete="off" spellcheck="false">
    </div>
    <div class="row">
      <label for="quality">الجودة</label>
      <select id="quality">
        <option value="best" selected>أفضل جودة متاحة{% if cap %} (حتى {{ cap }}p){% endif %}</option>
        {% if not cap or cap == '1080' %}<option value="1080">1080p</option>{% endif %}
        {% if not cap or cap in ('1080','720') %}<option value="720">720p</option>{% endif %}
        <option value="mp3">صوت فقط (MP3)</option>
      </select>
    </div>
    <button id="go">تنزيل</button>

    <div id="status" class="status">
      <div class="msg" id="msg">بيبدأ...</div>
      <div class="bar"><i id="bar"></i></div>
      <div class="line"><span id="pct">0%</span><span id="extra"></span></div>
    </div>

    <div id="err" class="err"></div>

    <div id="ok" class="ok">
      <div class="t" id="oktitle"></div>
      <a id="oklink" href="#">تنزيل الملف</a>
      <div class="meta" id="okmeta"></div>
    </div>

    {% if not ffmpeg_ok %}
    <div class="warn">ffmpeg مش متثبت على الجهاز، فالجودات 1080p/720p وتحويل MP3 مش هيشتغلوا. راجع README لخطوات التركيب.</div>
    {% endif %}
  </div>

  <p class="foot">بيشتغل مع ريديت، ساوند كلاود، فيسبوك، ديلي موشن وغيرهم.<br>
  استخدمه للمحتوى اللي من حقك تنزّله.</p>
</div>

<script>
const $ = id => document.getElementById(id);
const goBtn = $('go'), urlIn = $('url'), qSel = $('quality');
const statusBox = $('status'), errBox = $('err'), okBox = $('ok');
let timer = null;

function reset(){
  clearInterval(timer);
  statusBox.classList.remove('show');
  errBox.classList.remove('show');
  okBox.classList.remove('show');
  $('oktitle').textContent = '';
  $('okmeta').textContent = '';
  const oldLink = $('oklink');
  if(oldLink){ oldLink.removeAttribute('href'); oldLink.href = '#'; }
  $('bar').style.width = '0%';
  $('pct').textContent = '0%';
  $('extra').textContent = '';
}

function showError(text){
  clearInterval(timer);
  statusBox.classList.remove('show');
  errBox.textContent = text;
  errBox.classList.add('show');
  goBtn.disabled = false;
  goBtn.textContent = 'تنزيل';
}

function fmtSize(b){
  if(!b) return '';
  const mb = b / 1048576;
  return mb >= 1 ? mb.toFixed(1) + ' ميجا' : (b/1024).toFixed(0) + ' كيلو';
}
function fmtDur(s){
  if(!s) return '';
  s = Math.round(s);
  const m = Math.floor(s/60), sec = s%60;
  return m ? m + ' دقيقة ' + sec + ' ثانية' : sec + ' ثانية';
}

async function poll(jobId){
  try{
    const r = await fetch('/api/status/' + jobId);
    const d = await r.json();
    if(!r.ok){ return showError(d.error || 'حصل خطأ.'); }

    if(d.status === 'error'){ return showError(d.error || 'التنزيل فشل.'); }

    statusBox.classList.add('show');
    $('msg').textContent = d.message || '';
    const pct = d.percent || 0;
    $('bar').style.width = Math.min(pct, 100) + '%';
    $('pct').textContent = d.status === 'processing' ? '99%' : pct.toFixed(0) + '%';

    if(d.status === 'done'){
      clearInterval(timer);
      statusBox.classList.remove('show');
      goBtn.disabled = false;
      goBtn.textContent = 'تنزيل تاني';
      $('oktitle').textContent = d.title ? '✓ ' + d.title : '✓ الفيديو جاهز';
      $('oklink').href = d.file_url;
      const bits = [];
      if(d.size) bits.push(fmtSize(d.size));
      if(d.duration) bits.push('المدة: ' + fmtDur(d.duration));
      $('okmeta').textContent = bits.join(' • ');
      okBox.classList.add('show');
    }
  }catch(e){ showError('مش قادر أوصل للتطبيق. اتأكد إنه شغال.'); }
}

async function start(){
  const url = urlIn.value.trim();
  if(!url){ return showError('الصق لينك الفيديو الأول.'); }
  reset();
  goBtn.disabled = true;
  goBtn.textContent = 'بيشتغل...';
  statusBox.classList.add('show');
  $('msg').textContent = 'بيبدأ...';

  try{
    const r = await fetch('/api/download', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({url: url, quality: qSel.value})
    });
    const d = await r.json();
    if(!r.ok){ return showError(d.error || 'حصل خطأ.'); }
    timer = setInterval(() => poll(d.job_id), 800);
    poll(d.job_id);
  }catch(e){ showError('مش قادر أوصل للتطبيق. اتأكد إنه شغال.'); }
}

goBtn.addEventListener('click', start);
urlIn.addEventListener('keydown', e => { if(e.key === 'Enter') start(); });
</script>
</body>
</html>
"""


# ----------------------------------------------------------------- routes ---
@app.route("/")
def index():
    return render_template_string(HTML, ffmpeg_ok=bool(FFMPEG), cap=QUALITY_CAP)


@app.route("/healthz")
def healthz():
    return jsonify(ok=True, ffmpeg=bool(FFMPEG))


@app.route("/api/download", methods=["POST"])
def api_download():
    cleanup_old_files()
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    quality = (data.get("quality") or "best").strip()

    if not valid_url(url):
        return jsonify(error="اللينك مش صحيح. الصق لينك فيديو كامل يبدأ بـ http أو https."), 400
    if quality not in QUALITIES:
        quality = "best"
    if quality != "best" and not FFMPEG:
        return jsonify(error="اختيار الجودة ده أو تحويل MP3 محتاج ffmpeg. "
                             "ركّب ffmpeg زي ما مكتوب في README، أو اختار «أفضل جودة متاحة»."), 400
    if not _slots.acquire(blocking=False):
        return jsonify(error="فيه تنزيلات كتير شغالة دلوقتي. استنى شوية وجرّب تاني."), 429

    job_id = uuid.uuid4().hex[:16]
    with _lock:
        _jobs[job_id] = {
            "id": job_id, "url": url, "quality": quality,
            "status": "queued", "percent": 0, "created": time.time(),
            "message": "في الانتظار...",
        }
    threading.Thread(target=run_job, args=(job_id, url, quality), daemon=True).start()
    return jsonify(job_id=job_id)


@app.route("/api/status/<job_id>")
def api_status(job_id):
    job = get_job(job_id)
    if not job:
        return jsonify(error="التنزيل ده مش موجود أو انتهت صلاحيته."), 404
    out = {
        "status": job.get("status"),
        "percent": job.get("percent", 0),
        "message": job.get("message", ""),
        "title": job.get("title"),
        "duration": job.get("duration"),
        "size": job.get("size"),
        "error": job.get("error"),
    }
    if job.get("status") == "done":
        out["file_url"] = "/api/file/" + job_id
    return jsonify(out)


@app.route("/api/file/<job_id>")
def api_file(job_id):
    job = get_job(job_id)
    if not job or job.get("status") != "done":
        return jsonify(error="الملف مش جاهز."), 404
    path = Path(job["filepath"])
    if not path.exists():
        return jsonify(error="الملف انتهت صلاحيته. اعمل التنزيل تاني."), 404
    return send_file(str(path), as_attachment=True, download_name=job.get("filename") or path.name)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    print("Video Downloader -> http://localhost:%d" % port)
    if QUALITY_CAP:
        print("سقف الجودة مضبوط على %sp." % QUALITY_CAP)
    if not FFMPEG:
        print("!! ffmpeg مش موجود: الجودات العالية و MP3 مش هيشتغلوا. راجع README.")
    app.run(host="0.0.0.0", port=port, threaded=True, debug=False)
