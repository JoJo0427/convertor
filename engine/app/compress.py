"""Make a video fit under a size limit.

This is deliberately not a converter in the registry. A converter answers "what
can this become"; compression answers "how do I get this under 16 MB", and the
output format is not the point. Registered as one, it would appear in the format
browser, compete with the ordinary MP4 route and offer a "convert MP4 to MP4"
that means something different depending on which one won. It borrows the job
runner instead, through a pinned route.

The module is in two halves. Planning is pure arithmetic over a probed `Source`,
so the numbers on screen can be tested without encoding anything. Encoding
recomputes the same plan from the same options, so what was shown and what runs
cannot drift apart.
"""

from __future__ import annotations

import asyncio
import math
import uuid
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

# capabilities.CAPS is replaced when FFmpeg is probed at startup, so it is always
# read through the module. For the same reason converters.media, which does copy
# it, is imported only once a job runs: importing it from here would load it
# before the probe and leave every media converter believing FFmpeg can do nothing.
from . import capabilities, detect, engines, machine
from .converters.base import target_path
from .errors import ConversionError, tool_failed
from .registry import Converter, InputFile, Route, RunContext, Step

CONVERTER_ID = "media.compress"

# Decimal megabytes throughout. Services disagree about whether their "16 MB" is
# 16,000,000 or 16,777,216 bytes; the smaller reading is accepted by both.
MB = 1_000_000

# Aim below the limit: container overhead and rate control both add a little.
_HEADROOM = 0.97

# Email is 18 rather than the advertised 25 because attachments travel as base64,
# which adds a third: an 18 MB file is a 25 MB message.
TARGETS = [
    {"id": "whatsapp", "label": "WhatsApp", "megabytes": 16, "detail": "16 MB"},
    {"id": "email", "label": "Email", "megabytes": 18, "detail": "18 MB",
     "note": "Most email stops at 25 MB, and attachments grow by about a third "
             "when sent. An 18 MB file stays under that."},
    {"id": "discord", "label": "Discord", "megabytes": 10, "detail": "10 MB"},
    {"id": "slack", "label": "Slack", "megabytes": 100, "detail": "100 MB"},
]

_ENCODERS = {"h264": "libx264", "h265": "libx265"}
_CODECS = [
    {"id": "h264", "label": "H.264", "detail": "Plays everywhere"},
    {"id": "h265", "label": "H.265", "detail": "Sharper at the same size, newer devices"},
]

_LADDER = (2160, 1440, 1080, 720, 480, 360, 240)
_MIN_VIDEO_KBPS = 50
_MIN_AUDIO_KBPS = 48


# -------------------------------------------------------------------- the model


@dataclass(frozen=True)
class Source:
    """What matters about the video, as it is displayed rather than as stored."""

    name: str
    size: int
    duration: float
    width: int
    height: int
    fps: float
    video_index: int
    video_codec: str
    video_kbps: int | None = None
    audio_index: int | None = None
    audio_codec: str | None = None
    audio_kbps: int | None = None
    audio_channels: int | None = None
    sample_rate: int | None = None
    hdr: bool = False

    @property
    def short_side(self) -> int:
        return min(self.width, self.height)

    def to_dict(self) -> dict:
        return {
            "name": self.name, "size": self.size, "duration": self.duration,
            "width": self.width, "height": self.height, "fps": self.fps,
            "videoCodec": self.video_codec, "videoKbps": self.video_kbps,
            "audioCodec": self.audio_codec, "audioKbps": self.audio_kbps,
            "audioChannels": self.audio_channels, "sampleRate": self.sample_rate,
            "hdr": self.hdr,
        }


@dataclass(frozen=True)
class Request:
    kind: str  # size | bitrate
    amount: float  # megabytes, or video kbps
    resolution: str = "auto"
    codec: str = "h264"
    keep_audio: bool = True

    def to_options(self) -> dict:
        key = "megabytes" if self.kind == "size" else "videoKbps"
        return {
            "target": {"kind": self.kind, key: self.amount},
            "resolution": self.resolution,
            "codec": self.codec,
            "keepAudio": self.keep_audio,
        }


def _invalid(title: str, detail: str) -> ConversionError:
    return ConversionError(code="invalid_request", title=title, detail=detail,
                           suggestions=["Change the setting and try again."])


def parse_request(payload: dict) -> Request:
    target = payload.get("target")
    if not isinstance(target, dict) or target.get("kind") not in ("size", "bitrate"):
        raise _invalid("Choose what to aim for",
                       "Compression needs either a size limit or a bitrate.")
    kind = target["kind"]
    key, low, high, unit = (
        ("megabytes", 1, 10_000, "MB") if kind == "size"
        else ("videoKbps", _MIN_VIDEO_KBPS, 100_000, "kbps")
    )
    raw = target.get(key)
    try:
        # bool is an int in Python, and True is not a size.
        amount = math.nan if isinstance(raw, bool) else float(raw)
    except (TypeError, ValueError):
        amount = math.nan
    if not math.isfinite(amount) or not low <= amount <= high:
        raise _invalid(f"That {'size' if kind == 'size' else 'bitrate'} cannot be used",
                       f"Enter a number from {low} to {high:,} {unit}.")

    codec = payload.get("codec", "h264")
    if not isinstance(codec, str) or codec not in _ENCODERS:
        raise _invalid("That codec is not offered", "Choose H.264 or H.265.")
    resolution = str(payload.get("resolution") or "auto")
    if resolution not in ("auto", "source") and resolution not in map(str, _LADDER):
        raise _invalid("That resolution is not offered",
                       "Choose Auto, the original size, or one of the listed sizes.")
    return Request(kind, amount, resolution, codec, payload.get("keepAudio") is not False)


# --------------------------------------------------------------------- planning


def _even(value: float) -> int:
    """The nearest even number: 4:2:0 video cannot have an odd dimension."""
    return max(2, 2 * round(value / 2))


def needed_kbps(width: int, height: int, fps: float, codec: str) -> float:
    """The bitrate at which this picture looks decent, for ordinary footage.

    Anchored at 1600 kbps for 1080p30 H.264. The 0.75 power is the usual rule of
    thumb for how it scales: detail does not grow as fast as pixels do, so
    doubling the pixels does not need double the bits.
    """
    load = width * height * fps / (1920 * 1080 * 30)
    return 1600 * load ** 0.75 * (0.65 if codec == "h265" else 1.0)


def _quality(ratio: float) -> str:
    if ratio >= 2.2:
        return "close"
    if ratio >= 1:
        return "fair"
    return "soft" if ratio >= 0.5 else "poor"


def _audio_kbps(source: Source, total: float, keep: bool) -> int | None:
    if not keep or source.audio_index is None:
        return None
    tier = 128 if total >= 1200 else 96 if total >= 600 else 64 if total >= 300 \
        else _MIN_AUDIO_KBPS
    return max(16, min(tier, source.audio_kbps)) if source.audio_kbps else tier


def _rung(source: Source, rung: int | None, video_kbps: float, codec: str) -> dict:
    """One resolution choice, with how it will look at this bitrate."""
    if rung is None:
        width, height = _even(source.width), _even(source.height)
        identity, label = "source", f"Original ({source.short_side}p)"
    else:
        scale = rung / source.short_side
        width, height = _even(source.width * scale), _even(source.height * scale)
        identity, label = str(rung), f"{rung}p"

    fps = source.fps
    ratio = video_kbps / needed_kbps(width, height, fps, codec)
    if fps > 33 and ratio < 1:
        # Bits are short, and a high frame rate is the least visible thing to
        # give up. Divide by a whole number so frames are dropped evenly.
        fps = fps / round(fps / 30)
        ratio = video_kbps / needed_kbps(width, height, fps, codec)
    return {"id": identity, "label": label, "width": width, "height": height,
            "fps": round(fps, 3), "quality": _quality(ratio), "_ratio": ratio}


def build_plan(source: Source, request: Request) -> dict:
    """Everything the screen shows and everything the encoder needs."""
    limit: int | None = None
    if request.kind == "size":
        limit = int(request.amount * MB)
        total = limit * _HEADROOM * 8 / source.duration / 1000
        audio = _audio_kbps(source, total, request.keep_audio)
        video = total - (audio or 0)
        if source.video_kbps:
            # Spending more bits than the source has cannot add detail.
            video = min(video, source.video_kbps)
        done = source.size <= limit
    else:
        video = request.amount
        audio = _audio_kbps(source, video, request.keep_audio)
        done = source.video_kbps is not None and video >= source.video_kbps

    status, smallest = "ready", None
    if done:
        status = "already_fits"
    elif video < _MIN_VIDEO_KBPS:
        status = "impossible"
        floor = _MIN_VIDEO_KBPS + (_audio_kbps(source, 0, request.keep_audio) or 0)
        smallest = math.ceil(floor * 1000 * source.duration / 8 / _HEADROOM / MB)
    video = max(video, 1)

    rungs = [_rung(source, None, video, request.codec)]
    rungs += [_rung(source, r, video, request.codec)
              for r in _LADDER if r < source.short_side]
    auto = next((r for r in rungs if r["_ratio"] >= 1), rungs[-1])
    if request.resolution == "auto":
        chosen = auto
    else:
        # One choice covers a whole batch, and some files may already be smaller
        # than it. Those keep their size: enlarging adds bytes, not detail.
        chosen = next((r for r in rungs if r["id"] == request.resolution), rungs[0])

    notices: list[dict] = []
    if status == "ready" and chosen["_ratio"] < 1:
        if chosen["id"] != auto["id"]:
            notices.append({
                "level": "warning", "title": "That is a large picture for this size",
                "detail": f"Auto would use {auto['width']} × {auto['height']}, which "
                          "leaves more detail in every frame.",
            })
        else:
            notices.append({
                "level": "warning", "title": "This is a long video for this size",
                "detail": "Even the smallest picture will look soft. A larger limit, "
                          "or a shorter clip, would look better.",
            })
    if source.hdr and status == "ready":
        notices.append({
            "level": "info", "title": "HDR video",
            "detail": "Colours may look slightly different, because the smaller file "
                      "stores fewer brightness levels.",
        })

    def public(rung: dict) -> dict:
        return {k: v for k, v in rung.items() if not k.startswith("_")}

    return {
        "source": source.to_dict(),
        "status": status,
        "limitBytes": limit,
        "estimatedBytes": int((video + (audio or 0)) * 1000 * source.duration / 8),
        "resolutions": [{**public(auto), "id": "auto", "label": "Auto"},
                        *map(public, rungs)],
        "autoResolution": auto["id"],
        "selected": {
            "width": chosen["width"], "height": chosen["height"], "fps": chosen["fps"],
            "videoKbps": int(video), "audioKbps": audio, "quality": chosen["quality"],
        },
        "smallestMegabytes": smallest,
        "notices": notices,
    }


# --------------------------------------------------------------------- probing


def _number(value: object) -> float:
    try:
        number = float(Fraction(str(value)))
    except (ValueError, ZeroDivisionError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _rotation(stream: dict) -> int:
    for side in stream.get("side_data_list") or []:
        if "rotation" in side:
            return int(_number(side["rotation"])) % 360
    return int(_number((stream.get("tags") or {}).get("rotate", 0))) % 360


def source_from_probe(name: str, size: int, data: dict) -> Source:
    streams = data.get("streams") or []
    container = data.get("format") or {}
    # Cover art is stored as a one-frame video stream. It is not the video.
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not (s.get("disposition") or {}).get("attached_pic")), None)
    if video is None or not video.get("width") or not video.get("height"):
        raise ConversionError(
            code="no_video_stream", title="This file has no video in it",
            detail=f"{name} cannot be compressed here because no moving picture was "
                   "found in it.",
            suggestions=["Choose a video file.",
                         "To shrink audio or images, use Convert."])
    duration = _number(container.get("duration")) or _number(video.get("duration"))
    if duration <= 0:
        raise ConversionError(
            code="unknown_duration", title="The length of this video could not be read",
            detail=f"{name} does not say how long it is, and a size limit cannot be "
                   "shared out without knowing that.",
            suggestions=["Convert it to MP4 first, then compress the result."])

    width, height = int(video["width"]), int(video["height"])
    aspect = _number(str(video.get("sample_aspect_ratio") or "1:1").replace(":", "/"))
    if aspect > 0:
        width = round(width * aspect)
    # Phones store portrait video sideways with a note to turn it.
    if _rotation(video) in (90, 270):
        width, height = height, width

    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    audio_kbps = round(_number((audio or {}).get("bit_rate")) / 1000) or None
    video_kbps = round(_number(video.get("bit_rate")) / 1000) or None
    if video_kbps is None and _number(container.get("bit_rate")):
        # MKV and WebM do not record it per stream; what is not audio is video.
        video_kbps = max(
            1, round(_number(container["bit_rate"]) / 1000) - (audio_kbps or 0))

    fps = _number(video.get("avg_frame_rate")) or _number(video.get("r_frame_rate")) or 30.0
    return Source(
        name=name, size=size, duration=duration, width=width, height=height,
        fps=round(min(fps, 240.0), 3),
        video_index=int(video["index"]), video_codec=str(video.get("codec_name") or ""),
        video_kbps=video_kbps,
        audio_index=int(audio["index"]) if audio else None,
        audio_codec=audio.get("codec_name") if audio else None,
        audio_kbps=audio_kbps,
        audio_channels=int(audio.get("channels") or 0) or None if audio else None,
        sample_rate=int(_number(audio.get("sample_rate"))) or None if audio else None,
        hdr=video.get("color_transfer") in ("smpte2084", "arib-std-b67"),
    )


_PROBED: dict[tuple, Source] = {}


async def probe(item: InputFile) -> Source:
    """Read the file, once. The screen asks again on every change of setting."""
    engines.require("ffmpeg")
    stat = item.path.stat()
    key = (str(item.path), stat.st_size, stat.st_mtime_ns)
    if key not in _PROBED:
        data = await detect._probe_media(item.path)
        source = source_from_probe(item.name, stat.st_size, data or {})
        if len(_PROBED) >= 500:
            _PROBED.clear()
        _PROBED[key] = source
    return _PROBED[key]


# ----------------------------------------------------------------- entry points


def overview() -> dict:
    ready = engines.available("ffmpeg")
    codecs = [{**c, "available": ready and capabilities.CAPS.has_encoder(_ENCODERS[c["id"]])}
              for c in _CODECS]
    usable = any(c["available"] for c in codecs)
    return {
        "available": usable,
        "reason": "" if usable else "FFmpeg is missing, or this copy of it cannot "
                                    "write H.264 or H.265 video.",
        "targets": TARGETS,
        "codecs": codecs,
        # How many run at once on this computer, so the screen can say so.
        "parallel": machine.video_slots(),
    }


def _require_encoder(codec: str) -> str:
    encoder = _ENCODERS[codec]
    if not capabilities.CAPS.has_encoder(encoder):
        label = next(c["label"] for c in _CODECS if c["id"] == codec)
        raise ConversionError(
            code="encoder_missing", title=f"{label} is not available here",
            detail=f"The installed FFmpeg was built without {encoder}.",
            suggestions=["Choose the other codec."])
    return encoder


async def plan_batch(items: list[InputFile], payload: dict) -> list[dict]:
    """One entry per file: its plan, or why that file cannot have one."""
    request = parse_request(payload)
    _require_encoder(request.codec)
    probing = asyncio.Semaphore(4)

    async def one(item: InputFile) -> dict:
        try:
            async with probing:
                source = await probe(item)
            return {"fileId": item.id, "plan": build_plan(source, request), "error": None}
        except ConversionError as exc:
            return {"fileId": item.id, "plan": None, "error": exc.to_dict()}
        except OSError as exc:
            return {"fileId": item.id, "plan": None, "error": ConversionError(
                code="unreadable", title=f"{item.name} could not be read",
                detail=str(exc)[:200], suggestions=["Add the file again."]).to_dict()}

    return list(await asyncio.gather(*map(one, items)))


def ready_ids(entries: list[dict]) -> list[str]:
    """The files worth compressing. If there are none, says why."""
    ready = [e["fileId"] for e in entries if e["plan"] and e["plan"]["status"] == "ready"]
    if not ready:
        for entry in entries:
            if entry["error"]:
                raise ConversionError(**entry["error"])
        for entry in entries:
            ensure_ready(entry["plan"])
    return ready


def ensure_ready(plan: dict) -> None:
    if plan["status"] == "already_fits":
        raise ConversionError(
            code="already_fits", title="This video is already small enough",
            detail=f"{plan['source']['name']} is within what you asked for, so "
                   "compressing it would only lose quality.",
            suggestions=["Send it as it is.", "Or choose a smaller size."])
    if plan["status"] == "impossible":
        raise ConversionError(
            code="cannot_fit", title="This video is too long for that size",
            detail="There would be too little data per second to make a picture.",
            suggestions=[f"Allow at least {plan['smallestMegabytes']} MB.",
                         "Or trim the video first."])


def route_for(items: list[InputFile]) -> Route:
    return Route([Step(CONVERTER, items[0].format_id, "mp4")])


def is_compression(route: dict) -> bool:
    """Whether a stored history entry came from here rather than from Convert."""
    steps = route.get("steps") or [{}]
    return steps[0].get("converterId") == CONVERTER_ID


# -------------------------------------------------------------------- encoding


def pass_args(
    source: Source, plan: dict, codec: str, path: Path, out: Path | None,
    *, number: int, video_kbps: int, stats: str,
) -> list[str]:
    """The FFmpeg arguments for one of the two passes. No `out` on the first."""
    chosen = plan["selected"]
    filters = [f"scale={chosen['width']}:{chosen['height']}:flags=lanczos", "setsar=1"]
    if chosen["fps"] < source.fps - 0.01:
        filters.insert(0, f"fps={chosen['fps']}")

    args = ["-nostdin", "-y", "-i", str(path), "-map", f"0:{source.video_index}",
            "-vf", ",".join(filters), "-c:v", _ENCODERS[codec],
            "-b:v", f"{video_kbps}k", "-preset", "medium", "-pix_fmt", "yuv420p"]
    if codec == "h265":
        # FFmpeg does not pass -pass on to x265, so it goes in x265's own options.
        # Those are split on ":", which would break on a Windows drive letter:
        # hence a bare file name here, and FFmpeg run inside the work folder.
        args += ["-x265-params", f"pass={number}:stats={stats}:log-level=error",
                 # Apple players refuse HEVC under FFmpeg's default "hev1" tag.
                 "-tag:v", "hvc1"]
    else:
        args += ["-pass", str(number), "-passlogfile", stats]

    if out is None:
        return [*args, "-an", "-sn", "-dn", "-f", "null", "-"]

    audio = chosen["audioKbps"]
    if audio:
        args += ["-map", f"0:{source.audio_index}", "-c:a", "aac", "-b:a", f"{audio}k"]
        # One clear channel beats two starved ones, and surround becomes stereo.
        if audio <= _MIN_AUDIO_KBPS:
            args += ["-ac", "1"]
        elif (source.audio_channels or 2) > 2:
            args += ["-ac", "2"]
    else:
        args.append("-an")
    return [*args, "-sn", "-dn", "-movflags", "+faststart", "-f", "mp4", str(out)]


# Measured peaks for one encode: up to 0.8 GB at 1080p and 2.75 GB at 4K. A 4K
# source stays expensive when the result is small, because it is still decoded.
_SMALL_ENCODE = 1 * machine.GB
_LARGE_ENCODE = 3 * machine.GB
_memory_claimed = 0


async def _claim_memory(ctx: RunContext, source: Source) -> int:
    """Wait until this encode fits the memory budget. One alone always may run.

    Polling rather than a lock, because a waiting file still has to notice that
    it was cancelled. There is no await between the check and the claim, so two
    files cannot both take the last of it.
    """
    global _memory_claimed
    cost = _LARGE_ENCODE if source.width * source.height > 2560 * 1440 else _SMALL_ENCODE
    while _memory_claimed and _memory_claimed + cost > machine.video_memory_budget():
        ctx.progress(0.0, "Waiting for memory")
        await asyncio.sleep(0.5)
    _memory_claimed += cost
    return cost


def _megabytes(size: int) -> str:
    return f"{size / MB:.2f} MB"


async def _run(ctx: RunContext) -> list[Path]:
    global _memory_claimed
    from .converters.media import _run_ffmpeg

    item = ctx.inputs[0]
    request = parse_request(ctx.options)
    _require_encoder(request.codec)
    ctx.progress(0.0, "Reading the video")
    source = await probe(item)
    plan = build_plan(source, request)
    ensure_ready(plan)

    claimed = await _claim_memory(ctx, source)
    # FFmpeg runs inside the work folder, so relative paths would stop resolving.
    path = item.path.resolve()
    out = target_path(ctx, item.name, "mp4", suffix="-compressed").resolve()
    # Taken at once: two files in a batch can share a name, and the second would
    # otherwise be handed the same path before the first had written anything.
    out.touch()
    stats = f"pass-{uuid.uuid4().hex[:8]}"
    limit = plan["limitBytes"]
    video_kbps = plan["selected"]["videoKbps"]

    async def encode(number: int, kbps: int, base: float, span: float, verb: str) -> None:
        def progress(fraction: float, message: str) -> None:
            # _run_ffmpeg writes "name — 40%"; the stage is more use than the name.
            ctx.progress(fraction, verb)

        scoped = RunContext(inputs=ctx.inputs, target=ctx.target, options=ctx.options,
                            workdir=ctx.workdir, outdir=ctx.outdir, progress=progress)
        progress(base, verb)
        args = pass_args(source, plan, request.codec, path,
                         out if number == 2 else None,
                         number=number, video_kbps=kbps, stats=stats)
        code, stderr = await _run_ffmpeg(scoped, item, args, source.duration,
                                         base, span, cwd=ctx.workdir,
                                         background=True)
        if code != 0:
            raise tool_failed("FFmpeg", item.name, stderr)

    try:
        await encode(1, video_kbps, 0.0, 0.35, "Analysing the video")
        await encode(2, video_kbps, 0.35, 0.45, "Compressing")

        # The estimate is not the result. Measure it, and if it missed, spend
        # fewer bits; the analysis from the first pass is still good.
        for attempt in range(2):
            size = out.stat().st_size
            if limit is None or size <= limit:
                break
            overshoot = (size - limit * _HEADROOM) * 8 / source.duration / 1000
            video_kbps = max(10, int(min(video_kbps - overshoot, video_kbps * 0.98)))
            await encode(2, video_kbps, 0.8 + attempt * 0.1, 0.09,
                         "Slightly over the limit, adjusting")
    except BaseException:
        out.unlink(missing_ok=True)
        raise
    finally:
        _memory_claimed -= claimed
        for leftover in ctx.workdir.glob(f"{stats}*"):
            leftover.unlink(missing_ok=True)

    size = out.stat().st_size
    if limit is not None and size > limit:
        ctx.warn("Still over the limit",
                 f"The result is {_megabytes(size)}, which is {_megabytes(size - limit)} "
                 "too large. This video needs a smaller resolution or a larger limit.")
    elif size >= source.size:
        ctx.warn("This did not make it smaller",
                 f"The result is {_megabytes(size)} and the original was "
                 f"{_megabytes(source.size)}. Keep the original, or lower the bitrate.")
    ctx.progress(1.0, "Compressed")
    return [out]


CONVERTER = Converter(
    id=CONVERTER_ID,
    label="Compress video",
    description="Re-encodes a video in two passes to fit under a size limit.",
    inputs=frozenset(),
    outputs=frozenset({"mp4"}),
    run=_run,
    engines=("ffmpeg",),
)
