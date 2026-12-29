import random

from ytagent.trends.ideas import Motivation

GROUPS = {"indian": ["Kabir", "Chanakya", "Mary Kom"], "sport": ["Bruce Lee"], "philosophy": ["Seneca", "Rumi"]}


def test_grouped_people_come_from_different_groups():
    group_of = {p: g for g, people in GROUPS.items() for p in people}
    for seed in range(50):
        picked = Motivation(people=GROUPS, per_run=2).pick(random.Random(seed))
        assert len({group_of[p] for p in picked}) == 2


def test_more_people_than_groups_has_no_repeats():
    picked = Motivation(people=GROUPS, per_run=10).pick(random.Random(1))
    assert sorted(picked) == sorted(p for people in GROUPS.values() for p in people)


def test_plain_list_and_empty_still_work():
    items = Motivation(people=["Kabir", "Seneca", "Rumi"], per_run=2).fetch(None)
    assert len({i.raw["person"] for i in items}) == 2
    assert Motivation(people=[]).fetch(None) == []
    assert Motivation(people={}).fetch(None) == []
