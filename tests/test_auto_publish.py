"""Automatic publishing: one checked Short of the series a day, everything else waits for approval."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from ytagent import review
from ytagent.config import get_settings

TZ = "Asia/Kolkata"


def at(hhmm: str, day: int = 30) -> datetime:  # IST
    return datetime.fromisoformat(f"2026-12-{day}T{hhmm}:00+05:30").astimezone(UTC)


def short(yid: str, score: int = 80, **changes) -> SimpleNamespace:
    meta = {"theme": "india-stories", "facts_checked": True, "problems": [], "quality": {"score": score}}
    meta |= changes.pop("meta", {})
    base = {"youtube_id": yid, "format": "short", "status": "pending_review", "title": yid, "publish_at": None,
            "created_at": at("13:40"), "meta": meta, "script": {"pillar": "story"}}
    return SimpleNamespace(**(base | changes))


def test_time_of_the_automatic_short():
    assert review.auto_time(at("18:00"), "19:00", [], TZ) is None             # too early to choose
    assert review.auto_time(at("18:20"), "19:00", [], TZ) == at("19:00")
    assert review.auto_time(at("18:50"), "19:00", [], TZ) == at("18:50")      # too late to schedule: at once
    assert review.auto_time(at("21:30"), "19:00", [], TZ) == at("21:30")      # the PC was off at 19:00
    assert review.auto_time(at("21:30"), "19:00", [at("19:00")], TZ) is None  # one a day
    assert review.auto_time(at("18:20"), "19:00", [at("21:30", 29)], TZ) == at("19:00")


def test_only_checked_new_shorts_of_the_series_qualify():
    bad = [short("score", 60), short("facts", meta={"facts_checked": False}), short("qa", meta={"problems": ["x"]}),
           short("old", created_at=at("13:40", 20)), short("theme", meta={"theme": ""}), short("long", format="long"),
           short("rejected"), short("public"), short("done", status="published")]
    backlog = short("backlog", 99)
    del backlog.meta["theme"], backlog.meta["facts_checked"]
    rows = [*bad, backlog]
    statuses = {r.youtube_id: {"privacyStatus": "private"} for r in rows} | {"public": {"privacyStatus": "public"}}

    def pick(rows, theme="india-stories"):
        return review.auto_pick(rows, statuses, {"rejected"}, theme, 70, at("18:20"))

    assert pick(rows) is None
    a, b = short("a", 75), short("b", 85)
    statuses |= {"a": {"privacyStatus": "private"}, "b": {"privacyStatus": "private"}}
    assert pick([*rows, a, b]) is b
    assert pick([a, b], theme="") is None


def test_leftover_drafts_do_not_stop_production(monkeypatch):
    from ytagent import autopilot

    now = datetime.now(UTC)
    rows = [SimpleNamespace(created_at=now - timedelta(days=d), status="pending_review") for d in (1, 2, 5, 9)]

    @contextmanager
    def session():
        yield SimpleNamespace(execute=lambda q: SimpleNamespace(all=lambda: rows))

    monkeypatch.setattr("ytagent.db.session_scope", session)
    for auto, waiting in ((True, 2), (False, 4)):
        monkeypatch.setattr(get_settings().publishing, "auto_publish", auto)
        assert autopilot._draft_counts("india-stories")[1] == waiting


@pytest.mark.parametrize(("issues", "theme", "good", "ok"), [
    ([], True, True, True), (["x"], True, True, False), ([], False, True, False), ([], True, False, False)])
def test_final_check_needs_facts_theme_and_a_story(monkeypatch, issues, theme, good, ok):
    from ytagent import pipeline
    from ytagent.script import SeriesCheck

    problems = [SimpleNamespace(line=0, problem=x) for x in issues]
    monkeypatch.setattr(pipeline, "unsupported", lambda *a: problems)
    monkeypatch.setattr(pipeline, "fits_series", lambda *a: SeriesCheck(
        reason="r", about_theme=theme, worth_watching=good))
    assert pipeline._facts_hold(None, SimpleNamespace(sources=["s"])) is ok
    assert not pipeline._facts_hold(None, SimpleNamespace(sources=[]))


def test_footage_of_another_country_is_refused():
    from ytagent.media.visuals import fits_story

    story = "The bronze statues of ancient India"
    assert not fits_story("statue, sculpture, bronze, Copenhagen, Denmark", "bronze statue close up", story, True)
    assert fits_story("statue, sculpture, bronze", "bronze statue close up", story, True)


class FakeYouTube:
    """Just enough of the Data API: playlists with items, video status and updates."""

    def __init__(self, lists, statuses):
        self.lists, self.statuses, self.updates = lists, statuses, []

    def _call(self, result):
        return SimpleNamespace(execute=lambda: result)

    def playlists(self):
        return SimpleNamespace(list=lambda **k: self._call(
            {"items": [{"id": n, "snippet": {"title": n}} for n in self.lists]}))

    def playlistItems(self):  # noqa: N802
        def items(playlistId, **k):  # noqa: N803
            return self._call({"items": [{"id": f"{playlistId}/{v}", "contentDetails": {"videoId": v},
                                          "snippet": {"title": v}} for v in self.lists[playlistId]]})

        def delete(id):
            name, vid = id.split("/")
            self.lists[name].remove(vid)
            return self._call({})
        return SimpleNamespace(list=items, delete=delete, insert=lambda **k: self._call({}))

    def videos(self):
        def update(part, body):
            self.updates.append(body)
            return self._call({})
        return SimpleNamespace(
            list=lambda part, id: self._call({"items": [{"id": v, "status": dict(self.statuses[v])}
                                                        for v in id.split(",")]}), update=update)


@pytest.fixture
def run(monkeypatch):
    def go(rows, now, lists, statuses, auto=True):
        yt = FakeYouTube(lists, statuses)

        @contextmanager
        def session():
            yield SimpleNamespace(scalars=lambda q: rows, commit=lambda: None)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now

        monkeypatch.setattr("ytagent.db.session_scope", session)
        monkeypatch.setattr(review, "data_api", lambda: yt)
        monkeypatch.setattr(review, "datetime", Clock)
        settings = get_settings()
        monkeypatch.setattr(settings.publishing, "auto_publish", auto)
        monkeypatch.setattr(settings.publishing, "slots", ["19:00"])
        return review.sync(), yt
    return go


def _private(*ids):
    return {i: {"privacyStatus": "private", "embeddable": True} for i in ids}


def test_sync_schedules_the_best_short_and_leaves_the_rest(run):
    rows = [short("a", 75), short("b", 85), short("weekly", 99, format="long")]
    lists = {"Pending review": ["a", "b", "weekly"], "Approved": [], "Rejected": []}
    report, yt = run(rows, at("18:20"), lists, _private("a", "b", "weekly"))
    assert [(u["id"], u["status"]["privacyStatus"], u["status"]["publishAt"]) for u in yt.updates] == [
        ("b", "private", "2026-12-30T13:30:00Z")]
    assert rows[1].status == "scheduled" and len(report["scheduled"]) == 1
    assert yt.lists["Pending review"] == ["a", "weekly"]


def test_sync_waits_when_switched_off_or_rejected(run):
    lists = {"Pending review": ["a"], "Approved": [], "Rejected": []}
    assert run([short("a")], at("18:20"), lists, _private("a"), auto=False)[1].updates == []
    lists = {"Pending review": ["a"], "Approved": [], "Rejected": ["a"]}
    row = short("a")
    assert run([row], at("18:20"), lists, _private("a"))[1].updates == []
    assert row.status == "rejected"


def test_rejecting_a_scheduled_short_calls_it_off(run):
    row = short("a", status="scheduled", publish_at=at("19:00"))
    statuses = {"a": {"privacyStatus": "private", "publishAt": "2026-12-30T13:30:00Z"}}
    _, yt = run([row], at("18:40"), {"Pending review": [], "Approved": [], "Rejected": ["a"]}, statuses)
    assert yt.updates == [{"id": "a", "status": {"privacyStatus": "private"}}] and row.status == "rejected"
