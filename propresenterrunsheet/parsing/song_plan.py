"""Ask which runsheet lines are sung songs, and which library file each is.

Its own call because the main read types every line without seeing the
library. On a young adults runsheet (29 Nov 2026) GPT-4.1 mini typed
"Washed", "Thank God I'm Free" and "The Blood / Worthy Of It All" as
prayer_and_ministry in two runs out of three — and only a line typed
"song" was ever looked up, so most of the set never reached the playlist.

Code narrows: propresenter/library.song_candidates offers only files
whose names look like a part of some line. The model decides which lines
are songs and which file(s) each one is — a medley is two. Every number
it answers with is checked against what it was shown.
"""
from .ask import ask_json

_MAX_LINES = 80

PROMPT = (
    "Below are the lines of a church service's runsheet, numbered, each with "
    "the kind of moment a first read took it for in [brackets], and song "
    "files from the church's ProPresenter library that may fit them, "
    "numbered. Say which lines are sung songs, and which file each song is.\n"
    "- A line can hold several songs (\"Song A / Song B\"): give each one's "
    "file, in the order sung.\n"
    "- \"Reprise X\", \"X (Reprise)\" or \"X - Reprise\" is song X sung again: "
    "give X's file, whether or not X appears earlier in the list.\n"
    "- A song title followed only by a name is still the song: the name is "
    "who leads it.\n"
    "- A line for someone speaking is not a song, even when its title is "
    "also a song's name and even when its notes say it happens during a "
    "song: one marked MC, host, welcome, recap, interview, testimony, "
    "announcements, prayer or preach, or whose notes describe talking or "
    "screens. The [bracket] is a hint, not the answer: the first read often "
    "misses songs.\n"
    "- A line that only describes a time of singing or prayer (\"Worship\", "
    "\"Response Moment\") is not a song unless it names one. Neither is a "
    "moment of the service such as communion, offering, baptism or prayer, "
    "even when a file shares its name.\n"
    "- Only pick a file whose name is clearly that song. When none is, leave "
    "the line out.\n"
    "Answer with JSON only: "
    "{\"songs\": [{\"line\": 5, \"files\": [3]}, {\"line\": 9, \"files\": [7, 8]}]}"
)


def _line(it: dict) -> str:
    """`[kind] title — note`. The kind is the first read's guess: a hint
    worth having (it gets MC moments and the preach right far more often
    than songs) but never binding."""
    title = (it.get("title") or "").strip()
    note = " ".join((it.get("notes") or "").split())[:160]
    kind = str(it.get("type") or "other").replace("_", " ")
    return f"[{kind}] {title} — {note}" if note else f"[{kind}] {title}"


def plan_songs(items: list, files: list, or_key: str, configured_model: str,
               post=None):
    """{line index: [file index, …]} — held to the lines and files shown,
    each file once per line, at most four to a line. {} when there is
    nothing to ask or the model found no songs; None when the model didn't
    answer, so the caller can fall back to matching song titles by name.
    """
    lines = [(i, it) for i, it in enumerate(items or [])
             if isinstance(it, dict) and (it.get("title") or "").strip()][:_MAX_LINES]
    if not (lines and files and or_key):
        return {}
    data = ask_json(
        f"{PROMPT}\n\nRUNSHEET:\n" + "\n".join(f"{i}. {_line(it)}" for i, it in lines)
        + "\n\nFILES:\n" + "\n".join(f"{n}. {f.get('name', '')}" for n, f in enumerate(files)),
        or_key, configured_model, label="Song plan", post=post)
    if data is None:
        return None
    shown = {i for i, _ in lines}
    out = {}
    for pick in data.get("songs") if isinstance(data.get("songs"), list) else []:
        line = pick.get("line") if isinstance(pick, dict) else None
        nums = pick.get("files") if isinstance(pick, dict) else None
        if not (isinstance(line, int) and not isinstance(line, bool)
                and line in shown and isinstance(nums, list)):
            continue
        good = [n for n in nums if isinstance(n, int) and not isinstance(n, bool)
                and 0 <= n < len(files)]
        good = list(dict.fromkeys(good))[:4]
        if good:
            out[line] = good
    return out
