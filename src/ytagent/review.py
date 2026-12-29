"""Approval flow on YouTube: you move a private Short from "Pending review" to "Approved" (or "Rejected")
in YouTube Studio; this sync publishes approved Shorts at the next best time slot.

Run every ~10 minutes by the autopilot. Quota: ~4 units per run plus 50 per scheduled video.
The agent never deletes videos; it only moves playlist entries and changes visibility/schedule.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from googleapiclient.errors import HttpError
from sqlalchemy import select

from ytagent.config import get_settings
from ytagent.youtube import data_api

log = logging.getLogger(__name__)

PENDING, APPROVED, REJECTED, RECOMMENDED = "Pending review", "Approved", "Rejected", "⭐ Recommended"
_WRITABLE_STATUS = ("privacyStatus", "embeddable", "license", "publicStatsViewable", "publishAt",
                    "selfDeclaredMadeForKids", "containsSyntheticMedia")


def next_slot(now: datetime, slots: list[str], taken: list[datetime], tz: str, min_gap_h: float,
              lead_min: int = 20) -> datetime:
    """The next daily slot (local "HH:MM") at least `lead_min` ahead and `min_gap_h` away from taken times."""
    zone = ZoneInfo(tz)
    local_now = now.astimezone(zone)
    for day in range(0, 14):
        date = (local_now + timedelta(days=day)).date()
        for slot in sorted(slots):
            hh, mm = (int(x) for x in slot.split(":"))
            when = datetime(date.year, date.month, date.day, hh, mm, tzinfo=zone)
            if when < local_now + timedelta(minutes=lead_min):
                continue
            if all(abs((when - t).total_seconds()) >= min_gap_h * 3600 for t in taken):
                return when.astimezone(UTC)
    return (now + timedelta(hours=1)).astimezone(UTC)


_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def next_weekly_slot(now: datetime, day: str, hhmm: str, tz: str, taken: list[datetime],
                     lead_min: int = 60) -> datetime:
    """The next free weekly time for the long video, e.g. Sunday 11:00."""
    zone = ZoneInfo(tz)
    local = now.astimezone(zone)
    hh, mm = (int(x) for x in hhmm.split(":"))
    ahead = (_DAYS.index(day.lower()[:3]) - local.weekday()) % 7
    when = (local + timedelta(days=ahead)).replace(hour=hh, minute=mm, second=0, microsecond=0)
    while when < local + timedelta(minutes=lead_min) or any(abs(when - t) < timedelta(hours=12) for t in taken):
        when += timedelta(days=7)
    return when.astimezone(UTC)


AUTO_MAX_AGE = timedelta(days=3)  # older drafts are no longer published automatically
AUTO_LEAD = timedelta(minutes=45)  # the day's Short is chosen this long before its slot, so late drafts still count


def auto_time(now: datetime, slot: str, published: list[datetime], tz: str) -> datetime | None:
    """When to publish today's automatic Short: at the slot, or right away if the PC was off then. None if it is too
    early to choose, or if a Short already has today's place."""
    zone = ZoneInfo(tz)
    local = now.astimezone(zone)
    hh, mm = (int(x) for x in slot.split(":"))
    when = local.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if local < when - AUTO_LEAD or any(t.astimezone(zone).date() == local.date() for t in published):
        return None
    return max(when, local).astimezone(UTC) if when - local >= timedelta(minutes=20) else now


def auto_pick(rows: list, statuses: dict[str, dict], rejected: set[str], theme: str, min_score: int,
              now: datetime):
    """The best recent draft of the series that passed every check, or None. Older Shorts without the final fact check
    never qualify."""
    good = [r for r in rows if r.format == "short" and r.status == "pending_review" and r.youtube_id not in rejected
            and theme and (r.meta or {}).get("theme") == theme and r.meta.get("facts_checked")
            and not r.meta.get("problems") and r.meta.get("quality", {}).get("score", 0) >= min_score
            and now - r.created_at < AUTO_MAX_AGE
            and statuses.get(r.youtube_id, {}).get("privacyStatus") == "private"
            and not statuses[r.youtube_id].get("publishAt")]
    return max(good, key=lambda r: r.meta["quality"]["score"], default=None)


def _playlists(yt) -> dict[str, str]:
    resp = yt.playlists().list(part="snippet", mine=True, maxResults=50).execute()
    return {p["snippet"]["title"]: p["id"] for p in resp["items"]}


def _items(yt, playlist_id: str) -> list[dict]:
    items, token = [], None
    while True:
        resp = yt.playlistItems().list(part="snippet,contentDetails", playlistId=playlist_id, maxResults=50,
                                       pageToken=token).execute()
        items += resp["items"]
        token = resp.get("nextPageToken")
        if not token:
            return items


def _remove_from(yt, playlist_items: list[dict], video_id: str) -> None:
    """Take a video out of a playlist (the video itself is untouched) and out of our local copy of it."""
    for item in [i for i in playlist_items if i["contentDetails"]["videoId"] == video_id]:
        yt.playlistItems().delete(id=item["id"]).execute()
        playlist_items.remove(item)


def _add_to(yt, playlist_id: str | None, video_id: str) -> None:
    if not playlist_id:
        log.warning("topic playlist missing on the channel; run `ytagent brand apply --yes` to create it")
        return
    yt.playlistItems().insert(part="snippet", body={"snippet": {
        "playlistId": playlist_id, "resourceId": {"kind": "youtube#video", "videoId": video_id}}}).execute()


def _first_comment(yt, video_id: str, question: str) -> str:
    """Start the conversation under a Short that just went live (comments are a strong engagement signal).
    Needs the youtube.force-ssl permission: run `ytagent youtube login` once if it is missing."""
    try:
        yt.commentThreads().insert(part="snippet", body={"snippet": {"videoId": video_id, "topLevelComment": {
            "snippet": {"textOriginal": f"{question} 👇"}}}}).execute()
        return "posted"
    except HttpError as exc:
        log.warning("first comment on %s failed (%s): run `ytagent youtube login` to grant comment access",
                    video_id, exc.status_code)
        return f"failed {exc.status_code}"


def _video_status(yt, video_ids: list[str]) -> dict[str, dict]:
    out = {}
    for i in range(0, len(video_ids), 50):
        resp = yt.videos().list(part="status", id=",".join(video_ids[i:i + 50])).execute()
        out.update({v["id"]: v["status"] for v in resp["items"]})
    return out


def sync() -> dict:
    """Process Approved / Rejected playlists and catch Shorts published manually or by schedule."""
    from ytagent.db import session_scope
    from ytagent.models import Video
    from ytagent.publish import PLAYLIST

    cfg = get_settings().publishing
    yt = data_api()
    lists = _playlists(yt)
    if APPROVED not in lists:
        return {"error": "no 'Approved' playlist on the channel"}
    pending = _items(yt, lists[PENDING]) if PENDING in lists else []
    if RECOMMENDED in lists:  # entries there leave together with their "Pending review" entry
        pending += _items(yt, lists[RECOMMENDED])
    approved = _items(yt, lists[APPROVED])
    rejected = _items(yt, lists[REJECTED]) if REJECTED in lists else []
    report = {"scheduled": [], "published_now": [], "rejected": [], "went_live": []}
    now = datetime.now(UTC)

    with session_scope() as s:
        by_yt = {v.youtube_id: v for v in s.scalars(select(Video).where(Video.youtube_id.is_not(None)))}
        # Shorts and the weekly video have separate slots.
        taken, taken_long = ([v.publish_at for v in by_yt.values() if v.status == "scheduled" and v.publish_at
                              and (v.format == "long") == is_long] for is_long in (False, True))
        # Finished videos need no status check: that saves most of the daily API quota.
        open_ids = {k for k, v in by_yt.items() if v.status in ("pending_review", "scheduled")}
        ids = list({i["contentDetails"]["videoId"] for i in pending + approved + rejected} | open_ids)
        statuses = _video_status(yt, ids) if ids else {}

        for item in approved:
            vid = item["contentDetails"]["videoId"]
            status = statuses.get(vid)
            row = by_yt.get(vid)
            if status is None:  # deleted on YouTube
                _remove_from(yt, approved, vid)
                continue
            if status["privacyStatus"] == "public" or status.get("publishAt"):
                _remove_from(yt, approved, vid)  # already live or already scheduled (e.g. by you)
                _remove_from(yt, pending, vid)
                continue
            body = {k: status[k] for k in _WRITABLE_STATUS if k in status}
            if cfg.publish_mode == "now":
                body.pop("publishAt", None)
                body["privacyStatus"] = "public"
                when = now
            else:
                if row and row.format == "long":
                    weekly = get_settings().long_video
                    when = next_weekly_slot(now, weekly.publish_day, weekly.publish_time, cfg.timezone, taken_long)
                    taken_long.append(when)
                else:
                    when = next_slot(now, cfg.slots, taken, cfg.timezone, cfg.min_gap_hours)
                    taken.append(when)
                body.update({"privacyStatus": "private", "publishAt": when.isoformat().replace("+00:00", "Z")})
            yt.videos().update(part="status", body={"id": vid, "status": body}).execute()
            if row:  # saved at once: a later error (e.g. the daily API quota) must not undo it
                row.status = "published" if cfg.publish_mode == "now" else "scheduled"
                row.publish_at = when
                s.commit()
            pillar = (row.script or {}).get("pillar") if row else None
            _add_to(yt, lists.get(PLAYLIST.get(pillar, "")), vid)
            _remove_from(yt, approved, vid)
            _remove_from(yt, pending, vid)
            title = row.title if row else item["snippet"]["title"]
            key = "published_now" if cfg.publish_mode == "now" else "scheduled"
            report[key].append(f"{title} @ {when.astimezone(ZoneInfo(cfg.timezone)):%a %d %b %H:%M}")

        for item in rejected:
            vid = item["contentDetails"]["videoId"]
            row, st = by_yt.get(vid), statuses.get(vid)
            if st and st["privacyStatus"] == "private" and st.get("publishAt"):  # already scheduled: call it off
                body = {k: st[k] for k in _WRITABLE_STATUS if k in st and k != "publishAt"}
                yt.videos().update(part="status", body={"id": vid, "status": body}).execute()
                st.pop("publishAt")
            if row and row.status not in ("rejected", "published"):
                row.status = "rejected"
                report["rejected"].append(row.title)
            _remove_from(yt, pending, vid)

        if cfg.auto_publish:
            done = [v.publish_at for v in by_yt.values()
                    if v.format == "short" and v.publish_at and v.status in ("scheduled", "published")]
            when = auto_time(now, sorted(cfg.slots)[0], done, cfg.timezone)
            row = when and auto_pick(list(by_yt.values()), statuses, {i["contentDetails"]["videoId"] for i in rejected},
                                     get_settings().theme_name, cfg.auto_min_score, now)
            if row:
                vid = row.youtube_id
                body = {k: statuses[vid][k] for k in _WRITABLE_STATUS if k in statuses[vid]}
                body.update({"privacyStatus": "public"} if when == now else
                            {"privacyStatus": "private", "publishAt": when.isoformat().replace("+00:00", "Z")})
                yt.videos().update(part="status", body={"id": vid, "status": body}).execute()
                # "scheduled" also when it is public at once: the next run notices it live and posts the comment.
                row.status, row.publish_at = "scheduled", when
                row.meta = {**row.meta, "auto_published": True}
                s.commit()
                _add_to(yt, lists.get(PLAYLIST.get((row.script or {}).get("pillar"), "")), vid)
                _remove_from(yt, pending, vid)
                report["scheduled"].append(f"{row.title} @ {when.astimezone(ZoneInfo(cfg.timezone)):%a %d %b %H:%M}")

        # Shorts that went live (scheduled time passed, or you published one yourself).
        for vid, row in by_yt.items():
            st = statuses.get(vid)
            if st and st["privacyStatus"] == "public" and row.status in ("pending_review", "scheduled"):
                row.status = "published"
                row.publish_at = row.publish_at or now
                report["went_live"].append(row.title)
                question = (row.script or {}).get("comment_question", "")
                if question:
                    row.meta = {**(row.meta or {}), "first_comment": _first_comment(yt, vid, question)}
                s.commit()  # before anything else can fail, or the comment would be posted again next time
            if st and st["privacyStatus"] == "public":
                _remove_from(yt, pending, vid)
    return {k: v for k, v in report.items() if v}
