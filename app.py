"""유튜브 주소 → 영상 재생 + MP3/MP4 추출 웹앱 (Flask + yt-dlp + ffmpeg)

실행:  python app.py   →  브라우저에서 http://127.0.0.1:5000
"""
import os
import re
import shutil
import threading
import uuid

from flask import Flask, abort, jsonify, render_template, request, send_file
import yt_dlp

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

app = Flask(__name__)
jobs = {}  # job_id -> 상태 정보
jobs_lock = threading.Lock()

YT_ID_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|embed/|shorts/|live/|v/)|youtu\.be/)([A-Za-z0-9_-]{11})"
)


def find_ffmpeg():
    """시스템 ffmpeg가 있으면 쓰고, 없으면 imageio-ffmpeg가 내려받은 실행파일을 쓴다."""
    path = shutil.which("ffmpeg")
    if path:
        return path
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


FFMPEG = find_ffmpeg()


def extract_video_id(url: str):
    url = url.strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", url):
        return url
    m = YT_ID_RE.search(url)
    return m.group(1) if m else None


def safe_name(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", name).strip()
    return (name or "media")[:120]


def update(job_id, **kw):
    with jobs_lock:
        jobs[job_id].update(kw)


def run_job(job_id, video_id, fmt, quality):
    out_dir = os.path.join(DOWNLOAD_DIR, job_id)
    os.makedirs(out_dir, exist_ok=True)
    state = {"part": 0}

    def hook(d):
        # MP4는 영상/오디오를 따로 받아 합치므로 여러 파트의 진행률을 이어 붙인다
        parts = len(d.get("info_dict", {}).get("requested_formats") or []) or 1
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            frac = d.get("downloaded_bytes", 0) / total if total else 0
            pct = (state["part"] + frac) / parts * 90
            label = "다운로드 중" if parts == 1 else f"다운로드 중 ({state['part'] + 1}/{parts})"
            update(job_id, progress=round(pct, 1), stage=label)
        elif d["status"] == "finished":
            state["part"] = min(state["part"] + 1, parts)
            if state["part"] >= parts:
                update(job_id, progress=90, stage="MP3 변환 중" if fmt == "mp3" else "MP4로 합치는 중")

    opts = {
        "outtmpl": os.path.join(out_dir, "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "progress_hooks": [hook],
    }
    if fmt == "mp3":
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": str(quality)},
            {"key": "FFmpegMetadata"},
        ]
    else:
        # 선택한 해상도 이하에서 가장 좋은 화질, 호환성 좋은 H.264 + AAC 우선
        opts["format"] = f"bv*[height<={quality}]+ba/b[height<={quality}]/bv*+ba/b"
        opts["format_sort"] = [f"res:{quality}", "vcodec:h264", "acodec:m4a"]
        opts["merge_output_format"] = "mp4"
        opts["postprocessors"] = [
            {"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"},
            {"key": "FFmpegMetadata"},
        ]
    if FFMPEG:
        opts["ffmpeg_location"] = FFMPEG

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=True)
        path = os.path.join(out_dir, f"{video_id}.{fmt}")
        if not os.path.exists(path):
            raise RuntimeError(f"{fmt.upper()} 파일이 만들어지지 않았습니다 (ffmpeg 확인 필요).")
        update(
            job_id,
            status="done",
            progress=100,
            stage="완료",
            file=path,
            format=fmt,
            title=info.get("title", video_id),
            size=os.path.getsize(path),
        )
    except Exception as e:  # noqa: BLE001
        msg = re.sub(r"\x1b\[[0-9;]*m", "", str(e))
        update(job_id, status="error", stage="실패", error=msg)


@app.route("/")
def index():
    return render_template("index.html", ffmpeg_ok=bool(FFMPEG))


@app.post("/api/info")
def api_info():
    url = (request.json or {}).get("url", "")
    vid = extract_video_id(url)
    if not vid:
        return jsonify(error="올바른 유튜브 주소가 아닙니다."), 400
    try:
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True}) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)
        return jsonify(
            id=vid,
            title=info.get("title"),
            channel=info.get("uploader") or info.get("channel"),
            duration=info.get("duration"),
            thumbnail=info.get("thumbnail"),
        )
    except Exception:
        # 정보 조회에 실패해도 영상 재생은 가능하도록 ID만 돌려준다
        return jsonify(id=vid, title=None)


@app.post("/api/extract")
def api_extract():
    data = request.json or {}
    vid = extract_video_id(data.get("url", ""))
    if not vid:
        return jsonify(error="올바른 유튜브 주소가 아닙니다."), 400
    fmt = data.get("format", "mp3")
    quality = data.get("quality")
    if fmt == "mp4":
        if quality not in (360, 480, 720, 1080, 1440, 2160):
            quality = 720
    else:
        fmt = "mp3"
        if quality not in (128, 192, 256, 320):
            quality = 192
    job_id = uuid.uuid4().hex[:12]
    with jobs_lock:
        jobs[job_id] = {"status": "running", "progress": 0, "stage": "준비 중", "video_id": vid}
    threading.Thread(target=run_job, args=(job_id, vid, fmt, quality), daemon=True).start()
    return jsonify(job_id=job_id)


@app.get("/api/status/<job_id>")
def api_status(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            abort(404)
        public = {k: v for k, v in job.items() if k != "file"}
    return jsonify(public)


@app.get("/download/<job_id>")
def download(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
    if not job or job.get("status") != "done":
        abort(404)
    fmt = job.get("format", "mp3")
    return send_file(
        job["file"],
        mimetype="audio/mpeg" if fmt == "mp3" else "video/mp4",
        as_attachment=request.args.get("play") != "1",
        download_name=safe_name(job.get("title", "media")) + "." + fmt,
    )


if __name__ == "__main__":
    if not FFMPEG:
        print("⚠ ffmpeg를 찾지 못했습니다. `pip install imageio-ffmpeg` 또는 ffmpeg 설치가 필요합니다.")
    print("▶ http://127.0.0.1:5000 에서 실행 중")
    app.run(host="127.0.0.1", port=5000, debug=False, threaded=True)
