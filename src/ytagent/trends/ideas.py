"""Evergreen idea sources: Wikipedia "Did you know", LLM-proposed ideas, motivation from great people.

They produce TrendItems like the trend sources, so ideas flow through the same merge + scoring pipeline.
"""

from __future__ import annotations

import html
import random
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import zip_longest
from typing import Literal

import httpx
from pydantic import BaseModel, Field

from ytagent.providers import llm
from ytagent.trends.base import TrendItem, topic_key

MOTIVATION_THEMES = ["failure", "hard work", "dreams", "fear", "learning", "patience", "success", "discipline",
                     "self-belief", "time"]


def parse_dyk(page_html: str) -> list[TrendItem]:
    items = []
    for li in re.findall(r"<li>(.*?)</li>", page_html, re.S):
        text = html.unescape(re.sub(r"<[^>]+>", "", li)).strip()
        if not text.startswith("... that"):
            continue
        fact = re.sub(r"\s*\((pictured|illustrated)\)", "", text[len("... that "):]).rstrip("?").strip()
        link = re.search(r'<b><a href="/wiki/([^"#]+)"', li) or re.search(r'<a href="/wiki/([^"#:]+)"', li)
        url = f"https://en.wikipedia.org/wiki/{link.group(1)}" if link else None
        items.append(TrendItem(source="wikipedia_dyk", external_id=topic_key(fact), title=f"Did you know: {fact}",
                               url=url, strength=0.55, context="format hint: facts or funny",
                               raw={"fact": fact}))
    return items


@dataclass
class WikipediaDYK:
    name: str = "wikipedia_dyk"

    def fetch(self, client: httpx.Client) -> list[TrendItem]:
        resp = client.get("https://en.wikipedia.org/w/api.php", params={
            "action": "parse", "page": "Template:Did_you_know", "prop": "text",
            "format": "json", "formatversion": 2})
        resp.raise_for_status()
        return parse_dyk(resp.json()["parse"]["text"])


class Idea(BaseModel):
    title: str = Field(description="the specific surprising fact, question or story, max 12 words")
    format: Literal["facts", "funny", "story", "money", "world"]


class IdeaList(BaseModel):
    ideas: list[Idea]


@dataclass
class EvergreenIdeas:
    categories: list[str]
    per_run: int = 8
    name: str = "evergreen"
    theme: str = ""
    focus: str = ""
    formats: list[str] = field(default_factory=list)

    def fetch(self, client: httpx.Client) -> list[TrendItem]:
        rng = random.Random(datetime.now(UTC).strftime("%Y%m%d%H"))
        picked = rng.sample(self.categories, k=min(3, len(self.categories)))
        prompt = (
            f"Suggest {self.per_run} ideas for viral YouTube Shorts in these categories: {', '.join(picked)}.\n"
            "Each idea must be ONE specific, surprising and TRUE thing that can be verified on Wikipedia or a "
            "reputable site (e.g. 'Octopuses have three hearts and blue blood', 'The man who survived two "
            "atomic bombs'). Mix formats: 'facts' (mind-blowing facts), 'funny' (funny or weird facts), "
            "'story' (a short true story), 'money' (prices, everyday economics, how brands make money; no investment "
            "advice), 'world' (surprising countries, cities, regional foods, natural wonders, travel "
            "destinations). History and famous people fit 'facts' or 'story'. Avoid politics, current wars, "
            "tragedies, medical advice and anything you are unsure "
            "is true. No generic topics like 'facts about space'.")
        if self.focus:
            prompt += (f"\n\nTHEME, stricter than everything above: {self.focus}\nEvery idea must clearly fit this "
                       "theme and name the specific person, place, dish or thing. Prefer lesser-known stories over "
                       f"ones everybody has heard. Use only these formats: {', '.join(self.formats)}.")
        # One call per run, and idea quality drives everything downstream: use the writer model.
        ideas = llm.complete_json("writer", [{"role": "user", "content": prompt}], IdeaList).ideas
        return [TrendItem(source="evergreen", external_id=topic_key(i.title), title=i.title, strength=0.6,
                          context=f"format hint: {i.format}",
                          raw={"format": i.format, "theme": self.theme})
                for i in ideas[: self.per_run]]


@dataclass
class Motivation:
    # A plain list, or lists by group (settings.yaml): then each run takes people from different groups.
    people: list[str] | dict[str, list[str]] = field(default_factory=list)
    per_run: int = 2
    name: str = "motivation"
    theme: str = ""

    def pick(self, rng: random.Random) -> list[str]:
        groups = list(self.people.values()) if isinstance(self.people, dict) else [self.people]
        shuffled = [rng.sample(g, k=len(g)) for g in rng.sample(groups, k=len(groups))]
        # Round-robin: one person from every group before a second from any.
        rounds = [p for row in zip_longest(*shuffled) for p in row if p is not None]
        return rounds[: self.per_run]

    def fetch(self, client: httpx.Client) -> list[TrendItem]:
        rng = random.Random(datetime.now(UTC).strftime("%Y%m%d"))
        items = []
        for person in self.pick(rng):
            theme = rng.choice(MOTIVATION_THEMES)
            title = f"{person} on {theme}"
            items.append(TrendItem(source="motivation", external_id=topic_key(title), title=title, strength=0.65,
                                   context=f"format hint: motivation; person: {person}; theme: {theme}",
                                   raw={"person": person, "about": theme, "theme": self.theme}))
        return items
