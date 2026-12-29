"""Configuration: secrets from .env, behaviour from config/settings.yaml."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]


class Env(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore")

    database_url: str = "postgresql+psycopg://ytagent:change-me@127.0.0.1:5432/ytagent"
    ollama_api_base: str = "http://127.0.0.1:11434"
    searxng_url: str = "http://127.0.0.1:8888"
    # Full path when ffmpeg is not on PATH (MoviePy reads the same FFMPEG_BINARY variable).
    ffmpeg_binary: str = "ffmpeg"
    youtube_api_key: str = ""
    youtube_client_secrets: str = "secrets/youtube_client_secret.json"
    pexels_api_key: str = ""
    gemini_api_key: str = ""
    cloudflare_account_id: str = ""
    cloudflare_api_token: str = ""
    pixabay_api_key: str = ""
    ntfy_topic: str = ""


class ChannelCfg(BaseModel):
    name: str = "TBD"
    tagline: str = ""
    handle: str = ""
    youtube_channel_id: str = ""
    language: str = "en"
    geo: str = "IN"
    niches: list[str] = Field(default_factory=list)
    blocked_topics: list[str] = Field(default_factory=list)


class LlmCfg(BaseModel):
    fast: str
    writer: str
    # Tried in order when a role's model fails (rate limit, overload, outage, missing key).
    fallbacks: dict[str, list[str]] = Field(default_factory=dict)
    embed: str
    embed_dims: int = 1024
    timeout_s: int = 600
    hosted_timeout_s: int = 120


class ThemeCfg(BaseModel):
    """One focused series. While enabled it overrides the general mix (niches, idea categories, people, format
    shares, idea sources); the general settings stay in the file and return when it is disabled."""

    enabled: bool = False
    name: str = ""                  # saved on topics and Shorts, so caps and learning count only this series
    focus: str = ""                 # what every Short must be about (idea, scoring and script prompts)
    niches: list[str] = Field(default_factory=list)
    categories: list[str] = Field(default_factory=list)
    people_groups: list[str] = Field(default_factory=list)
    formats: dict[str, float] = Field(default_factory=dict)
    sources: list[str] = Field(default_factory=list)


class ScoringCfg(BaseModel):
    w_traffic: float = 0.30
    w_corroboration: float = 0.25
    w_freshness: float = 0.15
    w_llm_fit: float = 0.30
    freshness_half_life_h: float = 18


class TrendsCfg(BaseModel):
    sources: dict[str, dict[str, Any]] = Field(default_factory=dict)
    scoring: ScoringCfg = Field(default_factory=ScoringCfg)
    keep_days: int = 14


class PathsCfg(BaseModel):
    data_dir: str = "data"


class VoiceCfg(BaseModel):
    host_voice: str = "Puck"
    host_style: str = "the channel's cheerful, curious cartoon bee host"
    require_host_voice: bool = True
    language_code: str = ""         # accent, e.g. "en-IN" (Indian English); "" = the voice's default
    delivery: str = "expressive"    # natural: plain even narration | expressive: an emotion per line + quips
    gemini_tts_models: list[str] = Field(default_factory=list)
    tts_plain_models: list[str] = Field(default_factory=list)
    engine: str = "kokoro"
    voice: str = "af_heart"
    speed: float = 1.08
    line_gap_s: float = 0.16


class CaptionsCfg(BaseModel):
    whisper_model: str = "base.en"


class VideoCfg(BaseModel):
    width: int = 1080
    height: int = 1920
    fps: int = 30
    target_seconds: int = 31        # narration is nudged (max 8% faster) towards this
    max_short_seconds: int = 90     # QA limit (YouTube Shorts allow up to 3 minutes)


class VisualsCfg(BaseModel):
    min_match: float = 0.25          # CLIP bar for real footage (clear matches score ~0.27-0.31)
    ai_style: str = ("vibrant 3D claymation stop-motion style, soft warm studio lighting, playful, cinematic "
                     "composition, highly detailed, vertical 9:16, no text, no letters, no watermark")
    ai_daily_cap: int = 120          # stay inside Cloudflare's free daily allocation


class AutopilotCfg(BaseModel):
    ideas_every_hours: int = 3
    produce_every_hours: int = 1    # one Short per run while the PC is on
    produce_start: str = "00:30"    # first run of the day; offset from ideas (:15) and review (:05)
    keep_video_days: int = 7        # then delete final.mp4/voice.wav of finished Shorts (they live on YouTube)
    cleanup_at: str = "05:30"
    score_limit: int = 12
    max_drafts_per_day: int = 0     # 0 = no limit
    max_pending_review: int = 0     # skip production while this many Shorts wait for review; 0 = no limit
    require_gemini_writer: bool = True


class LongVideoCfg(BaseModel):
    """The weekly widescreen video (see longform.py)."""

    enabled: bool = False
    check_at: str = "14:00"         # daily check: continue an unfinished video, or start one when it is due
    every_days: int = 6
    min_words: int = 1200           # the natural voice speaks ~2.5 words/s: about 8-10 minutes
    max_words: int = 1500
    min_chapters: int = 5
    max_chapters: int = 6
    min_minutes: float = 5.0        # QA limits
    max_minutes: float = 12.0
    ai_style: str = ("quiet hand-painted gouache illustration, muted natural colours, visible brush strokes, authentic "
                     "Indian setting and people, wide documentary composition, no text, no letters, no watermark")
    max_attempts: int = 6           # runs (days) before an unfinished video is given up
    publish_day: str = "sun"
    publish_time: str = "11:00"
    hashtags: str = "#buzzbee #india"


class PublishingCfg(BaseModel):
    mode: str = "manual"
    contains_synthetic_media: bool = False
    publish_mode: str = "slot"       # slot: schedule approved Shorts for the next slot | now: publish at once
    slots: list[str] = Field(default_factory=lambda: ["13:00", "19:30"])
    timezone: str = "Asia/Kolkata"
    min_gap_hours: float = 4.0
    auto_publish: bool = False       # Shorts go public without approval: the day's best checked draft, one a day
    auto_min_score: int = 70         # quality score a Short needs for that


class FormatCfg(BaseModel):
    share: float
    voice: str
    speed: float = 1.05
    music: str = ""
    gemini_voice: str = "Puck"
    style: str = "a friendly, engaging host"


class Settings(BaseModel):
    channel: ChannelCfg
    theme: ThemeCfg = Field(default_factory=ThemeCfg)
    llm: LlmCfg
    formats: dict[str, FormatCfg] = Field(default_factory=dict)
    trends: TrendsCfg
    voice: VoiceCfg = Field(default_factory=VoiceCfg)
    captions: CaptionsCfg = Field(default_factory=CaptionsCfg)
    video: VideoCfg = Field(default_factory=VideoCfg)
    publishing: PublishingCfg = Field(default_factory=PublishingCfg)
    autopilot: AutopilotCfg = Field(default_factory=AutopilotCfg)
    long_video: LongVideoCfg = Field(default_factory=LongVideoCfg)
    visuals: VisualsCfg = Field(default_factory=VisualsCfg)
    paths: PathsCfg = Field(default_factory=PathsCfg)
    env: Env = Field(default_factory=Env)

    @property
    def theme_name(self) -> str:
        """Name of the active theme, "" for the general mix."""
        return self.theme.name if self.theme.enabled else ""

    @property
    def data_dir(self) -> Path:
        path = ROOT / self.paths.data_dir
        path.mkdir(parents=True, exist_ok=True)
        return path


def apply_theme(settings: Settings) -> Settings:
    """Narrow the general settings to the active theme."""
    theme = settings.theme
    if not theme.enabled:
        return settings
    unknown = set(theme.formats) - set(settings.formats)
    if not theme.name or not theme.focus or not theme.formats or unknown:
        raise ValueError(f"theme needs name, focus and formats defined under `formats:` (unknown: {unknown})")
    settings.channel.niches = theme.niches or settings.channel.niches
    for name, fmt in settings.formats.items():
        fmt.share = theme.formats.get(name, 0.0)
    sources = settings.trends.sources
    if theme.sources:
        for name, cfg in sources.items():
            cfg["enabled"] = name in theme.sources
    if theme.categories and "evergreen" in sources:
        sources["evergreen"]["categories"] = theme.categories
    people = sources.get("motivation", {}).get("people")
    if theme.people_groups and isinstance(people, dict):
        sources["motivation"]["people"] = {g: people[g] for g in theme.people_groups}
    return settings


def load_settings(path: Path | None = None) -> Settings:
    raw = yaml.safe_load((path or ROOT / "config" / "settings.yaml").read_text(encoding="utf-8"))
    return apply_theme(Settings(**raw))


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return load_settings()
