"""Publishing: a publish package for manual upload, or a private API upload into "Pending review"."""

from __future__ import annotations

import logging
import re
from pathlib import Path

from googleapiclient.http import MediaFileUpload

from ytagent.config import get_settings
from ytagent.research import Source
from ytagent.script import ShortScript
from ytagent.youtube import data_api

log = logging.getLogger(__name__)

# YouTube categories: 22 People & Blogs, 23 Comedy, 24 Entertainment, 27 Education
CATEGORY = {"facts": "27", "funny": "23", "motivation": "22", "story": "24", "trending": "24", "money": "27",
            "world": "19"}
CATEGORY_NAME = {"19": "Travel & Events", "22": "People & Blogs", "23": "Comedy", "24": "Entertainment",
                 "27": "Education"}
PLAYLIST = {"facts": "🧠 Bee Curious", "funny": "😂 Funny Buzz", "motivation": "🔥 Bee Inspired",
            "story": "🎬 The Real Story", "trending": "🐝 Buzz Check", "money": "💰 Money Buzz",
            "world": "🌍 World Buzz"}
HASHTAGS = "#shorts #buzzbee"
RECOMMENDED = "⭐ Recommended"  # private playlist: the best-scoring Shorts waiting for review


def full_description(script: ShortScript, sources: list[Source], credits: list[str] | None = None) -> str:
    body = re.split(r"\n\s*Sources?:", script.description)[0].strip()
    used = [sources[i - 1] for i in script.sources_used if 0 < i <= len(sources)] or sources
    lines = [body, "", "Sources:"] + [f"- {s.url}" for s in used] if used else [body]
    if credits:
        lines += ["", "Credits:"] + [f"- {c}" for c in dict.fromkeys(credits)]
    return "\n".join([*lines, "", HASHTAGS])[:4900]


def write_package(work: Path, script: ShortScript, description: str) -> Path:
    pkg = work / "publish.txt"
    synthetic = "Yes" if get_settings().publishing.contains_synthetic_media else "No"
    pkg.write_text(
        f"TITLE\n{script.title}\n\n"
        f"DESCRIPTION\n{description}\n\n"
        f"TAGS\n{', '.join(script.tags)}\n\n"
        f"SETTINGS\n- Category: {CATEGORY_NAME[CATEGORY[script.pillar]]}\n"
        f"- Audience: No, it's not made for kids\n"
        f"- Altered or synthetic content: {synthetic}\n"
        f"- Playlist: {PLAYLIST[script.pillar]}\n",
        encoding="utf-8")
    return pkg


def _playlist_id(yt, title: str) -> str | None:
    resp = yt.playlists().list(part="snippet", mine=True, maxResults=50).execute()
    return next((p["id"] for p in resp["items"] if p["snippet"]["title"] == title), None)


def _insert(yt, final: Path, body: dict) -> str:
    media = MediaFileUpload(str(final), mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
    request = yt.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    while response is None:
        _, response = request.next_chunk()
    return response["id"]


def upload_long(final: Path, title: str, description: str, tags: list[str], thumbnail: Path, captions: Path) -> str:
    """Upload the weekly video as private into "Pending review". A missing thumbnail or caption track is only logged:
    both can be added in YouTube Studio (custom thumbnails need a phone-verified channel)."""
    yt = data_api()
    video_id = _insert(yt, final, {
        "snippet": {"title": title[:100], "description": description, "tags": tags, "categoryId": "27",
                    "defaultLanguage": "en", "defaultAudioLanguage": "en"},
        "status": {"privacyStatus": "private", "selfDeclaredMadeForKids": False,
                   "containsSyntheticMedia": get_settings().publishing.contains_synthetic_media}})

    def playlist() -> None:
        target = _playlist_id(yt, "Pending review")
        if target:
            yt.playlistItems().insert(part="snippet", body={"snippet": {
                "playlistId": target, "resourceId": {"kind": "youtube#video", "videoId": video_id}}}).execute()

    def picture() -> None:
        image = MediaFileUpload(str(thumbnail), mimetype="image/jpeg")
        yt.thumbnails().set(videoId=video_id, media_body=image).execute()

    def subtitles() -> None:
        track = {"snippet": {"videoId": video_id, "language": "en", "name": "English"}}
        file = MediaFileUpload(str(captions), mimetype="application/octet-stream")
        yt.captions().insert(part="snippet", body=track, media_body=file).execute()

    for name, step in (("playlist entry", playlist), ("thumbnail", picture), ("captions", subtitles)):
        try:
            step()
        except Exception as exc:  # the video itself is up: never upload it twice because of an extra
            log.warning("%s for %s failed: %s", name, video_id, str(exc)[:300])
    log.info("uploaded long video %s (private, pending review)", video_id)
    return video_id


def upload_private(final: Path, script: ShortScript, description: str, recommended: bool = False) -> str:
    """Upload as private and file it under "Pending review" (and "⭐ Recommended" when its quality score is
    high: review those first). Returns the YouTube video id."""
    yt = data_api()
    body = {
        "snippet": {"title": script.title[:100], "description": description, "tags": script.tags,
                    "categoryId": CATEGORY[script.pillar], "defaultLanguage": "en", "defaultAudioLanguage": "en"},
        "status": {"privacyStatus": "private", "selfDeclaredMadeForKids": False,
                   "containsSyntheticMedia": get_settings().publishing.contains_synthetic_media},
    }
    video_id = _insert(yt, final, body)
    for title in ["Pending review"] + ([RECOMMENDED] if recommended else []):
        playlist = _playlist_id(yt, title)
        if playlist:
            yt.playlistItems().insert(part="snippet", body={"snippet": {
                "playlistId": playlist, "resourceId": {"kind": "youtube#video", "videoId": video_id}}}).execute()
    log.info("uploaded %s (private, pending review%s)", video_id, ", recommended" if recommended else "")
    return video_id
