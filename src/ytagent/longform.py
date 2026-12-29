"""Weekly widescreen video (6-10 minutes) that expands the best recent Short.

A long video needs more free model and voice requests than one day allows, and the PC may be switched off half-way.
Every step is therefore saved in the video's folder; the daily job continues an unfinished video before starting one.
"""

from __future__ import annotations

import json
import logging
import shutil
import wave
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
from sqlalchemy import select

from ytagent.config import get_settings
from ytagent.db import session_scope
from ytagent.learn import performance
from ytagent.media.reactions import loudness_envelope, render_host_frames
from ytagent.media.render import pick_music
from ytagent.media.visuals import (
    Visual,
    article_candidates,
    best_of,
    commons_candidates,
    find_subject_visual,
    find_visual,
    fits_story,
    key_terms,
    title_names,
)
from ytagent.media.voice import Word, _write_wav, narrate_lines
from ytagent.media.widescreen import (
    WideSegment,
    cut_points,
    join,
    part_ass,
    qa_long,
    render_part,
    split_long,
    srt,
    thumbnail,
)
from ytagent.models import Topic, Video
from ytagent.pipeline import STRONG_MATCH, _slug, main_subject_of
from ytagent.providers.images import generate
from ytagent.providers.tts import Line
from ytagent.publish import upload_long
from ytagent.research import Brief, Source
from ytagent.script_long import (
    LongScript,
    LongShot,
    NotEnoughResearch,
    ShotList,
    build_long_brief,
    describe,
    fact_check_long,
    plan_shots,
    write_long,
)

log = logging.getLogger(__name__)

MIN_SHORT_VIEWS = 100   # a published Short needs this many views before it counts as "did well"
PAUSE_S = 0.7           # silence between parts
REPEAT_GAP, MAX_REPEATS = 5, 3  # a subject photo returns after 5 others at the earliest, and is shown 3 times at most
MIN_MOVING = 0.4        # below this share of moving footage, a photo is swapped for a video when one fits


def _read(path: Path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def _write(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


# --- which topic, and is it time -----------------------------------------------------------------------------


def unfinished() -> int | None:
    """The long video that was interrupted, if any."""
    with session_scope() as s:
        return s.scalar(select(Video.id).where(Video.format == "long", Video.status == "rendering")
                        .order_by(Video.id.desc()).limit(1))


def due(now: datetime, last_made: datetime | None, waiting: bool, every_days: int) -> str:
    """Why no new long video should be started now, or "" to go ahead."""
    if waiting:
        return "the last weekly video is still waiting for your review"
    if last_made and now - last_made < timedelta(days=every_days):
        return f"already made one on {last_made:%d %b}"
    return ""


def not_due() -> str:
    with session_scope() as s:
        rows = s.execute(select(Video.created_at, Video.status).where(
            Video.format == "long", Video.status.not_in(["failed", "rejected"])).order_by(Video.id.desc())).all()
    return due(datetime.now(UTC), rows[0].created_at if rows else None,
               any(r.status == "pending_review" for r in rows), get_settings().long_video.every_days)


def pick_topic() -> tuple[int, int | None]:
    """(topic id, id of the Short it expands): the best recent Short of the series, else its best unused idea."""
    theme = get_settings().theme_name
    since = datetime.now(UTC) - timedelta(days=28)
    with session_scope() as s:
        taken = set(s.scalars(select(Video.topic_id).where(Video.format == "long")))
        shorts = select(Video).where(Video.format == "short", Video.status == "published", Video.created_at >= since,
                                     Video.topic_id.is_not(None))
        if theme:
            shorts = shorts.where(Video.meta["theme"].astext == theme)
        measured = [(v, v.meta.get("stats") or {}) for v in s.scalars(shorts) if v.topic_id not in taken]
        ranked = sorted(((performance(stats), v) for v, stats in measured
                         if (stats.get("views") or 0) >= MIN_SHORT_VIEWS), key=lambda x: -x[0])
        if ranked:
            return ranked[0][1].topic_id, ranked[0][1].id
        ideas = select(Topic).where(Topic.status == "scored")
        if theme:
            ideas = ideas.where(Topic.llm["theme"].astext == theme)
        topics = [t for t in s.scalars(ideas.order_by(Topic.score.desc()).limit(60)) if t.id not in taken]
        if not topics:
            raise ValueError("no idea available for a long video yet")
        # A story that fills eight minutes beats a single surprising fact.
        fits = {"long": 2, "both": 1}
        best = max(topics, key=lambda t: (fits.get(t.llm.get("best_format"), 0), t.score or 0))
        return best.id, None


# --- one part (opening, chapter or closing) ------------------------------------------------------------------


def _load_wav(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path)) as w:
        samples = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
        return samples.astype(np.float32) / 32768.0, w.getframerate()


def _voice(paragraphs: list[str], folder: Path) -> tuple[np.ndarray, int, list[Word]]:
    saved = _read(folder / "words.json")
    if saved is None:
        narration = narrate_lines([Line("Narrator", p) for p in paragraphs], folder, fit_short=False, min_heard=0.85)
        saved = [asdict(w) for w in narration.words]
        _write(folder / "words.json", saved)
    samples, sr = _load_wav(folder / "voice.wav")
    return samples, sr, [Word(**w) for w in saved]


def _picture(shot: LongShot, seconds: float, used: set[str], credits: list[str], main: str, pool: list,
             story: str, shown: list[str]) -> tuple[Visual | None, bool]:
    """(best picture for a shot, whether it shows the video's subject). The subject's own article pictures come first
    for shots about it, then footage of the exact scene, then the broader backup search, then any article picture.
    Stock must fit the place of the story. Without any, the scene is painted, or a subject photo is shown again
    (`shown`: the subject photos so far, in order)."""
    def from_pool(taken: set[str], bar: float) -> Visual | None:
        mine = set(taken)
        found = best_of(pool, shot.query, mine, credits, bar=bar)
        shown.extend(mine - taken)
        used.update(mine - taken)
        return found

    def stock(query: str, bar: float) -> Visual | None:
        return find_visual(query, seconds, used, credits, min_match=bar,
                           accept=lambda note: fits_story(note, query, story, shot.anywhere and not shot.subject))

    if shot.subject and title_names(key_terms(main), shot.subject):
        visual = from_pool(used, 0.22)
        if visual:
            return visual, True
    visual = None
    if shot.subject:
        visual = find_subject_visual(shot.subject, shot.query, seconds, used, credits)
    visual = visual or stock(shot.query, 0.26) or (stock(shot.backup, 0.26) if shot.backup else None)
    if visual is None:
        visual = from_pool(used, 0.23)
        if visual:
            return visual, True
        settings = get_settings()
        drawn = generate(shot.scene, settings.data_dir / "cache" / "ai", settings.long_video.ai_style)
        if drawn:
            return Visual(drawn, still=True), False
        again = {key for key in shown if key in shown[-REPEAT_GAP:] or shown.count(key) >= MAX_REPEATS}
        visual = from_pool(again, 0.18)
        return visual, visual is not None
    return visual, False


def _footage(shots: list[LongShot], spans: list[tuple[float, float, int]], frames: list[int], used: set[str],
             credits: list[str], main: str, pool: list, story: str,
             shown: list[str]) -> tuple[list[WideSegment], str]:
    """Best real footage per shot (a shot without any holds the previous picture longer), and the first picture that
    shows the subject itself, for the thumbnail."""
    out: list[WideSegment] = []
    subject_picture = ""
    moving = total = 0
    waiting = 0  # frames of leading shots without a picture: given to the first one found
    for (start, end, index), count in zip(spans, frames, strict=True):
        shot, seconds = shots[index], end - start
        visual, shows_subject = _picture(shot, seconds, used, credits, main, pool, story, shown)
        if (visual is None or visual.still) and not shows_subject and total and moving / total < MIN_MOVING:
            clip = find_visual(shot.query, seconds, used, credits, min_match=STRONG_MATCH, video_only=True,
                               accept=lambda note, s=shot: fits_story(note, s.query, story, s.anywhere))
            visual = clip or visual
        total += count
        if visual is None:
            if out:
                out[-1].frames += count
            else:
                waiting += count
            continue
        if shows_subject and not subject_picture:
            subject_picture = str(visual.path)
        moving += 0 if visual.still else count
        out.append(WideSegment(visual.path, count + waiting, visual.still))
        waiting = 0
    if not out:
        raise RuntimeError("no footage found for a whole part")
    return out, subject_picture


def _part(index: int, heading: str, paragraphs: list[str], script: LongScript, subject: str, pool: list, state: dict,
          work: Path, last: bool) -> None:
    """Voice, shots, footage and rendering of one part; skipped when it is already finished."""
    folder = work / "parts" / f"{index:02d}"
    video = work / "parts" / f"part_{index:02d}.mp4"
    if str(index) in state["parts"] and video.exists():
        return
    folder.mkdir(parents=True, exist_ok=True)
    fps = get_settings().video.fps
    samples, sr, words = _voice(paragraphs, folder)
    total = round((len(samples) / sr + PAUSE_S) * fps)
    saved = _read(folder / "shots.json")
    shots = ShotList(shots=saved).shots if saved else plan_shots(script.title, subject, paragraphs)
    _write(folder / "shots.json", [s.model_dump() for s in shots])
    spans = split_long(cut_points([s.words for s in shots], words, total / fps), total / fps)
    edges = [round(start * fps) for start, _, _ in spans] + [total]
    frames = [b - a for a, b in zip(edges, edges[1:], strict=False)]
    used, credits = set(state["used"]), []
    story = " ".join([script.title, *(p for _, ps in script.parts() for p in ps)])
    shown = list(state.get("shown", []))
    segments, picture = _footage(shots, spans, frames, used, credits, subject or main_subject_of(shots), pool, story,
                                 shown)
    seen: set[int] = set()
    labels = []
    for start, end, shot in spans:
        if shots[shot].label and shot not in seen:
            labels.append((start + 0.3, min(end, start + 4.5), shots[shot].label))
        seen.add(shot)
    seconds = total / fps
    host = render_host_frames(seconds, loudness_envelope(samples, sr, 0.0, seconds, fps), folder / "host", fps)
    render_part(segments, part_ass(heading, labels, (max(0.0, seconds - 8), seconds) if last else None), host, folder,
                video)
    shutil.rmtree(folder / "host", ignore_errors=True)
    shutil.rmtree(folder / "fonts", ignore_errors=True)
    if picture and not state.get("thumbnail"):
        state["thumbnail"] = picture
        thumbnail(Path(picture), True, script.thumbnail_text, work / "thumbnail.jpg")
    elif index == 0:  # replaced as soon as a picture of the subject itself is found
        thumbnail(segments[0].source, segments[0].still, script.thumbnail_text, work / "thumbnail.jpg")
    state["used"], state["shown"] = sorted(used), shown
    state["parts"][str(index)] = {"frames": total, "credits": credits,
                                  "moving": round(sum(s.frames for s in segments if not s.still) / total, 2)}
    _write(work / "state.json", state)
    log.info("long part %d done: %.0fs, %d pictures", index, seconds, len(segments))


# --- the whole video -----------------------------------------------------------------------------------------


def _start(topic_id: int | None) -> int:
    settings = get_settings()
    short_id = None
    if topic_id is None:
        topic_id, short_id = pick_topic()
    with session_scope() as s:
        topic = s.get(Topic, topic_id)
        if topic is None:
            raise ValueError(f"topic {topic_id} not found")
        video = Video(topic_id=topic_id, format="long", status="rendering")
        s.add(video)
        s.flush()
        work = settings.data_dir / "videos" / f"{video.id:04d}-long-{_slug(topic.title)}"
        work.mkdir(parents=True, exist_ok=True)
        video.meta = {"dir": str(work), "expands": short_id, "attempts": 0, "theme": settings.theme_name}
        log.info("long video %d: %r (expands Short %s)", video.id, topic.title, short_id)
        return video.id


def _script(work: Path, topic: str, urls: list[str], hook: str) -> tuple[LongScript, Brief, str, list[str]]:
    """Research and checked script, from the video's folder when an earlier run already made them."""
    saved = _read(work / "brief.json")
    if saved:
        brief, subject = Brief(topic, [Source(**x) for x in saved["sources"]]), saved["subject"]
    else:
        brief, subject = build_long_brief(topic, urls)
        _write(work / "brief.json", {"subject": subject, "sources": [asdict(x) for x in brief.sources]})
    done = _read(work / "script.json")
    if done:
        return LongScript.model_validate(done["script"]), brief, subject, done["check"]
    note_file = get_settings().data_dir / "weekly_note.txt"  # your own opinion or detail for the next video
    note = note_file.read_text(encoding="utf-8").strip() if note_file.exists() else ""
    script, check = fact_check_long(write_long(brief, hook, note), brief, note)
    _write(work / "script.json", {"script": script.model_dump(), "check": check, "note": note})
    if note:
        note_file.replace(work / "note.txt")
    return script, brief, subject, check


def make_long(topic_id: int | None = None, upload: bool = True) -> dict:
    """Continue the interrupted long video, or start one. Raises on failure; finished steps are kept either way."""
    settings = get_settings()
    cfg = settings.long_video
    video_id = (None if topic_id else unfinished()) or _start(topic_id)
    with session_scope() as s:
        row = s.get(Video, video_id)
        topic = s.get(Topic, row.topic_id)
        attempts = row.meta.get("attempts", 0) + 1
        row.meta = {**row.meta, "attempts": attempts}
        work, short_id = Path(row.meta["dir"]), row.meta.get("expands")
        short = s.get(Video, short_id) if short_id else None
        hook = (short.script or {}).get("hook", "") if short else ""
        title, urls, fmt = topic.title, list(topic.urls), topic.llm.get("content_format") or "story"
    try:
        script, brief, subject, check = _script(work, title, urls, hook)
        state = _read(work / "state.json") or {"used": [], "parts": {}}
        parts = script.parts()
        article = next((x.title.removeprefix("Wikipedia: ") for x in brief.sources
                        if x.title.startswith("Wikipedia: ")), "")
        pool = article_candidates(article) if article else []
        have = {c.note for c in pool}
        pool += [c for c in commons_candidates(subject, set(), limit=20, require_title=True) if c.note not in have]
        for index, (heading, paragraphs) in enumerate(parts):
            _part(index, heading, paragraphs, script, subject, pool, state, work, last=index == len(parts) - 1)
        result = _finish(video_id, work, script, brief, state, check, fmt, upload)
    except Exception as exc:
        if attempts >= cfg.max_attempts or isinstance(exc, NotEnoughResearch):
            with session_scope() as s:
                s.get(Video, video_id).status = "failed"
            shutil.rmtree(work / "parts", ignore_errors=True)
        raise
    return result


def _finish(video_id: int, work: Path, script: LongScript, brief: Brief, state: dict, check: list[str], fmt: str,
            upload: bool) -> dict:
    settings = get_settings()
    cfg, fps = settings.long_video, settings.video.fps
    parts = script.parts()
    videos, sound, words, chapters, line, at, sr = [], [], [], [], 0, 0.0, 24000
    for index, (heading, paragraphs) in enumerate(parts):
        samples, sr, mine = _voice(paragraphs, work / "parts" / f"{index:02d}")
        seconds = state["parts"][str(index)]["frames"] / fps
        padded = np.zeros(round(seconds * sr), dtype=np.float32)
        padded[: len(samples)] = samples[: len(padded)]
        sound.append(padded)
        words += [Word(w.text, w.start + at, w.end + at, w.line + line) for w in mine]
        chapters.append((at, heading or ("Intro" if index == 0 else "The answer")))
        videos.append(work / "parts" / f"part_{index:02d}.mp4")
        line += len(paragraphs)
        at += seconds
    _write_wav(work / "voice.wav", np.concatenate(sound), sr)
    final = join(videos, work / "voice.wav", work, pick_music(video_id, "ambient"))
    (work / "captions.srt").write_text(srt(words), encoding="utf-8")
    credits = [c for index in range(len(parts)) for c in state["parts"][str(index)]["credits"]]
    description, missing = describe(script, brief.sources, credits, chapters, cfg.hashtags)
    if missing:
        check = [*check, "Add these picture credits in a comment, they did not fit: " + "; ".join(missing)]
    (work / "publish.txt").write_text(f"TITLE\n{script.title}\n\nDESCRIPTION\n{description}\n\nTAGS\n"
                                      f"{', '.join(script.tags)}\n", encoding="utf-8")
    problems = qa_long(final, at, cfg.min_minutes * 60, cfg.max_minutes * 60)
    # Saved before the upload, so an upload that fails is repeated without making the video again.
    youtube_id = None
    if upload and not problems and settings.publishing.mode == "api":
        youtube_id = _read(work / "upload.json") or upload_long(
            final, script.title, description, script.tags, work / "thumbnail.jpg", work / "captions.srt")
        _write(work / "upload.json", youtube_id)
    status = "failed" if problems else "pending_review"
    with session_scope() as s:
        row = s.get(Video, video_id)
        row.status, row.title, row.description, row.tags = status, script.title, description, script.tags
        row.script = {**script.model_dump(), "pillar": fmt}
        row.youtube_id = youtube_id
        row.meta = {**row.meta, "duration": round(at, 1), "problems": problems, "check": check,
                    "sources": [x.url for x in brief.sources]}
    if not problems:
        shutil.rmtree(work / "parts", ignore_errors=True)
    return {"video_id": video_id, "title": script.title, "status": status, "minutes": round(at / 60, 1),
            "problems": problems, "check": check, "youtube_id": youtube_id, "final": str(final)}
