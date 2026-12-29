"""Topic score (0-100) = weighted heuristic signals + LLM judgement of fit and ad-safety."""

from __future__ import annotations

import logging
import re
from datetime import timedelta
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from ytagent.config import ROOT, Settings
from ytagent.models import Topic, TrendSignal, utcnow
from ytagent.providers import llm

log = logging.getLogger(__name__)

SIGNAL_WINDOW = timedelta(hours=48)
IDEA_SOURCES = {"wikipedia_dyk", "evergreen", "motivation"}


class TopicAssessment(BaseModel):
    summary: str
    category: str = Field(description="one or two words, e.g. tech, sports, entertainment, finance")
    niche_fit: int = Field(ge=0, le=10)
    ad_safety: int = Field(ge=0, le=10)
    sensitive: bool
    blocked: bool
    evergreen: bool
    on_theme: bool = Field(description="true only if the idea clearly fits the channel theme")
    content_format: Literal["facts", "funny", "motivation", "story", "trending", "money", "world"]
    best_format: Literal["short", "long", "both"]
    angle: str


_FORMATS = {"facts", "funny", "motivation", "story", "trending", "money", "world"}


def _hint_format(topic: Topic) -> str:
    """Format hinted by the idea source ("format hint: motivation"), else facts."""
    for sig in topic.signals:
        m = re.search(r"format hint: (\w+)", sig.raw.get("context", ""))
        if m and m.group(1) in _FORMATS:
            return m.group(1)
    return "facts"


def _stored(topic: Topic, theme: str = "") -> TopicAssessment | None:
    """The saved assessment; older ones without content_format get it from the source hint."""
    if not topic.llm or (theme and topic.llm.get("theme") != theme):
        return None  # judged for another theme (or none): judge again
    data = {k: v for k, v in topic.llm.items() if v is not None}
    data.setdefault("content_format", _hint_format(topic))
    data.setdefault("on_theme", True)
    if "content_format" not in topic.llm or topic.llm["content_format"] is None:
        topic.llm = {**topic.llm, "content_format": data["content_format"]}
    return TopicAssessment(**data)


def heuristic(signals: list[TrendSignal], first_seen_hours: float, half_life_h: float) -> dict[str, float]:
    latest: dict[str, TrendSignal] = {}
    for sig in sorted(signals, key=lambda x: x.observed_at):
        latest[sig.source] = sig
    traffic = max((s.strength for s in latest.values()), default=0.0)
    sources = len(latest)
    max_related = max((s.related for s in latest.values()), default=0)
    corroboration = 0.7 * min(1.0, (sources - 1) / 3) + 0.3 * min(1.0, max_related / 8)
    freshness = 0.5 ** (first_seen_hours / half_life_h)
    return {"traffic": round(traffic, 4), "corroboration": round(corroboration, 4),
            "freshness": round(freshness, 4), "sources": sources}


def combine(h: dict[str, float], assessment: TopicAssessment | None, settings: Settings) -> float:
    w = settings.trends.scoring
    if assessment is not None and (assessment.blocked or assessment.sensitive):
        return 0.0
    # Until the LLM has looked at a topic, assume an average fit so it can still rank for assessment.
    fit = 0.5 if assessment is None else (assessment.niche_fit / 10) * (assessment.ad_safety / 10)
    total = (w.w_traffic * h["traffic"] + w.w_corroboration * h["corroboration"]
             + w.w_freshness * h["freshness"] + w.w_llm_fit * fit)
    weights = w.w_traffic + w.w_corroboration + w.w_freshness + w.w_llm_fit
    return round(100 * total / weights, 2)


# News, weather, policy, releases and celebrity updates flopped on the channel (0-40 views each).
NEWS_WORDS = re.compile(
    r"\b(weather|alert|forecast|mandates?|election|poll|minister|government|court|verdict|policy|breaking|"
    r"announce[sd]?|launch(es|ed)?|released?|trailer|teaser|mv|music video|single|album|season \d+|episode|"
    r"match|vs\.?|score|live|today|tonight|this week|update|news|dies|death|arrested|scandal)\b", re.I)
MIN_NICHE_FIT = 6


def newsy(title: str, assessment: TopicAssessment, from_trends: bool) -> bool:
    """Trend-sourced topics must be evergreen, fit the channel well and not read like news."""
    if not from_trends:
        return assessment.niche_fit < MIN_NICHE_FIT - 2
    return (not assessment.evergreen or assessment.niche_fit < MIN_NICHE_FIT
            or bool(NEWS_WORDS.search(title)))


def assess(topic: Topic, signals: list[TrendSignal], settings: Settings) -> TopicAssessment:
    ch = settings.channel
    channel_desc = "; ".join(ch.niches) if ch.niches else "broad entertainment and information"
    context = " | ".join(dict.fromkeys(s.raw.get("context", "") for s in signals if s.raw.get("context")))
    prompt = (ROOT / "prompts" / "topic_assess.md").read_text(encoding="utf-8").format(
        channel_desc=channel_desc, geo=ch.geo, language=ch.language,
        blocked="; ".join(ch.blocked_topics) or "nothing listed",
        theme=settings.theme.focus if settings.theme_name else "no special theme: any idea that suits the channel",
        title=topic.title,
        signals=", ".join(f"{s.source} strength {s.strength:.2f}" for s in signals[-6:]),
        context=context[:1500] or "none",
    )
    result = llm.complete_json("fast", [{"role": "user", "content": prompt}], TopicAssessment)
    enabled = [f for f, c in settings.formats.items() if c.share > 0]
    if settings.theme_name and result.content_format not in enabled:  # else the topic could never be picked
        hint = _hint_format(topic)
        result.content_format = hint if hint in enabled else enabled[0]
    return result


def in_theme(signals: list[TrendSignal], theme: str) -> bool:
    """Was this topic proposed for the active theme? Everything counts when no theme is active."""
    return not theme or any(sig.raw.get("theme") == theme for sig in signals)


def score_topics(s: Session, settings: Settings, llm_limit: int = 20) -> dict[str, int]:
    """Recompute heuristics for all live topics; ask the LLM about the best unassessed ones."""
    now = utcnow()
    topics = s.scalars(
        select(Topic).where(Topic.status.in_(["new", "scored"])).options(selectinload(Topic.signals))
    ).all()
    theme = settings.theme_name
    topics = [t for t in topics if in_theme(t.signals, theme)]  # leave the general backlog untouched
    ranked = []
    for topic in topics:
        recent = [x for x in topic.signals if x.observed_at >= now - SIGNAL_WINDOW] or topic.signals
        hours = (now - topic.first_seen_at).total_seconds() / 3600
        h = heuristic(recent, hours, settings.trends.scoring.freshness_half_life_h)
        assessment = _stored(topic, theme)
        ranked.append((combine(h, assessment, settings), topic, recent, h))

    assessed = rejected = 0
    # Evergreen ideas first (the channel's core content), then everything else by provisional score.
    ranked.sort(key=lambda r: (any(sig.source in IDEA_SOURCES for sig in r[2]), r[0]), reverse=True)
    for provisional, topic, recent, h in ranked:
        assessment = _stored(topic, theme)
        if assessment is None and assessed < llm_limit:
            try:
                assessment = assess(topic, recent, settings)
                topic.llm = {**assessment.model_dump(), "theme": theme}
                topic.summary = assessment.summary
                assessed += 1
            except Exception as exc:
                log.warning("assessment failed for %r: %s", topic.title, exc)
        topic.score = combine(h, assessment, settings) if assessment else provisional
        topic.score_breakdown = {**h, "llm_fit": None if assessment is None else
                                 round(assessment.niche_fit * assessment.ad_safety / 100, 3)}
        if assessment is None:
            continue
        from_trends = not any(sig.source in IDEA_SOURCES for sig in recent)
        off_theme = bool(theme) and not assessment.on_theme
        if off_theme or assessment.blocked or assessment.sensitive or newsy(topic.title, assessment, from_trends):
            topic.status = "rejected"
            rejected += 1
        else:
            topic.status = "scored"
    return {"topics": len(ranked), "assessed": assessed, "rejected": rejected}
