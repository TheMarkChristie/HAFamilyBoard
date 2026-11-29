"""The committed sample states: exactly what render_cards.py builds, about an invented household only (the repository is
public, so nobody real, and nowhere anybody real goes, belongs in it)."""
import json
import os
from datetime import datetime

import _load  # noqa: F401
import render_cards as rc

FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures_states.json")
PEOPLE = {"Alex", "Alba", "Robin"}
BIRTHDAYS = {"Alex", "Alba", "Robin", "Granny Sample", "Onkel Test", "Leapling"}
PLACES = {None, "Teams", "Example Dental Clinic", "A friend's", "Example Hall", "Example Park", "Example Arena", "Sample Stadium",
          "Oslo Gardermoen (OSL) to Edinburgh (EDI)", "North Shields - IJmuiden"}


def _values(node, key):
    if isinstance(node, dict):
        for name, value in node.items():
            if name == key:
                yield value
            yield from _values(value, key)
    elif isinstance(node, list):
        for item in node:
            yield from _values(item, key)


def _fixture():
    with open(FIXTURE, encoding="utf-8") as handle:
        return json.load(handle)


def test_the_committed_states_are_what_render_cards_builds():
    states = _fixture()
    now = datetime.fromisoformat(states[0]["last_updated"]).astimezone(rc.OSLO)
    assert json.loads(json.dumps(rc.sample_states(now))) == states


def test_the_sample_household_and_its_places_are_invented():
    states = _fixture()
    assert {p["name"] for people in _values(states, "people") for p in people if isinstance(p, dict)} == PEOPLE
    upcoming = next(s for s in states if s["attributes"]["family_board"] == "birthdays")["attributes"]["upcoming"]
    assert {b["name"] for b in upcoming} <= BIRTHDAYS
    assert set(_values(states, "location")) <= PLACES
