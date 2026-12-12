"""Simple mp3/mp4 download engine (no split, no normalize, no identify)."""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time

from yt_dlp import YoutubeDL

import config
import naming


def progress_percent(d: dict) -> float:
    """yt-dlp progress dict → 0~100. total 미상이면 0."""
    if d.get("status") == "finished":
        return 100.0
    total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
    done = d.get("downloaded_bytes") or 0
    if not total:
        return 0.0
    return max(0.0, min(100.0, done / total * 100.0))


def _safe_write(msg: str) -> None:
    if sys.stdout is not None:  # 창모드 exe(stdout=None) 크래시 방지
        try:
            sys.stdout.write(msg)
            sys.stdout.flush()
        except Exception:
            pass


def _progress_hook(d: dict) -> None:
    if d.get("status") == "downloading":
        _safe_write(f"\r다운로드 중... {d.get('_percent_str', '0%')}          ")
    elif d.get("status") == "finished":
        _safe_write("\n변환 중...\n")


def _make_hook(cb) -> callable:
    def _hook(d: dict) -> None:
        _progress_hook(d)
        if cb is not None:
            try:
                cb(progress_percent(d))
            except Exception:
                pass
    return _hook


def _ffmpeg_location() -> str | None:
    """check_ffmpeg() 실경로의 디렉토리 (yt-dlp ffmpeg_location용).

    yt-dlp는 바이너리 경로 대신 디렉토리를 받으면
    같은 폴더의 ffmpeg+ffprobe를 둘 다 찾는다.
    """
    try:
        exe = config.check_ffmpeg()
    except Exception:
        return None
    d = os.path.dirname(exe)
    return d or None


def _base_opts(on_progress=None) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "progress_hooks": [_make_hook(on_progress)],
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 30,
        "geo_bypass": True,
        # 믹스/RD(list=) 포함 URL이 와도 단일 영상만 받도록 강제
        "noplaylist": True,
        "nocheckcertificate": False,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/126.0.0.0 Safari/537.36"
            ),
            "Referer": "https://www.youtube.com/",
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
        },
        **config.cookie_opts(),
        **({"ffmpeg_location": loc} if (loc := _ffmpeg_location()) else {}),
    }
    return opts


def _download_with_retry(url: str, make_opts, prefix: str, final: str,
                         pick_ext: str | None, attempts: int = 3) -> None:
    """yt-dlp 다운로드(+후처리)를 재시도하고 결과를 final로 옮긴다.

    403 등 일시 오류는 새 URL로 다시 추출하면 성공하는 경우가 많다.
    yt-dlp 반환 코드가 0이 아니면 산출물이 있어도 실패로 본다.
    pick_ext: 선호 확장자(예 '.mp3'). None이면 가장 큰 파일.
    """
    last_err = "알 수 없는 오류"
    for attempt in range(1, attempts + 1):
        tmp = tempfile.mkdtemp(prefix=prefix)
        try:
            with YoutubeDL(make_opts(tmp)) as ydl:
                ret = ydl.download([url])
            files = [os.path.join(tmp, f) for f in os.listdir(tmp)
                     if os.path.isfile(os.path.join(tmp, f))]
            if pick_ext:
                files = [f for f in files if f.lower().endswith(pick_ext)]
            if ret == 0 and files:
                shutil.move(max(files, key=os.path.getsize), final)
                return
            last_err = ("다운로드 또는 변환에 실패했습니다."
                        if ret else f"{pick_ext or '파일'}을 찾지 못했습니다.")
        except Exception as e:
            last_err = str(e) or type(e).__name__
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        if attempt < attempts:
            _safe_write(f"\n재시도 {attempt}/{attempts - 1} (잠시 후)...\n")
            time.sleep(3 * attempt)
    raise RuntimeError(f"{attempts}회 시도 후 실패: {last_err}")


def normalize_loudness(path: str, bitrate: str) -> None:
    """EBU R128 single-pass로 음량을 평준화합니다 (in-place). 핸드폰 재생시 곡간 음량차를 없애는 용도."""
    import subprocess

    ffmpeg = config.check_ffmpeg()
    tmp_out = path + ".norm.mp3"
    cmd = [
        ffmpeg, "-y", "-i", path,
        "-filter:a", f"loudnorm=I={config.LOUDNORM_I}:TP={config.LOUDNORM_TP}:LRA={config.LOUDNORM_LRA}",
        "-ar", "44100", "-b:a", f"{bitrate}k",
        tmp_out,
    ]
    r = subprocess.run(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600,
        **({"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}),
    )
    if r.returncode != 0 or not os.path.exists(tmp_out):
        if os.path.exists(tmp_out):
            os.remove(tmp_out)
        raise RuntimeError("음량 평준화에 실패했습니다.")
    shutil.move(tmp_out, path)


def download_audio(url: str, artist: str, title: str, bitrate: str = config.DEFAULT_AUDIO_BITRATE, normalize: bool = True, on_progress=None) -> str:
    if bitrate not in config.AUDIO_BITRATES:
        raise ValueError(f"지원하지 않는 비트레이트: {bitrate} (가능: {', '.join(config.AUDIO_BITRATES)})")
    config.ensure_dirs()
    config.check_ffmpeg()
    base = naming.song_filename(artist, title)
    final = naming.unique_path(config.get_audio_dir(), base, ".mp3")

    def make_opts(tmp: str) -> dict:
        return {
            **_base_opts(on_progress),
            "format": "bestaudio/best",
            "outtmpl": os.path.join(tmp, "%(title)s.%(ext)s"),
            "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": bitrate}],
        }

    _download_with_retry(url, make_opts, "mdl_audio_", final, ".mp3")
    if normalize:
        _safe_write("음량 평준화 중... (EBU R128)\n")
        normalize_loudness(final, bitrate)
    _tag_mp3(final, artist, title)
    return final


def download_video(url: str, artist: str, title: str, quality: str = config.DEFAULT_VIDEO_QUALITY, on_progress=None) -> str:
    if quality not in config.VIDEO_FORMATS:
        raise ValueError(f"지원하지 않는 화질: {quality} (가능: {', '.join(config.VIDEO_FORMATS)})")
    config.ensure_dirs()
    config.check_ffmpeg()
    base = naming.song_filename(artist, title)
    final = naming.unique_path(config.get_video_dir(), base, ".mp4")

    def make_opts(tmp: str) -> dict:
        return {
            **_base_opts(on_progress),
            "format": config.VIDEO_FORMATS[quality],
            "merge_output_format": "mp4",
            "outtmpl": os.path.join(tmp, "%(title)s.%(ext)s"),
        }

    _download_with_retry(url, make_opts, "mdl_video_", final, None)
    return final


def _tag_mp3(path: str, artist: str, title: str) -> None:
    try:
        from mutagen.easyid3 import EasyID3

        audio = EasyID3(path)
        audio["artist"] = artist
        audio["title"] = title
        audio.save()
    except Exception:
        pass
