import os
import re
import shutil
import subprocess
import json
import urllib.parse
import urllib.request
import uuid
from flask import Flask, request, jsonify, send_file, after_this_request
from flask_cors import CORS
import yt_dlp

try:
    import imageio_ffmpeg
    IMAGEIO_FFMPEG_AVAILABLE = True
except ImportError:
    imageio_ffmpeg = None
    IMAGEIO_FFMPEG_AVAILABLE = False

try:
    from pytubefix import YouTube, Playlist
    PYTUBEFIX_AVAILABLE = True
except ImportError:
    YouTube = None
    Playlist = None
    PYTUBEFIX_AVAILABLE = False

app = Flask(__name__)
CORS(app)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
GENERATED_DIR = os.path.join(BASE_DIR, "downloads", "gerados")
os.makedirs(GENERATED_DIR, exist_ok=True)


def _configure_ffmpeg_path() -> None:
    """Garante que o executável do imageio-ffmpeg fique disponível no PATH se o sistema não tiver."""
    if shutil.which("ffmpeg") is not None:
        return
    if IMAGEIO_FFMPEG_AVAILABLE and imageio_ffmpeg is not None:
        try:
            exe_path = imageio_ffmpeg.get_ffmpeg_exe()
            if exe_path and os.path.isfile(exe_path):
                exe_dir = os.path.dirname(exe_path)
                current_path = os.environ.get("PATH", "")
                if exe_dir not in current_path.split(os.pathsep):
                    os.environ["PATH"] = exe_dir + os.pathsep + current_path
        except Exception:
            pass


_configure_ffmpeg_path()


def get_ffmpeg_exe() -> str | None:
    path_exe = shutil.which("ffmpeg")
    if path_exe:
        return path_exe
    if IMAGEIO_FFMPEG_AVAILABLE and imageio_ffmpeg is not None:
        try:
            exe_path = imageio_ffmpeg.get_ffmpeg_exe()
            if exe_path and os.path.isfile(exe_path):
                return exe_path
        except Exception:
            pass
    return None


def get_ffprobe_exe() -> str | None:
    path_probe = shutil.which("ffprobe")
    if path_probe:
        return path_probe
    ffmpeg_exe = get_ffmpeg_exe()
    if ffmpeg_exe:
        candidate = os.path.join(os.path.dirname(ffmpeg_exe), "ffprobe")
        if os.path.isfile(candidate):
            return candidate
        if os.path.isfile(candidate + ".exe"):
            return candidate + ".exe"
    return None


def has_ffmpeg() -> bool:
    return get_ffmpeg_exe() is not None


def format_duration(seconds):
    if not seconds:
        return "00:00"
    mins, secs = divmod(int(seconds), 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def sanitize_filename(name: str) -> str:
    without_emoji = re.sub(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", "", name or "")
    cleaned = re.sub(r'[\\/:*?"<>|]+', "", without_emoji)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or "youtube_media"

_TITLE_TRANSLATION_CACHE: dict[str, str] = {}


def _is_likely_portuguese(text: str) -> bool:
    """Heurística rápida para evitar traduzir títulos que já parecem estar em português."""
    if not text:
        return False
    lower = " " + re.sub(r"[^a-zA-Zà-úÀ-Ú0-9\s]", " ", text.lower()) + " "
    if re.search(r"[ãõçáéíóúâêô]", lower):
        return True
    pt_markers = (
        " de ", " da ", " do ", " das ", " dos ", " para ", " com ", " como ",
        " em ", " na ", " no ", " nas ", " nos ", " um ", " uma ", " uns ",
        " umas ", " por ", " que ", " não ", " mais ", " seu ", " sua ",
        " seus ", " suas ", " aula ", " curso ", " tutorial ", " episódio ",
        " parte ", " guia ", " resumo ", " completo ", " grátis ", " hoje ",
    )
    hits = sum(1 for marker in pt_markers if marker in lower)
    return hits >= 2


def translate_title_to_portuguese(title: str) -> str:
    """Traduz o título do vídeo para português (com cache em memória e fallback seguro)."""
    cleaned = (title or "").strip()
    if not cleaned:
        return "download"

    if cleaned in _TITLE_TRANSLATION_CACHE:
        return _TITLE_TRANSLATION_CACHE[cleaned]

    if _is_likely_portuguese(cleaned):
        _TITLE_TRANSLATION_CACHE[cleaned] = cleaned
        return cleaned

    translated = cleaned
    try:
        query = urllib.parse.quote(cleaned)
        api_url = (
            "https://translate.googleapis.com/translate_a/single"
            f"?client=gtx&sl=auto&tl=pt&dt=t&q={query}"
        )
        req = urllib.request.Request(
            api_url,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw_body = resp.read().decode("utf-8", errors="ignore")
            parsed = json.loads(raw_body)
            if isinstance(parsed, list) and parsed and isinstance(parsed[0], list):
                parts = [
                    seg[0]
                    for seg in parsed[0]
                    if isinstance(seg, list) and seg and isinstance(seg[0], str)
                ]
                joined = "".join(parts).strip()
                if joined:
                    translated = joined
    except Exception:
        translated = cleaned

    _TITLE_TRANSLATION_CACHE[cleaned] = translated
    return translated


def _cleanup_job_files(job_id: str):
    try:
        for fname in os.listdir(GENERATED_DIR):
            if fname.startswith(f"{job_id}_"):
                fpath = os.path.join(GENERATED_DIR, fname)
                if os.path.exists(fpath):
                    os.remove(fpath)
    except Exception:
        pass


def _find_job_file(job_id: str) -> str | None:
    try:
        for fname in os.listdir(GENERATED_DIR):
            if fname.startswith(f"{job_id}_"):
                fpath = os.path.join(GENERATED_DIR, fname)
                if os.path.isfile(fpath) and os.path.getsize(fpath) > 0:
                    return fpath
    except Exception:
        pass
    return None


def _has_audio_stream(file_path: str) -> bool:
    """Verifica se o ficheiro de vídeo contém faixa de áudio usando ffprobe ou ffmpeg."""
    if not file_path or not os.path.exists(file_path):
        return False

    ffprobe_bin = get_ffprobe_exe()
    if ffprobe_bin:
        try:
            proc = subprocess.run(
                [
                    ffprobe_bin,
                    "-v",
                    "error",
                    "-select_streams",
                    "a",
                    "-show_entries",
                    "stream=codec_type",
                    "-of",
                    "csv=p=0",
                    file_path,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            return bool(proc.stdout and "audio" in proc.stdout.lower())
        except Exception:
            pass

    ffmpeg_bin = get_ffmpeg_exe()
    if ffmpeg_bin:
        try:
            proc = subprocess.run(
                [ffmpeg_bin, "-i", file_path],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            output = (proc.stderr or "") + (proc.stdout or "")
            return "Audio:" in output
        except Exception:
            pass

    return True


def _mux_video_and_audio_if_needed(
    video_path: str, audio_path: str, output_path: str
) -> bool:
    """Junta vídeo e áudio num único MP4 com áudio compatível (AAC)."""
    ffmpeg_bin = get_ffmpeg_exe()
    if not ffmpeg_bin or not os.path.exists(video_path) or not os.path.exists(audio_path):
        return False
    cmd = [
        ffmpeg_bin,
        "-y",
        "-i",
        video_path,
        "-i",
        audio_path,
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-movflags",
        "+faststart",
        output_path,
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return (
        proc.returncode == 0
        and os.path.isfile(output_path)
        and os.path.getsize(output_path) > 0
    )


def _format_score(fmt: dict) -> tuple:
    height = fmt.get("height") or 0
    tbr = fmt.get("tbr") or fmt.get("abr") or fmt.get("vbr") or 0
    return (height, tbr)


def _pick_youtube_format(
    info: dict, media_format: str, quality: str, ffmpeg_available: bool
) -> str | None:
    formats = info.get("formats")
    if not isinstance(formats, list) or not formats:
        return None

    usable = [
        f
        for f in formats
        if isinstance(f, dict) and f.get("format_id") and f.get("vcodec") != "images"
    ]
    if not usable:
        return None

    if media_format == "mp3":
        def _audio_rank(fmt: dict) -> tuple:
            lang = str(fmt.get("language") or "").lower()
            fmt_note = str(fmt.get("format_note") or "").lower()
            is_original = 1 if ("original" in fmt_note or lang.endswith("-orig")) else 0
            not_en = 0 if (lang.startswith("en") or "english" in fmt_note) else 1
            bitrate = fmt.get("abr") or fmt.get("tbr") or 0
            return (is_original, not_en, bitrate)

        audio_only = [
            f
            for f in usable
            if (f.get("acodec") and f.get("acodec") != "none")
            and (not f.get("vcodec") or f.get("vcodec") == "none")
        ]
        any_audio = [
            f for f in usable if f.get("acodec") and f.get("acodec") != "none"
        ]
        pool = audio_only or any_audio
        if not pool:
            return None
        best_audio = max(pool, key=_audio_rank)
        return str(best_audio["format_id"])

    target_h = int(re.sub(r"[^0-9]", "", quality) or "720")

    if not ffmpeg_available:
        progressive = [
            f
            for f in usable
            if (f.get("vcodec") and f.get("vcodec") != "none")
            and (f.get("acodec") and f.get("acodec") != "none")
        ]
        if not progressive:
            return None

        within_h = [f for f in progressive if (f.get("height") or 0) <= target_h]
        chosen = max(within_h or progressive, key=_format_score)
        return str(chosen["format_id"])

    videos = [
        f
        for f in usable
        if (f.get("vcodec") and f.get("vcodec") != "none")
        and (not f.get("acodec") or f.get("acodec") == "none")
    ]
    audios = [
        f
        for f in usable
        if (f.get("acodec") and f.get("acodec") != "none")
        and (not f.get("vcodec") or f.get("vcodec") == "none")
    ]

    if videos and audios:
        def _mux_audio_rank(fmt: dict) -> tuple:
            lang = str(fmt.get("language") or "").lower()
            fmt_note = str(fmt.get("format_note") or "").lower()
            is_original = 1 if ("original" in fmt_note or lang.endswith("-orig")) else 0
            not_en = 0 if (lang.startswith("en") or "english" in fmt_note) else 1
            bitrate = fmt.get("abr") or fmt.get("tbr") or 0
            return (is_original, not_en, bitrate)

        within_h = [f for f in videos if (f.get("height") or 0) <= target_h]
        best_v = max(within_h or videos, key=_format_score)
        best_a = max(audios, key=_mux_audio_rank)
        return f"{best_v['format_id']}+{best_a['format_id']}"

    progressive = [
        f
        for f in usable
        if (f.get("vcodec") and f.get("vcodec") != "none")
        and (f.get("acodec") and f.get("acodec") != "none")
    ]
    if progressive:
        within_h = [f for f in progressive if (f.get("height") or 0) <= target_h]
        chosen = max(within_h or progressive, key=_format_score)
        return str(chosen["format_id"])

    return None


def _resolve_title(url: str, ydl_info: dict | None = None, probe_info: dict | None = None) -> str:
    """Obtém o título do vídeo e traduz para português."""
    candidates = [
        ydl_info.get("title") if isinstance(ydl_info, dict) else None,
        probe_info.get("title") if isinstance(probe_info, dict) else None,
    ]
    for cand in candidates:
        if isinstance(cand, str) and cand.strip():
            return sanitize_filename(translate_title_to_portuguese(cand))

    if PYTUBEFIX_AVAILABLE:
        try:
            yt = YouTube(url)
            pt_title = getattr(yt, "title", None)
            if isinstance(pt_title, str) and pt_title.strip():
                return sanitize_filename(translate_title_to_portuguese(pt_title))
        except Exception:
            pass

    return "download"


def _preview_with_pytubefix(url: str, base_api_url: str) -> dict:
    if not PYTUBEFIX_AVAILABLE:
        raise RuntimeError("pytubefix não está instalado.")

    if "list=" in url or "/playlist" in url:
        pl = Playlist(url)
        entries = list(pl.videos)
        items = []
        for idx, vid in enumerate(entries, start=1):
            watch_url = getattr(vid, "watch_url", None) or f"https://www.youtube.com/watch?v={vid.video_id}"
            items.append(
                {
                    "id": f"{vid.video_id}-{idx}",
                    "index": idx,
                    "title": sanitize_filename(translate_title_to_portuguese(getattr(vid, "title", None) or f"Vídeo {idx}")),
                    "duration": format_duration(getattr(vid, "length", 0)),
                    "watchUrl": watch_url,
                    "downloadUrl": f"{base_api_url}/api/download?url={watch_url}",
                }
            )
        return {
            "isPlaylist": True,
            "playlistTitle": sanitize_filename(translate_title_to_portuguese(getattr(pl, "title", None) or "Playlist_YouTube")),
            "items": items,
        }

    yt = YouTube(url)
    watch_url = getattr(yt, "watch_url", None) or url
    return {
        "isPlaylist": False,
        "playlistTitle": sanitize_filename(translate_title_to_portuguese(getattr(yt, "title", None) or "Vídeo_YouTube")),
        "items": [
            {
                "id": f"{yt.video_id}-1",
                "index": 1,
                "title": sanitize_filename(translate_title_to_portuguese(getattr(yt, "title", None) or "Vídeo 1")),
                "duration": format_duration(getattr(yt, "length", 0)),
                "watchUrl": watch_url,
                "downloadUrl": f"{base_api_url}/api/download?url={watch_url}",
            }
        ],
    }


def _formats_with_pytubefix(url: str) -> dict:
    if not PYTUBEFIX_AVAILABLE:
        raise RuntimeError("pytubefix não está instalado.")

    yt = YouTube(url)
    formats_out = []
    for s in yt.fmt_streams:
        res_str = getattr(s, "resolution", None) or ""
        height_match = re.search(r"(\d+)p", res_str)
        height = int(height_match.group(1)) if height_match else None
        abr_str = getattr(s, "abr", None) or ""
        abr_match = re.search(r"(\d+)", abr_str)
        abr = int(abr_match.group(1)) if abr_match else None

        is_progressive = bool(getattr(s, "is_progressive", False))
        includes_video = bool(getattr(s, "includes_video_track", False))
        includes_audio = bool(getattr(s, "includes_audio_track", False))

        formats_out.append(
            {
                "format_id": str(getattr(s, "itag", "")),
                "ext": getattr(s, "subtype", None) or "mp4",
                "height": height,
                "fps": getattr(s, "fps", None),
                "abr": abr,
                "tbr": abr,
                "hasVideo": includes_video,
                "hasAudio": includes_audio,
                "progressive": is_progressive,
            }
        )

    return {
        "title": translate_title_to_portuguese(getattr(yt, "title", "") or ""),
        "ffmpegAvailable": has_ffmpeg(),
        "formats": formats_out,
    }


def _download_with_pytubefix(
    url: str,
    media_format: str,
    quality: str,
    job_id: str,
    ffmpeg_available: bool,
    preferred_title: str | None = None,
) -> tuple[str, str]:
    if not PYTUBEFIX_AVAILABLE:
        raise RuntimeError("pytubefix não está instalado.")

    yt = YouTube(url)
    safe_title = sanitize_filename(
        translate_title_to_portuguese(preferred_title or getattr(yt, "title", None) or "download")
    )
    target_num = int(re.sub(r"[^0-9]", "", quality) or "720")
    ffmpeg_bin = get_ffmpeg_exe()

    if media_format == "mp3":
        audio_stream = yt.streams.get_audio_only()
        if audio_stream is None:
            raise RuntimeError("pytubefix não encontrou stream de áudio para o vídeo.")

        raw_filename = f"{job_id}_raw_{safe_title}"
        downloaded_path = audio_stream.download(
            output_path=GENERATED_DIR, filename=raw_filename
        )
        if not downloaded_path or not os.path.exists(downloaded_path):
            raise RuntimeError("Falha ao transferir áudio com pytubefix.")

        if ffmpeg_available and ffmpeg_bin:
            mp3_path = os.path.join(GENERATED_DIR, f"{job_id}_{safe_title}.mp3")
            cmd = [
                ffmpeg_bin,
                "-y",
                "-i",
                downloaded_path,
                "-vn",
                "-ab",
                f"{target_num if target_num in (128, 192, 320) else 192}k",
                "-ar",
                "44100",
                mp3_path,
            ]
            proc = subprocess.run(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
            )
            if os.path.exists(downloaded_path):
                os.remove(downloaded_path)
            if proc.returncode != 0 or not os.path.exists(mp3_path):
                raise RuntimeError("Falha ao converter áudio para MP3 com FFmpeg.")
            return mp3_path, f"{safe_title}.mp3"

        _, ext = os.path.splitext(downloaded_path)
        final_ext = ext if ext else ".m4a"
        final_path = os.path.join(GENERATED_DIR, f"{job_id}_{safe_title}{final_ext}")
        os.replace(downloaded_path, final_path)
        return final_path, f"{safe_title}{final_ext}"

    # Modo MP4: prioriza stream progressivo (já tem vídeo + áudio) até target_num
    progressive_streams = (
        yt.streams.filter(progressive=True, file_extension="mp4")
        .order_by("resolution")
        .desc()
    )

    chosen_stream = None
    for stream in progressive_streams:
        res_txt = getattr(stream, "resolution", "") or ""
        m = re.search(r"(\d+)p", res_txt)
        res_h = int(m.group(1)) if m else 0
        if 0 < res_h <= target_num:
            chosen_stream = stream
            break

    if chosen_stream is None:
        chosen_stream = progressive_streams.first()

    if chosen_stream is not None:
        raw_filename = f"{job_id}_vid_{safe_title}"
        downloaded_path = chosen_stream.download(
            output_path=GENERATED_DIR, filename=raw_filename
        )
        if downloaded_path and os.path.exists(downloaded_path):
            _, ext = os.path.splitext(downloaded_path)
            final_ext = ext if ext else ".mp4"
            final_path = os.path.join(GENERATED_DIR, f"{job_id}_{safe_title}{final_ext}")
            if downloaded_path != final_path:
                os.replace(downloaded_path, final_path)
            if _has_audio_stream(final_path):
                return final_path, f"{safe_title}{final_ext}"

    # Se não houver progressivo com áudio ou o vídeo veio sem áudio, junta vídeo + áudio com FFmpeg
    video_streams = (
        yt.streams.filter(file_extension="mp4")
        .order_by("resolution")
        .desc()
    )
    chosen_video = None
    for stream in video_streams:
        res_txt = getattr(stream, "resolution", "") or ""
        m = re.search(r"(\d+)p", res_txt)
        res_h = int(m.group(1)) if m else 0
        if 0 < res_h <= target_num:
            chosen_video = stream
            break
    if chosen_video is None:
        chosen_video = video_streams.first() or yt.streams.get_highest_resolution()

    audio_stream = yt.streams.get_audio_only()

    if chosen_video and audio_stream and ffmpeg_available:
        vid_raw = chosen_video.download(
            output_path=GENERATED_DIR, filename=f"{job_id}_vpart_{safe_title}"
        )
        aud_raw = audio_stream.download(
            output_path=GENERATED_DIR, filename=f"{job_id}_apart_{safe_title}"
        )
        merged_path = os.path.join(GENERATED_DIR, f"{job_id}_{safe_title}.mp4")
        if _mux_video_and_audio_if_needed(vid_raw, aud_raw, merged_path):
            for p in (vid_raw, aud_raw):
                if p and os.path.exists(p) and p != merged_path:
                    try:
                        os.remove(p)
                    except Exception:
                        pass
            return merged_path, f"{safe_title}.mp4"

    if chosen_video:
        vid_fallback = chosen_video.download(
            output_path=GENERATED_DIR, filename=f"{job_id}_{safe_title}"
        )
        if vid_fallback and os.path.exists(vid_fallback):
            _, ext = os.path.splitext(vid_fallback)
            final_ext = ext if ext else ".mp4"
            final_path = os.path.join(GENERATED_DIR, f"{job_id}_{safe_title}{final_ext}")
            if vid_fallback != final_path:
                os.replace(vid_fallback, final_path)
            return final_path, f"{safe_title}{final_ext}"

    raise RuntimeError("pytubefix não encontrou stream de vídeo disponível.")


@app.get("/api/preview")
def preview():
    url = request.args.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL obrigatória"}), 400

    base_api_url = request.host_url.rstrip("/")
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)

        raw_entries = (
            info.get("entries")
            if isinstance(info, dict) and "entries" in info
            else [info]
        )
        is_playlist = bool(
            isinstance(info, dict) and "entries" in info and info.get("entries")
        )
        playlist_title = (
            info.get("title") if isinstance(info, dict) else None
        ) or "Playlist_YouTube"

        items = []

        for idx, entry in enumerate(raw_entries or [], start=1):
            if not isinstance(entry, dict):
                continue

            video_id = entry.get("id") or f"vid-{idx}"
            watch_url = (
                entry.get("url")
                or entry.get("webpage_url")
                or f"https://www.youtube.com/watch?v={video_id}"
            )
            if not watch_url.startswith("http"):
                watch_url = f"https://www.youtube.com/watch?v={video_id}"

            stream_download_url = f"{base_api_url}/api/download?url={watch_url}"

            items.append(
                {
                    "id": f"{video_id}-{idx}",
                    "index": idx,
                    "title": sanitize_filename(translate_title_to_portuguese(entry.get("title") or f"Vídeo {idx}")),
                    "duration": format_duration(entry.get("duration")),
                    "watchUrl": watch_url,
                    "downloadUrl": stream_download_url,
                }
            )

        if not items:
            return jsonify(_preview_with_pytubefix(url, base_api_url))

        return jsonify(
            {
                "isPlaylist": is_playlist,
                "playlistTitle": sanitize_filename(translate_title_to_portuguese(playlist_title)),
                "items": items,
            }
        )
    except Exception as ydl_err:
        try:
            return jsonify(_preview_with_pytubefix(url, base_api_url))
        except Exception:
            return jsonify({"error": str(ydl_err)}), 500


@app.get("/api/formats")
def list_formats():
    url = request.args.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL obrigatória"}), 400

    try:
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True}) as ydl:
            info = ydl.extract_info(url, download=False)

        raw_formats = info.get("formats") if isinstance(info, dict) else []
        formats_out = []
        for f in raw_formats or []:
            if not isinstance(f, dict) or not f.get("format_id"):
                continue
            vcodec = f.get("vcodec") or "none"
            acodec = f.get("acodec") or "none"
            formats_out.append(
                {
                    "format_id": str(f.get("format_id")),
                    "ext": f.get("ext"),
                    "height": f.get("height"),
                    "fps": f.get("fps"),
                    "abr": f.get("abr"),
                    "tbr": f.get("tbr"),
                    "hasVideo": vcodec != "none",
                    "hasAudio": acodec != "none",
                    "progressive": vcodec != "none" and acodec != "none",
                }
            )

        if not formats_out:
            return jsonify(_formats_with_pytubefix(url))

        return jsonify(
            {
                "title": translate_title_to_portuguese(info.get("title") if isinstance(info, dict) else ""),
                "ffmpegAvailable": has_ffmpeg(),
                "formats": formats_out,
            }
        )
    except Exception as ydl_err:
        try:
            return jsonify(_formats_with_pytubefix(url))
        except Exception:
            return jsonify({"error": str(ydl_err)}), 500


@app.get("/api/download")
def download():
    url = request.args.get("url", "").strip()
    media_format = request.args.get("format", "mp4").lower().strip()
    quality = request.args.get("quality", "720p").strip()

    if not url:
        return jsonify({"error": "URL obrigatória"}), 400

    if media_format not in ("mp4", "mp3"):
        return jsonify({"error": "Formato inválido. Use 'mp4' ou 'mp3'."}), 400

    ffmpeg_available = has_ffmpeg()
    ffmpeg_bin = get_ffmpeg_exe()

    if media_format == "mp3" and not ffmpeg_available:
        return (
            jsonify(
                {
                    "error": "FFmpeg não encontrado. Instale o FFmpeg ou imageio-ffmpeg para converter em MP3 ou use o formato MP4."
                }
            ),
            400,
        )

    job_id = uuid.uuid4().hex[:10]
    out_template = os.path.join(GENERATED_DIR, f"{job_id}_%(title)s.%(ext)s")
    ydl_error = None

    try:
        probe_info = {}
        try:
            probe_opts = {
                "quiet": True,
                "no_warnings": True,
                "extractor_args": {"youtube": {"lang": ["pt", "en"]}},
            }
            with yt_dlp.YoutubeDL(probe_opts) as probe_ydl:
                extracted = probe_ydl.extract_info(url, download=False)
                if isinstance(extracted, dict):
                    probe_info = extracted
        except Exception:
            probe_info = {}

        picked_format = _pick_youtube_format(
            probe_info,
            media_format=media_format,
            quality=quality,
            ffmpeg_available=ffmpeg_available,
        )

        if media_format == "mp3":
            bitrate = re.sub(r"[^0-9]", "", quality) or "192"
            base_opts = {
                "quiet": True,
                "no_warnings": True,
                "outtmpl": out_template,
                "postprocessors": [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": bitrate,
                    }
                ],
            }
            if ffmpeg_bin:
                base_opts["ffmpeg_location"] = ffmpeg_bin
            candidate_formats = (
                [picked_format, "bestaudio/best", "best"]
                if picked_format
                else ["bestaudio/best", "best"]
            )
            expected_ext = ".mp3"
        else:
            base_opts = {
                "quiet": True,
                "no_warnings": True,
                "outtmpl": out_template,
                "extractor_args": {"youtube": {"lang": ["pt", "en"]}},
            }
            if ffmpeg_available:
                if ffmpeg_bin:
                    base_opts["ffmpeg_location"] = ffmpeg_bin
                base_opts["merge_output_format"] = "mp4"
                base_opts["postprocessor_args"] = ["-c:a", "aac", "-b:a", "192k"]
                fallback_expr = "bestvideo+bestaudio/best"
            else:
                fallback_expr = "best"

            candidate_formats = (
                [picked_format, fallback_expr, "best"]
                if picked_format
                else [fallback_expr, "best"]
            )
            expected_ext = ".mp4"

        info = None
        for fmt_selector in candidate_formats:
            _cleanup_job_files(job_id)
            try:
                opts = {**base_opts, "format": fmt_selector}
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                ydl_error = None
                break
            except Exception as err:
                ydl_error = err
                continue

        generated_file = _find_job_file(job_id)

        # Se o ficheiro MP4 gerado pelo yt-dlp não tiver faixa de áudio, tenta fallback com pytubefix + ffmpeg
        if generated_file and media_format == "mp4" and not _has_audio_stream(generated_file):
            _cleanup_job_files(job_id)
            generated_file = None

        raw_title = _resolve_title(url, ydl_info=info, probe_info=probe_info)

        if not generated_file:
            _cleanup_job_files(job_id)
            generated_file, download_name = _download_with_pytubefix(
                url=url,
                media_format=media_format,
                quality=quality,
                job_id=job_id,
                ffmpeg_available=ffmpeg_available,
                preferred_title=raw_title,
            )
        else:
            _, actual_ext = os.path.splitext(generated_file)
            final_ext = actual_ext if actual_ext else expected_ext
            download_name = f"{raw_title}{final_ext}"

        @after_this_request
        def cleanup(response):
            _cleanup_job_files(job_id)
            return response

        mimetype = "audio/mpeg" if media_format == "mp3" else "video/mp4"
        return send_file(
            generated_file,
            as_attachment=True,
            download_name=download_name,
            mimetype=mimetype,
        )
    except Exception as e:
        _cleanup_job_files(job_id)
        detail = f"{e}"
        if ydl_error and str(ydl_error) not in detail:
            detail = f"{ydl_error} | pytubefix: {e}"
        return jsonify({"error": detail}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=3000, debug=False, threaded=True)