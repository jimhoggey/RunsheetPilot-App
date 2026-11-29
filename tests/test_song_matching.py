"""Songs from a real young adults runsheet (29 Nov 2026).

The first read typed "Washed", "Thank God I'm Free" and "The Blood /
Worthy Of It All" as prayer_and_ministry in two runs of three, so they
were never looked up, and a second run found songs the first one missed.
Now a song check that can see the library decides which lines are songs,
code holds it to what it was shown, and medleys are two songs.
"""
import json

import pytest

import propresenterrunsheet.parsing.song_plan as sp
import propresenterrunsheet.routes.parse as parse_mod
from propresenterrunsheet.propresenter.library import match_song, song_candidates, song_parts
from propresenterrunsheet.propresenter.playlist import build_playlist_payload
from propresenterrunsheet.settings import save_settings

LIBRARY = [{"uuid": f"U{i}", "name": n, "index": i} for i, n in enumerate([
    "Washed", "Thank God I'm Free", "The Blood", "Worthy Of It All", "Worthy",
    "Look At What The Lord Has Done", "Preach Title", "Communion"])]
YA = [
    {"type": "other", "title": "5 Minute Timer"},
    {"type": "prayer_and_ministry", "title": "Washed"},
    {"type": "prayer_and_ministry", "title": "Thank God I'm Free"},
    {"type": "mc_on_stage", "title": "Look At What The Lord Has Done - Laura MC",
     "notes": "Within praise song: Recap Year"},
    {"type": "song", "title": "Reprise Thank God I'm Free"},
    {"type": "prayer_and_ministry", "title": "The Blood / Worthy Of It All"},
    {"type": "sermon", "title": "Preach - Matt Wecker"},
]


@pytest.mark.parametrize("title, parts", [
    ("Washed", ["Washed"]),
    ("Reprise Thank God I'm Free", ["Thank God I'm Free"]),
    ("Reprise - The Blood / Worthy Of It All", ["The Blood", "Worthy Of It All"]),
    ("Build My Life + Holy Forever", ["Build My Life", "Holy Forever"]),
    ("Way Maker (Reprise)", ["Way Maker"]),
    ("Look At What The Lord Has Done - Laura MC", ["Look At What The Lord Has Done"]),
    ("", []),
])
def test_a_song_line_is_cut_down_to_its_songs(title, parts):
    assert song_parts(title) == parts


def test_a_medley_matches_each_of_its_songs():
    first, also, score = match_song("The Blood / Worthy Of It All", LIBRARY)
    assert (first["name"], [a["name"] for a in also], score) == (
        "The Blood", ["Worthy Of It All"], 1.0)


def test_the_ai_sees_a_shortlist_not_the_library():
    big = LIBRARY + [{"uuid": f"X{i}", "name": f"Unrelated Song {i}"} for i in range(1300)]
    offered = {x["name"] for x in song_candidates(YA, big)}
    assert {"Washed", "Thank God I'm Free", "The Blood", "Worthy Of It All"} <= offered
    assert len(offered) < 20


# ── the call ────────────────────────────────────────────────────────────────

def test_every_number_is_held_to_what_was_shown(openrouter):
    openrouter.say(json.dumps({"songs": [
        {"line": 1, "files": [0, 0, 99, "1", True]}, {"line": 99, "files": [0]},
        {"line": 5, "files": [2, 3]}, {"line": 2, "files": []}, "junk"]}))
    assert sp.plan_songs(YA, LIBRARY, "sk-or-x", "") == {1: [0], 5: [2, 3]}


def test_each_line_carries_the_first_reads_guess_as_a_hint(openrouter):
    sent = openrouter.say('{"songs": []}')
    sp.plan_songs(YA, LIBRARY, "sk-or-x", "")
    asked = sent["body"]["messages"][0]["content"]
    assert "1. [prayer and ministry] Washed" in asked
    assert "3. [mc on stage] Look At What The Lord Has Done - Laura MC — Within" in asked


def test_no_answer_is_told_apart_from_no_songs(openrouter):
    openrouter.say('{"songs": []}', status=500)
    assert sp.plan_songs(YA, LIBRARY, "sk-or-x", "") is None
    openrouter.forbid()
    assert sp.plan_songs(YA, [], "sk-or-x", "") == {}
    assert sp.plan_songs(YA, LIBRARY, "", "") == {}


# ── through /api/match ──────────────────────────────────────────────────────

@pytest.fixture
def match(client, monkeypatch):
    save_settings({"or_key": "k"})

    def post(items, answer, **body):
        def _plan(parsed, offered, *a, **k):
            names = [o["name"] for o in offered]
            return None if answer is None else {
                i: [names.index(n) for n in songs] for i, songs in answer.items()}
        monkeypatch.setattr(parse_mod, "plan_songs", _plan)
        return client.post("/api/match", json={
            "parsed": [dict(it) for it in items], "library": LIBRARY, **body}).get_json()["items"]
    return post


def test_the_song_check_turns_lines_into_songs_with_their_files(match):
    got = match(YA, {1: ["Washed"], 2: ["Thank God I'm Free"],
                     5: ["The Blood", "Worthy Of It All"]})
    assert [r["parsed"]["type"] for r in got][:3] == ["other", "song", "song"]
    medley = got[5]["match"]
    assert (medley["name"], [a["name"] for a in medley["also"]]) == ("The Blood", ["Worthy Of It All"])
    assert got[5]["parsed"]["songs"] == ["The Blood", "Worthy Of It All"]


def test_an_mc_moment_or_a_sermon_never_becomes_a_song(match):
    got = match(YA, {3: ["Look At What The Lord Has Done"], 6: ["Preach Title"]})
    assert got[3]["parsed"]["type"] == "mc_on_stage" and not got[3]["match"]
    assert got[6]["parsed"]["type"] == "sermon"


def test_a_reprise_is_its_song_even_when_the_ai_leaves_it_out(match):
    items = [{"type": "prayer_and_ministry", "title": "Thank God I'm Free (Reprise)"}]
    got = match(items, {})
    assert got[0]["parsed"]["type"] == "song"
    assert got[0]["match"]["name"] == "Thank God I'm Free"


def test_a_line_turned_into_a_song_keeps_folder_media_but_not_template_slides(match):
    template = {"header": {"name": "Worship"}, "items": [{"name": "Last week's song"}]}
    folder = {"header": {"name": "Washed"}, "from_bin": True,
              "items": [{"name": "Loop", "uuid": "L", "from_bin": True, "job": "start"}]}
    items = [{"type": "prayer_and_ministry", "title": "Washed", "library_match": template},
             {"type": "prayer_and_ministry", "title": "Thank God I'm Free", "library_match": folder}]
    got = match(items, {0: ["Washed"], 1: ["Thank God I'm Free"]})
    assert got[0]["parsed"]["library_match"] is None
    assert [e["uuid"] for e in got[1]["parsed"]["library_match"]["items"]] == ["L"]


def test_with_no_answer_songs_are_still_matched_by_name_part_by_part(match):
    items = [{"type": "song", "title": "Reprise - The Blood / Worthy Of It All"}]
    got = match(items, None)
    assert [got[0]["match"]["name"]] + [a["name"] for a in got[0]["match"]["also"]] == [
        "The Blood", "Worthy Of It All"]


def test_rematch_reuses_the_song_check_without_asking_again(client, monkeypatch):
    monkeypatch.setattr(parse_mod, "plan_songs", lambda *a, **k: pytest.fail("no AI on Re-match"))
    monkeypatch.setattr(parse_mod, "link_items_to_template", lambda *a, **k: 0)
    monkeypatch.setattr(parse_mod, "pp_base", lambda *a, **k: "http://pp")
    item = {"type": "song", "title": "The Blood / Worthy Of It All",
            "songs": ["The Blood", "Worthy Of It All"]}
    got = client.post("/api/match", json={"parsed": [item], "library": LIBRARY,
                                          "rematch_template": True,
                                          "template_playlist_uuid": "TPL"}).get_json()["items"]
    assert got[0]["match"]["also"][0]["name"] == "Worthy Of It All"


# ── into the playlist ───────────────────────────────────────────────────────

def test_a_medley_is_every_song_in_order_under_one_header():
    payload = build_playlist_payload([{
        "parsed": {"type": "song", "title": "The Blood / Worthy Of It All"},
        "match": {"uuid": "U2", "name": "The Blood",
                  "also": [{"uuid": "U3", "name": "Worthy Of It All"}, {"name": "no uuid"}]}}])
    assert [it["type"] for it in payload] == ["header", "presentation", "presentation"]
    assert [it["id"]["uuid"] for it in payload[1:]] == ["U2", "U3"]


# ── every ProPresenter library ──────────────────────────────────────────────

def test_songs_come_from_every_library_not_just_the_first(monkeypatch):
    import requests
    import propresenterrunsheet.routes.library as lib_mod
    monkeypatch.setattr(lib_mod, "pp_base", lambda *a, **k: "http://pp")
    pages = {
        "http://pp/v1/libraries": [{"uuid": "LIB-A", "name": "Default"},
                                   {"uuid": "LIB-B", "name": "Songs"},
                                   {"uuid": "../timer", "name": "bad"}],
        "http://pp/v1/library/LIB-A": {"items": [{"uuid": "1", "name": "Welcome"}]},
        "http://pp/v1/library/LIB-B": {"items": [{"uuid": "2", "name": "Washed"},
                                                 {"uuid": "1", "name": "Welcome"}]},
    }
    asked = []

    class _R:
        def __init__(self, url):
            self.url = url

        def raise_for_status(self):
            if self.url not in pages:
                raise requests.HTTPError(self.url)

        def json(self):
            return pages[self.url]
    monkeypatch.setattr(requests, "get", lambda url, **k: (asked.append(url), _R(url))[1])
    items = lib_mod._fetch_library_via_api("localhost", "50001")
    assert [it["name"] for it in items] == ["Welcome", "Washed"], "merged, each once"
    assert not any("timer" in u for u in asked), "an id that isn't one never reaches a URL"
