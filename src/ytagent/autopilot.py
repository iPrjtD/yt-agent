"""Autopilot: short jobs run by Windows Task Scheduler (ideas every few hours, Shorts overnight, cleanup).

Each job checks the services it needs, takes a lock so runs never overlap, logs to data/logs/ and updates
data/READY.md with the Shorts waiting for review/upload.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx
from sqlalchemy import select

from ytagent.config import ROOT, get_settings
from ytagent.proc import NO_WINDOW

log = logging.getLogger("ytagent.autopilot")
DOCKER_DESKTOP = Path(r"C:\Program Files\Docker\Docker\Docker Desktop.exe")


def setup_logging() -> Path:
    logs = get_settings().data_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / f"autopilot-{datetime.now():%Y-%m-%d}.log"
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    for noisy in ("httpx", "LiteLLM", "litellm", "phonemizer"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return path


def _pid_alive(pid: int) -> bool:
    """Is a process with this id still running? (Windows: OpenProcess + exit code; elsewhere: signal 0.)"""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


@contextmanager
def lock(name: str = "autopilot", wait_s: int = 0):
    """One job at a time (rendering and the local models need the whole CPU).

    The lock holds the owner's process id: if that process is gone (crashed, or killed by Task Scheduler's
    time limit) the lock is stale and is taken over at once. A live owner is waited for up to `wait_s`.
    """
    path = get_settings().data_dir / f"{name}.lock"
    deadline = time.time() + wait_s
    while path.exists():
        try:
            owner = int(path.read_text(encoding="utf-8").strip() or 0)
        except (OSError, ValueError):
            owner = 0
        if owner != os.getpid() and _pid_alive(owner):
            if time.time() < deadline:
                time.sleep(15)
                continue
            raise RuntimeError(f"another autopilot job is running ({path.name}, pid {owner})")
        log.info("taking over stale lock %s (pid %s is gone)", path.name, owner)
        break
    path.write_text(str(os.getpid()), encoding="utf-8")
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


# --- services ------------------------------------------------------------------------------------------------

DOCKER_TIMEOUT_S = 25  # right after the PC wakes, the Docker CLI can hang indefinitely without a limit


def _docker(*args: str, timeout: int = DOCKER_TIMEOUT_S) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(["docker", *args], cwd=ROOT, capture_output=True, text=True, timeout=timeout,
                              creationflags=NO_WINDOW)
    except (subprocess.TimeoutExpired, OSError) as exc:
        log.warning("docker %s did not answer: %s", " ".join(args[:2]), type(exc).__name__)
        return None


def _docker_ok() -> bool:
    out = _docker("info", "--format", "{{.ServerVersion}}")
    return bool(out and out.returncode == 0 and out.stdout.strip())


def _wait_for_network(max_wait_s: int = 120) -> None:
    """After waking from sleep Wi-Fi takes a while; jobs that start immediately would fail or stall."""
    for _ in range(max_wait_s // 5):
        try:
            httpx.get("https://www.googleapis.com/generate_204", timeout=5)
            return
        except httpx.HTTPError:
            time.sleep(5)
    log.warning("network still unavailable after %ss", max_wait_s)


def _ollama_ok() -> bool:
    try:
        return httpx.get(f"{get_settings().env.ollama_api_base}/api/version", timeout=5).is_success
    except httpx.HTTPError:
        return False


def ensure_services(need_models: bool = True) -> None:
    """Start Docker Desktop / the containers / Ollama if they are not up yet (e.g. right after boot or wake)."""
    _wait_for_network()
    if not _docker_ok() and DOCKER_DESKTOP.exists():
        log.info("starting Docker Desktop")
        subprocess.Popen([str(DOCKER_DESKTOP)], creationflags=NO_WINDOW)
        for _ in range(36):
            time.sleep(5)
            if _docker_ok():
                break
    if not _docker_ok():
        raise RuntimeError("Docker is not responding")
    _docker("compose", "up", "-d", "db", "searxng", timeout=120)
    if need_models and not _ollama_ok():
        exe = shutil.which("ollama") or r"D:\tools\Ollama\ollama.exe"
        log.info("starting Ollama server")
        subprocess.Popen([exe, "serve"], creationflags=NO_WINDOW, env={**os.environ,
                         "OLLAMA_MODELS": os.environ.get("OLLAMA_MODELS", r"D:\tools\ollama-models")})
        for _ in range(24):
            time.sleep(5)
            if _ollama_ok():
                break
    for _ in range(12):  # the database container may still be starting
        try:
            from sqlalchemy import text

            from ytagent.db import get_engine
            with get_engine().connect() as conn:
                conn.execute(text("select 1"))
            log.info("services ready (docker, database%s)", ", ollama" if need_models else "")
            return
        except Exception:
            time.sleep(5)
    raise RuntimeError("database not reachable")


# --- notifications and the ready list ------------------------------------------------------------------------


def notify(title: str, message: str) -> None:
    """Phone push via ntfy.sh when NTFY_TOPIC is set (free, no account); always logged."""
    log.info("%s: %s", title, message)
    topic = get_settings().env.ntfy_topic
    if not topic:
        return
    try:
        httpx.post(f"https://ntfy.sh/{topic}", content=message.encode("utf-8"),
                   headers={"Title": title.encode("utf-8"), "Tags": "bee"}, timeout=15)
    except httpx.HTTPError as exc:
        log.warning("ntfy failed: %s", exc)


def _weekly_entry(v) -> str:
    """The weekly video in READY.md, with what to look at before approving it."""
    meta = v.meta or {}
    link = (f"https://youtu.be/{v.youtube_id} (private)" if v.youtube_id
            else f"`{Path(meta.get('dir', '')) / 'final.mp4'}`")
    lines = [f"**#{v.id} {v.title}** ({meta.get('duration', 0) / 60:.1f} min): {link}", ""]
    lines += [f"- Check: {c}" for c in meta.get("check", [])]
    if meta.get("expands"):
        lines.append(f"- After it goes live, open Short #{meta['expands']} in YouTube Studio and set this as its "
                     "\"Related video\", so viewers can tap through to it.")
    return "\n".join(lines) + "\n\n"


def write_ready_list() -> Path:
    """data/READY.md: Shorts waiting for you to review and upload (manual mode)."""
    from ytagent.db import session_scope
    from ytagent.models import Video

    path = get_settings().data_dir / "READY.md"
    with session_scope() as s:
        waiting = s.scalars(select(Video).where(Video.status == "pending_review").order_by(Video.id)).all()
        videos = [v for v in waiting if v.format != "long"]
        weekly = "".join(_weekly_entry(v) for v in waiting if v.format == "long")
        theme = get_settings().theme_name
        if theme:  # the current series first, the older backlog below it
            videos.sort(key=lambda v: (v.meta or {}).get("theme") != theme)
        rows = [f"| {v.id} | {v.title} | {(v.script or {}).get('pillar', '')} | "
                + (f"https://youtu.be/{v.youtube_id} (private)" if v.youtube_id
                   else f"`{Path((v.meta or {}).get('dir', '')) / 'final.mp4'}`") + " |" for v in videos]
        scheduled = s.scalars(select(Video).where(Video.status == "scheduled").order_by(Video.publish_at)).all()
        upcoming = [f"| {v.id} | {v.title} | {v.publish_at:%a %d %b %H:%M} UTC | https://youtu.be/{v.youtube_id} |"
                    for v in scheduled if v.publish_at]
    path.write_text(
        "# Shorts ready for review\n\n"
        "In YouTube Studio → Content → Playlists → **Pending review**: watch each Short, then add it to the\n"
        "**Approved** playlist (it gets published at the next slot) or **Rejected**. Shorts without a YouTube\n"
        "link were not uploaded: upload `final.mp4` yourself with the text in `publish.txt`.\n\n"
        + (f"## Weekly video\n\n{weekly}## Shorts\n\n" if weekly else "") +
        "| id | title | format | video |\n|---|---|---|---|\n" + "\n".join(rows) + "\n\n"
        "## Scheduled\n\n| id | title | goes live | link |\n|---|---|---|---|\n" + "\n".join(upcoming) + "\n",
        encoding="utf-8")
    return path


# --- jobs ----------------------------------------------------------------------------------------------------


def job_ideas() -> dict:
    """Collect trend + idea sources and score new topics (local model)."""
    from ytagent.db import session_scope
    from ytagent.trends.collector import collect
    from ytagent.trends.scoring import score_topics

    settings = get_settings()
    with session_scope() as s:
        collected = collect(s, settings)
    with session_scope() as s:
        scored = score_topics(s, settings, llm_limit=settings.autopilot.score_limit)
    return {"collected": collected.get("items"), "new": collected.get("created"), **scored}


def gemini_writer_available(full: bool = False) -> bool:
    """Is a Gemini writer left today? `full`: one of the better models, not a lite one."""
    from ytagent.providers.llm import _exhausted

    cfg = get_settings().llm
    chain = [cfg.writer, *cfg.fallbacks.get("writer", [])]
    return any(m.startswith("gemini/") and m not in _exhausted() and not (full and "lite" in m) for m in chain)


def production_limit(made_today: int, waiting: int, cfg) -> str:
    """Why no Short should be made now, or "" to go ahead."""
    if cfg.max_drafts_per_day and made_today >= cfg.max_drafts_per_day:
        return f"daily limit: {made_today} drafts made today"
    if cfg.max_pending_review and waiting >= cfg.max_pending_review:
        return f"review limit: {waiting} Shorts waiting for you"
    return ""


def _draft_counts(theme: str) -> tuple[int, int]:
    """Drafts made today (local time), and Shorts waiting for review; only the active theme's when one is on."""
    from ytagent.db import session_scope
    from ytagent.models import Video
    from ytagent.review import AUTO_MAX_AGE

    midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    query = select(Video.created_at, Video.status).where(Video.status.not_in(["failed", "rendering"]),
                                                         Video.format == "short")
    if theme:
        query = query.where(Video.meta["theme"].astext == theme)
    with session_scope() as s:
        rows = s.execute(query).all()
    waiting = [r for r in rows if r.status == "pending_review"]
    if get_settings().publishing.auto_publish:  # leftovers too old to be published must not stop production
        waiting = [r for r in waiting if datetime.now(UTC) - r.created_at < AUTO_MAX_AGE]
    return sum(r.created_at >= midnight for r in rows), len(waiting)


def job_produce() -> dict:
    """Make one Short (format mix decides the topic); retries once with another topic on failure."""
    from ytagent.db import session_scope
    from ytagent.media.voice import VoiceUnavailable
    from ytagent.models import Topic, Video
    from ytagent.pipeline import make_short

    settings = get_settings()
    limit = production_limit(*_draft_counts(settings.theme_name), settings.autopilot)
    if limit:
        log.info("no Short made: %s", limit)
        return {"skipped": limit}
    if settings.autopilot.require_gemini_writer and not gemini_writer_available(full=True):
        notify("Buzzbee: production postponed", "Gemini daily quota is used up; the next run will try again.")
        return {"skipped": "gemini quota"}
    last_error = ""
    for _ in range(3):  # a topic without real opening footage is skipped cheaply (before narration)
        try:
            result = make_short()
            if result["status"] == "pending_review":
                notify("Buzzbee: new Short ready 🐝", f"#{result['video_id']} {result['title']}")
            return result
        except VoiceUnavailable:  # Buzzbee's voice quota is used up: keep the topic, try at the next run
            notify("Buzzbee: production postponed", "Gemini voice quota is used up; the next run will try again.")
            return {"skipped": "voice quota"}
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"[:300]
            log.exception("produce failed")
            with session_scope() as s:  # don't pick the same topic again
                video = s.scalars(select(Video).order_by(Video.id.desc()).limit(1)).first()
                if video and video.topic_id and video.status == "failed":
                    s.get(Topic, video.topic_id).status = "rejected"
    notify("Buzzbee: production failed", last_error)
    return {"error": last_error}


def job_long() -> dict:
    """The weekly long video: continue an unfinished one, or start one when it is due (checked daily)."""
    from ytagent import longform
    from ytagent.media.voice import VoiceUnavailable
    from ytagent.script_long import NotEnoughResearch

    settings = get_settings()
    if not settings.long_video.enabled:
        return {"skipped": "long_video.enabled is false"}
    if longform.unfinished() is None and (reason := longform.not_due()):
        return {"skipped": reason}
    if not gemini_writer_available(full=True):  # a lite model writes stiff scripts: better a day later
        return {"postponed": "Gemini daily quota is used up; continues tomorrow"}
    for _ in range(3):  # a topic with too little research is given up at once: take the next one
        try:
            result = longform.make_long()
        except NotEnoughResearch as exc:
            log.info("%s; trying another topic", exc)
            continue
        except VoiceUnavailable:
            return {"postponed": "voice quota is used up; the finished parts are kept and it continues tomorrow"}
        if result["status"] == "pending_review":
            notify("Buzzbee: weekly video ready 🐝", f"#{result['video_id']} {result['title']}")
        return result
    return {"error": "no topic with enough research"}


def job_cleanup() -> dict:
    """Delete stock/archive cache older than 7 days, and the local video files of finished Shorts (published,
    rejected, failed) after `keep_video_days`: they live on YouTube; scripts and plans are kept."""
    from ytagent.db import session_scope
    from ytagent.models import Video

    settings = get_settings()
    data = settings.data_dir
    cutoff = time.time() - 7 * 86400
    removed = 0
    for path in (data / "cache" / "pixabay").glob("*"):
        if path.is_file() and path.stat().st_mtime < cutoff:
            path.unlink(missing_ok=True)
            removed += 1
    for path in (data / "logs").glob("autopilot-*.log"):
        if path.stat().st_mtime < time.time() - 30 * 86400:
            path.unlink(missing_ok=True)
    video_cutoff = time.time() - settings.autopilot.keep_video_days * 86400
    freed = 0
    with session_scope() as s:
        done = s.scalars(select(Video).where(Video.status.in_(["published", "rejected", "failed"]))).all()
        folders = [Path(v.meta["dir"]) for v in done if (v.meta or {}).get("dir")]
    for folder in folders:
        for name in ("final.mp4", "voice.wav"):
            path = folder / name
            if path.is_file() and path.stat().st_mtime < video_cutoff:
                path.unlink(missing_ok=True)
                freed += 1
    return {"cache_files_removed": removed, "video_files_removed": freed}


def job_review() -> dict:
    """Publish/schedule Shorts you moved to "Approved"; handle "Rejected"; notice Shorts that went live."""
    from ytagent.review import sync

    result = sync()
    for title in result.get("scheduled", []) + result.get("published_now", []):
        notify("Buzzbee: Short scheduled 🐝", title)
    return result


def job_learn() -> dict:
    """Pull YouTube Analytics per Short, shift the format mix toward what performs, write PERFORMANCE.md."""
    from ytagent.learn import run_learning

    result = run_learning()
    shares = ", ".join(f"{k} {v:.0%}" for k, v in sorted(result["shares"].items(), key=lambda kv: -kv[1]))
    notify("Buzzbee: daily performance", f"{result['videos']} Shorts analysed. Mix: {shares}")
    return result


JOBS = {"ideas": job_ideas, "produce": job_produce, "cleanup": job_cleanup, "review": job_review,
        "learn": job_learn, "long": job_long}
LIGHT_JOBS = {"review", "learn"}  # quick API jobs: own lock, no local models needed


def run(job: str) -> dict:
    log_path = setup_logging()
    log.info("=== %s ===", job)
    try:
        # Heavy jobs queue behind each other (e.g. ideas while a Short renders) instead of being skipped.
        with lock("review" if job in LIGHT_JOBS else "autopilot", wait_s=300 if job in LIGHT_JOBS else 1200):
            ensure_services(need_models=job not in LIGHT_JOBS | {"cleanup"})
            result = JOBS[job]()
            write_ready_list()
    except Exception as exc:
        log.exception("%s failed", job)
        result = {"error": f"{type(exc).__name__}: {exc}"[:300]}
    log.info("%s -> %s (log: %s)", job, result, log_path.name)
    return result
