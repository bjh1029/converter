"""유튜브 → 영상 보기 & MP3 / MP4 추출 (Streamlit)

로컬 실행:  streamlit run streamlit_app.py
"""
import os
import re
import shutil
import tempfile

import streamlit as st
import yt_dlp

st.set_page_config(page_title="유튜브 → MP3 / MP4", page_icon="🎵", layout="centered")

YT_ID_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|embed/|shorts/|live/|v/)|youtu\.be/)([A-Za-z0-9_-]{11})"
)
MP3_QUALITY = {"128 kbps": 128, "192 kbps": 192, "256 kbps": 256, "320 kbps": 320}
MP4_QUALITY = {"360p": 360, "480p": 480, "720p (HD)": 720, "1080p (FHD)": 1080}


@st.cache_resource
def find_ffmpeg():
    """시스템 ffmpeg(Streamlit Cloud는 packages.txt로 설치)를 쓰고, 없으면 imageio-ffmpeg를 쓴다."""
    path = shutil.which("ffmpeg")
    if path:
        return path
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


@st.cache_resource
def js_runtimes():
    """유튜브 보안 확인(JS)을 풀 실행기. pip로 설치한 deno를 우선 쓰고, 없으면 node를 시도한다."""
    runtimes = {}
    try:
        import deno

        runtimes["deno"] = {"path": deno.find_deno_bin()}
    except Exception:
        if shutil.which("deno"):
            runtimes["deno"] = {}
    if shutil.which("node"):
        runtimes["node"] = {}
    return runtimes


def base_opts():
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True}
    if js_runtimes():
        opts["js_runtimes"] = js_runtimes()
    return opts


def extract_video_id(url: str):
    url = url.strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", url):
        return url
    m = YT_ID_RE.search(url)
    return m.group(1) if m else None


def safe_name(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", name or "").strip()
    return (name or "media")[:120]


@st.cache_data(show_spinner=False, ttl=3600)
def get_info(video_id):
    try:
        with yt_dlp.YoutubeDL({**base_opts(), "skip_download": True}) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
        return {"title": info.get("title"), "channel": info.get("uploader"), "duration": info.get("duration")}
    except Exception:
        return {}


def fmt_time(s):
    if not s:
        return ""
    h, m, sec = s // 3600, s % 3600 // 60, s % 60
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def download(video_id, fmt, quality, ffmpeg, progress):
    out_dir = tempfile.mkdtemp(prefix="yt_")
    state = {"part": 0}

    def hook(d):
        # MP4는 영상/오디오를 따로 받아 합치므로 여러 파트의 진행률을 이어 붙인다
        parts = len(d.get("info_dict", {}).get("requested_formats") or []) or 1
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            frac = d.get("downloaded_bytes", 0) / total if total else 0
            pct = min((state["part"] + frac) / parts * 0.9, 0.9)
            label = "다운로드 중" if parts == 1 else f"다운로드 중 ({state['part'] + 1}/{parts})"
            progress.progress(pct, text=f"{label} · {int(pct * 100)}%")
        elif d["status"] == "finished":
            state["part"] = min(state["part"] + 1, parts)
            if state["part"] >= parts:
                progress.progress(0.9, text="MP3 변환 중…" if fmt == "mp3" else "MP4로 합치는 중…")

    opts = {
        **base_opts(),
        "outtmpl": os.path.join(out_dir, "%(id)s.%(ext)s"),
        "progress_hooks": [hook],
        "ffmpeg_location": ffmpeg,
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

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=True)
        path = os.path.join(out_dir, f"{video_id}.{fmt}")
        if not os.path.exists(path):
            raise RuntimeError(f"{fmt.upper()} 파일이 만들어지지 않았습니다 (ffmpeg 확인 필요).")
        with open(path, "rb") as f:
            data = f.read()
        progress.progress(1.0, text="완료")
        return {"data": data, "title": info.get("title", video_id), "fmt": fmt, "id": video_id}
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def explain_error(msg: str) -> str:
    msg = re.sub(r"\x1b\[[0-9;]*m", "", msg)
    blocked = ("Sign in to confirm", "not a bot", "HTTP Error 403", "Forbidden")
    if any(k in msg for k in blocked):
        tip = (
            "유튜브가 이 서버의 다운로드를 차단했습니다 (클라우드 서버에서 자주 발생). "
            "잠시 뒤 다시 시도하거나, 내 컴퓨터에서 `streamlit run streamlit_app.py`로 실행하면 대부분 해결됩니다."
        )
        if not js_runtimes():
            tip += " (JS 실행기 deno가 없어 보안 확인을 풀지 못했습니다. requirements.txt에 deno가 있는지 확인하세요.)"
        return tip + "\n\n" + msg
    return msg


# ---------------- 화면 ----------------
st.title("유튜브 → 영상 보기 & MP3 / MP4 추출")
st.caption("유튜브 주소를 붙여넣으면 영상을 재생하고, MP3(오디오) 또는 MP4(영상) 파일로 저장할 수 있습니다.")

ffmpeg = find_ffmpeg()
if not ffmpeg:
    st.warning("ffmpeg를 찾지 못해 변환이 안 됩니다. `pip install imageio-ffmpeg` 후 다시 실행하세요.")

url = st.text_input("유튜브 주소", placeholder="https://www.youtube.com/watch?v=...")
if not url:
    st.stop()

video_id = extract_video_id(url)
if not video_id:
    st.error("올바른 유튜브 주소가 아닙니다.")
    st.stop()

st.video(f"https://www.youtube.com/watch?v={video_id}")
info = get_info(video_id)
if info.get("title"):
    st.markdown(f"**{info['title']}**")
    sub = " · ".join(x for x in [info.get("channel"), fmt_time(info.get("duration"))] if x)
    if sub:
        st.caption(sub)

c1, c2 = st.columns([1, 2])
fmt_label = c1.radio("형식", ["MP3", "MP4"], horizontal=True)
fmt = fmt_label.lower()
choices = MP3_QUALITY if fmt == "mp3" else MP4_QUALITY
default = list(choices).index("192 kbps" if fmt == "mp3" else "720p (HD)")
q_label = c2.selectbox("품질", list(choices), index=default)

if st.button(f"{fmt_label} 추출", type="primary", disabled=not ffmpeg):
    progress = st.progress(0.0, text="준비 중…")
    try:
        st.session_state["result"] = download(video_id, fmt, choices[q_label], ffmpeg, progress)
    except Exception as e:  # noqa: BLE001
        st.session_state.pop("result", None)
        progress.empty()
        st.error("실패: " + explain_error(str(e)))

res = st.session_state.get("result")
if res and res["id"] == video_id:
    size = len(res["data"]) / 1024 / 1024
    st.success(f"완료 · {res['title']} ({size:.1f} MB)")
    if res["fmt"] == "mp3":
        st.audio(res["data"], format="audio/mpeg")
    else:
        st.video(res["data"], format="video/mp4")
    st.download_button(
        f"⬇ {res['fmt'].upper()} 다운로드",
        data=res["data"],
        file_name=safe_name(res["title"]) + "." + res["fmt"],
        mime="audio/mpeg" if res["fmt"] == "mp3" else "video/mp4",
    )
