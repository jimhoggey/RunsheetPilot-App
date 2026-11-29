"""User-settings routes — /api/settings (GET/POST), the model picker and
the saved media folders per service.

GET /api/settings tacks on the discovered ProPresenter root and library
folders so the UI can pre-fill its dropdowns; the POST is a partial
update that merges into whatever's already on disk."""

import difflib
import logging
import string
import sys

from flask import Blueprint, jsonify, request

from ..config import DATA_DIR, VERSION, WHATS_NEW, recent_release_notes
from ..parsing.models import (
    catalogue_entry, estimate_cost, fetch_catalogue, fetch_key_info,
    free_model_ids, is_router, measured_costs, pick_default_model,
    pick_paid_model, reasoning_for, recommended_models, usable_models,
)
from ..propresenter.media_bin import fetch_media_bin
from ..propresenter.media_match import (
    JOBS, bin_folders, folder_job, recommended_folders, tokens as service_words,
)
from ..propresenter.net import pp_base, pp_id
from ..propresenter.paths import find_library_dirs, find_pp_root
from ..propresenter.templates import fetch_pp_playlists, template_candidates
from ..settings import load_settings, save_settings
from .. import stats


bp = Blueprint("settings", __name__)
log = logging.getLogger("pp_runsheet")


@bp.route("/api/models", methods=["GET"])
def get_models():
    """Free models that can return the JSON the parser needs, best first.

    Fetched live from OpenRouter rather than hardcoded — a baked-in list goes
    stale the moment a model is retired, which is exactly how the old default
    (`google/gemini-2.0-flash-exp:free`) ended up 404ing for everyone.

    `auto` is what an unset model setting resolves to, so the dropdown can
    label the automatic option without re-implementing the ranking. Both go
    empty rather than erroring when OpenRouter can't be reached, so Settings
    still opens offline.
    """
    # force=True: the catalogue is cached for hours, which is right for
    # the parse path but wrong here — this is the moment the operator is
    # LOOKING at the list, and a model withdrawn since launch must not
    # still be offered. One request, fails soft to the cache.
    catalogue = fetch_catalogue(force=True)
    # Is the key funded? Paid models are offered only when it is —
    # showing them to someone who can't pay produces a 402 on their first
    # parse, which is a far worse first impression than a shorter list.
    # Unknown (offline, bad key) is treated as not funded.
    settings = load_settings()
    info = fetch_key_info((settings.get("or_key") or "").strip())
    funded = bool(info.get("funded"))
    # For the line under the key in Settings: free or paid, what's left,
    # and what a runsheet has really cost on each model this install used.
    key = {**info, "measured": measured_costs(settings.get("parse_costs"))}

    if not catalogue:
        return jsonify({"models": [], "auto": None, "available": False,
                        "recommended": [], "funded": funded, "key": key})
    # A key with credit runs on a paid model (resolve_model), so the free
    # list is not offered and Automatic names the paid pick. Without credit
    # — including a weekly limit used up — Automatic is free-only, as it
    # must be on a fresh install.
    paid = pick_paid_model(catalogue) if funded else None
    models = [] if paid else [
        {"id": m["id"], "name": m.get("name") or m["id"],
         "context_length": m.get("context_length") or 0}
        for m in usable_models(catalogue)]
    saved = (settings.get("or_model") or "").strip()
    return jsonify({"models": models,
                    "auto": paid or pick_default_model(catalogue),
                    # A free model saved from before the key had credit:
                    # parses already run on `auto`, so the page moves the
                    # setting to Automatic to show that.
                    "free_saved": bool(paid and saved in free_model_ids(catalogue)),
                    "recommended": recommended_models(catalogue) if funded
                                   else [],
                    "funded": funded,
                    "key": key,
                    "available": True})


_ID_CHARS = frozenset(string.ascii_letters + string.digits + "_.-:/")


def _looks_like_model_id(text: str) -> bool:
    """vendor/model, optionally :variant — the shape of every OpenRouter
    id. Plain string checks rather than a pattern: linear on any input."""
    vendor, _, model = text.partition("/")
    return (len(text) <= 120 and bool(vendor) and bool(model)
            and "/" not in model and ":" not in vendor and set(text) <= _ID_CHARS)


@bp.route("/api/models/check", methods=["POST"])
def check_model():
    """A model id pasted into Settings: is it real, and what would a
    runsheet cost on it? Looked up in the catalogue, priced the way the
    recommended models are (estimate_cost). No prompt is sent."""
    model_id = str((request.get_json(silent=True) or {}).get("model") or "").strip()
    if not _looks_like_model_id(model_id):
        return jsonify({"ok": False, "message": "That doesn't look like an "
                        "OpenRouter model id. They look like openai/gpt-4.1-mini."})
    catalogue = fetch_catalogue()
    if catalogue and not catalogue_entry(catalogue, model_id):
        catalogue = fetch_catalogue(force=True)     # listed since the cache?
    if not catalogue:
        return jsonify({"ok": False, "message": "Couldn't reach OpenRouter to check it."})
    entry = catalogue_entry(catalogue, model_id)
    if entry is None:
        ids = [m.get("id") for m in catalogue.get("data") or []
               if isinstance(m, dict) and isinstance(m.get("id"), str)]
        near = difflib.get_close_matches(model_id, ids, n=1)
        return jsonify({"ok": False, "message": f"OpenRouter has no model called "
                        f"{model_id}." + (f" Did you mean {near[0]}?" if near else "")})

    cost = None if is_router(model_id) else estimate_cost(entry)
    if is_router(model_id):
        price = "its price depends on the model it picks"
    elif cost is None:
        price = "its price isn't listed"
    elif cost == 0:
        price = "free"
    else:   # two significant figures, never 5e-05: "about $0.00049"
        price = f"about ${float(f'{cost:.2g}'):.10f}".rstrip("0") + " a runsheet"
    thinks = entry.get("reasoning") if isinstance(entry.get("reasoning"), dict) else {}
    if reasoning_for(model_id, catalogue):
        note = " Its reasoning is kept to the minimum."
    elif thinks.get("mandatory") or thinks.get("default_enabled"):
        note = (" It reasons before every answer, so runsheets take longer "
                "and cost more than that.")
    else:
        note = ""
    return jsonify({"ok": True, "cost_per_parse": cost,
                    "message": f"OpenRouter has it — {price}.{note}"})


@bp.route("/api/whats_new", methods=["GET"])
def get_whats_new():
    """Whether to show the once-per-version what's-new popup, and its notes.

    Shows when the running VERSION differs from the last one this install
    recorded — which catches the in-app updater's relaunch AND a manually
    installed DMG, because the trigger is the version change itself, not
    the update action.

    A fresh install (no recorded version) never shows: nothing is "new"
    to someone seeing the app for the first time — their first sight
    should be the welcome greeter, not a changelog. Recording the current
    version here is what arms the popup for their NEXT update.

    Deliberately does NOT mark the version seen — only the dismiss POST
    does. If the app dies between this call and the popup rendering, the
    notes survive to the next launch instead of being silently eaten.
    """
    last = (load_settings().get("last_seen_version") or "").strip()
    if not last:
        save_settings({"last_seen_version": VERSION})
        return jsonify({"show": False, "version": VERSION, "notes": []})
    if last != VERSION:
        stats.track("whats_new_shown", from_version=last)
    return jsonify({
        "show":    last != VERSION,
        "version": VERSION,
        "notes":   list(WHATS_NEW)[:3],
    })


@bp.route("/api/release_notes", methods=["GET"])
def get_release_notes():
    """What changed across the last few releases — for the version badge.

    Distinct from /api/whats_new in two ways that matter: it spans several
    versions rather than only the running one, and it is READ-ONLY. It must
    never mark a version seen, or an operator glancing at the changelog
    would silently rob themselves of the popup after their next update.

    Served from RELEASE_NOTES in config.py rather than the GitHub API on
    purpose — a booth with no internet still gets its changelog, and the
    published release bodies have turned out to be an unreliable source
    (several are GitHub's auto-generated "What's Changed" list).
    """
    return jsonify({"current": VERSION, "releases": recent_release_notes(3)})


@bp.route("/api/whats_new/seen", methods=["POST"])
def post_whats_new_seen():
    """The popup was dismissed — never show these notes again.

    save_settings merges into the file, so the operator's key/host are
    untouched.
    """
    save_settings({"last_seen_version": VERSION})
    return jsonify({"ok": True})


@bp.route("/api/settings", methods=["GET"])
def get_settings():
    # The UI has successfully reached the backend, so this launch is not
    # a "won't open" case — clear the boot marker. This is the first call
    # the front end makes, and doing it here (not on every poll) keeps it
    # to one filesystem touch per run.
    stats.boot_ok()
    s = load_settings()
    pp_root = find_pp_root()
    s["pp_root"] = pp_root
    s["library_dirs"] = find_library_dirs(pp_root)
    s["platform"] = sys.platform
    s["version"] = VERSION
    s["data_dir"] = str(DATA_DIR)
    return jsonify(s)


@bp.route("/api/settings", methods=["POST"])
def post_settings():
    body = request.get_json(silent=True) or {}
    # Read BEFORE writing — this is the only moment the old values still
    # exist, and diffing here rather than in the browser means every writer
    # is covered, including the ones that bypass the UI's autosave (the
    # model dropdown, and the port-discovery writeback that saves without
    # anyone touching the keyboard).
    before = load_settings()
    save_settings(body)
    # Apply the analytics toggle immediately — waiting for a restart to
    # honour "turn this off" is not a real opt-out. Deliberately before
    # track(): someone who just switched analytics OFF must not have that
    # very action phoned home.
    if "stats_enabled" in body:
        stats.set_enabled(bool(body.get("stats_enabled")))
    # keys= is kept so existing charts don't go blank; it is now the least
    # informative thing in the event.
    stats.track("settings_saved", keys=len(body),
                **stats.settings_change_props(before, body))
    return jsonify({"ok": True})


@bp.route("/api/media_folders", methods=["POST"])
def post_media_folders():
    """Save which Media-bin folders one service draws on, each one's job,
    and what the church says each holds — from Settings → Service folders
    or the folder picker under Step 1.
    {"service": "Summit", "template": uuid?, "folders": [...],
     "jobs": {folder: job}, "notes": {folder: text}}.
    A job that isn't one of media_match.JOBS is dropped, and the folder's
    name decides it instead.

    Upserts one row in settings["media_folders_by_service"] rather than
    taking the whole list from the browser, and checks every value: these
    are names the operator typed or ProPresenter returned, and they go
    back out into the page and a model prompt. With a `template`, the row
    is that template's (one per template). Without one, rows are the same
    service when their words are (media_match.tokens), so "Summit" and
    "summit " are one row. An empty `folders` removes the row.
    """
    body = request.get_json(silent=True)
    body = body if isinstance(body, dict) else {}
    named = body.get("service")
    # A string only: str(["Summit"]) is "['Summit']", which still reads as
    # the word summit and would have been saved as a row.
    service = named.strip()[:120] if isinstance(named, str) else ""
    words = service_words(service)
    template = body.get("template")
    try:
        if template and not isinstance(template, str):
            raise ValueError("not text")
        template = pp_id(template) if template else ""
    except ValueError:
        return jsonify({"ok": False, "error": "That isn't a ProPresenter template."}), 400
    if not (words or template):
        return jsonify({"ok": False,
                        "error": "Say which service these folders are for."}), 400
    raw = body.get("folders")
    folders = list(dict.fromkeys(
        f.strip()[:200] for f in (raw if isinstance(raw, list) else [])
        if isinstance(f, str) and f.strip()))[:50]
    same = (lambda r: r.get("template") == template) if template else (
        lambda r: not r.get("template")
        and service_words(str(r.get("match") or "")) == words)
    saved = [r for r in load_settings().get("media_folders_by_service") or []
             if isinstance(r, dict)]
    old = next((r for r in saved if same(r)), {})
    rows = [r for r in saved if not same(r)]
    raw = body.get("jobs")
    jobs = {f: raw[f] for f in folders
            if isinstance(raw, dict) and raw.get(f) in JOBS}
    # The picker under Step 1 has no notes box: a save from it keeps the
    # notes written in Settings for the folders still ticked.
    raw = body.get("notes") if "notes" in body else old.get("notes")
    notes = {f: " ".join(raw[f].split())[:200] for f in folders
             if isinstance(raw, dict) and isinstance(raw.get(f), str)
             and raw[f].strip()}
    if folders:
        rows.append({"match": service, "folders": folders, "jobs": jobs,
                     **({"template": template} if template else {}),
                     **({"notes": notes} if notes else {})})
    save_settings({"media_folders_by_service": rows})
    return jsonify({"ok": True, "rows": rows})


@bp.route("/api/service_folders", methods=["GET"])
def get_service_folders():
    """Everything Settings → Service folders shows: each template in
    ProPresenter with the folders whose names look like its service
    (`suggested`, a one-click start), the rows saved for templates and
    services, and the Media bin's folders to choose from, each with the
    job its name suggests. ProPresenter not answering still returns the
    saved rows, with `pp_ok` false, so the section can say so instead of
    going blank.
    """
    settings = load_settings()
    rows = [r for r in settings.get("media_folders_by_service") or []
            if isinstance(r, dict)]
    playlists, bin_items = [], []
    try:
        base = pp_base(settings.get("pp_host"), settings.get("pp_port"))
        playlists = fetch_pp_playlists(base)       # [] when PP doesn't answer
        bin_items = fetch_media_bin(base)
    except Exception:
        log.info("Service folders: ProPresenter didn't answer", exc_info=True)
    folders = [{**f, "job": folder_job(f["name"])} for f in bin_folders(bin_items)]
    named = [p for p in template_candidates(playlists) if p.get("uuid")]
    names = [p.get("name", "") for p in named]
    templates = [{"uuid": p["uuid"], "name": p.get("name", ""),
                  "suggested": recommended_folders(bin_items, p.get("name", ""),
                                                   rows, names)[:6]}
                 for p in named]
    # No playlists and no folders at all is ProPresenter not answering, not
    # a ProPresenter with nothing in it.
    return jsonify({"pp_ok": bool(playlists or folders), "templates": templates,
                    "rows": rows, "bin_folders": folders})
