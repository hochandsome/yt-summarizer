#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import os, re, json, uuid, io, functools
from datetime import datetime
import anthropic
from flask import (Flask, render_template_string, request, Response,
                   stream_with_context, jsonify, send_file,
                   session, redirect, url_for)
from youtube_transcript_api import YouTubeTranscriptApi
from youtube_transcript_api._errors import NoTranscriptFound, TranscriptsDisabled

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "yt-summarizer-secret-2026")

PASSWORD = os.environ.get("APP_PASSWORD", "xzxz")

# Vercel dung /tmp vi filesystem read-only
IS_VERCEL = bool(os.environ.get("VERCEL"))
HISTORY_FILE = "/tmp/history.json" if IS_VERCEL else os.path.join(os.path.dirname(os.path.abspath(__file__)), "history.json")

_summaries: dict = {}

# ── Models ─────────────────────────────────────────────────────────────────────

MODELS = {
    "haiku":  ("claude-haiku-4-5",  False),
    "sonnet": ("claude-sonnet-4-6", True),
    "opus":   ("claude-opus-4-6",   True),
}

SYSTEM_PROMPT = """Bạn là chuyên gia tóm tắt nội dung video. Phân tích transcript và tạo bản tóm tắt có cấu trúc rõ ràng.

Quy tắc:
- Dùng tiếng Việt hoàn toàn
- Cấu trúc phân cấp: # Ý chính → ## Ý phụ → - Chi tiết
- Mỗi ý phải kèm mốc thời gian dạng [MM:SS] lấy từ transcript (ví dụ: [03:42])
- Bắt đầu bằng 1-2 câu tóm tắt tổng quan (không cần timestamp)
- Cuối có phần **Điểm cốt lõi** (3-5 bullet ngắn, không cần timestamp)
- Súc tích, không lan man"""

# ── Auth ───────────────────────────────────────────────────────────────────────

def login_required(f):
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("logged_in"):
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated


@app.route("/login", methods=["GET", "POST"])
def login():
    error = ""
    if request.method == "POST":
        if request.form.get("password") == PASSWORD:
            session["logged_in"] = True
            return redirect(url_for("index"))
        error = "Mật khẩu không đúng."
    return render_template_string(LOGIN_HTML, error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

# ── Helpers ────────────────────────────────────────────────────────────────────

def extract_video_id(url: str) -> str:
    m = re.search(r"(?:v=|/v/|youtu\.be/|/embed/|/shorts/)([A-Za-z0-9_-]{11})", url)
    if m:
        return m.group(1)
    raise ValueError("Không tìm được video ID từ URL này.")


def fmt_time(seconds: float) -> str:
    s = int(seconds)
    h, m, sec = s // 3600, (s % 3600) // 60, s % 60
    return f"{h:02d}:{m:02d}:{sec:02d}" if h > 0 else f"{m:02d}:{sec:02d}"


def get_video_title(url: str) -> str:
    try:
        import yt_dlp
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True}) as ydl:
            info = ydl.extract_info(url, download=False)
            return info.get("title", "Video YouTube")
    except Exception:
        return "Video YouTube"


def get_transcript(video_id: str) -> tuple:
    ytt = YouTubeTranscriptApi()
    try:
        tl = ytt.list(video_id)
    except TranscriptsDisabled:
        raise RuntimeError("Video này đã tắt phụ đề/transcript.")

    preferred = ["vi", "en", "en-US", "en-GB"]
    obj, lang = None, None
    for l in preferred:
        try:
            obj = tl.find_manually_created_transcript([l]); lang = l; break
        except Exception:
            pass
    if obj is None:
        for l in preferred:
            try:
                obj = tl.find_generated_transcript([l]); lang = l + " (auto)"; break
            except Exception:
                pass
    if obj is None:
        all_t = list(tl)
        if not all_t:
            raise NoTranscriptFound(video_id, preferred, {})
        obj = all_t[0]; lang = obj.language_code

    fetched = obj.fetch()
    lines, chunk_text, chunk_start = [], [], 0.0
    for seg in fetched:
        if not seg.text.strip():
            continue
        if not chunk_text:
            chunk_start = seg.start
        chunk_text.append(seg.text.strip())
        if seg.start - chunk_start >= 30:
            lines.append(f"[{fmt_time(chunk_start)}] {' '.join(chunk_text)}")
            chunk_text = []
    if chunk_text:
        lines.append(f"[{fmt_time(chunk_start)}] {' '.join(chunk_text)}")
    return "\n".join(lines), lang

# ── History ────────────────────────────────────────────────────────────────────

def load_history() -> list:
    if not os.path.exists(HISTORY_FILE):
        return []
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def save_to_history(entry: dict):
    history = load_history()
    history.insert(0, entry)
    history = history[:100]
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)

# ── Export ─────────────────────────────────────────────────────────────────────

def export_txt(title, summary):
    buf = io.BytesIO(f"{title}\n{'='*60}\n\n{summary}".encode("utf-8"))
    buf.seek(0); return buf


def export_docx(title, summary):
    from docx import Document
    from docx.shared import Pt
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    doc = Document()
    h = doc.add_heading(title, level=0)
    h.alignment = WD_ALIGN_PARAGRAPH.LEFT
    doc.add_paragraph(f"Tóm tắt bởi YouTube Summarizer — {datetime.now().strftime('%d/%m/%Y %H:%M')}")
    doc.add_paragraph("")
    for line in summary.split("\n"):
        line = line.rstrip()
        if not line:
            doc.add_paragraph(""); continue
        if line.startswith("# "):
            doc.add_heading(line[2:], level=1)
        elif line.startswith("## "):
            doc.add_heading(line[3:], level=2)
        elif line.startswith("### "):
            doc.add_heading(line[4:], level=3)
        else:
            doc.add_paragraph(line)
    buf = io.BytesIO(); doc.save(buf); buf.seek(0); return buf


def export_pdf(title, summary):
    from fpdf import FPDF
    pdf = FPDF()
    pdf.add_page()
    font_name = "Helvetica"
    pdf.set_font(font_name, "B", 16)
    safe = lambda s: s.encode("latin-1", "replace").decode("latin-1")
    pdf.multi_cell(0, 10, safe(title))
    pdf.set_font(font_name, "", 9)
    pdf.cell(0, 6, f"Tóm tắt — {datetime.now().strftime('%d/%m/%Y %H:%M')}", ln=True)
    pdf.ln(4)
    for line in summary.split("\n"):
        line = line.rstrip()
        if not line:
            pdf.ln(3); continue
        if line.startswith("# "):
            pdf.set_font(font_name, "B", 13); pdf.multi_cell(0, 8, safe(line[2:]))
        elif line.startswith("## "):
            pdf.set_font(font_name, "B", 11); pdf.multi_cell(0, 7, safe(line[3:]))
        else:
            pdf.set_font(font_name, "", 10); pdf.multi_cell(0, 6, safe(line))
    buf = io.BytesIO(pdf.output()); buf.seek(0); return buf

# ── Routes ─────────────────────────────────────────────────────────────────────

@app.route("/")
@login_required
def index():
    return render_template_string(MAIN_HTML)


@app.route("/history")
@login_required
def get_history():
    return jsonify(load_history())


@app.route("/history/<hid>", methods=["DELETE"])
@login_required
def delete_history(hid):
    history = [h for h in load_history() if h.get("id") != hid]
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)
    return jsonify({"ok": True})


@app.route("/export/<fmt>/<sid>")
@login_required
def export(fmt, sid):
    entry = _summaries.get(sid)
    if not entry:
        for h in load_history():
            if h.get("id") == sid:
                entry = h; break
    if not entry:
        return "Không tìm thấy.", 404
    title, summary = entry.get("title", "Video"), entry.get("summary", "")
    safe_name = re.sub(r'[\\/*?:"<>|]', "_", title)[:60]
    if fmt == "txt":
        return send_file(export_txt(title, summary), as_attachment=True,
                         download_name=safe_name + ".txt", mimetype="text/plain; charset=utf-8")
    elif fmt == "docx":
        return send_file(export_docx(title, summary), as_attachment=True,
                         download_name=safe_name + ".docx",
                         mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    elif fmt == "pdf":
        return send_file(export_pdf(title, summary), as_attachment=True,
                         download_name=safe_name + ".pdf", mimetype="application/pdf")
    return "Format không hợp lệ.", 400


@app.route("/summarize")
@login_required
def summarize():
    url = request.args.get("url", "").strip()
    model_key = request.args.get("model", "haiku")
    if model_key not in MODELS:
        model_key = "haiku"

    def generate():
        def send(event, data):
            return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

        if not url:
            yield send("error", {"text": "Vui lòng nhập link YouTube."}); return
        if not os.environ.get("ANTHROPIC_API_KEY"):
            yield send("error", {"text": "Thiếu ANTHROPIC_API_KEY."}); return

        try:
            video_id = extract_video_id(url)
        except ValueError as e:
            yield send("error", {"text": str(e)}); return

        sid = str(uuid.uuid4())
        yield send("sid", {"sid": sid})
        yield send("status", {"text": "Đang lấy thông tin video..."})
        title = get_video_title(url)
        yield send("title", {"text": title})
        yield send("status", {"text": "Đang lấy transcript..."})

        try:
            transcript, lang = get_transcript(video_id)
        except Exception as e:
            yield send("error", {"text": f"Không lấy được transcript: {e}"}); return

        yield send("status", {"text": f"Transcript OK ({lang}). Đang tóm tắt..."})

        model_id, supports_thinking = MODELS[model_key]
        extra = {"thinking": {"type": "adaptive"}} if supports_thinking else {}
        user_message = (f"Tóm tắt video: **{title}** (ngôn ngữ: {lang})\n\n"
                        f"Transcript:\n{transcript}\n\n"
                        f"Tóm tắt phân cấp kèm timestamp, tiếng Việt.")
        full_summary = []
        try:
            client = anthropic.Anthropic()
            with client.messages.stream(
                model=model_id, max_tokens=8096, system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": user_message}], **extra,
            ) as stream:
                for event in stream:
                    if event.type == "content_block_delta" and event.delta.type == "text_delta":
                        full_summary.append(event.delta.text)
                        yield send("token", {"text": event.delta.text})

            final = stream.get_final_message()
            usage = (f"Model: {model_id} | "
                     f"Tokens: {final.usage.input_tokens:,} in / {final.usage.output_tokens:,} out")
            entry = {"id": sid, "url": url, "title": title,
                     "summary": "".join(full_summary), "model": model_id,
                     "lang": lang, "created_at": datetime.now().isoformat(), "usage": usage}
            _summaries[sid] = entry
            save_to_history(entry)
            yield send("done", {"usage": usage, "sid": sid})
        except Exception as e:
            yield send("error", {"text": str(e)})

    return Response(stream_with_context(generate()), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

# ── Templates ──────────────────────────────────────────────────────────────────

LOGIN_HTML = """<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Đăng nhập — YouTube Summarizer</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:#0f0f0f;color:#e8e8e8;min-height:100vh;display:flex;align-items:center;justify-content:center}
.card{background:#141414;border:1px solid #222;border-radius:16px;padding:40px;width:100%;max-width:360px}
h1{font-size:1.3rem;font-weight:700;margin-bottom:6px;color:#fff}
h1 span{color:#ff4444}
.sub{font-size:.82rem;color:#555;margin-bottom:28px}
label{display:block;font-size:.8rem;color:#666;margin-bottom:6px}
input[type=password]{width:100%;padding:12px 14px;background:#1a1a1a;border:1px solid #2a2a2a;border-radius:8px;color:#fff;font-size:.95rem;outline:none;transition:border-color .2s;margin-bottom:16px}
input[type=password]:focus{border-color:#ff4444}
button{width:100%;padding:12px;background:#ff4444;border:none;border-radius:8px;color:#fff;font-size:.95rem;font-weight:700;cursor:pointer;transition:background .2s}
button:hover{background:#e03333}
.error{background:#1e0a0a;border:1px solid #5a2020;border-radius:6px;padding:10px 14px;color:#ff8888;font-size:.82rem;margin-bottom:14px}
</style>
</head>
<body>
<div class="card">
  <h1>▶ YouTube <span>Summarizer</span></h1>
  <div class="sub">Nhập mật khẩu để tiếp tục</div>
  {% if error %}<div class="error">{{ error }}</div>{% endif %}
  <form method="POST">
    <label>Mật khẩu</label>
    <input type="password" name="password" placeholder="••••••••" autofocus>
    <button type="submit">Đăng nhập</button>
  </form>
</div>
</body>
</html>"""

MAIN_HTML = r"""<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>YouTube Summarizer</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:#0f0f0f;color:#e8e8e8;min-height:100vh;display:flex}
.sidebar{width:270px;min-width:270px;background:#141414;border-right:1px solid #1e1e1e;display:flex;flex-direction:column;height:100vh;position:sticky;top:0}
.sidebar-header{padding:16px 14px 10px;font-size:.75rem;color:#555;font-weight:600;letter-spacing:.06em;text-transform:uppercase;border-bottom:1px solid #1e1e1e;display:flex;justify-content:space-between;align-items:center}
.sidebar-header button{background:none;border:none;color:#444;font-size:.72rem;cursor:pointer;padding:3px 7px;border-radius:4px}
.sidebar-header button:hover{color:#fff;background:#2a2a2a}
.history-list{flex:1;overflow-y:auto;padding:6px}
.history-list::-webkit-scrollbar{width:3px}
.history-list::-webkit-scrollbar-thumb{background:#2a2a2a;border-radius:2px}
.history-item{padding:9px 11px;border-radius:7px;cursor:pointer;margin-bottom:3px;transition:background .12s;position:relative}
.history-item:hover{background:#1a1a1a}
.history-item.active{background:#1e1e1e;border:1px solid #2a2a2a}
.h-title{font-size:.8rem;color:#ccc;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-bottom:2px}
.h-meta{font-size:.7rem;color:#444}
.h-del{position:absolute;top:7px;right:7px;background:none;border:none;color:#333;cursor:pointer;font-size:.75rem;display:none;padding:2px 4px;border-radius:3px}
.history-item:hover .h-del{display:block}
.h-del:hover{color:#ff4444}
.no-history{padding:20px;text-align:center;color:#333;font-size:.8rem}
.logout-btn{padding:12px 14px;border-top:1px solid #1e1e1e;font-size:.75rem;color:#444;cursor:pointer;background:none;border-left:none;border-right:none;border-bottom:none;width:100%;text-align:left;transition:color .15s}
.logout-btn:hover{color:#888}
.main{flex:1;display:flex;flex-direction:column;align-items:center;padding:36px 24px;overflow-y:auto;min-width:0}
.container{width:100%;max-width:760px}
h1{font-size:1.45rem;font-weight:700;margin-bottom:24px;color:#fff}
h1 span{color:#ff4444}
.input-row{display:flex;gap:10px;margin-bottom:10px}
input[type=text]{flex:1;padding:12px 15px;background:#1a1a1a;border:1px solid #252525;border-radius:9px;color:#fff;font-size:.93rem;outline:none;transition:border-color .2s;min-width:0}
input[type=text]:focus{border-color:#ff4444}
input[type=text]::placeholder{color:#3a3a3a}
.model-row{display:flex;gap:7px;margin-bottom:16px;flex-wrap:wrap;align-items:center}
.model-row label{font-size:.78rem;color:#444;margin-right:2px}
.model-btn{padding:6px 14px;border-radius:20px;border:1px solid #252525;background:#1a1a1a;color:#666;font-size:.78rem;cursor:pointer;transition:all .12s}
.model-btn:hover{border-color:#3a3a3a;color:#ccc}
.model-btn.active{background:#ff4444;border-color:#ff4444;color:#fff}
#go-btn{padding:12px 20px;background:#ff4444;border:none;border-radius:9px;color:#fff;font-size:.93rem;font-weight:700;cursor:pointer;transition:background .2s;white-space:nowrap}
#go-btn:hover{background:#e03333}
#go-btn:disabled{background:#2a2a2a;color:#555;cursor:not-allowed}
.status{font-size:.78rem;color:#555;min-height:16px;margin-bottom:10px}
.spinner{display:inline-block;width:9px;height:9px;border:2px solid #2a2a2a;border-top-color:#ff4444;border-radius:50%;animation:spin .7s linear infinite;margin-right:5px;vertical-align:middle}
@keyframes spin{to{transform:rotate(360deg)}}
.error-box{background:#1a0808;border:1px solid #4a1818;border-radius:8px;padding:11px 14px;color:#ff7777;font-size:.85rem;display:none;margin-bottom:10px}
.result-box{background:#141414;border:1px solid #1e1e1e;border-radius:11px;padding:24px;display:none;position:relative}
.result-title{font-size:1rem;font-weight:700;color:#fff;margin-bottom:4px}
.result-url{font-size:.73rem;color:#3a3a3a;margin-bottom:14px}
.result-url a{color:#3a3a3a;text-decoration:none}
.result-url a:hover{color:#666}
.export-row{display:flex;gap:7px;margin-bottom:16px;flex-wrap:wrap;align-items:center}
.exp-btn{padding:5px 13px;border-radius:5px;border:1px solid #252525;background:#1a1a1a;color:#666;font-size:.75rem;cursor:pointer;transition:all .12s;text-decoration:none;display:inline-block}
.exp-btn:hover{color:#fff}
.exp-btn.txt:hover{border-color:#66aaff;color:#66aaff}
.exp-btn.docx:hover{border-color:#66ccaa;color:#66ccaa}
.exp-btn.pdf:hover{border-color:#ffaa66;color:#ffaa66}
hr.div{border:none;border-top:1px solid #1e1e1e;margin:14px 0}
.result-content{line-height:1.8;font-size:.9rem;white-space:pre-wrap;color:#bbb;font-family:inherit}
.usage{font-size:.72rem;color:#333;margin-top:14px;padding-top:10px;border-top:1px solid #1a1a1a}
.copy-btn{position:absolute;top:14px;right:14px;padding:4px 11px;background:#1a1a1a;border:1px solid #252525;border-radius:5px;color:#555;font-size:.74rem;cursor:pointer;transition:all .12s}
.copy-btn:hover{background:#252525;color:#fff}
</style>
</head>
<body>
<div class="sidebar">
  <div class="sidebar-header">
    Lịch sử
    <button onclick="clearHistory()">Xoá tất cả</button>
  </div>
  <div class="history-list" id="history-list"><div class="no-history">Chưa có video nào</div></div>
  <button class="logout-btn" onclick="location.href='/logout'">⎋ Đăng xuất</button>
</div>

<div class="main">
<div class="container">
  <h1>▶ YouTube <span>Summarizer</span></h1>

  <div class="input-row">
    <input type="text" id="url-input" placeholder="Dán link YouTube vào đây..." autofocus>
    <button id="go-btn" onclick="startSummarize()">Tóm tắt</button>
  </div>
  <div class="model-row">
    <label>Model:</label>
    <button class="model-btn active" data-model="haiku" onclick="selectModel(this)">Haiku · Nhanh &amp; rẻ</button>
    <button class="model-btn" data-model="sonnet" onclick="selectModel(this)">Sonnet · Cân bằng</button>
    <button class="model-btn" data-model="opus" onclick="selectModel(this)">Opus · Chất lượng cao</button>
  </div>

  <div class="status" id="status"></div>
  <div class="error-box" id="error-box"></div>

  <div class="result-box" id="result-box">
    <button class="copy-btn" onclick="copyResult()">Sao chép</button>
    <div class="result-title" id="result-title"></div>
    <div class="result-url" id="result-url"></div>
    <div class="export-row" id="export-row" style="display:none">
      <span style="font-size:.74rem;color:#444;line-height:2.2">Tải về:</span>
      <a class="exp-btn txt" id="exp-txt" href="#" target="_blank">TXT</a>
      <a class="exp-btn docx" id="exp-docx" href="#" target="_blank">DOCX</a>
      <a class="exp-btn pdf" id="exp-pdf" href="#" target="_blank">PDF</a>
    </div>
    <hr class="div">
    <div class="result-content" id="result-content"></div>
    <div class="usage" id="usage"></div>
  </div>
</div>
</div>

<script>
let selectedModel="haiku", rawText="", currentSid="", currentUrl="";

document.getElementById("url-input").addEventListener("keydown",e=>{if(e.key==="Enter")startSummarize()});

function selectModel(btn){
  document.querySelectorAll(".model-btn").forEach(b=>b.classList.remove("active"));
  btn.classList.add("active"); selectedModel=btn.dataset.model;
}
function setStatus(msg,spin=false){
  document.getElementById("status").innerHTML=spin?`<span class="spinner"></span>${msg}`:msg;
}
function showError(msg){
  const el=document.getElementById("error-box");
  el.textContent="Lỗi: "+msg; el.style.display="block";
}
function startSummarize(){
  const url=document.getElementById("url-input").value.trim();
  if(!url){showError("Vui lòng nhập link YouTube.");return;}
  currentUrl=url;
  document.getElementById("error-box").style.display="none";
  document.getElementById("result-box").style.display="none";
  document.getElementById("export-row").style.display="none";
  document.getElementById("result-content").textContent="";
  document.getElementById("result-title").textContent="";
  document.getElementById("result-url").innerHTML="";
  document.getElementById("usage").textContent="";
  document.getElementById("go-btn").disabled=true;
  rawText=""; currentSid="";

  const es=new EventSource("/summarize?"+new URLSearchParams({url,model:selectedModel}));
  es.addEventListener("sid",e=>{currentSid=JSON.parse(e.data).sid;});
  es.addEventListener("status",e=>{setStatus(JSON.parse(e.data).text,true);});
  es.addEventListener("title",e=>{
    const t=JSON.parse(e.data).text;
    document.getElementById("result-title").textContent=t;
    document.getElementById("result-url").innerHTML=`<a href="${currentUrl}" target="_blank">${currentUrl}</a>`;
    document.getElementById("result-box").style.display="block";
  });
  es.addEventListener("token",e=>{
    rawText+=JSON.parse(e.data).text;
    document.getElementById("result-content").textContent=rawText;
    window.scrollTo(0,document.body.scrollHeight);
  });
  es.addEventListener("done",e=>{
    const d=JSON.parse(e.data);
    document.getElementById("usage").textContent=d.usage;
    const sid=d.sid||currentSid;
    document.getElementById("exp-txt").href=`/export/txt/${sid}`;
    document.getElementById("exp-docx").href=`/export/docx/${sid}`;
    document.getElementById("exp-pdf").href=`/export/pdf/${sid}`;
    document.getElementById("export-row").style.display="flex";
    setStatus("Hoàn thành ✓");
    document.getElementById("go-btn").disabled=false;
    loadHistory(); es.close();
  });
  es.addEventListener("error",e=>{
    if(e.data){try{showError(JSON.parse(e.data).text);}catch{showError("Lỗi không xác định.");}}
    setStatus(""); document.getElementById("go-btn").disabled=false; es.close();
  });
  es.onerror=()=>{
    if(document.getElementById("go-btn").disabled){setStatus("");document.getElementById("go-btn").disabled=false;}
    es.close();
  };
}
function copyResult(){
  navigator.clipboard.writeText(rawText).then(()=>{
    const btn=document.querySelector(".copy-btn");
    btn.textContent="Đã sao chép!"; setTimeout(()=>btn.textContent="Sao chép",2000);
  });
}
async function loadHistory(){
  const res=await fetch("/history");
  const items=await res.json();
  const el=document.getElementById("history-list");
  if(!items.length){el.innerHTML='<div class="no-history">Chưa có video nào</div>';return;}
  el.innerHTML=items.map(item=>{
    const d=new Date(item.created_at).toLocaleDateString("vi-VN",{day:"2-digit",month:"2-digit",hour:"2-digit",minute:"2-digit"});
    return `<div class="history-item" data-id="${item.id}" onclick="loadFromHistory('${item.id}')">
      <div class="h-title">${esc(item.title)}</div>
      <div class="h-meta">${d}</div>
      <button class="h-del" onclick="delHist(event,'${item.id}')">✕</button>
    </div>`;
  }).join("");
}
function esc(s){return s.replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;");}
async function loadFromHistory(id){
  const res=await fetch("/history");
  const items=await res.json();
  const item=items.find(i=>i.id===id);
  if(!item)return;
  rawText=item.summary; currentSid=item.id; currentUrl=item.url;
  document.getElementById("url-input").value=item.url;
  document.getElementById("result-title").textContent=item.title;
  document.getElementById("result-url").innerHTML=`<a href="${item.url}" target="_blank">${item.url}</a>`;
  document.getElementById("result-content").textContent=item.summary;
  document.getElementById("usage").textContent=item.usage||"";
  document.getElementById("exp-txt").href=`/export/txt/${id}`;
  document.getElementById("exp-docx").href=`/export/docx/${id}`;
  document.getElementById("exp-pdf").href=`/export/pdf/${id}`;
  document.getElementById("export-row").style.display="flex";
  document.getElementById("result-box").style.display="block";
  document.getElementById("error-box").style.display="none";
  document.querySelectorAll(".history-item").forEach(el=>el.classList.toggle("active",el.dataset.id===id));
}
async function delHist(e,id){
  e.stopPropagation();
  await fetch(`/history/${id}`,{method:"DELETE"});
  loadHistory();
}
async function clearHistory(){
  if(!confirm("Xoá toàn bộ lịch sử?"))return;
  const items=await(await fetch("/history")).json();
  for(const i of items)await fetch(`/history/${i.id}`,{method:"DELETE"});
  loadHistory();
}
loadHistory();
</script>
</body>
</html>"""

if __name__ == "__main__":
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("CANH BAO: Chua set ANTHROPIC_API_KEY!")
    print("Mo trinh duyet: http://localhost:5000")
    app.run(host="127.0.0.1", port=5000, debug=False, threaded=True)
