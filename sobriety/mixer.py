"""Two-track mixes with ffmpeg: crossfade join or a quiet second track on top.

ffmpeg runs as a separate process with a timeout, one thread and an address
space limit. Input paths are fixed names inside a private directory. Inputs are
restricted twice: `-protocol_whitelist file` (no network) and `-format_whitelist`
(plain media containers only), so a crafted HLS playlist or a concat script
cannot make ffmpeg read other local files.
"""

import json
import logging
import resource
import subprocess

log = logging.getLogger("sobriety")

MIN_SECONDS = 15.0  # shortest result
MAX_SECONDS = 30.0  # longest result
TARGET = 24.0
FADE = 3.0  # crossfade length of the join
QUIET = 0.3  # gain of the second track in the overlay
RUN_TIMEOUT = 120  # seconds for one ffmpeg run
PROBE_TIMEOUT = 15
NORM = "loudnorm=I=-16:TP=-1.5:LRA=11,aresample=44100,aformat=channel_layouts=stereo"
MODES = ("concat", "overlay")
# Demuxers allowed for input: no hls, concat, image2, data URLs and the like.
FORMATS = "mov,mp4,matroska,webm,ogg,mp3,wav,flac,aac,aiff,avi,amr"
# Backstop against runaway growth. Measured: concat needs 800-1200 MB of address
# space (virtual, far above its ~276 MB RSS); the container's mem_limit is the
# real bound.
ADDRESS_SPACE = 2 * 1024**3


class MixError(Exception):
    """Failure with a text that is safe to show the person."""


def base(*paths_and_limits):
    """Common ffmpeg head with one `-t limit -i path` pair per input."""
    args = [
        "ffmpeg",
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-threads",
        "1",
        "-filter_complex_threads",
        "1",
    ]
    for path, limit in paths_and_limits:
        args += input_guard() + ["-t", f"{limit:.2f}", "-i", str(path)]
    return args


def input_guard():
    return ["-protocol_whitelist", "file", "-format_whitelist", FORMATS]


def limit_memory():
    """preexec for the child only: cap its address space."""
    resource.setrlimit(resource.RLIMIT_AS, (ADDRESS_SPACE, ADDRESS_SPACE))


def tail(out):
    return [
        "-map",
        "[o]",
        "-vn",
        "-map_metadata",
        "-1",
        "-c:a",
        "libmp3lame",
        "-b:a",
        "192k",
        "-f",
        "mp3",
        str(out),
    ]


def plan(mode, dur_a, dur_b):
    """(limit a, limit b, result seconds) or MixError when the tracks are short."""
    if mode == "concat":
        part = min((TARGET + FADE) / 2, dur_a, dur_b)
        total = 2 * part - FADE
        if total < MIN_SECONDS:
            raise MixError(
                "Для склейки треки слишком короткие: нужно хотя бы по "
                f"{(MIN_SECONDS + FADE) / 2:.0f} с каждый."
            )
        return part, part, total
    if mode == "overlay":
        total = min(MAX_SECONDS, max(dur_a, dur_b))
        if total < MIN_SECONDS:
            raise MixError(
                f"Для наложения нужен хотя бы один трек от {MIN_SECONDS:.0f} с."
            )
        return min(total, dur_a), min(total, dur_b), total
    raise MixError("Неизвестный режим.")


def concat_args(a, b, out, limit_a, limit_b):
    graph = (
        f"[0:a]{NORM}[x];[1:a]{NORM}[y];[x][y]acrossfade=d={FADE:g}:c1=tri:c2=tri[o]"
    )
    return base((a, limit_a), (b, limit_b)) + ["-filter_complex", graph] + tail(out)


def overlay_args(a, b, out, limit_a, limit_b, total):
    graph = (
        f"[0:a]{NORM}[x];[1:a]{NORM},volume={QUIET:g}[y];"
        "[x][y]amix=inputs=2:duration=longest:normalize=0[o]"
    )
    return (
        base((a, limit_a), (b, limit_b))
        + ["-filter_complex", graph, "-t", f"{total:.2f}"]
        + tail(out)
    )


def build(mode, a, b, out, dur_a, dur_b):
    """(ffmpeg arguments, result seconds)."""
    limit_a, limit_b, total = plan(mode, dur_a, dur_b)
    if mode == "concat":
        return concat_args(a, b, out, limit_a, limit_b), total
    return overlay_args(a, b, out, limit_a, limit_b, total), total


def probe(path):
    """Seconds of the first audio stream; MixError for a non-audio or broken file."""
    args = [
        "ffprobe",
        "-v",
        "error",
        *input_guard(),
        "-select_streams",
        "a:0",
        "-show_entries",
        "stream=codec_type:format=duration",
        "-of",
        "json",
        str(path),
    ]
    try:
        done = subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=PROBE_TIMEOUT,
            preexec_fn=limit_memory,
        )
        info = json.loads(done.stdout or b"{}")
        if done.returncode or not info.get("streams"):
            raise ValueError
        duration = float(info["format"]["duration"])
    except subprocess.TimeoutExpired:
        raise MixError("Файл долго разбирается; пришлите другой.") from None
    except (OSError, ValueError, KeyError, TypeError):
        raise MixError(
            "Не нашёл в файле звук. Пришлите аудио, голосовое или видео."
        ) from None
    if not 0 < duration < 86400:
        raise MixError("Не удалось определить длину файла.")
    return duration


def make_mix(mode, a, b, out, timeout=RUN_TIMEOUT):
    """Probe both inputs and write the mix to `out`. Returns its seconds."""
    args, total = build(mode, a, b, out, probe(a), probe(b))
    try:
        done = subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            preexec_fn=limit_memory,
        )
    except subprocess.TimeoutExpired:
        log.warning("Микс: ffmpeg остановлен по тайм-ауту")
        raise MixError("Обработка заняла слишком много времени.") from None
    except OSError:
        log.warning("Микс: ffmpeg не запустился")
        raise MixError("Обработка сейчас недоступна.") from None
    if done.returncode:
        log.warning("Микс: ffmpeg завершился с кодом %s", done.returncode)
        raise MixError("Не получилось собрать микс из этих файлов.")
    return total
