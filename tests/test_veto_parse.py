"""Veto text parser (research)."""
from __future__ import annotations

from scripts.veto_parse import parse_veto

TAGS = {1: "DRG", 2: "JDG"}


def test_bo3() -> None:
    v = parse_veto("DRG ban Haven; JDG ban Pearl; DRG pick Abyss; JDG pick Breeze; DRG ban Split; "
                   "JDG ban Bind; Corrode remains", TAGS)
    assert v is not None and v.shape_ok(3)
    assert v.picks() == [(1, "Abyss"), (2, "Breeze")] and v.played() == ["Abyss", "Breeze", "Corrode"]


def test_bo5_and_junk_prefix() -> None:
    v = parse_veto("Map Veto & VOD Unavaliable; DRG ban Pearl; JDG ban Breeze; DRG pick Corrode; JDG pick Split; "
                   "DRG pick Abyss; JDG pick Haven; Bind remains", TAGS)
    assert v is not None and v.shape_ok(5) and len(v.picks()) == 4


def test_one_unknown_tag_resolves_to_other_team() -> None:
    v = parse_veto("DRG ban Haven; JD ban Pearl; DRG pick Abyss; JD pick Breeze; DRG ban Split; JD ban Bind; "
                   "Corrode remains", TAGS)
    assert v is not None and v.picks() == [(1, "Abyss"), (2, "Breeze")]


def test_no_veto() -> None:
    assert parse_veto("VOD Unavaliable", TAGS) is None
