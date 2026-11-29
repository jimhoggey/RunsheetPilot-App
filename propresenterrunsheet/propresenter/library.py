"""ProPresenter library scanning + fuzzy title matching.

`.pro` files are protobufs with a UUID near the start of the binary; we
read the first 64 KB and grep out the UUID rather than parsing the whole
file. `fuzzy_match` is a thin SequenceMatcher wrapper used everywhere
song titles meet user-typed strings."""

import difflib
import re
from pathlib import Path


_UUID_RE = re.compile(
    rb"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)


def _uuid_from_binary(path: Path) -> str:
    try:
        with open(path, "rb") as f:
            data = f.read(64 * 1024)  # UUID is in the header; no need to read whole file
        m = _UUID_RE.search(data)
        return m.group().decode() if m else ""
    except Exception:
        return ""


def scan_library(directory: str) -> list:
    items = []
    for i, pro in enumerate(sorted(Path(directory).rglob("*.pro"))):
        items.append({"name": pro.stem, "uuid": _uuid_from_binary(pro), "index": i})
    return items


def _norm(s: str) -> str:
    """Lowercase + strip punctuation. Used both by fuzzy_match here and by
    the Service Mate's PP auto-track to normalise titles before comparison."""
    return re.sub(r"[^\w\s]", "", (s or "").lower().strip())


def fuzzy_match(name: str, items: list, threshold: float = 0.55):
    best_score, best = 0.0, None
    nn = _norm(name)
    for item in items:
        s = difflib.SequenceMatcher(None, nn, _norm(item.get("name", ""))).ratio()
        if s > best_score:
            best_score, best = s, item
    return (best, best_score) if best_score >= threshold else (None, best_score)


# Strict threshold for the LLM-name resolver — the model already had the
# library names in its prompt, so a low score here means it hallucinated
# rather than mis-spelled. Set high so we drop hallucinations on the floor
# instead of binding them to a random presentation.
LIBRARY_NAME_RESOLVE_THRESHOLD = 0.85


def resolve_library_name(name: str, items: list):
    """Take the EXACT (or near-exact) name the LLM emitted as `library_match`
    and resolve it back to a real library item dict, or None.

    Two-pass:
      1. exact normalised-string lookup (covers copy-paste from the prompt)
      2. tight fuzzy fallback at LIBRARY_NAME_RESOLVE_THRESHOLD — catches the
         occasional LLM dropped-comma / changed-casing without admitting
         genuinely wrong names ("Welcome" ≠ "Welcome to Christ").

    Returns the matched item dict (with uuid/name/index) or None."""
    if not name or not items:
        return None
    needle = _norm(name)
    if not needle:
        return None
    for item in items:
        if _norm(item.get("name", "")) == needle:
            return item
    match, score = fuzzy_match(name, items, threshold=LIBRARY_NAME_RESOLVE_THRESHOLD)
    return match


# How a runsheet writes a song line around the song itself: "Reprise - X",
# "X (Reprise)", "X - Laura MC", "X / Y" for a medley. Titles arrive from
# the request, so spaces are collapsed and the length capped before any
# pattern sees them, and every pattern is linear (CodeQL #199-#202: the
# first version's `\s*…\s*$` shapes were polynomial on runs of spaces).
_REPRISE_END = re.compile(r"\( ?reprise ?\)$", re.I)
_MEDLEY = re.compile(r" ?[/+|] ?")
_DASHES = (" - ", " – ", " — ")


def _without_reprise(s: str) -> str:
    low = s.lower()
    if low.startswith("reprise") and not low[7:8].isalnum():
        return s[7:].lstrip(" :-–—")
    return _REPRISE_END.sub("", s).rstrip()


def _without_trailer(s: str) -> str:
    """Everything before the last " - ", when something is before it."""
    cut = max(s.rfind(d) for d in _DASHES)
    return s[:cut].rstrip() if cut > 0 else s


def song_parts(title: str) -> list:
    """The song names one runsheet line may hold, cleaned: "Reprise - The
    Blood / Worthy Of It All" → ["The Blood", "Worthy Of It All"],
    "Look At What The Lord Has Done - Laura MC" → ["Look At What The Lord
    Has Done"]. Only the last " - …" is dropped, and only when something is
    left, so "It Is Well - Live" loses "Live" but "Hallelujah" stays."""
    text = _without_reprise(" ".join(str(title or "").split())[:200])
    parts = []
    for part in _MEDLEY.split(text):
        part = _without_reprise(part.strip())
        parts.append(_without_trailer(part) or part)
    return [p for p in parts if p][:4]


def match_song(title: str, items: list, threshold: float = 0.55) -> tuple:
    """(first match, [the medley's other matches], score) for a song line,
    matching each part of it (song_parts) on its own — a whole line like
    "The Blood / Worthy Of It All" scores under the threshold against
    either song. The score is the first part's."""
    found = [fuzzy_match(p, items, threshold) for p in song_parts(title)]
    hits = [m for m, _ in found if m]
    if not hits:
        return None, [], max((s for _, s in found), default=0.0)
    return hits[0], hits[1:], next(s for m, s in found if m)


def song_candidates(items: list, library: list, per_part: int = 3,
                    cap: int = 150) -> list:
    """The library files worth offering the song-choosing model for these
    runsheet lines: for each part of each line, the few closest names that
    look alike at all. Code only narrows here — which line is a song, and
    which file it is, is the model's call (parsing/song_plan.py)."""
    # The library arrives in the request body: only real entries count.
    names = [(_norm(x["name"]), x) for x in library or []
             if isinstance(x, dict) and x.get("uuid") and isinstance(x.get("name"), str)]
    out, seen = [], set()
    for it in items or []:
        title = it.get("title") if isinstance(it, dict) else ""
        for part in song_parts(title or ""):
            needle = _norm(part)
            if not needle:
                continue
            # The part is seq2, analysed once; each name is swapped in as seq1.
            m = difflib.SequenceMatcher(None, "", needle)
            scored = []
            for norm_name, x in names:
                m.set_seq1(norm_name)
                if m.real_quick_ratio() >= 0.6 and m.quick_ratio() >= 0.6:
                    r = m.ratio()
                    if r >= 0.6:
                        scored.append((r, x))
            for _, x in sorted(scored, key=lambda t: -t[0])[:per_part]:
                if x["uuid"] not in seen:
                    seen.add(x["uuid"])
                    out.append(x)
    return out[:cap]
