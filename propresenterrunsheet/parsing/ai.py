"""OpenRouter prompt template + JSON-cleanup helpers for runsheet parsing.

The default prompt sent to the model lives here as a constant; the user
can override it via the UI ("Edit AI Prompt" modal) and their version is
persisted in settings. The route handler still drives the actual HTTP
call — this module owns the template + the response-cleanup that
extracts JSON from whatever the model returns (some models wrap output
in markdown fences, some emit a bare array, some emit a full object)."""

import json
import re
from typing import Optional


# The fixed list of runsheet item types. The model is TOLD to use exactly
# these (see the TYPE section of DEFAULT_PROMPT), but prompt wording is
# not enforcement — a live parse once came back with the literal type
# "worship and ministry time" (the whole item title), which broke the tag
# colours and the Service Mate cue lookup. canonicalize_item_type() is the
# enforcement: whatever the model emits, only these six survive.
ALLOWED_ITEM_TYPES = ("song", "mc_on_stage", "announcement", "sermon",
                      "prayer_and_ministry", "other")

# Word → canonical type. Applied token-by-token to whatever the model
# invented, most-specific first (a "song" token wins over a "ministry"
# token so "worship songs" stays a song). "worship" maps to
# prayer_and_ministry because the operator's definition folds ministry
# time — including the worship-block header — into that type; actual
# songs are tagged "song" individually.
_TYPE_SYNONYM_TOKENS = (
    ("song",                ("song", "songs")),
    ("mc_on_stage",         ("mc", "host", "emcee")),
    ("sermon",              ("sermon", "preach", "preaching", "message")),
    ("announcement",        ("announcement", "announcements", "notice",
                             "notices")),
    ("prayer_and_ministry", ("prayer", "ministry", "altar", "worship")),
)


def canonicalize_item_type(t) -> str:
    """Clamp a model-emitted type to ALLOWED_ITEM_TYPES.

    Exact members pass through (after trimming/casing/space→underscore
    normalisation, so "MC on stage" works). Everything else is matched by
    token against the synonym table above; anything unrecognised —
    including the retired scripture/offering/video types — becomes
    "other". Never raises: this runs on model output.
    """
    if not isinstance(t, str):
        return "other"
    norm = re.sub(r"[^\w]+", "_", t.strip().lower()).strip("_")
    if norm in ALLOWED_ITEM_TYPES:
        return norm
    tokens = set(norm.split("_"))
    for canonical, words in _TYPE_SYNONYM_TOKENS:
        if tokens & set(words):
            return canonical
    return "other"


# Fed to the model with `{RUNSHEET}` replaced by the extracted PDF text.
#
# Kept short on purpose, and built on one rule per question rather than a
# rule per runsheet that once went wrong (the old one had grown rules that
# fought: "never a song when a person is named" against songs written with
# their leader's name). When a runsheet breaks it, fix the principle it
# breaks; check any change with .claude/skills/prompt-eval/eval.py.
#   • what is an item — every row of the schedule, nothing else (section 1)
#   • the one way a row gives more than one item — songs in its notes (2)
#   • what the type is — the title decides, first fit in a fixed order (4)
# It only needs a best guess at which lines are songs: the song check
# (parsing/song_plan.py) sees the church's library and makes the final call.
DEFAULT_PROMPT = """\
You are reading a church service runsheet (order of service). The operator
builds the service's ProPresenter playlist from your answer, so it must
hold every part of the service, in order. Runsheets differ from church to
church (tables, plain lists, screenshots); these rules cover all of them.

## 1. ITEMS: one per row of the schedule
A row is a line that starts with a time of day ("5:00 PM", "19:40"). If
the runsheet has no times of day at all, a row is instead a line that
carries a duration ("Welcome 10 min"); a total is not a row.
- Every row becomes exactly one item, in the runsheet's order. Nothing
  disqualifies a row: not that it comes before the service starts (setup,
  team prayer, arrival), not that it is short, not that only names sit
  under it.
- Lines under a row with no time of their own are that row's notes, all
  of them. Only a short heading that names the next group of rows
  ("Welcome and Next Steps") is neither a note nor an item.
- Anything outside the rows is not an item, never adds one, and is no
  row's notes: a roster of who is serving above the first row; rehearsal
  times, upcoming dates or the week's song list below the last.

## 2. SONGS LISTED INSIDE A ROW: the only time a row gives extra items
Songs that have their own rows are already items; add nothing for them.
Other runsheets put the songs in the notes of a worship row: a list of
song titles under it, one per line or separated by commas, with or
without a "Songs:" or "Song:" label. Short lines under a worship row that
read as titles ARE that list. Then output the row itself, followed by one
`song` item for each title, in order: the title as written, start_time "",
duration_min 0. Those titles move out of the row's notes and into their
own items; a title in neither place is a song missing from the service.
A row whose notes name no songs gives no song items.
Songs joined by a slash ("Song A / Song B") are a medley sung as one:
always ONE item, titled as written.

## 3. FIELDS
- title: the row's name as the runsheet writes it. One short line: no
  time, no duration, none of the notes. People named in it stay in it. If
  the names follow the activity with nothing between them, add a colon
  ("Games Night Amos & Ethan" becomes "Games Night: Amos & Ethan");
  otherwise change nothing.
- start_time: the row's time exactly as written ("6:25 PM"); "" if none.
- duration_min: the row's length in whole minutes; 0 if not given.
- notes: everything else written in the row, in the runsheet's own words:
  every line under its title down to the next row, comments, screens and
  videos to show, lighting, who is involved, a sermon's title and
  scripture. A labelled comment after the title on the same line is notes
  too, and only that comment: "Offering - Ps Sam Tech Team: Giving slide"
  is titled "Offering - Ps Sam", with the notes "Tech Team: Giving slide".
  Never the time or the duration. "" if there is nothing.
- type: see section 4.

## 4. TYPE: exactly one of
## mc_on_stage, sermon, announcement, song, prayer_and_ministry, other
The TITLE decides the type, by what it says is happening. The notes and
people's names never change it. Go down this list and take the first
that fits:
1. mc_on_stage: the title marks a host or MC speaking: "MC", "Host", a
   welcome (with or without connection cards), a close or wrap up,
   landing worship, a recap, an interview, a testimony, a culture moment
   or culture spot. Also when the rest of the title could be a song's
   name: "Way Maker - Dan MC" is Dan speaking.
2. sermon: the preach, message, sermon or talk.
3. announcement: telling the congregation what is on: notices,
   announcements, upcoming dates, celebrations, next steps, and kids or
   youth being sent out to their own programme ("Kids Out"). Never a
   reading or a prayer.
4. song: the title holds a specific song's own name. It reads as a lyric
   or a phrase, not as a description of what happens. Still a song with
   "Reprise", "Song:" or "Hymn:" in front of the name, as a medley, or
   with its leader's name after it ("Reprise Way Maker", "Way Maker -
   Hannah"). "Reprise Song" and "Response Song" hold no song's name, so
   they are 5, not this.
5. prayer_and_ministry: a time of prayer, response, ministry or altar
   call, and a reading joined with prayer ("Scripture Reading and
   Prayer"); also a worship slot that names no song: "Worship", "Praise
   and Worship", "Response Song", "Reprise Song".
6. other: everything else: setup, arrival, countdowns and timers, going
   live, videos, games, offering, scripture readings, meals, pack down.
Never invent a type, and never use the title as the type.

## 5. ANSWER: one JSON object, no markdown, nothing around it
{"service_name": "<the service's title and date, e.g. 'Sunday Service —
                   3 May 2026'>",
 "service_type": "<which kind of service this is, 1-3 words, no date, in
                   the words of the title at the top of the runsheet:
                   'Youth', 'Young Adults', 'Sunday Morning', 'Kids'. Go
                   by that title, not by the items; Youth and Young Adults
                   are different services. '' if the runsheet never says>",
 "items": [{"type": "...", "title": "...", "start_time": "...",
            "duration_min": 0, "notes": "..."}]}
Check two things before you answer:
- Count the rows. `items` needs at least that many.
- Look at each worship row again. If lines under it are song titles,
  each one must be its own `song` item straight after the row.

## EXAMPLE
Runsheet:
    Friday Youth, 14 Aug 2026
    Sound: Kim   Screens: Lee
    6:00 PM 30 Team Setup + Band practice
    6:30 PM 25 Praise and Worship
        Amazing Grace
        Build My Life / Holy Forever
        Lights 30%
    6:55 PM 5 MC Welcome Ollie & Elliot
        - Camp promo screen
    7:00 PM 4 Great Are You Lord - Hannah
    7:04 PM 25 Preach - Ps David
        King Jesus, John 10
    7:29 PM 10 Response Time
    Pack down: all teams
Answer:
{"service_name":"Friday Youth — 14 Aug 2026","service_type":"Youth","items":[
 {"type":"other","title":"Team Setup + Band practice","start_time":"6:00 PM","duration_min":30,"notes":""},
 {"type":"prayer_and_ministry","title":"Praise and Worship","start_time":"6:30 PM","duration_min":25,"notes":"Lights 30%"},
 {"type":"song","title":"Amazing Grace","start_time":"","duration_min":0,"notes":""},
 {"type":"song","title":"Build My Life / Holy Forever","start_time":"","duration_min":0,"notes":""},
 {"type":"mc_on_stage","title":"MC Welcome: Ollie & Elliot","start_time":"6:55 PM","duration_min":5,"notes":"- Camp promo screen"},
 {"type":"song","title":"Great Are You Lord - Hannah","start_time":"7:00 PM","duration_min":4,"notes":""},
 {"type":"sermon","title":"Preach - Ps David","start_time":"7:04 PM","duration_min":25,"notes":"King Jesus, John 10"},
 {"type":"prayer_and_ministry","title":"Response Time","start_time":"7:29 PM","duration_min":10,"notes":""}]}

RUNSHEET:
---
{RUNSHEET}
---
"""


# Append to the prompt to ask the model for per-role cue lines (used by the
# Service Mate clocks). Kept separate so user-customised prompts in the UI
# don't accidentally lose this — the route always glues this on at send.
SERVICE_MATE_CUE_ADDENDUM = (
    "\n\nADDITIONAL FIELD — `cues`:\n"
    "For EACH item, also include a `cues` object with three keys — "
    "`screen`, `sound`, `lights`. Each key holds an ARRAY of 1-3 short "
    "imperative phrases (≤ 55 chars each) telling the operator at that "
    "station what to do while this item is current. The clock rotates "
    "through them, five seconds each, so give each station every distinct "
    "thing it needs — not one line crammed with several.\n"
    "  - cues.screen  — what the SCREEN/lyric op should cue\n"
    "  - cues.sound   — what the SOUND op should do (which mics on/off)\n"
    "  - cues.lights  — what the LIGHTS op should do\n"
    "Read the notes for specifics and turn anything station-relevant into "
    "its own cue for THAT station. A video in the notes matters to screen "
    "AND sound; a panel discussion means several mics; a solo means one.\n"
    "Example, for an MC welcome whose notes mention a trailer video:\n"
    "  cues.screen = [\"Slide — Welcome\", \"Trailer video ready\"]\n"
    "  cues.sound  = [\"Mics on for Kiara & Annie\", "
    "\"Trailer video — unmute audio\"]\n"
    "  cues.lights = [\"Spot — MCs\", \"House down for video\"]\n"
    "One cue is fine when there is only one thing to say. If you can't tell, "
    "use an empty array.\n\n"
    "ADDITIONAL FIELD — `lighting_steps`:\n"
    "For EACH item, an ARRAY of the house-lighting changes that happen "
    "DURING that item, in order. Each step is "
    "{\"level\": \"12%\", \"when\": \"halfway through the song\"}: `level` "
    "short (≤ 20 chars), `when` a loose moment within the item (≤ 45 "
    "chars) or \"\" — the operator judges the exact moment, so keep it "
    "general. EVERY lighting level the runsheet writes for an item is a "
    "step, wherever it is written (\"Lights 30%\" → 30%; \"down to 2%\" → 2%; "
    "\"20% at thanks band\" → 20% when \"thanks band\"). A level with no "
    "lights named is the house lights. Unlike `cues`, never invent a "
    "level; an item the runsheet gives no lighting for gets []."
)

# The longest lighting guide kept (Service Mate settings). Planning it onto
# a runsheet is parsing/lighting_plan.py's own call.
LIGHTING_GUIDE_MAX_CHARS = 12000


# Appended to the prompt when the operator has a TEMPLATE PLAYLIST set up
# in ProPresenter — a reusable playlist with section headers like "Culture",
# "Welcome", "Worship", each followed by the slides used every week. The
# model picks an EXACT section name; the route resolves the name to a
# section and the playlist builder expands the runsheet item into the
# section's slides. Operators stop recreating the same content weekly.
LIBRARY_CONTEXT_ADDENDUM = (
    "\n\nADDITIONAL FIELD — `library_match`:\n"
    "Below is a list of SECTION names from the operator's template playlist\n"
    "in ProPresenter. Each section already contains the slides we want to\n"
    "show for that part of the service — we will paste them into the new\n"
    "playlist whenever a runsheet item clearly corresponds to one.\n\n"
    "For EACH runsheet item, decide whether it CLEARLY corresponds to one\n"
    "of these sections (e.g. runsheet 'Culture Moment - Generosity - Ps\n"
    "Sarah' → section 'Culture'; runsheet 'Welcome and Connection Cards'\n"
    "→ section 'Welcome'). If yes, set `library_match` to the EXACT section\n"
    "name from the list below (copy-paste it). If no clear match exists,\n"
    "set `library_match` to an empty string.\n\n"
    "A section can match more than one item: when the same part of the\n"
    "service comes up twice (a ministry time after the message and again\n"
    "at the close), tag each of them.\n\n"
    "Be conservative — only match when the runsheet item is clearly the\n"
    "same content the section was built for. Don't try to match every item;\n"
    "songs, action items, scripture readings rarely have a section match.\n\n"
    "SECTIONS:\n{LIBRARY_NAMES}\n"
)

# Cap how many library names we send to the model — most runsheets only
# need a handful, and a 2k-item library would balloon the prompt.
LIBRARY_NAMES_MAX = 200


def assemble_prompt(template: str, runsheet_text: str,
                    library_names: Optional[list] = None,
                    ) -> str:
    """Substitute the runsheet text into the user's (or default) template,
    appending the Service Mate cue addendum so the model also emits
    per-role cue lines. If `library_names` is provided, also append the
    library-context addendum so the model can tag items with the
    name of an existing presentation it should reuse."""
    if "{RUNSHEET}" in template:
        prompt = template.replace("{RUNSHEET}", runsheet_text)
    else:
        prompt = f"{template}\n\nRUNSHEET:\n---\n{runsheet_text}\n---"
    if library_names:
        # Sorted + capped so the prompt is stable across runs (helps caching
        # on the OpenRouter side) and never blows the context window.
        names = sorted({(n or "").strip() for n in library_names if n})
        names = [n for n in names if n][:LIBRARY_NAMES_MAX]
        if names:
            block = "\n".join(f"- {n}" for n in names)
            prompt += LIBRARY_CONTEXT_ADDENDUM.replace("{LIBRARY_NAMES}", block)
    # The church's lighting guide is NOT appended here. Asking one prompt to
    # both read the runsheet's own lighting and map the guide's moments onto
    # it traded them against each other; it gets its own call
    # (parsing/lighting_plan.py), which also keeps this prompt smaller.
    return prompt + SERVICE_MATE_CUE_ADDENDUM


def parse_ai_response(content: str):
    """Pull the JSON out of an OpenRouter response. Handles markdown fences
    and either a `{service_name, items}` object or a bare items array.
    Returns (items, service_name, service_type) or raises a json error.

    `service_type` is the model's answer to "which KIND of service is
    this" — the single hint every template-resolution point shares, so
    parse, re-match and create can't reach different verdicts about which
    template to reuse. It is "" for a bare array, for an older reply that
    predates the field, and for a customised prompt that doesn't ask for
    it; callers must treat "" as "no extra evidence", not as a mismatch.
    """
    content = content.strip()
    content = re.sub(r"^```[a-z]*\n?", "", content)
    content = re.sub(r"\n?```$", "", content)
    m_obj = re.search(r"\{.*\}", content, re.DOTALL)
    m_arr = re.search(r"\[.*\]", content, re.DOTALL)
    if m_obj:
        data = json.loads(m_obj.group())
    elif m_arr:
        data = json.loads(m_arr.group())
    else:
        data = json.loads(content)
    if isinstance(data, list):
        return data, "", ""
    if isinstance(data, dict):
        return (data.get("items", []),
                (data.get("service_name") or "").strip(),
                (data.get("service_type") or "").strip())
    return [], "", ""
