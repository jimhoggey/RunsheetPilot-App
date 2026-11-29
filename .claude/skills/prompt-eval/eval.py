#!/usr/bin/env python3
"""Score DEFAULT_PROMPT against labelled runsheets: is every row there, is
each line typed right, are the songs found, are the notes kept.

    python3 .claude/skills/prompt-eval/eval.py                    # this prompt
    python3 .claude/skills/prompt-eval/eval.py --baseline origin/main
    python3 .claude/skills/prompt-eval/eval.py --models openai/gpt-4.1 --runs 2

A case is cases/*.json (synthetic, committed) or cases/local/*.json (real
runsheets, gitignored: they hold people's names):

    {"source": "sunday.txt",          a .txt, .pdf or picture; a path
                                      relative to the case, or absolute
     "lines": [{"title": "Washed", "time": "4:45", "type": ["song"],
                "notes": ["words the notes must keep"]}]}

A song the model must split out of a row's notes has `"split": true` in
place of a time. `type` lists every answer that counts as right. Requests go out as the app sends
them (routes/parse.py `_openrouter_post`): same body, same privacy rule.
"""
import argparse
import base64
import json
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path.insert(0, str(REPO))

from propresenterrunsheet.config import APP_NAME                       # noqa: E402
from propresenterrunsheet.parsing import ai                            # noqa: E402
from propresenterrunsheet.parsing.models import (                      # noqa: E402
    fetch_catalogue, model_reading, reasoning_for)
from propresenterrunsheet.parsing.openrouter import Stopped, chat      # noqa: E402
from propresenterrunsheet.parsing.pdf import extract_pdf_text          # noqa: E402
from propresenterrunsheet.parsing.timed_rows import rescue_missing_rows  # noqa: E402
from propresenterrunsheet.settings import load_settings                # noqa: E402

URL = "https://openrouter.ai/api/v1/chat/completions"
IMAGES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
TIMEOUT_S = 60      # the app's own limit (_AI_TIMEOUT_S)


def prompt_at(ref: str) -> str:
    """DEFAULT_PROMPT as it was at a git ref."""
    src = subprocess.run(
        ["git", "-C", str(REPO), "show", f"{ref}:propresenterrunsheet/parsing/ai.py"],
        capture_output=True, text=True, check=True).stdout
    scope = {}
    exec(src, scope)        # our own file, from our own history
    return scope["DEFAULT_PROMPT"]


def load_case(path: Path) -> dict:
    case = json.loads(path.read_text(encoding="utf-8"))
    src = Path(case["source"])
    src = src if src.is_absolute() else path.parent / src
    mime = IMAGES.get(src.suffix.lower())
    if mime:
        case["attach"], case["text"] = (mime, src.read_bytes()), ""
    else:
        case["text"] = (extract_pdf_text(str(src)) if src.suffix.lower() == ".pdf"
                        else src.read_text(encoding="utf-8"))
    case["name"] = path.stem
    return case


def ask(template: str, case: dict, model: str, key: str):
    """One read of one runsheet: (items, seconds, cost, error)."""
    catalogue = fetch_catalogue()
    attach = case.get("attach")
    if attach:
        model = model_reading(catalogue, model, "image") or model
        url = f"data:{attach[0]};base64,{base64.b64encode(attach[1]).decode()}"
        content = [{"type": "text", "text": ai.assemble_prompt(
                        template, "(The runsheet is the attached picture.)")},
                   {"type": "image_url", "image_url": {"url": url}}]
    else:
        content = ai.assemble_prompt(template, case["text"][:7000])
    body = {"model": model, "temperature": 0.1,
            "messages": [{"role": "user", "content": content}],
            "usage": {"include": True},
            "provider": {"data_collection": "deny"},
            "response_format": {"type": "json_object"}}
    effort = reasoning_for(model, catalogue)
    if effort:
        body["reasoning"] = effort
    t0 = time.time()
    try:
        r = chat(requests.post, URL, body=body, timeout_s=TIMEOUT_S, headers={
            "Authorization": f"Bearer {key}", "HTTP-Referer": "runsheet-pilot",
            "X-Title": APP_NAME, "Content-Type": "application/json"})
    except Stopped:
        return None, time.time() - t0, None, "timeout"
    except requests.RequestException as e:
        return None, time.time() - t0, None, type(e).__name__
    dt = time.time() - t0
    if r.status_code != 200:
        return None, dt, None, f"HTTP {r.status_code}"
    reply = r.json()
    cost = (reply.get("usage") or {}).get("cost")
    try:
        items, _, _ = ai.parse_ai_response(
            ((reply.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
    except ValueError:
        return None, dt, cost, "unparseable"
    items = [i for i in items if isinstance(i, dict)]
    for i in items:
        i["type"] = ai.canonicalize_item_type(i.get("type"))
    return items, dt, cost, ""


def _tokens(s) -> set:
    return set(re.findall(r"[a-z0-9]+", str(s or "").casefold().replace("'", "").replace("’", "")))


def _clock(s) -> str:
    m = re.search(r"\d{1,2}[:.]\d{2}", str(s or ""))
    return m.group().replace(".", ":").lstrip("0") if m else ""


def score(case: dict, items: list) -> dict:
    """Pair each expected line with the item most like it (same time when
    both have one, at least half the expected title's words), then count."""
    lines = case["lines"]
    pairs = []
    for li, line in enumerate(lines):
        want = _tokens(line["title"])
        for ii, it in enumerate(items):
            got = _tokens(it.get("title"))
            a, b = _clock(line.get("time")), _clock(it.get("start_time"))
            if (a and b and a != b) or len(want & got) * 2 < len(want):
                continue
            pairs.append((len(want & got) / len(want | got), bool(a) == bool(b), li, ii))
    match, used = {}, set()
    for _, _, li, ii in sorted(pairs, key=lambda p: (-p[0], -p[1], p[2], p[3])):
        if li not in match and ii not in used:
            match[li] = ii
            used.add(ii)
    wrong, lost_notes = [], 0
    rows = [li for li, l in enumerate(lines) if not l.get("split")]
    songs = [li for li, l in enumerate(lines) if l["type"] == ["song"]]
    noted = [li for li, l in enumerate(lines) if l.get("notes")]
    for li, line in enumerate(lines):
        it = items[match[li]] if li in match else None
        if it is None:
            wrong.append(f"missing: {line['title']}")
        elif it["type"] not in line["type"]:
            wrong.append(f"{it['type']}: {line['title']}")
        if li in noted and not (it and all(
                w.casefold() in str(it.get("notes") or "").casefold() for w in line["notes"])):
            lost_notes += 1
    extra = [it for ii, it in enumerate(items) if ii not in used]
    song_ok = sum(1 for li in songs if li in match and items[match[li]]["type"] == "song")
    false_songs = (sum(1 for it in extra if it["type"] == "song")
                   + sum(1 for li, ii in match.items()
                         if items[ii]["type"] == "song" and "song" not in lines[li]["type"]))
    return {"rows": (sum(1 for li in rows if li in match), len(rows)),
            "types": (len(lines) - len(wrong), len(lines)),
            "songs": (song_ok, len(songs)),
            "notes": (len(noted) - lost_notes, len(noted)),
            "false_songs": false_songs, "extra": len(extra),
            "wrong": wrong + [f"extra {it['type']}: {it.get('title')}" for it in extra]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default="openai/gpt-4.1-mini")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--baseline", help="git ref whose prompt to run too")
    ap.add_argument("--only", help="comma-separated case names")
    ap.add_argument("--out", help="folder to keep each reply's items in")
    ap.add_argument("--quiet", action="store_true", help="no per-run misses")
    args = ap.parse_args()

    key = (load_settings().get("or_key") or "").strip()
    if not key:
        sys.exit("no OpenRouter key in settings")
    only = set(filter(None, (args.only or "").split(",")))
    cases = [load_case(p) for p in sorted([*HERE.glob("cases/*.json"),
                                           *HERE.glob("cases/local/*.json")])
             if not only or p.stem in only]
    prompts = {"new": ai.DEFAULT_PROMPT}
    if args.baseline:
        prompts = {"old": prompt_at(args.baseline), **prompts}

    fmt = "{:14} {:4} {:22} {:>7} {:>7} {:>7} {:>7} {:>6} {:>6} {:>5} {:>8}"
    print(fmt.format("runsheet", "", "model", "rows", "types", "songs", "notes",
                     "false", "extra", "sec", "cost"))
    spent = 0.0
    for case in cases:
        for label, template in prompts.items():
            for model in filter(None, args.models.split(",")):
                got, secs, costs, misses, errs = [], [], [], [], []
                for n in range(args.runs):
                    items, dt, cost, err = ask(template, case, model, key)
                    secs.append(dt)
                    costs.append(cost or 0.0)
                    if err:
                        errs.append(err)
                        continue
                    s = score(case, items)
                    # Rows the app's guard would have had to put back.
                    s["rescued"] = (rescue_missing_rows(items, case["text"])[1]
                                    if case["text"] else 0)
                    got.append(s)
                    misses.append(s["wrong"])
                    if args.out:
                        out = Path(args.out)
                        out.mkdir(parents=True, exist_ok=True)
                        (out / f"{case['name']}-{label}-{model.split('/')[-1]}-{n}.json"
                         ).write_text(json.dumps(items, indent=1), encoding="utf-8")
                spent += sum(costs)

                def frac(k):
                    return (f"{sum(s[k][0] for s in got)}/{sum(s[k][1] for s in got)}"
                            if got else "-")
                print(fmt.format(
                    case["name"][:14], label, model.split("/")[-1][:22],
                    frac("rows"), frac("types"), frac("songs"), frac("notes"),
                    sum(s["false_songs"] for s in got), sum(s["extra"] for s in got),
                    f"{statistics.mean(secs):.1f}", f"${statistics.mean(costs):.4f}")
                    + (f"  [{', '.join(errs)}]" if errs else ""))
                if not args.quiet:
                    for n, m in enumerate(misses):
                        for w in m:
                            print(f"      run {n + 1}: {w}")
    print(f"\nrows/types/songs/notes are summed over the runs; false = lines "
          f"wrongly typed song; extra = items that are no line of the "
          f"runsheet. Spent ${spent:.3f}.")


if __name__ == "__main__":
    main()
