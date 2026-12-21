"""Structured strength / gym workouts via the Peaksware strength API.

Endurance workouts (`tp_create_workout`) use the main TrainingPeaks fitness API
with power/HR/pace interval structures. Strength workouts are a completely
different model — `workoutType: "StructuredStrength"` posted to the Peaksware
strength API (`api.peakswaresb.com`, same Bearer token we already use for
`tp_analyze_workout`). Exercises come from a library (numeric string IDs): the
built-in ones are baked into `tp_mcp/data/exercises.json`, and the live list
(`GET libraryContent`) adds the user's own custom exercises. `tp_search_exercises`
merges both and falls back to the baked catalogue when the live call fails.

Verified against the live API:
  • create  → POST   /rx/activity/v1/workouts/save        (returns numeric id)
  • update  → POST   /rx/activity/v1/workouts/save        (SAME endpoint — it is an
              UPSERT keyed on the numeric `id`; posting a document that carries an
              existing id edits in place and returns that same id, with no duplicate
              appearing on the calendar)
  • list    → GET    /rx/activity/v1/workouts/calendar/{calendarId}/{start}/{end}
              (bare JSON array of workout summaries — the ONLY discovery route;
              strength workouts never appear in the /fitness/v6 endpoints)
  • detail  → GET    /rx/activity/v1/workouts/{id}         (full blocks/sets, {data} wrapper)
  • summary → GET    /rx/activity/v1/workouts/{id}/summary
  • delete  → DELETE /rx/activity/v1/workouts/{id}
  • library → GET    /rx/activity/v1/libraryContent
              ({data: {exercises, blocks, muscleGroups}}; each exercise is
              {exerciseId, title, canEdit, ownerId, searchAttributes{primaryMuscleGroups,
              secondaryMuscleGroups, alternateTitles}} — no parameters; `canEdit`
              marks the user's own exercises)
  • custom exercises (probed 2026-12-20, live API):
      GET    /rx/activity/v1/exercises/{id}       → {data: exercise}
      POST   /rx/activity/v1/exercises (no body)  → {data: blank model} with a
             temporary UUID id and default Reps + WeightLb parameters; nothing
             is stored yet (GET on that id is 404)
      PUT    /rx/activity/v1/exercises (full exercise) → {data: exercise}; for a
             model from POST it creates the exercise and replaces the UUID with a
             numeric id, for an existing id it updates. A partial body is 404
             "Could not find exercise", so an update is GET → mutate → PUT.
             Empty title → 400 {errors: {title: [...]}}; unknown parameter or
             more than 3 parameters → 400 "Invalid exercise".
      DELETE /rx/activity/v1/exercises/{id}       → {data: <numeric id>}; 404 after
      GET    /rx/activity/v1/parameters/exercise  → bare list of the parameter
             objects an exercise may carry ({parameter, title, unit, category, range})
    A workout prescription needs only `exercise: {id, title, parameters: []}` for
    a custom id too; the server enriches it exactly like a built-in one.
  • exercise history (probed 2026-12-20, live API):
      GET /rx/activity/v1/analytics/{calendarId}/exercise/{exerciseId}?limit=N
      → bare list, newest first, of {workoutId, title, prescribedDateTime,
      completedDateTime, prescriptions[]} with the same prescription shape as a
      workout detail. Without `limit` it returns one entry; an unused or unknown
      exercise id returns [].
  • a prescription must declare its own `parameters` (the prescribed columns),
    distinct from the exercise's library parameters and each set's values;
  • parameter metadata may be minimal (`{parameter, inputFormat}`);
  • Superset/Circuit blocks require an equal number of sets across exercises.

Update semantics (probed 2026-08-02, live API):
  • PARTIAL PAYLOADS ARE REJECTED. Posting `{id, blocks}` alone returns 400 with
    `calendarId`, `workoutType` and `prescribedDate` all "required". An update
    must therefore GET the full document, mutate it, and post the whole thing
    back — which is also what makes updates non-destructive.
  • A full-document round-trip preserves EVERYTHING the server owns. Verified on
    a Garmin-synced workout: `completedTss`, `completedTssSource`,
    `completedIntensityFactor`, `completionSource`, `startDateTime`,
    `completedDateTime`, `executedDurationInSeconds` and the attached FIT `files`
    all survived untouched; `lastUpdatedAt` was the only field the server changed.
    This is why editing a device-synced workout must never be done as
    delete-then-recreate: the exercise detail is reconstructible, the HR-derived
    training load is not.
  • Completion is flagged with `isComplete` (on blocks, prescriptions AND sets) —
    NOT `completed`, which the server accepts with a 200 and silently ignores,
    leaving `complianceState: "NoCompletion"`. Set `isComplete` at all three
    levels plus each parameter's `executedValue`, and the server recomputes
    compliance correctly (`Compliant` / 100%).
  • Sets carry an undocumented `setOrigin` field; it round-trips harmlessly.

This tool is intentionally unit-agnostic: it passes through whatever weight
parameter the caller supplies (`WeightKg`, `WeightLb`, `WeightPercentage`, …).
Choosing a default unit (e.g. kg) is the caller's concern, not the connector's.
"""

import asyncio
import datetime
import json
import logging
import uuid
from functools import lru_cache
from typing import Any

import httpx

from tp_mcp.client import TPClient

logger = logging.getLogger("tp-mcp")

STRENGTH_API_BASE = "https://api.peakswaresb.com"
STRENGTH_TIMEOUT = 30.0

# The full parameter catalogue (per exercise sets). Integer-format ones are
# whole counts; everything else is decimal. Anything outside this set is
# rejected so a typo can't silently produce an empty column.
_INTEGER_PARAMS = {"Reps", "RepsPerSide", "Cals"}
_KNOWN_PARAMS = _INTEGER_PARAMS | {
    "WeightKg", "WeightLb", "WeightPerSideKg", "WeightPerSideLb", "WeightPercentage",
    "Duration", "DistanceMeters", "DistanceKm", "DistanceFt", "DistanceYd",
    "DistanceMiles", "HeightCm", "HeightM", "HeightIn", "HeightFt",
    "RPE", "RIR", "Watts", "VelocityMetersPerSec",
}
_BLOCK_TYPES = {"WarmUp", "SingleExercise", "Superset", "Circuit", "CoolDown"}
# Blocks where every exercise must share the same number of sets (verified
# server constraint — otherwise save returns 400).
_EQUAL_SET_BLOCKS = {"Superset", "Circuit"}


def _input_format(parameter: str) -> str:
    return "Integer" if parameter in _INTEGER_PARAMS else "Decimal"


def _err(code: str, message: str) -> dict[str, Any]:
    return {"isError": True, "error_code": code, "message": message}


# ── Exercise catalogue (baked, offline) ─────────────────────────────────────
#
# PROVENANCE of `tp_mcp/data/exercises.json` (944 exercises):
#   The Peaksware strength API lists the library (`GET libraryContent`) without
#   parameters or video; each exercise IS readable individually by its numeric id (same
#   `api.peakswaresb.com` host + Bearer token as the workout endpoints). This
#   file is a one-time static snapshot built by fetching the exercises by id and
#   projecting each to the fields the tools use (id, title, videoUrl,
#   primary/secondary MuscleGroups, parameters). TP's library changes rarely;
#   the snapshot is refreshable by re-fetching by id if it ever drifts. It is
#   data, not code — reviewers can skip its contents.


@lru_cache(maxsize=1)
def _catalogue() -> dict[str, dict[str, Any]]:
    """The built-in exercise library, keyed by string id.

    Static snapshot baked from the per-id Peaksware endpoint — see the
    PROVENANCE note above for how it was generated / how to refresh it."""
    try:
        from importlib.resources import files

        text = files("tp_mcp").joinpath("data/exercises.json").read_text(encoding="utf-8")
    except Exception:  # dev / editable install fallback
        from pathlib import Path

        path = Path(__file__).resolve().parent.parent / "data" / "exercises.json"
        text = path.read_text(encoding="utf-8")
    return json.loads(text)


async def tp_search_exercises(
    query: str,
    limit: int = 20,
    muscle_group: str | None = None,
) -> dict[str, Any]:
    """Search the exercise library by name: built-in plus the user's custom exercises.

    Custom exercises come from the live library and carry `custom: True`; when
    that call fails the search still answers from the baked catalogue.

    Args:
        query: Substring to match against exercise titles (case-insensitive).
            Empty query with a muscle_group returns exercises for that muscle.
        limit: Max results (1-100).
        muscle_group: Optional filter on primary/secondary muscle group
            (case-insensitive substring, e.g. "glute", "ham").

    Returns:
        Dict with `count` and `exercises` (id, title, video_url, muscle_groups,
        and the parameter names the exercise natively prescribes).
    """
    q = (query or "").strip().lower()
    mg = (muscle_group or "").strip().lower()
    limit = max(1, min(int(limit or 20), 100))
    if not q and not mg:
        return _err("VALIDATION_ERROR", "Provide a search query or a muscle_group.")

    baked = _catalogue()
    custom: dict[str, dict[str, Any]] = {}
    access = None
    try:
        async with TPClient() as client:
            _, access, err = await _access(client)
            if not err and access:
                live = await _live_exercises(access)
                custom = {k: v for k, v in live.items() if k not in baked}
    except Exception:
        logger.debug("Live exercise library unavailable; searching the baked catalogue only")

    out: list[dict[str, Any]] = []
    for ex in {**custom, **baked}.values():
        if q and q not in ex["title"].lower():
            continue
        if mg:
            groups = " ".join(
                ex.get("primaryMuscleGroups", []) + ex.get("secondaryMuscleGroups", [])
            ).lower()
            if mg not in groups:
                continue
        hit = {
            "id": ex["id"],
            "title": ex["title"],
            "video_url": ex.get("videoUrl"),
            "muscle_groups": ex.get("primaryMuscleGroups", []),
            "parameters": [p["parameter"] for p in ex.get("parameters", [])],
        }
        if ex["id"] in custom:
            hit["custom"] = True
        out.append(hit)
    # Rank exact / prefix matches first for a name query — BEFORE truncating, so
    # an exact match that sits past `limit` in catalogue order isn't dropped.
    if q:
        out.sort(key=lambda e: (e["title"].lower() != q, not e["title"].lower().startswith(q)))
    out = out[:limit]
    custom_hits = [hit for hit in out if hit.get("custom")]
    if custom_hits and access:
        details = await asyncio.gather(
            *(_exercise_call(access, "GET", f"exercises/{hit['id']}") for hit in custom_hits)
        )
        for hit, (detail, _) in zip(custom_hits, details, strict=True):
            if detail:
                hit["video_url"] = detail.get("videoUrl")
                hit["parameters"] = [p.get("parameter") for p in detail.get("parameters") or []]
    return {"count": len(out), "exercises": out}


# ── Payload construction ────────────────────────────────────────────────────


def _validate_blocks(
    blocks: list[dict[str, Any]], catalogue: dict[str, dict[str, Any]] | None = None
) -> str | None:
    """Return an error string if the blocks are invalid, else None."""
    if not blocks:
        return "At least one block with one exercise is required."
    catalogue = catalogue or _catalogue()
    for bi, block in enumerate(blocks):
        btype = block.get("type", "SingleExercise")
        if btype not in _BLOCK_TYPES:
            return f"block[{bi}].type {btype!r} is invalid. Allowed: {sorted(_BLOCK_TYPES)}."
        exercises = block.get("exercises") or []
        if not exercises:
            return f"block[{bi}] ({btype}) has no exercises."
        set_counts = []
        for ei, ex in enumerate(exercises):
            eid = str(ex.get("id", "")).strip()
            if eid not in catalogue:
                return f"block[{bi}].exercise[{ei}] id {eid!r} not in the exercise library."
            sets = ex.get("sets") or []
            if not sets:
                return f"block[{bi}].exercise[{ei}] ({catalogue[eid]['title']}) has no sets."
            set_counts.append(len(sets))
            for si, s in enumerate(sets):
                if not isinstance(s, dict) or not s:
                    return f"block[{bi}].exercise[{ei}].set[{si}] must be a non-empty map of parameter→value."
                bad = [p for p in s if p not in _KNOWN_PARAMS]
                if bad:
                    return (
                        f"block[{bi}].exercise[{ei}].set[{si}] has unknown parameter(s) {bad}. "
                        f"Allowed: {sorted(_KNOWN_PARAMS)}."
                    )
        if btype in _EQUAL_SET_BLOCKS and len(set(set_counts)) > 1:
            return (
                f"block[{bi}] ({btype}) requires the same number of sets for every "
                f"exercise (got {set_counts})."
            )
    return None


def _u() -> str:
    return str(uuid.uuid4())


def _build_prescription(ex: dict[str, Any], catalogue: dict[str, Any]) -> dict[str, Any]:
    eid = str(ex["id"])
    meta = catalogue[eid]
    sets_in = ex.get("sets") or []
    # Prescribed columns = union of parameters used across this exercise's sets,
    # in first-seen order.
    columns: list[str] = []
    for s in sets_in:
        for p in s:
            if p not in columns:
                columns.append(p)
    sets_out = []
    for s in sets_in:
        values = [
            {
                "id": _u(),
                "parameter": p,
                "prescribedValue": str(v),
                "executedValue": None,
                "inputFormat": _input_format(p),
            }
            for p, v in s.items()
        ]
        sets_out.append({"id": _u(), "parameterValues": values})
    return {
        "id": _u(),
        # Send only id + title; the server enriches the exercise's parameter
        # metadata from its own library. (Our baked catalogue flattens `unit`
        # to a string for search, which the save API rejects.)
        "exercise": {"id": eid, "title": meta["title"], "parameters": []},
        "parameters": [{"parameter": p, "inputFormat": _input_format(p)} for p in columns],
        "sets": sets_out,
        "coachNotes": ex.get("notes"),
        "setSummaryTemplate": None,
    }


def _build_payload(
    athlete_id: int,
    date: str,
    title: str,
    blocks: list[dict[str, Any]],
    instructions: str | None,
    catalogue: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    catalogue = catalogue or _catalogue()
    blocks_out = []
    total_sets = 0
    for block in blocks:
        prescs = [_build_prescription(ex, catalogue) for ex in block["exercises"]]
        total_sets += sum(len(p["sets"]) for p in prescs)
        blocks_out.append(
            {
                "id": _u(),
                "blockType": block.get("type", "SingleExercise"),
                "title": block.get("title"),
                "coachNotes": block.get("notes"),
                "prescriptions": prescs,
            }
        )
    return {
        "id": _u(),
        "workoutType": "StructuredStrength",
        "calendarId": athlete_id,
        "title": title,
        "prescribedDate": date,
        "instructions": instructions,
        "blocks": blocks_out,
        "snapshot": {
            "totalBlocks": len(blocks_out),
            "completedBlocks": 0,
            "totalSets": total_sets,
            "completedSets": 0,
        },
    }


# ── Auth boilerplate (mirrors analyze.py — strength API is a different host) ──


async def _access(client: TPClient) -> tuple[int | None, str | None, dict[str, Any] | None]:
    athlete_id = await client.ensure_athlete_id()
    if not athlete_id:
        return None, None, _err("AUTH_INVALID", "Could not get athlete ID. Re-authenticate.")
    token = await client._ensure_access_token()
    if not token.success:
        return None, None, _err("AUTH_INVALID", token.message or "Failed to obtain access token.")
    access = client._token_cache.access_token
    if not access:
        return None, None, _err("AUTH_INVALID", "No access token available. Re-authenticate.")
    return athlete_id, access, None


def _headers(access: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {access}",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Origin": "https://app.trainingpeaks.com",
        "Referer": "https://app.trainingpeaks.com/",
    }


async def _exercise_call(
    access: str, method: str, path: str, body: Any = None, noun: str = "exercise"
) -> tuple[Any, dict[str, Any] | None]:
    try:
        async with httpx.AsyncClient(timeout=STRENGTH_TIMEOUT) as h:
            r = await h.request(
                method,
                f"{STRENGTH_API_BASE}/rx/activity/v1/{path}",
                headers=_headers(access),
                json=body,
            )
    except httpx.TimeoutException:
        return None, _err("NETWORK_ERROR", "Exercise library request timed out.")
    except httpx.RequestError:
        logger.exception("Network error calling the exercise library")
        return None, _err("NETWORK_ERROR", "A network error occurred.")

    if r.status_code == 200:
        payload = r.json()
        return (payload.get("data") if isinstance(payload, dict) else payload), None
    try:
        errs = r.json().get("errors")
    except Exception:
        errs = None
    if errs:
        return None, _err("API_ERROR", f"Strength API rejected the {noun}: {errs}")
    if r.status_code == 404:
        return None, _err("NOT_FOUND", f"{noun.capitalize()} not found.")
    if method == "PUT" and r.status_code in (402, 403):
        return None, _err(
            "PREMIUM_REQUIRED",
            f"TrainingPeaks refused to save the custom exercise (HTTP {r.status_code}). "
            "Saving custom exercises needs a TrainingPeaks Premium account.",
        )
    return None, _map_status(r.status_code, r.text)


async def _live_exercises(access: str) -> dict[str, dict[str, Any]]:
    data, err = await _exercise_call(access, "GET", "libraryContent")
    if err:
        return {}
    return {
        str(e["exerciseId"]): {
            "id": str(e["exerciseId"]),
            "title": e.get("title") or "",
            "primaryMuscleGroups": (e.get("searchAttributes") or {}).get("primaryMuscleGroups") or [],
            "secondaryMuscleGroups": (e.get("searchAttributes") or {}).get("secondaryMuscleGroups") or [],
            "canEdit": bool(e.get("canEdit")),
        }
        for e in (data or {}).get("exercises") or []
    }


async def _catalogue_with_live(
    blocks: list[dict[str, Any]], access: str
) -> dict[str, dict[str, Any]]:
    catalogue = _catalogue()
    ids = {str(ex.get("id", "")).strip() for b in blocks for ex in b.get("exercises") or []}
    if ids <= catalogue.keys():
        return catalogue
    return {**await _live_exercises(access), **catalogue}


def _map_status(status: int, body: str) -> dict[str, Any]:
    if status == 401:
        return _err("AUTH_EXPIRED", "Session expired. Run 'tp-mcp auth' to re-authenticate.")
    if status == 403:
        return _err("AUTH_INVALID", "Access denied. Check permissions or re-authenticate.")
    if status == 404:
        return _err("NOT_FOUND", "Strength workout not found.")
    if status == 429:
        return _err("RATE_LIMITED", "Rate limited. Please wait before retrying.")
    return _err("API_ERROR", f"Strength API error: {status} {body[:200]}")


# ── Tools ───────────────────────────────────────────────────────────────────


async def tp_create_strength_workout(
    date: str,
    title: str,
    blocks: list[dict[str, Any]],
    instructions: str | None = None,
) -> dict[str, Any]:
    """Create a structured strength (gym) workout on the athlete's calendar.

    Args:
        date: Planned date, YYYY-MM-DD.
        title: Workout title (e.g. "Upper Body").
        blocks: Ordered list of blocks. Each block is
            {"type": "WarmUp"|"SingleExercise"|"Superset"|"Circuit"|"CoolDown",
             "title": optional, "notes": optional,
             "exercises": [{"id": "<library id from tp_search_exercises>",
                            "notes": optional,
                            "sets": [{"Reps": "10", "WeightKg": "60"}, ...]}]}.
            Set values are a map of parameter name → value (strings or numbers).
            Weight unit is the caller's choice (WeightKg / WeightLb / …).
            For Superset / Circuit blocks every exercise must have the same
            number of sets.
        instructions: Optional free-text instructions for the whole session.

    Returns:
        Dict with the created `workout_id`, date, title, and block/set counts.
    """
    if not str(date).strip():
        return _err("VALIDATION_ERROR", "date is required (YYYY-MM-DD).")
    if not str(title).strip():
        return _err("VALIDATION_ERROR", "title is required.")
    if not isinstance(blocks, list):
        return _err("VALIDATION_ERROR", "blocks must be a list.")

    async with TPClient() as client:
        athlete_id, access, err = await _access(client)
        if err:
            return err
        catalogue = await _catalogue_with_live(blocks, access)
        invalid = _validate_blocks(blocks, catalogue)
        if invalid:
            return _err("VALIDATION_ERROR", invalid)
        payload = _build_payload(
            athlete_id, date.strip(), title.strip(), blocks, instructions, catalogue
        )
        try:
            async with httpx.AsyncClient(timeout=STRENGTH_TIMEOUT) as h:
                r = await h.post(
                    f"{STRENGTH_API_BASE}/rx/activity/v1/workouts/save",
                    headers=_headers(access),
                    json=payload,
                )
        except httpx.TimeoutException:
            return _err("NETWORK_ERROR", "Strength create timed out.")
        except httpx.RequestError:
            logger.exception("Network error creating strength workout")
            return _err("NETWORK_ERROR", "A network error occurred.")

        if r.status_code != 200:
            body = r.text
            # Surface the server's field-level validation verbatim — it is precise.
            try:
                errs = r.json().get("errors")
                if errs:
                    return _err("API_ERROR", f"Strength API rejected the workout: {errs}")
            except Exception:
                pass
            return _map_status(r.status_code, body)

        data = r.json().get("data", {})
        snap = data.get("snapshot") or payload["snapshot"]
        return {
            "workout_id": str(data.get("id")),
            "date": date.strip(),
            "title": title.strip(),
            "total_blocks": snap.get("totalBlocks"),
            "total_sets": snap.get("totalSets"),
        }


def _recount(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    """Recompute the snapshot counters from the blocks themselves.

    Counts actual `isComplete` flags rather than assuming, so the snapshot stays
    honest when a partially-completed workout is edited or appended to.
    """
    total_sets = completed_sets = 0
    total_pres = completed_pres = 0
    completed_blocks = 0
    for b in blocks:
        block_pres = b.get("prescriptions") or []
        total_pres += len(block_pres)
        block_sets = 0
        block_done = 0
        for p in block_pres:
            sets = p.get("sets") or []
            done = sum(1 for s in sets if s.get("isComplete"))
            total_sets += len(sets)
            completed_sets += done
            block_sets += len(sets)
            block_done += done
            if sets and done == len(sets):
                completed_pres += 1
        if block_sets and block_done == block_sets:
            completed_blocks += 1
    return {
        "totalBlocks": len(blocks),
        "completedBlocks": completed_blocks,
        "totalSets": total_sets,
        "completedSets": completed_sets,
        "totalPrescriptions": total_pres,
        "completedPrescriptions": completed_pres,
    }


def _mark_complete(blocks: list[dict[str, Any]]) -> None:
    """Mark every block/prescription/set complete, mirroring prescribed→executed.

    In-place. Used when logging a session that has already been performed, so
    TrainingPeaks shows executed sets/reps/volume rather than an unstarted plan.
    An existing `executedValue` is never overwritten — only blanks are filled.
    """
    for b in blocks:
        b["isComplete"] = True
        for p in b.get("prescriptions") or []:
            for s in p.get("sets") or []:
                s["isComplete"] = True
                for pv in s.get("parameterValues") or []:
                    if pv.get("executedValue") is None:
                        pv["executedValue"] = pv.get("prescribedValue")


def _iso_date(value: Any) -> str | None:
    try:
        return datetime.date.fromisoformat(str(value).strip()).isoformat()
    except ValueError:
        return None


def _clock_time(value: Any) -> str | None:
    try:
        return datetime.time.fromisoformat(str(value).strip()).strftime("%H:%M:%S")
    except ValueError:
        return None


def _exercise_outline(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "block": bi,
            "id": str((p.get("exercise") or {}).get("id")),
            "title": (p.get("exercise") or {}).get("title"),
            "sets": len(p.get("sets") or []),
        }
        for bi, b in enumerate(blocks)
        for p in b.get("prescriptions") or []
    ]


def _apply_exercise_edits(blocks: list[dict[str, Any]], edits: list[dict[str, Any]]) -> str | None:
    emptied: list[dict[str, Any]] = []
    for i, change in enumerate(edits):
        where = f"exercise_edits[{i}]"
        if not isinstance(change, dict):
            return f"{where} must be an object."
        eid = str(change.get("id", "")).strip()
        only_block = change.get("block")
        hits = [
            (bi, pi)
            for bi, b in enumerate(blocks)
            for pi, p in enumerate(b.get("prescriptions") or [])
            if str((p.get("exercise") or {}).get("id")) == eid and only_block in (None, bi)
        ]
        if not hits:
            return f"{where}: exercise id {eid!r} is not in this workout. Present: {_exercise_outline(blocks)}."
        if len(hits) > 1:
            return (
                f"{where}: exercise id {eid!r} is in blocks {[bi for bi, _ in hits]}; "
                "pass `block` (0-based) to pick one."
            )
        bi, pi = hits[0]
        prescriptions = blocks[bi]["prescriptions"]
        if change.get("remove"):
            del prescriptions[pi]
            if not prescriptions:
                emptied.append(blocks[bi])
            continue
        if "sets" not in change and "notes" not in change:
            return f"{where} needs sets, notes or remove."
        prescription = prescriptions[pi]
        if "sets" in change:
            title = prescription["exercise"].get("title")
            if any(s.get("isComplete") for s in prescription.get("sets") or []):
                return f"{where}: {title} already has completed sets; its sets cannot be replaced."
            one = {eid: {"title": title}}
            invalid = _validate_blocks([{"exercises": [{"id": eid, "sets": change["sets"]}]}], one)
            if invalid:
                return f"{where}: {invalid}"
            built = _build_prescription({"id": eid, "sets": change["sets"]}, one)
            prescription["parameters"] = built["parameters"]
            prescription["sets"] = built["sets"]
        if "notes" in change:
            prescription["coachNotes"] = change["notes"]
    blocks[:] = [b for b in blocks if not any(b is gone for gone in emptied)]
    for bi, b in enumerate(blocks):
        counts = [len(p.get("sets") or []) for p in b.get("prescriptions") or []]
        if b.get("blockType") in _EQUAL_SET_BLOCKS and len(set(counts)) > 1:
            return (
                f"block[{bi}] ({b.get('blockType')}) requires the same number of sets "
                f"for every exercise (got {counts})."
            )
    return None


def _blocks_as_input(
    doc: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    catalogue: dict[str, dict[str, Any]] = {}
    blocks = []
    for b in doc.get("blocks") or []:
        exercises = []
        for p in b.get("prescriptions") or []:
            exercise = p.get("exercise") or {}
            eid = str(exercise.get("id"))
            catalogue[eid] = {"title": exercise.get("title")}
            sets = []
            for s in p.get("sets") or []:
                values = {}
                for pv in s.get("parameterValues") or []:
                    planned = pv.get("prescribedValue")
                    value = planned if planned not in (None, "") else pv.get("executedValue")
                    if value not in (None, ""):
                        values[pv.get("parameter")] = value
                if values:
                    sets.append(values)
            if sets:
                exercises.append({"id": eid, "notes": p.get("coachNotes"), "sets": sets})
        if exercises:
            blocks.append(
                {
                    "type": b.get("blockType"),
                    "title": b.get("title"),
                    "notes": b.get("coachNotes"),
                    "exercises": exercises,
                }
            )
    return blocks, catalogue


async def tp_copy_strength_workout(
    workout_id: str, date: str, title: str | None = None
) -> dict[str, Any]:
    wid = str(workout_id).strip()
    if not wid:
        return _err("VALIDATION_ERROR", "workout_id is required.")
    target = _iso_date(date)
    if not target:
        return _err("VALIDATION_ERROR", "date must be YYYY-MM-DD.")
    async with TPClient() as client:
        athlete_id, access, err = await _access(client)
        if err or not access or not athlete_id:
            return err or _err("AUTH_INVALID", "No access token available. Re-authenticate.")
        doc, err = await _exercise_call(access, "GET", f"workouts/{wid}", noun="strength workout")
        if err:
            return err
        if not doc:
            return _err("NOT_FOUND", "Strength workout not found.")
        blocks, catalogue = _blocks_as_input(doc)
        invalid = _validate_blocks(blocks, catalogue)
        if invalid:
            return _err("VALIDATION_ERROR", f"Cannot copy workout {wid}: {invalid}")
        payload = _build_payload(
            athlete_id,
            target,
            str(title).strip() if title else doc.get("title"),
            blocks,
            doc.get("instructions"),
            catalogue,
        )
        saved, err = await _exercise_call(
            access, "POST", "workouts/save", payload, noun="strength workout"
        )
    if err:
        return err
    return {
        "workout_id": str((saved or {}).get("id")),
        "copied_from": wid,
        "date": target,
        "title": payload["title"],
        "exercises": _exercise_outline(payload["blocks"]),
    }


async def tp_update_strength_workout(
    workout_id: str,
    blocks: list[dict[str, Any]] | None = None,
    title: str | None = None,
    instructions: str | None = None,
    mode: str = "replace",
    mark_complete: bool = False,
    dry_run: bool = False,
    date: str | None = None,
    start_time: str | None = None,
    exercise_edits: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Update an existing strength workout in place (blocks, title, instructions).

    Fetches the full workout, applies the requested changes, and posts the whole
    document back to the upsert endpoint. Everything not explicitly changed is
    preserved — including Garmin-derived training load and the attached FIT file
    — which makes this the correct way to fill in a device-synced workout that
    arrived with an empty structure. Never delete-and-recreate for that: the
    exercise detail can be rebuilt, the HR-derived TSS cannot.

    Args:
        workout_id: The strength workout ID (from tp_get_strength_workouts).
        blocks: Optional replacement/additional blocks, same shape as
            tp_create_strength_workout. Omit to leave the structure alone (e.g.
            when only retitling, or only marking an existing plan complete).
        title: Optional new title.
        instructions: Optional new session instructions.
        mode: "replace" (default) swaps the block list for `blocks`; "append"
            adds them after the existing blocks.
        mark_complete: Mark every set complete and copy prescribed values into
            executed ones, so the workout reports real volume and compliance.
            Use when logging a session already performed. Existing executed
            values are left untouched.
        dry_run: Validate and build the update, report what would change, but
            send nothing.

    Returns:
        Dict with the workout_id, before/after block and set counts, the fields
        changed, and (for dry runs) `dry_run: True` with nothing written.
    """
    wid = str(workout_id).strip()
    if not wid:
        return _err("VALIDATION_ERROR", "workout_id is required.")
    if mode not in ("replace", "append"):
        return _err("VALIDATION_ERROR", f"mode must be 'replace' or 'append', got {mode!r}.")
    if blocks is not None and not isinstance(blocks, list):
        return _err("VALIDATION_ERROR", "blocks must be a list.")
    if blocks is not None and exercise_edits:
        return _err("VALIDATION_ERROR", "Pass blocks or exercise_edits, not both.")
    if exercise_edits is not None and not isinstance(exercise_edits, list):
        return _err("VALIDATION_ERROR", "exercise_edits must be a list.")
    if date is not None:
        date = _iso_date(date)
        if not date:
            return _err("VALIDATION_ERROR", "date must be YYYY-MM-DD.")
    if start_time is not None:
        start_time = _clock_time(start_time)
        if not start_time:
            return _err("VALIDATION_ERROR", "start_time must be HH:MM (24-hour).")
    if (
        blocks is None
        and title is None
        and instructions is None
        and date is None
        and start_time is None
        and not exercise_edits
        and not mark_complete
    ):
        return _err(
            "VALIDATION_ERROR",
            "Nothing to update: provide blocks, exercise_edits, title, instructions, "
            "date, start_time or mark_complete.",
        )

    async with TPClient() as client:
        _, access, err = await _access(client)
        if err:
            return err
        catalogue = _catalogue()
        if blocks is not None:
            catalogue = await _catalogue_with_live(blocks, access)
            invalid = _validate_blocks(blocks, catalogue)
            if invalid:
                return _err("VALIDATION_ERROR", invalid)
        try:
            async with httpx.AsyncClient(timeout=STRENGTH_TIMEOUT) as h:
                r = await h.get(
                    f"{STRENGTH_API_BASE}/rx/activity/v1/workouts/{wid}",
                    headers=_headers(access),
                )
                if r.status_code != 200:
                    return _map_status(r.status_code, r.text)
                doc = r.json().get("data") or {}
                if not doc:
                    return _err("NOT_FOUND", "Strength workout not found.")

                before = dict(doc.get("snapshot") or {})
                changed: list[str] = []

                if blocks is not None:
                    new_blocks = [
                        {
                            "id": _u(),
                            "blockType": b.get("type", "SingleExercise"),
                            "title": b.get("title"),
                            "coachNotes": b.get("notes"),
                            "prescriptions": [
                                _build_prescription(ex, catalogue) for ex in b["exercises"]
                            ],
                        }
                        for b in blocks
                    ]
                    if mode == "append":
                        doc["blocks"] = (doc.get("blocks") or []) + new_blocks
                    else:
                        doc["blocks"] = new_blocks
                    changed.append(f"blocks ({mode})")

                if exercise_edits:
                    invalid = _apply_exercise_edits(doc.setdefault("blocks", []), exercise_edits)
                    if invalid:
                        return _err("VALIDATION_ERROR", invalid)
                    changed.append("exercise_edits")
                if date is not None:
                    doc["prescribedDate"] = date
                    changed.append("date")
                if start_time is not None:
                    doc["prescribedStartTime"] = start_time
                    changed.append("start_time")

                if title is not None:
                    doc["title"] = str(title).strip()
                    changed.append("title")
                if instructions is not None:
                    doc["instructions"] = instructions
                    changed.append("instructions")
                if mark_complete:
                    _mark_complete(doc.get("blocks") or [])
                    changed.append("mark_complete")

                doc["snapshot"] = _recount(doc.get("blocks") or [])

                if dry_run:
                    return {
                        "workout_id": wid,
                        "dry_run": True,
                        "changed": changed,
                        "sets_before": before.get("totalSets"),
                        "sets_after": doc["snapshot"]["totalSets"],
                        "blocks_before": before.get("totalBlocks"),
                        "blocks_after": doc["snapshot"]["totalBlocks"],
                        "date": doc.get("prescribedDate"),
                        "exercises": _exercise_outline(doc.get("blocks") or []),
                    }

                r = await h.post(
                    f"{STRENGTH_API_BASE}/rx/activity/v1/workouts/save",
                    headers=_headers(access),
                    json=doc,
                )
        except httpx.TimeoutException:
            return _err("NETWORK_ERROR", "Strength update timed out.")
        except httpx.RequestError:
            logger.exception("Network error updating strength workout")
            return _err("NETWORK_ERROR", "A network error occurred.")

        if r.status_code != 200:
            try:
                errs = r.json().get("errors")
                if errs:
                    return _err("API_ERROR", f"Strength API rejected the update: {errs}")
            except Exception:
                pass
            return _map_status(r.status_code, r.text)

        data = r.json().get("data") or {}
        snap = data.get("snapshot") or doc["snapshot"]
        returned = str(data.get("id")) if data.get("id") is not None else wid
        result = {
            "workout_id": returned,
            "title": doc.get("title"),
            "date": doc.get("prescribedDate"),
            "changed": changed,
            "blocks_before": before.get("totalBlocks"),
            "blocks_after": snap.get("totalBlocks"),
            "sets_before": before.get("totalSets"),
            "sets_after": snap.get("totalSets"),
            "completed_sets": snap.get("completedSets"),
        }
        # The upsert must edit in place; a different id means a duplicate was
        # created and the caller needs to know immediately.
        if returned != wid:
            result["warning"] = (
                f"Server returned id {returned}, expected {wid} — a duplicate may "
                f"have been created. Check the calendar for that date."
            )
        return result


async def tp_get_strength_summary(workout_id: str) -> dict[str, Any]:
    """Get a strength workout's compliance summary (blocks / sets completed).

    Args:
        workout_id: The strength workout ID (from tp_create_strength_workout).

    Returns:
        Dict with compliance state/percent and block/prescription/set totals.
    """
    wid = str(workout_id).strip()
    if not wid:
        return _err("VALIDATION_ERROR", "workout_id is required.")
    async with TPClient() as client:
        _, access, err = await _access(client)
        if err:
            return err
        try:
            async with httpx.AsyncClient(timeout=STRENGTH_TIMEOUT) as h:
                r = await h.get(
                    f"{STRENGTH_API_BASE}/rx/activity/v1/workouts/{wid}/summary",
                    headers=_headers(access),
                )
        except httpx.TimeoutException:
            return _err("NETWORK_ERROR", "Strength summary timed out.")
        except httpx.RequestError:
            logger.exception("Network error reading strength summary")
            return _err("NETWORK_ERROR", "A network error occurred.")

        if r.status_code != 200:
            return _map_status(r.status_code, r.text)
        d = r.json().get("data", {})
        return {
            "workout_id": wid,
            "compliance_state": d.get("complianceState"),
            "compliance_percent": d.get("compliancePercent"),
            "total_blocks": d.get("totalBlocks"),
            "completed_blocks": d.get("completedBlocks"),
            "total_prescriptions": d.get("totalPrescriptions"),
            "completed_prescriptions": d.get("completedPrescriptions"),
            "total_sets": d.get("totalSets"),
            "completed_sets": d.get("completedSets"),
            "rpe": d.get("rpe"),
            "feel": d.get("feel"),
        }


def _min(seconds: Any) -> float | None:
    """Seconds → minutes (1 dp), or None."""
    if seconds is None:
        return None
    try:
        return round(float(seconds) / 60.0, 1)
    except (TypeError, ValueError):
        return None


def _fmt_set(s: dict[str, Any]) -> dict[str, Any]:
    """Flatten one set's parameterValues into prescribed/executed maps."""
    prescribed: dict[str, Any] = {}
    executed: dict[str, Any] = {}
    for pv in s.get("parameterValues") or []:
        p = pv.get("parameter")
        if not p:
            continue
        if pv.get("prescribedValue") is not None:
            prescribed[p] = pv["prescribedValue"]
        if pv.get("executedValue") is not None:
            executed[p] = pv["executedValue"]
    return {"prescribed": prescribed, "executed": executed, "complete": bool(s.get("isComplete"))}


def _fmt_prescription(p: dict[str, Any]) -> dict[str, Any]:
    """One prescription = one exercise + its sets."""
    ex = p.get("exercise") or {}
    return {
        "exercise": ex.get("title"),
        "exercise_id": str(ex.get("id")) if ex.get("id") is not None else None,
        "video_url": ex.get("videoUrl"),
        "notes": p.get("coachNotes"),
        "compliance_percent": p.get("compliancePercent"),
        "sets": [_fmt_set(s) for s in (p.get("sets") or [])],
    }


def _fmt_workout_detail(d: dict[str, Any]) -> dict[str, Any]:
    """Project a full strength workout detail payload to the fields tools expose."""
    blocks_out = []
    for b in d.get("blocks") or []:
        blocks_out.append(
            {
                "type": b.get("blockType"),
                "title": b.get("title"),
                "notes": b.get("coachNotes"),
                "compliance_percent": b.get("compliancePercent"),
                "exercises": [_fmt_prescription(p) for p in (b.get("prescriptions") or [])],
            }
        )
    snap = d.get("snapshot") or {}
    return {
        "workout_id": str(d.get("id")),
        "date": d.get("prescribedDate"),
        "start_time": d.get("prescribedStartTime"),
        "title": d.get("title"),
        "workout_type": d.get("workoutType"),
        "instructions": d.get("instructions"),
        "prescribed_duration_min": _min(d.get("prescribedDurationInSeconds")),
        "executed_duration_min": _min(d.get("executedDurationInSeconds")),
        "compliance_state": d.get("complianceState"),
        "compliance_percent": d.get("compliancePercent"),
        "rpe": d.get("rpe"),
        "feel": d.get("feel"),
        "total_sets": snap.get("totalSets"),
        "completed_sets": snap.get("completedSets"),
        "blocks": blocks_out,
    }


async def tp_get_strength_workouts(start_date: str, end_date: str) -> dict[str, Any]:
    """List structured strength (gym) workouts on the athlete's calendar in a date range.

    Strength workouts from TrainingPeaks' strength builder live on a separate API
    from endurance workouts and do NOT appear in `tp_get_workouts`. Use this to
    discover them (and their IDs), then `tp_get_strength_workout` for full detail.

    Args:
        start_date: Range start, YYYY-MM-DD.
        end_date: Range end, YYYY-MM-DD (inclusive).

    Returns:
        Dict with `count`, `date_range`, and `workouts` — each with workout_id,
        date, title, workout_type, planned duration, compliance, set totals, and
        an ordered `exercises` preview (from the workout's sequence summary).
    """
    start = str(start_date).strip()
    end = str(end_date).strip()
    if not start or not end:
        return _err("VALIDATION_ERROR", "start_date and end_date are required (YYYY-MM-DD).")

    async with TPClient() as client:
        athlete_id, access, err = await _access(client)
        if err:
            return err
        try:
            async with httpx.AsyncClient(timeout=STRENGTH_TIMEOUT) as h:
                r = await h.get(
                    f"{STRENGTH_API_BASE}/rx/activity/v1/workouts/calendar/{athlete_id}/{start}/{end}",
                    headers=_headers(access),
                )
        except httpx.TimeoutException:
            return _err("NETWORK_ERROR", "Strength list timed out.")
        except httpx.RequestError:
            logger.exception("Network error listing strength workouts")
            return _err("NETWORK_ERROR", "A network error occurred.")

        if r.status_code != 200:
            return _map_status(r.status_code, r.text)

        # This endpoint returns a bare JSON array of workout summaries.
        items = r.json()
        if not isinstance(items, list):
            items = items.get("data") or []
        workouts = [
            {
                "workout_id": str(w.get("id")),
                "date": w.get("prescribedDate"),
                "title": w.get("title"),
                "workout_type": w.get("workoutType"),
                "prescribed_duration_min": _min(w.get("prescribedDurationInSeconds")),
                "compliance_state": w.get("complianceState"),
                "compliance_percent": w.get("compliancePercent"),
                "total_sets": w.get("totalSets"),
                "completed_sets": w.get("completedSets"),
                "exercises": [
                    s.get("title") for s in (w.get("sequenceSummary") or []) if s.get("title")
                ],
            }
            for w in items
        ]
        workouts.sort(key=lambda w: w["date"] or "")
        return {
            "count": len(workouts),
            "date_range": {"start": start, "end": end},
            "workouts": workouts,
        }


def _response_field(r: httpx.Response, key: str) -> Any:
    if r.status_code != 200:
        return None
    payload = r.json()
    return payload.get(key) if isinstance(payload, dict) else None


async def tp_get_strength_workout(workout_id: str) -> dict[str, Any]:
    """Get a strength workout's full detail: blocks, exercises, sets, weights.

    Args:
        workout_id: The strength workout ID (from tp_get_strength_workouts).

    Returns:
        Dict with the workout metadata (date, title, duration, compliance, RPE,
        feel) and `blocks` → `exercises` → `sets`, each set giving prescribed vs
        executed parameter values (Reps, WeightKg, …) and a completion flag.
    """
    wid = str(workout_id).strip()
    if not wid:
        return _err("VALIDATION_ERROR", "workout_id is required.")
    async with TPClient() as client:
        _, access, err = await _access(client)
        if err:
            return err
        try:
            async with httpx.AsyncClient(timeout=STRENGTH_TIMEOUT) as h:
                r, comments, note = await asyncio.gather(
                    *(
                        h.get(
                            f"{STRENGTH_API_BASE}/rx/activity/v1/workouts/{wid}{part}",
                            headers=_headers(access),
                        )
                        for part in ("", "/comments", "/privateWorkoutNote")
                    )
                )
        except httpx.TimeoutException:
            return _err("NETWORK_ERROR", "Strength detail timed out.")
        except httpx.RequestError:
            logger.exception("Network error reading strength workout")
            return _err("NETWORK_ERROR", "A network error occurred.")

        if r.status_code != 200:
            return _map_status(r.status_code, r.text)
        d = r.json().get("data") or {}
        if not d:
            return _err("NOT_FOUND", "Strength workout not found.")
        return {
            **_fmt_workout_detail(d),
            "comments": _response_field(comments, "comments") or [],
            "private_note": _response_field(note, "note"),
        }


async def tp_delete_strength_workout(workout_id: str) -> dict[str, Any]:
    """Delete a strength workout.

    Args:
        workout_id: The strength workout ID to delete.

    Returns:
        Dict confirming deletion.
    """
    wid = str(workout_id).strip()
    if not wid:
        return _err("VALIDATION_ERROR", "workout_id is required.")
    async with TPClient() as client:
        _, access, err = await _access(client)
        if err:
            return err
        try:
            async with httpx.AsyncClient(timeout=STRENGTH_TIMEOUT) as h:
                r = await h.delete(
                    f"{STRENGTH_API_BASE}/rx/activity/v1/workouts/{wid}",
                    headers=_headers(access),
                )
        except httpx.TimeoutException:
            return _err("NETWORK_ERROR", "Strength delete timed out.")
        except httpx.RequestError:
            logger.exception("Network error deleting strength workout")
            return _err("NETWORK_ERROR", "A network error occurred.")

        if r.status_code not in (200, 204):
            return _map_status(r.status_code, r.text)
        return {"deleted": True, "workout_id": wid}


_MAX_EXERCISE_PARAMETERS = 3
_MAX_EXERCISE_TITLE = 128
_MUSCLE_GROUPS = {
    "Abs", "Biceps", "Calves", "Chest", "Forearms", "Glute", "Hamstrings",
    "LowerBack", "Quads", "Shoulders", "Triceps", "UpperBack",
}


def _fmt_exercise(d: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(d.get("id")),
        "title": d.get("title"),
        "instructions": d.get("instructions"),
        "video_url": d.get("videoUrl"),
        "parameters": [p.get("parameter") for p in d.get("parameters") or []],
        "primary_muscle_groups": d.get("primaryMuscleGroups") or [],
        "secondary_muscle_groups": d.get("secondaryMuscleGroups") or [],
        "custom": bool(d.get("canEdit")),
    }


async def tp_get_custom_exercises() -> dict[str, Any]:
    async with TPClient() as client:
        _, access, err = await _access(client)
        if err or not access:
            return err or _err("AUTH_INVALID", "No access token available. Re-authenticate.")
        data, err = await _exercise_call(access, "GET", "libraryContent")
    if err:
        return err
    own = [
        {
            "id": str(e.get("exerciseId")),
            "title": e.get("title"),
            "muscle_groups": (e.get("searchAttributes") or {}).get("primaryMuscleGroups") or [],
        }
        for e in (data or {}).get("exercises") or []
        if e.get("canEdit")
    ]
    return {"count": len(own), "exercises": own}


async def tp_get_custom_exercise(exercise_id: str) -> dict[str, Any]:
    eid = str(exercise_id).strip()
    if not eid:
        return _err("VALIDATION_ERROR", "exercise_id is required.")
    async with TPClient() as client:
        _, access, err = await _access(client)
        if err or not access:
            return err or _err("AUTH_INVALID", "No access token available. Re-authenticate.")
        data, err = await _exercise_call(access, "GET", f"exercises/{eid}")
    if err:
        return err
    return _fmt_exercise(data or {})


async def tp_save_custom_exercise(
    title: str | None = None,
    exercise_id: str | None = None,
    instructions: str | None = None,
    video_url: str | None = None,
    parameters: list[str] | None = None,
    primary_muscle_groups: list[str] | None = None,
) -> dict[str, Any]:
    eid = str(exercise_id or "").strip()
    if title is not None:
        title = str(title).strip()
    if title == "" or (not eid and title is None):
        return _err("VALIDATION_ERROR", "title is required.")
    if title and len(title) > _MAX_EXERCISE_TITLE:
        return _err("VALIDATION_ERROR", f"title allows at most {_MAX_EXERCISE_TITLE} characters.")
    if parameters is not None and (
        not isinstance(parameters, list) or len(parameters) > _MAX_EXERCISE_PARAMETERS
    ):
        return _err(
            "VALIDATION_ERROR",
            f"parameters must be a list of at most {_MAX_EXERCISE_PARAMETERS} parameter names.",
        )
    if primary_muscle_groups is not None:
        if not isinstance(primary_muscle_groups, list):
            return _err("VALIDATION_ERROR", "primary_muscle_groups must be a list.")
        primary_muscle_groups = [str(g).replace(" ", "") for g in primary_muscle_groups]
        bad = [g for g in primary_muscle_groups if g not in _MUSCLE_GROUPS]
        if bad:
            return _err(
                "VALIDATION_ERROR",
                f"Unknown muscle group(s) {bad}. Allowed: {sorted(_MUSCLE_GROUPS)}.",
            )

    async with TPClient() as client:
        _, access, err = await _access(client)
        if err or not access:
            return err or _err("AUTH_INVALID", "No access token available. Re-authenticate.")
        if eid:
            doc, err = await _exercise_call(access, "GET", f"exercises/{eid}")
        else:
            doc, err = await _exercise_call(access, "POST", "exercises")
        if err:
            return err
        if not doc or not doc.get("canEdit"):
            return _err(
                "VALIDATION_ERROR",
                f"Exercise {eid!r} is a built-in exercise and cannot be edited.",
            )
        if parameters is not None:
            available, err = await _exercise_call(access, "GET", "parameters/exercise")
            if err:
                return err
            by_name = {p["parameter"]: p for p in [*(available or []), *(doc.get("parameters") or [])]}
            bad = [p for p in parameters if p not in by_name]
            if bad:
                return _err(
                    "VALIDATION_ERROR",
                    f"Unknown parameter(s) {bad}. Allowed: {sorted(by_name)}.",
                )
            doc["parameters"] = [by_name[p] for p in parameters]
        if title is not None:
            doc["title"] = title
        if instructions is not None:
            doc["instructions"] = instructions
        if video_url is not None:
            doc["videoUrl"] = video_url
        if primary_muscle_groups is not None:
            doc["primaryMuscleGroups"] = primary_muscle_groups
        saved, err = await _exercise_call(access, "PUT", "exercises", doc)
    if err:
        return err
    return {**_fmt_exercise(saved or {}), "created": not eid}


async def tp_delete_custom_exercise(exercise_id: str) -> dict[str, Any]:
    eid = str(exercise_id).strip()
    if not eid:
        return _err("VALIDATION_ERROR", "exercise_id is required.")
    async with TPClient() as client:
        _, access, err = await _access(client)
        if err or not access:
            return err or _err("AUTH_INVALID", "No access token available. Re-authenticate.")
        _, err = await _exercise_call(access, "DELETE", f"exercises/{eid}")
    if err:
        return err
    return {"deleted": True, "exercise_id": eid}


async def tp_get_exercise_history(exercise_id: str, limit: int = 10) -> dict[str, Any]:
    eid = str(exercise_id).strip()
    if not eid:
        return _err("VALIDATION_ERROR", "exercise_id is required.")
    limit = max(1, min(int(limit or 10), 50))
    async with TPClient() as client:
        athlete_id, access, err = await _access(client)
        if err or not access:
            return err or _err("AUTH_INVALID", "No access token available. Re-authenticate.")
        data, err = await _exercise_call(
            access, "GET", f"analytics/{athlete_id}/exercise/{eid}?limit={limit}"
        )
    if err:
        return err
    sessions = [
        {
            "workout_id": str(w.get("workoutId")),
            "title": w.get("title"),
            "date": w.get("prescribedDateTime"),
            "completed": w.get("completedDateTime"),
            "prescriptions": [_fmt_prescription(p) for p in w.get("prescriptions") or []],
        }
        for w in data or []
    ]
    return {"exercise_id": eid, "count": len(sessions), "sessions": sessions}
