"""Weekly long video script: research plan -> deeper brief -> chaptered script -> fact check -> shot list."""

from __future__ import annotations

import logging
import re

import httpx
from pydantic import BaseModel, Field

from ytagent.config import ROOT, get_settings
from ytagent.providers import llm
from ytagent.research import Brief, Source, build_brief, wikipedia_article
from ytagent.script import FactCheck, Issue, Shot
from ytagent.trends.base import USER_AGENT

log = logging.getLogger(__name__)

MIN_SOURCES, MIN_RESEARCH_CHARS = 3, 6000
CHARS_PER_SOURCE = 7000
WORDS_PER_SHOT = 14


class NotEnoughResearch(RuntimeError):
    """Too little sourced material for a long video about this topic: take another topic."""


class ResearchPlan(BaseModel):
    subject: str = Field(description="the main person, place, dish or thing, exactly as its Wikipedia article is named")
    queries: list[str] = Field(description="4 different web searches that together cover the whole story")


class LongChapter(BaseModel):
    heading: str
    paragraphs: list[str] = Field(min_length=1)


class LongScript(BaseModel):
    title: str = Field(max_length=100)
    thumbnail_text: str
    opening: list[str] = Field(min_length=1)
    chapters: list[LongChapter] = Field(min_length=3, max_length=8)
    closing: list[str] = Field(min_length=1)
    description: str
    tags: list[str]
    sources_used: list[int] = Field(default_factory=list)
    comment_question: str

    def parts(self) -> list[tuple[str, list[str]]]:
        """(heading, paragraphs) in spoken order; the opening and closing have no heading."""
        return [("", self.opening), *((c.heading, c.paragraphs) for c in self.chapters), ("", self.closing)]

    def lines(self) -> list[str]:
        return [p for _, paragraphs in self.parts() for p in paragraphs]

    def word_count(self) -> int:
        return sum(len(p.split()) for p in self.lines())

    def replace_line(self, index: int, text: str) -> None:
        """Replace paragraph `index` as numbered by lines(); an empty text removes it unless it is the last one."""
        for _, paragraphs in self.parts():
            if index < len(paragraphs):
                if text.strip():
                    paragraphs[index] = text.strip()
                elif len(paragraphs) > 1:
                    del paragraphs[index]
                return
            index -= len(paragraphs)


class LongShot(Shot):
    label: str = Field(description="short on-screen fact, max 5 words, or empty")
    anywhere: bool = Field(default=False, description="true only for a close-up of an object or nature, no people, "
                                                      "that looks the same in any country")
    backup: str = Field(default="", description="broader stock search used when the first finds nothing")


class ShotList(BaseModel):
    shots: list[LongShot] = Field(min_length=1)


class LineFix(BaseModel):
    line: int
    text: str = Field(description="the corrected paragraph; empty to remove it")


class LineFixes(BaseModel):
    fixes: list[LineFix]


def build_long_brief(topic: str, context_urls: list[str] | None = None) -> tuple[Brief, str]:
    """Full Wikipedia article plus several web articles. Returns the brief and the main subject's name."""
    plan = llm.complete_json("writer", [{"role": "user", "content": (
        f"I am researching a documentary video about: {topic}\nName its main subject and give 4 web searches that "
        "together cover the background, the people involved, how it happened or works, and what is known today.")}],
        ResearchPlan)
    brief = Brief(topic=topic)
    with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=20, follow_redirects=True) as client:
        try:
            article = wikipedia_article(client, plan.subject)
            if article:
                brief.sources.append(article)
        except httpx.HTTPError as exc:
            log.info("wikipedia lookup failed: %s", exc)
    seen = {s.url for s in brief.sources}
    for n, query in enumerate(plan.queries[:4]):
        for source in build_brief(query, context_urls if n == 0 else None, want=2).sources:
            if source.url not in seen:
                seen.add(source.url)
                brief.sources.append(source)
    chars = sum(len(s.text[:CHARS_PER_SOURCE]) for s in brief.sources)
    log.info("long brief for %r (%s): %d sources, %d characters", topic, plan.subject, len(brief.sources), chars)
    if len(brief.sources) < MIN_SOURCES or chars < MIN_RESEARCH_CHARS:
        raise NotEnoughResearch(f"only {len(brief.sources)} sources ({chars} characters) for {topic!r}")
    return brief, plan.subject


def write_long(brief: Brief, short_hook: str = "", note: str = "") -> LongScript:
    settings = get_settings()
    cfg = settings.long_video
    prompt = (ROOT / "prompts" / "long_script.md").read_text(encoding="utf-8").format(
        channel=settings.channel.name, topic=brief.topic, research=brief.as_prompt(CHARS_PER_SOURCE),
        theme=f"Series theme: {settings.theme.focus}" if settings.theme_name else "",
        short_note=f"It expands a Short that did well. The Short opened with: {short_hook}" if short_hook else "",
        host_note=("The host's own view, to weave in naturally as the narrator's opinion (keep its meaning, "
                   "say \"I\"):\n"
                   f"{note}\n" if note else ""),
        min_words=cfg.min_words, max_words=cfg.max_words, min_minutes=6, max_minutes=10,
        min_chapters=cfg.min_chapters, max_chapters=cfg.max_chapters)
    messages = [{"role": "user", "content": prompt}]
    script = llm.complete_json("writer", messages, LongScript, temperature=0.7)
    for _ in range(2):
        words = script.word_count()
        if words >= cfg.min_words * 0.9:
            break
        log.info("long script has %d words; asking for more", words)
        longer = llm.complete_json("writer", [
            *messages, {"role": "assistant", "content": script.model_dump_json()},
            {"role": "user", "content": f"That is only {words} spoken words; it must have "
             f"{cfg.min_words}-{cfg.max_words}. Expand every chapter with more real detail from "
             "the research. Same JSON format."}], LongScript)
        script = max(script, longer, key=LongScript.word_count)
    return script


def _issues(script: LongScript, brief: Brief, note: str) -> list[Issue]:
    lines = script.lines()
    numbered = "\n".join(f"{i}: {line}" for i, line in enumerate(lines))
    own = f"\n\nThe host's own opinion, which is allowed: {note}" if note else ""
    prompt = (f"Research:\n{brief.as_prompt(CHARS_PER_SOURCE)}{own}\n\nScript paragraphs:\n{numbered}\n\n"
              "List every paragraph that states a fact, number, date, name, quote or scene the research does NOT "
              "support, or that exaggerates it. Say exactly what is wrong. Opinions, questions and general remarks are "
              "fine. List only real errors: leave out a paragraph if you conclude it is supported, or if "
              "the script itself "
              "already corrects the claim. Also list figures that contradict each other. Return an empty list if "
              "everything is supported.")
    found = llm.complete_json("writer", [{"role": "user", "content": prompt}], FactCheck).issues
    return [i for i in found if 0 <= i.line < len(lines)]


def fact_check_long(script: LongScript, brief: Brief, note: str = "", rounds: int = 2) -> tuple[LongScript, list[str]]:
    """Correct unsupported paragraphs, then check again. Returns the script and what still needs a human look."""
    issues = _issues(script, brief, note)
    for _ in range(rounds):
        if not issues:
            return script, []
        log.info("long fact check: %d issue(s): %s", len(issues), "; ".join(f"{i.line}: {i.problem}" for i in issues))
        lines = script.lines()
        listed = "\n\n".join(f"Paragraph {i.line}: {lines[i.line]}\nProblem: {i.problem}" for i in issues)
        request = (
            f"Research:\n{brief.as_prompt(CHARS_PER_SOURCE)}\n\nThese paragraphs of a spoken script have problems:\n\n"
            f"{listed}\n\nRewrite each one so every claim is supported by the research, keeping its length, plain "
            "spoken style and role in the story. If nothing in it can be supported, return an empty text.")
        fixes = llm.complete_json("writer", [{"role": "user", "content": request}], LineFixes).fixes
        wanted = {i.line for i in issues}
        for fix in sorted(fixes, key=lambda f: -f.line):  # last first: removing one must not shift the others
            if fix.line in wanted:
                script.replace_line(fix.line, fix.text)
        issues = _issues(script, brief, note)
    lines = script.lines()
    return script, [f"\"{lines[i.line][:140]}\": {i.problem}" for i in issues]


def plan_shots(title: str, subject: str, paragraphs: list[str]) -> list[LongShot]:
    text = "\n".join(paragraphs)
    prompt = (ROOT / "prompts" / "long_shots.md").read_text(encoding="utf-8").format(
        title=title, subject=subject, text=text, count=max(2, round(len(text.split()) / WORDS_PER_SHOT)))
    return llm.complete_json("writer", [{"role": "user", "content": prompt}], ShotList).shots


def _short_credit(credit: str) -> str:
    """"Photo: A, CC BY 4.0, via Wikimedia Commons (https://commons.../File:X.jpg)" -> "A, CC BY 4.0: File:X.jpg"."""
    m = re.match(r"(?:Photo|Footage): (.*), via Wikimedia Commons "
                 r"\(https://commons\.wikimedia\.org/wiki/(.*)\)$", credit)
    return f"{m.group(1)[:60]}: {m.group(2)}" if m else credit


def describe(script: LongScript, sources: list[Source], credits: list[str], chapters: list[tuple[float, str]],
             hashtags: str) -> tuple[str, list[str]]:
    """Video description with YouTube chapters (the first must be 0:00), sources and credits, plus the credits that
    did not fit in YouTube's 5,000 characters (the licences require them, so they must be added elsewhere)."""
    used = [sources[i - 1] for i in script.sources_used if 0 < i <= len(sources)] or sources
    body = re.split(r"\n\s*Sources?:", script.description)[0].strip()
    stamps = [f"{int(at) // 60}:{int(at) % 60:02d} {name}" for at, name in chapters]
    text = "\n".join([body, "", "Chapters:", *stamps, "", "Sources:", *(f"- {s.url}" for s in used)])
    tail = f"\n\n{hashtags}"
    missing = []
    unique = list(dict.fromkeys(credits))
    if unique:
        text += "\n\nPictures from Wikimedia Commons (commons.wikimedia.org/wiki/...):"
    for credit in unique:
        line = f"\n- {_short_credit(credit)}"
        if len((text + line + tail).encode("utf-8")) > 4950:
            missing.append(credit)
        else:
            text += line
    return (text + tail).replace("<", "(").replace(">", ")"), missing
