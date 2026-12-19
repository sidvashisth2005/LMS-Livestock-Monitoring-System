"""Turns a spoken sentence (Hindi, Hinglish or English, as written down by the browser) into a rover
command. Plain word matching: every command can be checked in tests/test_voice.py, and nothing is guessed.
"""

import re

STOP = ("stop", "halt", "ruk", "roko", "rok do", "band karo", "bas karo", "रुक", "रोक", "बंद करो", "बस करो", "स्टॉप")
FOLLOW = ("follow", "peeche", "piche", "pichhe", "फॉलो", "पीछे", "पीछा", "फ़ॉलो")
FIND = ("find", "search", "dhoond", "dhund", "khoj", "ke paas", "go to", "locate", "ढूंढ", "ढूँढ", "खोज", "के पास", "फाइंड")
PATROL = ("patrol", "gasht", "gast", "chakkar", "round laga", "गश्त", "चक्कर", "पेट्रोल", "पैट्रोल", "राउंड")
HOME = ("home", "ghar", "wapas", "vapas", "wapis", "come back", "घर", "वापस", "वापिस", "होम")
GUARD = ("guard", "pehra", "pahra", "nigrani", "watch", "पहरा", "निगरानी", "गार्ड")
WHO = {
    "person": ("person", "human", "insaan", "insan", "aadmi", "admi", "mujhe", "mere", "follow me",
               "इंसान", "आदमी", "मुझे", "मेरे", "व्यक्ति"),
    "cow": ("cow", "gaay", "gai", "gaye", "गाय"),
    "dog": ("dog", "kutta", "kutte", "कुत्त", "डॉग"),
    "cat": ("cat", "billi", "बिल्ली"),
    "sheep": ("sheep", "bhed", "भेड़", "भेड"),
    "horse": ("horse", "ghoda", "ghode", "घोड़"),
    "animal": ("animal", "janwar", "jaanwar", "जानवर", "पशु"),
}  # fmt: skip
NAMES = {
    "person": "insaan",
    "cow": "gaay",
    "dog": "kutte",
    "cat": "billi",
    "sheep": "bhed",
    "horse": "ghode",
    "animal": "jaanwar",
}
BELT = ("belt", "collar", "patta", "बेल्ट", "पट्टा", "कॉलर")
DIGITS = {
    "zero": 0, "oh": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9,
    "shunya": 0, "ek": 1, "do": 2, "teen": 3, "char": 4, "paanch": 5,
    "che": 6, "saat": 7, "aath": 8, "nau": 9,
    "जीरो": 0, "ज़ीरो": 0, "शून्य": 0, "वन": 1, "एक": 1, "टू": 2, "दो": 2, "थ्री": 3, "तीन": 3, "चार": 4,
    "पांच": 5, "पाँच": 5,
    "छह": 6, "छः": 6, "सात": 7, "आठ": 8, "नौ": 9,
}  # fmt: skip


def _has(text: str, words) -> bool:
    """A word starts with one of `words` (so "ruko", "dhoondho" match their stems)."""
    return any(re.search(rf"(?<![\w\u0900-\u097f]){re.escape(w)}", text) for w in words)


def belt_id(text: str) -> str | None:
    """'C001', 'c 1', 'see zero zero one', 'सी जीरो जीरो वन' -> 'C001'."""
    text = text.translate(str.maketrans("०१२३४५६७८९", "0123456789"))
    m = re.search(r"(?<![\w\u0900-\u097f])(?:c|see|sea|सी)[\s\-.]*((?:\d[\s\-.]*){1,4})(?!\w)", text)
    if m:
        return f"C{int(re.sub(r'[^0-9]', '', m[1])):03d}"
    m = re.search(r"(?<![\w\u0900-\u097f])(?:c|see|sea|सी)\s+(.+)", text)
    number = ""
    for word in m[1].split() if m else ():
        if word not in DIGITS or len(number) == 4:
            break
        number += str(DIGITS[word])
    # one word alone may be an ordinary one ("see do ..."), three digits are a number
    return f"C{int(number):03d}" if len(number) >= 3 else None


def understand(text: str, default_belt: str = "C001") -> dict | None:
    """{"path": rover endpoint, "body": ..., "say": what it will do} or None when it is no command."""
    t = " ".join(text.lower().split())
    if _has(t, STOP):  # first: whatever else was said, stop
        return {"path": "/mode", "body": {"mode": "idle"}, "say": "Ruk gaya"}
    belt = belt_id(t)
    if belt or (_has(t, BELT) and (_has(t, FIND) or _has(t, FOLLOW))):
        belt = belt or default_belt
        return {
            "path": "/mission",
            "body": {"name": "find", "options": {"belt": belt}},
            "say": f"{belt} ko dhoondh raha hoon",
        }
    if _has(t, GUARD):
        return {"path": "/mission", "body": {"name": "guard", "options": {}}, "say": "Pehra de raha hoon"}
    if _has(t, PATROL):
        return {"path": "/mission", "body": {"name": "patrol", "options": {}}, "say": "Gasht par ja raha hoon"}
    who = next((k for k, words in WHO.items() if _has(t, words)), None)
    if _has(t, FOLLOW) or (who and _has(t, FIND)):
        return {"path": "/target", "body": {"label": who} if who else {}, "then": {"mode": "follow"},
                "say": f"{NAMES.get(who, 'nazdeeki jaanwar')} ke peeche ja raha hoon"}  # fmt: skip
    if _has(t, HOME):
        return {"path": "/mission", "body": {"name": "home", "options": {}}, "say": "Ghar ja raha hoon"}
    return None
