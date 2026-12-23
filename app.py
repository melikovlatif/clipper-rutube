import glob
import os
import re
import shutil
import tempfile
from urllib.parse import urlparse

from flask import Flask, jsonify, render_template, request, send_file
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError, download_range_func

app = Flask(__name__)

MAX_CLIP_SECONDS = 7200

# ---------- Валидация ссылок Rutube ----------
ALLOWED_HOSTS = {"rutube.ru", "www.rutube.ru", "m.rutube.ru"}
# Поддерживаемые типы ссылок:
#   /video/<id>/              - обычное видео
#   /video/private/<id>/?p=.. - приватное по ссылке (параметр p обязателен, его не трогаем)
#   /play/embed/<id>          - embed-ссылка
#   /shorts/<id>/             - шортсы
RUTUBE_PATH_RE = re.compile(r"^/(video(/private)?|play/embed|shorts)/[0-9a-zA-Z_-]+/?$")

# Заголовки: Rutube лучше отвечает на «браузерный» UA и Referer
BROWSER_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
    "Referer": "https://rutube.ru/",
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
}


class ClipError(Exception):
    """Ошибка, текст которой безопасно показать пользователю."""


def parse_time(value: str) -> float:
    """'205', '03:25', '1:03:25', '03:25.5' -> секунды."""
    value = (value or "").strip().replace(",", ".")
    if not value:
        raise ValueError("пустое значение")
    parts = value.split(":")
    if len(parts) > 3:
        raise ValueError("слишком много разделителей")
    seconds = 0.0
    for part in parts:
        if not re.fullmatch(r"\d+(\.\d+)?", part):
            raise ValueError("недопустимые символы")
        seconds = seconds * 60 + float(part)
    if len(parts) > 1 and float(parts[-1]) >= 60:
        raise ValueError("секунды должны быть меньше 60")
    if len(parts) == 3 and float(parts[1]) >= 60:  # было float(parts) - ошибка
        raise ValueError("минуты должны быть меньше 60")
    return seconds


def is_rutube_url(url: str) -> bool:
    """Принимаем только https?://(www.|m.)rutube.ru/<video|play/embed|shorts>/..."""
    try:
        p = urlparse(url)
        return (p.scheme in ("http", "https")
                and (p.hostname or "").lower() in ALLOWED_HOSTS
                and bool(RUTUBE_PATH_RE.match(p.path)))
    except ValueError:
        return False


def safe_filename(title: str) -> str:
    title = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", title).strip()
    return (title or "clip")[:80]


def explain_download_error(err: Exception) -> str:
    """Переводит типовые ошибки yt-dlp/Rutube в понятный текст."""
    msg = str(err).lower()
    if any(k in msg for k in ("geo", "region", "country", "в вашем регионе", "недоступно в")):
        return "Видео недоступно в регионе, где расположен сервер."
    if any(k in msg for k in ("private", "приват", "403", "forbidden", "login", "sign in")):
        return "Видео приватное или закрыто. Для приватных роликов нужна ссылка с параметром ?p=..."
    if any(k in msg for k in ("404", "not found", "удал", "unavailable", "removed")):
        return "Видео не найдено или удалено."
    if any(k in msg for k in ("timed out", "timeout", "connection")):
        return "Rutube не ответил вовремя. Попробуйте ещё раз."
    return "Rutube не отдал видео (ограничения, неверная ссылка или временный сбой)."


def download_clip(url, start, end, quality, audio_only, workdir):
    base_opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "http_headers": BROWSER_HEADERS,
        "socket_timeout": 20,
    }

    # 1) Метаданные без скачивания: длительность, название, live-статус
    with YoutubeDL(base_opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if info.get("is_live"):
        raise ClipError("Прямые трансляции не поддерживаются.")
    duration = info.get("duration")
    if duration and start >= duration:
        raise ClipError(f"Время начала выходит за длину видео ({int(duration)} с).")
    if duration and end > duration:
        end = duration

    opts = {
        **base_opts,
        "outtmpl": os.path.join(workdir, "clip.%(ext)s"),
        # Для HLS (.m3u8) yt-dlp при download_ranges сам запускает ffmpeg с -ss/-to
        # и забирает только нужные сегменты, а не весь ролик.
        "download_ranges": download_range_func(None, [(start, end)]),
        # Точные границы и синхронный звук: края фрагмента перекодируются,
        # иначе из-за ключевых кадров HLS возможен сдвиг/рассинхрон.
        "force_keyframes_at_cuts": True,
        "retries": 5,
        "fragment_retries": 5,
    }

    if audio_only:
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]
    else:
        # На Rutube HLS-варианты обычно уже содержат и видео, и звук,
        # поэтому "bv+ba" может не найтись - тогда сработает запасной "/b".
        opts["format"] = (f"bestvideo[height<={quality}]+bestaudio/best[height<={quality}]"
                          f"/bestvideo+bestaudio/best")
        opts["merge_output_format"] = "mp4"

    with YoutubeDL(opts) as ydl:
        ydl.download([url])

    files = [f for f in glob.glob(os.path.join(workdir, "clip.*"))
             if not f.endswith((".part", ".ytdl"))]
    if not files:
        raise ClipError("Не удалось получить файл. Попробуйте другой фрагмент.")

    path = files[0]
    ext = os.path.splitext(path)[1]
    name = f"{safe_filename(info.get('title') or 'clip')} [{int(start)}-{int(end)}]{ext}"
    return path, name


@app.route("/")
def home():
    return render_template("index.html")


@app.route("/download", methods=["POST"])
def download():
    url = (request.form.get("url") or "").strip()
    audio_only = request.form.get("audio_only") == "on"
    quality = request.form.get("quality", "720")
    if quality not in ("720", "1080"):
        quality = "720"

    if not is_rutube_url(url):
        return jsonify(error="Укажите корректную ссылку на Rutube (https://rutube.ru/video/...)."), 400
    try:
        start = parse_time(request.form.get("start_time"))
    except ValueError as e:
        return jsonify(error=f"Время начала: {e}."), 400
    try:
        end = parse_time(request.form.get("end_time"))
    except ValueError as e:
        return jsonify(error=f"Время окончания: {e}."), 400
    if start >= end:
        return jsonify(error="Время начала должно быть меньше времени окончания."), 400
    if end - start > MAX_CLIP_SECONDS:
        return jsonify(error=f"Максимальная длина фрагмента — {MAX_CLIP_SECONDS // 3600} ч."), 400

    workdir = tempfile.mkdtemp(prefix="clipper_")
    try:
        path, name = download_clip(url, start, end, quality, audio_only, workdir)
        response = send_file(path, as_attachment=True, download_name=name)
    except ClipError as e:
        shutil.rmtree(workdir, ignore_errors=True)
        return jsonify(error=str(e)), 400
    except DownloadError as e:
        shutil.rmtree(workdir, ignore_errors=True)
        app.logger.warning("yt-dlp: %s", e)
        return jsonify(error=explain_download_error(e)), 502
    except Exception:
        shutil.rmtree(workdir, ignore_errors=True)
        app.logger.exception("Ошибка при обработке")
        return jsonify(error="Внутренняя ошибка сервера. Проверьте, что установлен ffmpeg."), 500

    # Удаляем временную папку после полной отправки файла
    response.call_on_close(lambda: shutil.rmtree(workdir, ignore_errors=True))
    return response


if __name__ == "__main__":
    app.run(debug=True, port=5000)