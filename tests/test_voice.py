"""Spoken rover commands (backend/voice.py)."""

import pytest

from backend.voice import belt_id, understand


@pytest.mark.parametrize(
    "text, path, want",
    [
        ("C001 ko follow karo", "/mission", {"name": "find", "options": {"belt": "C001"}}),
        ("find c 7", "/mission", {"name": "find", "options": {"belt": "C007"}}),
        ("सी जीरो जीरो वन को ढूंढो", "/mission", {"name": "find", "options": {"belt": "C001"}}),
        ("belt wale ko dhoondho", "/mission", {"name": "find", "options": {"belt": "C001"}}),
        ("mere peeche aao", "/target", {"label": "person"}),
        ("follow the dog", "/target", {"label": "dog"}),
        ("गाय के पीछे जाओ", "/target", {"label": "cow"}),
        ("follow", "/target", {}),
        ("ghar jao", "/mission", {"name": "home", "options": {}}),
        ("वापस आओ", "/mission", {"name": "home", "options": {}}),
        ("patrol start karo", "/mission", {"name": "patrol", "options": {}}),
        ("पहरा दो", "/mission", {"name": "guard", "options": {}}),
        ("ruko", "/mode", {"mode": "idle"}),
        ("रुक जाओ", "/mode", {"mode": "idle"}),
        ("stop following the cow", "/mode", {"mode": "idle"}),
    ],
)
def test_commands(text, path, want):
    got = understand(text)
    assert (got["path"], got["body"]) == (path, want)


@pytest.mark.parametrize("text", ["", "aaj mausam kaisa hai", "hello rover", "truck aa gaya", "the cow is sick"])
def test_ordinary_talk_does_nothing(text):
    assert understand(text) is None


def test_belt_numbers():
    assert belt_id("c001") == belt_id("see zero zero one") == belt_id("सी ००१") == "C001"
    assert belt_id("c 12") == "C012"
    assert belt_id("abc 12") is None and belt_id("see do") is None
