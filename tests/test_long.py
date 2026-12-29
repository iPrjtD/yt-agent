from datetime import UTC, datetime, timedelta

from ytagent import longform
from ytagent.media import widescreen as ws
from ytagent.media.voice import Word
from ytagent.providers.tts import Line, natural_prompt
from ytagent.research import Source
from ytagent.review import next_weekly_slot
from ytagent.script_long import LongChapter, LongScript, describe


def _script(**kw) -> LongScript:
    base = dict(title="t", thumbnail_text="x", opening=["a", "b"], closing=["g"], description="About it.", tags=["x"],
                chapters=[LongChapter(heading=h, paragraphs=[h.lower(), f"{h.lower()}2"]) for h in ("C", "D", "E")],
                sources_used=[1], comment_question="q")
    return LongScript(**{**base, **kw})


def _words(text: str, step: float = 0.5) -> list[Word]:
    return [Word(w, i * step, i * step + 0.4, 0) for i, w in enumerate(text.split())]


def test_replace_line_uses_the_same_numbers_as_lines():
    s = _script()
    assert s.lines() == ["a", "b", "c", "c2", "d", "d2", "e", "e2", "g"]
    s.replace_line(5, "new")
    s.replace_line(3, "")
    assert s.lines() == ["a", "b", "c", "d", "new", "e", "e2", "g"]
    s.replace_line(2, "")  # the only paragraph left in its chapter stays
    assert "c" in s.lines()


def test_cuts_follow_the_spoken_words():
    words = _words("Long ago the river cut a valley here. " + "It rained a lot that year and the river rose. " * 2)
    cuts = ws.cut_points(["Long ago the river", "words never spoken here", "It rained a lot"], words, 20.0)
    assert cuts == [(0.0, 0), (4.0, 2)]
    spans = ws.split_long(cuts, 30.0)
    assert spans[0][0] == 0 and spans[-1][1] == 30.0
    assert all(end - start <= ws.MAX_SHOT_S + 1e-6 for start, end, _ in spans)
    assert all(a[1] == b[0] for a, b in zip(spans, spans[1:], strict=False))


def test_description_has_chapters_and_reports_credits_that_do_not_fit():
    credit = "Photo: Someone, CC BY 4.0, via Wikimedia Commons (https://commons.wikimedia.org/wiki/File:X{}.jpg)"
    text, missing = describe(_script(), [Source("s", "https://a.in", "t")], [credit.format(1)], [(0, "Intro"), (75, "C")], "#x")
    assert "0:00 Intro\n1:15 C" in text and "Someone, CC BY 4.0: File:X1.jpg" in text and not missing
    text, missing = describe(_script(), [], [credit.format(f"{i:060d}") for i in range(80)], [(0, "Intro")], "#x")
    assert len(text.encode()) <= 5000 and missing and text.endswith("#x")


def test_when_a_new_video_is_due():
    now = datetime(2026, 12, 30, tzinfo=UTC)
    assert longform.due(now, None, False, 6) == ""
    assert "waiting" in longform.due(now, None, True, 6)
    assert "already" in longform.due(now, now - timedelta(days=3), False, 6)
    assert longform.due(now, now - timedelta(days=6), False, 6) == ""


def test_weekly_slot_is_the_next_free_sunday():
    wed = datetime(2026, 12, 30, 6, 0, tzinfo=UTC)
    first = next_weekly_slot(wed, "sun", "11:00", "Asia/Kolkata", [])
    assert first == datetime(2027, 1, 3, 5, 30, tzinfo=UTC)
    assert next_weekly_slot(wed, "sun", "11:00", "Asia/Kolkata", [first]) == first + timedelta(days=7)
    assert next_weekly_slot(first, "sun", "11:00", "Asia/Kolkata", []) == first + timedelta(days=7)


def test_natural_prompt_has_no_emotion_tags():
    text = natural_prompt([Line("Narrator", "Hello there.", "shocked")], "a calm narrator")
    assert "Hello there." in text and "shocked" not in text and "[" not in text


def test_srt_times_never_overlap():
    text = ws.srt(_words("One two three. " + "word " * 40))
    assert text.startswith("1\n00:00:00,000 --> ") and "One two three." in text
    stamps = [line.split(" --> ") for line in text.splitlines() if "-->" in line]
    assert all(a[1] <= b[0] for a, b in zip(stamps, stamps[1:], strict=False))


def test_a_short_never_resumes_from_the_weekly_video(tmp_path):
    from ytagent.pipeline import _previous_attempt

    for name in ("0001-dabbawalas", "0002-long-dabbawalas", "0003-dabbawalas"):
        (tmp_path / name).mkdir()
    for name in ("script.json", "brief.json"):
        (tmp_path / "0002-long-dabbawalas" / name).write_text("{}")
    assert _previous_attempt(tmp_path / "0003-dabbawalas") is None
    for name in ("script.json", "brief.json"):
        (tmp_path / "0001-dabbawalas" / name).write_text("{}")
    assert _previous_attempt(tmp_path / "0003-dabbawalas").name == "0001-dabbawalas"


def test_subject_titles_may_be_spelled_differently():
    from ytagent.media.visuals import key_terms, title_names

    keys = key_terms("Dabbawala")
    assert title_names(keys, "File:Dabbawallah bicycle.jpg") and title_names(keys, "File:Mumbai dabbawalas at work.jpg")
    assert not title_names(keys, "File:Tiffin box.jpg")
    assert not title_names(key_terms("Kabir"), "File:Kabira street.jpg")  # short names must match exactly


def test_stock_must_fit_the_story():
    from ytagent.media.visuals import fits_story

    story = "Mumbai's dabbawalas carry lunch by train"
    assert fits_story("street, traffic, Mumbai, India", "busy mumbai street", story, False)
    assert not fits_story("Nha Trang, Vietnam, street, market", "indian street market", story, False)
    assert not fits_story("Golden Temple, Amritsar, India, pilgrimage", "religious pilgrimage india", story, False)
    assert not fits_story("breakfast, camping, cooking, egg", "indian woman cooking meal", story, False)
    assert not fits_story("shipping container, metal, port", "sorting metal containers", story, False)
    assert fits_story("old, ledger, book, paper", "old paper ledger book", story, True)
    assert not fits_story("man, reading, book, paper", "old paper ledger book", story, True)


def test_drawings_and_repeats_are_the_last_resort(monkeypatch):
    from pathlib import Path

    from ytagent.media.visuals import Visual
    from ytagent.script_long import LongShot

    calls, stock, drawn = [], {}, [Path("d.jpg")]

    def best_of(pool, scene, used, credits, bar):
        calls.append("pool")
        for key in pool:
            if key not in used:
                used.add(key)
                return Visual(Path(key), still=True)
        return None

    monkeypatch.setattr(longform, "find_visual", lambda q, *a, **k: calls.append(q) or stock.get(q))
    monkeypatch.setattr(longform, "best_of", best_of)
    monkeypatch.setattr(longform, "generate", lambda *a: calls.append("drawn") or drawn[0])
    shot = LongShot(words="w", query="q", scene="s", subject="", label="", backup="b")

    def pick(pool, used, shown):
        return longform._picture(shot, 5, used, [], "Dabbawala", pool, "story", shown)

    assert pick([], set(), [])[0].path == Path("d.jpg")
    assert calls == ["q", "b", "pool", "drawn"]
    drawn[0] = None
    keys = [f"k{i}" for i in range(7)]
    assert pick(keys, set(keys), list(keys))[0].path == Path("k0")  # the photo shown longest ago
    assert pick(keys[:5], set(keys[:5]), keys[:5])[0] is None         # all shown too recently
    stock["b"] = Visual(Path("clip.mp4"), still=False)
    assert pick([], set(), [])[0].path == Path("clip.mp4")
