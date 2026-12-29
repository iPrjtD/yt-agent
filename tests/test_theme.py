from ytagent.autopilot import production_limit
from ytagent.config import ROOT, AutopilotCfg, load_settings
from ytagent.models import Topic, TrendSignal
from ytagent.trends import scoring
from ytagent.trends.sources import build_sources


def _general(tmp_path):
    """The same settings file with the theme switched off."""
    text = (ROOT / "config" / "settings.yaml").read_text(encoding="utf-8")
    path = tmp_path / "settings.yaml"
    path.write_text(text.replace("theme:\n  enabled: true", "theme:\n  enabled: false", 1), encoding="utf-8")
    return load_settings(path)


def _themed(tmp_path):
    text = (ROOT / "config" / "settings.yaml").read_text(encoding="utf-8")
    path = tmp_path / "themed.yaml"
    path.write_text(text.replace("theme:\n  enabled: false", "theme:\n  enabled: true", 1), encoding="utf-8")
    return load_settings(path)


def test_theme_narrows_the_mix_and_general_mix_survives(tmp_path):
    themed, general = _themed(tmp_path), _general(tmp_path)
    assert {f for f, c in themed.formats.items() if c.share > 0} == set(themed.theme.formats)
    assert {s.name for s in build_sources(themed)} == {"evergreen", "motivation"}
    assert list(themed.trends.sources["motivation"]["people"]) == ["indian"]
    assert abs(sum(c.share for c in themed.formats.values()) - 1) < 1e-6
    assert general.theme_name == "" and general.formats["funny"].share > 0
    assert len(general.trends.sources["motivation"]["people"]) > 1


def test_production_limits():
    cfg = AutopilotCfg(max_drafts_per_day=3, max_pending_review=8)
    assert production_limit(2, 7, cfg) == ""
    assert "daily" in production_limit(3, 0, cfg)
    assert "review" in production_limit(0, 8, cfg)
    assert production_limit(99, 999, AutopilotCfg()) == ""


def test_old_topics_are_judged_again_for_a_theme():
    old = Topic(title="t", llm={"summary": "s", "category": "c", "niche_fit": 8, "ad_safety": 9, "sensitive": False,
                                "blocked": False, "evergreen": True, "content_format": "facts",
                                "best_format": "short", "angle": "a"}, signals=[])
    assert scoring._stored(old) is not None
    assert scoring._stored(old, "india-stories") is None


def test_only_ideas_proposed_for_the_theme_count():
    themed, other = TrendSignal(raw={"theme": "india-stories"}), TrendSignal(raw={})
    assert scoring.in_theme([other, themed], "india-stories")
    assert not scoring.in_theme([other], "india-stories")
    assert scoring.in_theme([other], "")


def test_format_outside_the_theme_is_replaced(monkeypatch, tmp_path):
    def fake(role, messages, model, **kw):
        assert "surprising TRUE stories from India" in messages[0]["content"]
        return model(summary="s", category="c", niche_fit=8, ad_safety=9, sensitive=False, blocked=False,
                     evergreen=True, on_theme=True, content_format="money", best_format="short", angle="a")

    monkeypatch.setattr(scoring.llm, "complete_json", fake)
    signal = TrendSignal(source="evergreen", strength=0.6, raw={"context": "format hint: world"})
    topic = Topic(title="t", signals=[signal])
    assert scoring.assess(topic, [signal], _themed(tmp_path)).content_format == "world"
