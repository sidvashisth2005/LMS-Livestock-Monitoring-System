"""Disease checker: tick the signs you see, get the most likely diseases.

disease_data.json holds 60 diseases. Each lists its signs with a number:
  3 = almost always seen   2 = common   1 = sometimes

The maths is "naive Bayes", which is just multiplying chances:
  score = how common the disease is  x  chance of sign 1  x  chance of sign 2  x ...
Then every score is divided by the total, so all of them add up to 100 %.

It is a guide for owners and not a diagnosis. A vet decides.
"""

import json
from pathlib import Path

DATA = json.loads((Path(__file__).parent / "disease_data.json").read_text(encoding="utf-8"))
SPECIES = ("cow", "goat", "sheep", "dog", "cat")
CHANCE = {3: 0.9, 2: 0.6, 1: 0.3}
CHANCE_OTHERWISE = 0.02  # a sign this disease doesn't cause can still be there for another reason


def diseases_of(species):
    return [disease for disease in DATA["diseases"] if species in disease["species"]]


def signs_of(species):
    """Only the signs that help to tell this species' diseases apart."""
    used = {sign for disease in diseases_of(species) for sign in disease["symptoms"]}
    return [sign for sign in DATA["signs"] if species in sign["species"] and sign["id"] in used]


def check(species, ticked):
    """The (up to) five most likely diseases, best first."""
    known = {sign["id"] for sign in signs_of(species)}
    ticked = [sign for sign in ticked if sign in known]
    if not ticked:
        return []

    scored = []
    for disease in diseases_of(species):
        score = disease["prevalence"]  # 1 = rare, 3 = common
        for sign in ticked:
            score *= CHANCE.get(disease["symptoms"].get(sign), CHANCE_OTHERWISE)
        scored.append((score, disease))
    total = sum(score for score, _ in scored)
    scored.sort(key=lambda pair: pair[0], reverse=True)

    results = []
    for score, disease in scored[:5]:
        percent = 100 * score / total
        if percent < 1 and results:
            break
        strongest = sorted(disease["symptoms"], key=disease["symptoms"].get, reverse=True)
        also_check = [sign for sign in strongest if sign in known and sign not in ticked][:4]
        results.append({**disease, "percent": round(percent), "also_check": also_check})
    return results
