"""Widescreen (16:9) renderer for the weekly video: each part is rendered on its own, then the parts are joined.

Rendering part by part keeps memory and temporary files small and lets an interrupted run continue where it stopped.
"""

from __future__ import annotations

import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageOps

from ytagent import brand
from ytagent.config import get_settings
from ytagent.media.render import MUSIC_VOLUME, _escape, _ts, decoded_audio_seconds, ffmpeg, probe
from ytagent.media.voice import Word
from ytagent.proc import NO_WINDOW

W, H = 1920, 1080
MIN_SHOT_S, MAX_SHOT_S = 2.5, 9.0
ENCODE = ["-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]


@dataclass
class WideSegment:
    source: Path
    frames: int
    still: bool


def cut_points(cues: list[str], words: list[Word], duration: float) -> list[tuple[float, int]]:
    """(start time, shot index) for each shot: where its first words are spoken. Shots whose words are not found or
    that would leave a cut shorter than MIN_SHOT_S are dropped; the first shot always starts at 0."""
    def norm(text: str) -> str:
        return "".join(ch for ch in text.lower() if ch.isalnum())

    spoken = [norm(w.text) for w in words]
    cuts, cursor = [(0.0, 0)], 0
    for index, cue_text in enumerate(cues):
        cue = [t for t in (norm(x) for x in cue_text.split()) if t][:4]
        hit = next((i for size in (len(cue), 3) if 0 < size <= len(cue) for i in range(cursor, len(spoken) - size + 1)
                    if spoken[i:i + size] == cue[:size]), None)
        if hit is None:
            continue
        cursor = hit + 1
        at = words[hit].start
        if index > 0 and at - cuts[-1][0] >= MIN_SHOT_S and duration - at >= MIN_SHOT_S:
            cuts.append((at, index))
    return cuts


def split_long(cuts: list[tuple[float, int]], duration: float) -> list[tuple[float, float, int]]:
    """(start, end, shot index), with shots longer than MAX_SHOT_S divided so the picture keeps changing."""
    out = []
    for k, (start, index) in enumerate(cuts):
        end = cuts[k + 1][0] if k + 1 < len(cuts) else duration
        pieces = max(1, int(np.ceil((end - start) / MAX_SHOT_S)))
        step = (end - start) / pieces
        out += [(start + n * step, start + (n + 1) * step, index) for n in range(pieces)]
    return out


def _is_wide(path: Path) -> bool:
    try:
        with Image.open(path) as img:
            w, h = ImageOps.exif_transpose(img).size
    except OSError:
        return True
    return w / h >= 1.3


def _segment(seg: WideSegment, out: Path, fps: int, zoom_in: bool) -> None:
    count = ["-frames:v", str(seg.frames)]
    if seg.still:
        bw, bh = W * 2, H * 2
        if _is_wide(seg.source):
            fill = f"[0:v]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},setsar=1[full];"
        else:  # portrait and square pictures: whole picture over a blurred copy instead of cropping heads off
            fill = (f"[0:v]split[a][b];[a]scale={W // 4}:{H // 4}:force_original_aspect_ratio=increase,"
                    f"crop={W // 4}:{H // 4},boxblur=8:2,eq=brightness=-0.2,scale={bw}:{bh},setsar=1[bg];"
                    f"[b]scale=-2:{bh},setsar=1[fg];[bg][fg]overlay=(W-w)/2:0[full];")
        z = f"1+0.08*on/{seg.frames}" if zoom_in else f"1.08-0.08*on/{seg.frames}"
        graph = (fill + f"[full]zoompan=z='{z}':d={seg.frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                 f":s={W}x{H}:fps={fps},format=yuv420p[v]")
        ffmpeg(["-i", str(seg.source), "-filter_complex", graph, "-map", "[v]", *count, *ENCODE, str(out)])
        return
    # 4:3 archive film and vertical clips keep their whole frame over a blurred copy; wide footage fills the screen.
    video = next(s for s in probe(seg.source)["streams"] if s["codec_type"] == "video")
    if video["width"] / video["height"] >= 1.5:
        graph = f"[0:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,fps={fps}[v]"
    else:
        graph = (f"[0:v]split[a][b];[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=24:2,"
                 f"eq=brightness=-0.2[bg];[b]scale=-2:{H}[fg];[bg][fg]overlay=(W-w)/2:0,setsar=1,fps={fps}[v]")
    ffmpeg(["-stream_loop", "-1", "-i", str(seg.source), "-filter_complex", graph, "-map", "[v]", *count, *ENCODE,
            str(out)])


def part_ass(heading: str, labels: list[tuple[float, float, str]], pill: tuple[float, float] | None) -> str:
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Chapter,Poppins Black,104,&H00FFFFFF,&H00FFFFFF,&H00141414,&H96000000,0,0,0,0,100,100,0,0,1,6,4,4,110,110,0,1
Style: Label,Poppins SemiBold,52,&H00141414,&H00141414,&H0000C3FF,&H0000C3FF,0,0,0,0,100,100,0,0,3,14,0,1,90,90,90,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events = []
    if heading:
        events.append(f"Dialogue: 1,{_ts(0.2)},{_ts(3.6)},Chapter,,0,0,0,,{{\\fad(300,300)}}{_escape(heading)}")
    for start, end, text in labels:
        if text and not (heading and start < 3.8):
            events.append(f"Dialogue: 0,{_ts(start)},{_ts(end)},Label,,0,0,0,,{{\\fad(200,200)}}{_escape(text)}")
    if pill:
        events.append(f"Dialogue: 2,{_ts(pill[0])},{_ts(pill[1])},Label,,0,0,0,,"
                      "{\\fad(200,0)}Subscribe for more true stories from India")
    return head + "\n".join(events) + "\n"


def render_part(segments: list[WideSegment], ass: str, host_dir: Path, work: Path, out: Path) -> None:
    """Video of one part (no sound): footage, talking host in the corner, chapter title and labels."""
    fps = get_settings().video.fps
    paths = [work / f"seg_{i:03d}.mp4" for i in range(len(segments))]
    with ThreadPoolExecutor(2) as pool:  # each FFmpeg already uses several cores
        list(pool.map(lambda i: _segment(segments[i], paths[i], fps, i % 2 == 0), range(len(segments))))
    (work / "concat.txt").write_text("".join(f"file '{p.name}'\n" for p in paths), encoding="utf-8")
    (work / "part.ass").write_text(ass, encoding="utf-8")
    shutil.copytree(brand.FONTS, work / "fonts", dirs_exist_ok=True)
    tmp = out.with_name(f"tmp_{out.name}")
    ffmpeg(["-f", "concat", "-safe", "0", "-i", "concat.txt", "-framerate", str(fps), "-i",
            str(host_dir.resolve() / "%05d.png"), "-filter_complex",
            f"[0:v][1:v]overlay={W - 270}:{H - 270}:eof_action=repeat[h];[h]ass=part.ass:fontsdir=fonts[v]", "-map",
            "[v]", "-frames:v", str(sum(s.frames for s in segments)), "-an", "-c:v", "libx264", "-preset", "fast", "-crf", "20",
            "-pix_fmt", "yuv420p", "-r", str(fps), str(tmp.resolve())], cwd=work)
    tmp.replace(out)  # a half-written part must never look finished
    for path in paths:
        path.unlink(missing_ok=True)


def join(parts: list[Path], voice_wav: Path, work: Path, music: Path | None = None) -> Path:
    """Parts + the whole narration (loudness-normalised once, so all chapters sound equally loud)."""
    (work / "parts.txt").write_text("".join(f"file '{p.resolve().as_posix()}'\n" for p in parts), encoding="utf-8")
    inputs = ["-i", str(voice_wav.resolve())]
    graph = "[0:a]"
    if music:
        inputs += ["-stream_loop", "-1", "-i", str(music.resolve())]
        graph = f"[1:a]volume={MUSIC_VOLUME * 0.7:.3f}[m];[0:a][m]amix=inputs=2:duration=first:normalize=0,"
    ffmpeg([*inputs, "-filter_complex", graph + "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[a]", "-map", "[a]",
            "-c:a", "pcm_s16le", "mix.wav"], cwd=work)
    ffmpeg(["-f", "concat", "-safe", "0", "-i", "parts.txt", "-i", "mix.wav", "-map", "0:v", "-map", "1:a",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", "final.mp4"], cwd=work)
    (work / "mix.wav").unlink(missing_ok=True)
    (work / "parts.txt").unlink(missing_ok=True)
    return work / "final.mp4"


def qa_long(final: Path, narration_seconds: float, min_s: float, max_s: float) -> list[str]:
    info = probe(final)
    video = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
    problems = []
    if not video or (video["width"], video["height"]) != (W, H):
        problems.append("wrong resolution")
    duration = float(info["format"]["duration"])
    if not min_s <= duration <= max_s:
        problems.append(f"duration {duration:.0f}s is outside {min_s:.0f}-{max_s:.0f}s")
    if video and abs(float(video.get("duration", duration)) - narration_seconds) > 1.0:
        problems.append(f"picture ({float(video['duration']):.1f}s) and sound ({narration_seconds:.1f}s) differ")
    heard = decoded_audio_seconds(final)
    if heard < narration_seconds - 1.0:
        problems.append(f"audio has gaps: {heard:.1f}s of {narration_seconds:.1f}s")
    return problems


def srt(words: list[Word], max_chars: int = 72) -> str:
    """Subtitles for YouTube's caption track (viewers can switch them on; nothing is burned into the picture)."""
    cues: list[list[Word]] = []
    for w in words:
        cur = cues[-1] if cues else None
        if (cur is None or w.line != cur[-1].line or len(" ".join(x.text for x in [*cur, w])) > max_chars
                or cur[-1].text[-1:] in ".?!"):
            cues.append([w])
        else:
            cur.append(w)

    def stamp(t: float) -> str:
        ms = round(t * 1000)
        return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"

    out = []
    for i, cue in enumerate(cues):
        end = max(cue[-1].end, cue[0].start + 0.8)
        if i + 1 < len(cues):
            end = min(end, cues[i + 1][0].start)
        out.append(f"{i + 1}\n{stamp(cue[0].start)} --> {stamp(end)}\n{' '.join(w.text for w in cue)}\n")
    return "\n".join(out)


def _picture(source: Path, still: bool) -> Image.Image:
    if still:
        return ImageOps.exif_transpose(Image.open(source)).convert("RGB")
    grab = source.with_suffix(".thumb.png")
    subprocess.run([get_settings().env.ffmpeg_binary, "-v", "error", "-y", "-ss", "0.5", "-i", str(source),
                    "-frames:v", "1", str(grab)], check=True, creationflags=NO_WINDOW)
    try:
        with Image.open(grab) as img:
            return img.convert("RGB")
    finally:
        grab.unlink(missing_ok=True)


def thumbnail(source: Path, still: bool, text: str, out: Path) -> Path:
    """1280x720: the video's opening picture, 2-4 big words on the left, Buzzbee top right (the time stamp is below)."""
    w, h = 1280, 720
    img = ImageOps.fit(_picture(source, still), (w, h), Image.LANCZOS).convert("RGBA")
    ramp = np.zeros((h, w), dtype=np.uint8)
    ramp[:] = np.clip(np.linspace(225, -60, w), 0, 225).astype(np.uint8)
    shade = Image.new("RGBA", (w, h), (12, 12, 12, 0))
    shade.putalpha(Image.fromarray(ramp))
    img.alpha_composite(shade)
    bee = brand.mascot(250, "shocked")
    img.alpha_composite(bee, (w - bee.width - 30, 30))
    draw = ImageDraw.Draw(img)
    words = text.upper().split()[:5]
    size = 150
    while size > 70:
        font = brand.font("Black", size)
        lines: list[str] = []
        for word in words:
            if lines and draw.textlength(f"{lines[-1]} {word}", font=font) <= 820:
                lines[-1] += f" {word}"
            else:
                lines.append(word)
        if len(lines) <= 3 and all(draw.textlength(ln, font=font) <= 820 for ln in lines):
            break
        size -= 10
    y = (h - len(lines) * size * 1.12) / 2
    for i, line in enumerate(lines):
        draw.text((50, y), line, font=font, fill=brand.HONEY if i == len(lines) - 1 else (255, 255, 255),
                  stroke_width=6, stroke_fill=(12, 12, 12))
        y += size * 1.12
    img.convert("RGB").save(out, quality=90)
    return out
