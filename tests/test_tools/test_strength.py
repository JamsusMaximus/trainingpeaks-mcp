"""Tests for structured strength workout tools."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tp_mcp.client.http import APIResponse
from tp_mcp.tools.strength import (
    _apply_exercise_edits,
    _blocks_as_input,
    _build_payload,
    _fmt_set,
    _fmt_workout_detail,
    _input_format,
    _min,
    _validate_blocks,
    tp_copy_strength_workout,
    tp_create_strength_workout,
    tp_delete_custom_exercise,
    tp_delete_strength_workout,
    tp_get_custom_exercise,
    tp_get_custom_exercises,
    tp_get_exercise_history,
    tp_get_strength_summary,
    tp_get_strength_workout,
    tp_get_strength_workouts,
    tp_save_custom_exercise,
    tp_search_exercises,
    tp_update_strength_workout,
)

TEST_ATHLETE_ID = 123456
TEST_ACCESS_TOKEN = "test_access_token"


def _mock_tp_client(athlete_id=TEST_ATHLETE_ID):
    mock_client = AsyncMock()
    mock_client.ensure_athlete_id = AsyncMock(return_value=athlete_id)
    mock_client._ensure_access_token = AsyncMock(return_value=APIResponse(success=True))
    cache = MagicMock()
    cache.access_token = TEST_ACCESS_TOKEN
    mock_client._token_cache = cache
    return mock_client


def _mock_http(status_code, json_data):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_data
    resp.text = str(json_data)
    http = AsyncMock()
    http.post.return_value = resp
    http.get.return_value = resp
    http.delete.return_value = resp
    return http


# ── Offline exercise search ──────────────────────────────────────────────────


def _resp(status_code, json_data):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_data
    resp.text = str(json_data)
    return resp


_LIBRARY = {"data": {"exercises": [
    {"exerciseId": "1", "title": "Air Squat", "canEdit": False, "ownerId": None,
     "searchAttributes": {"primaryMuscleGroups": ["Hamstrings"], "secondaryMuscleGroups": ["Quads"]}},
    {"exerciseId": "655591", "title": "Seated Calf Raise", "canEdit": True, "ownerId": TEST_ATHLETE_ID,
     "searchAttributes": {"primaryMuscleGroups": ["Calves"], "secondaryMuscleGroups": []}},
], "blocks": [], "muscleGroups": []}, "errors": {}}

_CUSTOM = {
    "id": "655591", "ownerId": TEST_ATHLETE_ID, "title": "Seated Calf Raise", "videoUrl": "",
    "instructions": "Sit.", "canEdit": True,
    "parameters": [{"parameter": "Reps", "title": "Reps", "category": "Reps", "range": None, "id": "1159979",
                    "unit": {"title": "Reps", "abbreviation": "", "unit": "Reps"}}],
    "primaryMuscleGroups": ["Calves"], "secondaryMuscleGroups": [],
}

_PARAMETERS = [
    {"parameter": "Reps", "title": "Reps", "category": "Reps", "range": None,
     "unit": {"title": "Reps", "abbreviation": "", "unit": "Reps"}},
    {"parameter": "WeightKg", "title": "Weight kg", "category": "Weight", "range": None,
     "unit": {"title": "Kilograms", "abbreviation": "kg", "unit": "Kilograms"}},
]


async def _with_api(http, tool, *args, **kwargs):
    with patch("tp_mcp.tools.strength.TPClient") as mtp:
        mtp.return_value.__aenter__.return_value = _mock_tp_client()
        with patch("tp_mcp.tools.strength.httpx.AsyncClient") as mh:
            mh.return_value.__aenter__.return_value = http
            return await tool(*args, **kwargs)


def _request_http(*responses):
    http = AsyncMock()
    http.request.side_effect = list(responses)
    return http


class TestSearchExercises:
    @pytest.fixture(autouse=True)
    def _offline(self):
        with patch("tp_mcp.tools.strength.TPClient", side_effect=RuntimeError("offline")):
            yield

    @pytest.mark.asyncio
    async def test_custom_exercises_from_live_library(self):
        http = _request_http(_resp(200, _LIBRARY), _resp(200, {"data": _CUSTOM}))
        r = await _with_api(http, tp_search_exercises, "calf raise", limit=2)
        first, second = r["exercises"]
        assert first["id"] == "655591" and first["custom"] is True
        assert first["parameters"] == ["Reps"]
        assert first["muscle_groups"] == ["Calves"]
        assert "custom" not in second

    @pytest.mark.asyncio
    async def test_live_failure_falls_back_to_baked(self):
        r = await _with_api(_request_http(_resp(500, {})), tp_search_exercises, "air squat")
        assert r["exercises"][0]["id"] == "1"

    @pytest.mark.asyncio
    async def test_name_match_exact_first(self):
        r = await tp_search_exercises("air squat")
        assert r["count"] >= 1
        assert r["exercises"][0]["title"] == "Air Squat"
        assert r["exercises"][0]["id"] == "1"
        assert r["exercises"][0]["video_url"]

    @pytest.mark.asyncio
    async def test_substring(self):
        r = await tp_search_exercises("squat", limit=5)
        assert r["count"] == 5
        assert all("squat" in e["title"].lower() for e in r["exercises"])

    @pytest.mark.asyncio
    async def test_muscle_group_filter(self):
        r = await tp_search_exercises("", muscle_group="glute", limit=3)
        assert r["count"] >= 1

    @pytest.mark.asyncio
    async def test_empty_query_errors(self):
        r = await tp_search_exercises("")
        assert r.get("error_code") == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    async def test_limit_capped(self):
        r = await tp_search_exercises("a", limit=1000)
        assert r["count"] <= 100

    @pytest.mark.asyncio
    async def test_exact_match_past_limit_still_surfaces(self):
        """Regression: ranking must happen BEFORE truncation. With the exact
        match last in catalogue order and limit=1, it must still win — not be
        cut by an earlier substring match."""
        def _ex(eid, title):
            return {"id": eid, "title": title, "videoUrl": None,
                    "primaryMuscleGroups": [], "secondaryMuscleGroups": [],
                    "parameters": []}
        catalogue = {
            "1": _ex("1", "Back Squat"),
            "2": _ex("2", "Front Squat"),
            "3": _ex("3", "Squat"),  # exact, but last
        }
        with patch("tp_mcp.tools.strength._catalogue", return_value=catalogue):
            r = await tp_search_exercises("squat", limit=1)
        assert r["count"] == 1
        assert r["exercises"][0]["title"] == "Squat"


# ── Validation (returns before any network call) ─────────────────────────────


class TestValidation:
    def test_empty_blocks(self):
        assert _validate_blocks([]) is not None

    def test_bad_block_type(self):
        err = _validate_blocks([{"type": "Nope", "exercises": [{"id": "1", "sets": [{"Reps": "8"}]}]}])
        assert err and "type" in err

    def test_unknown_exercise(self):
        err = _validate_blocks([{"type": "SingleExercise", "exercises": [{"id": "999999", "sets": [{"Reps": "8"}]}]}])
        assert err and "not in the exercise library" in err

    def test_live_library_id_accepted(self):
        blocks = [{"type": "SingleExercise", "exercises": [{"id": "655591", "sets": [{"Reps": "8"}]}]}]
        assert _validate_blocks(blocks, {"655591": {"id": "655591", "title": "Seated Calf Raise"}}) is None

    def test_unknown_parameter(self):
        err = _validate_blocks([{"type": "SingleExercise", "exercises": [{"id": "1", "sets": [{"Repz": "8"}]}]}])
        assert err and "unknown parameter" in err

    def test_no_sets(self):
        err = _validate_blocks([{"type": "SingleExercise", "exercises": [{"id": "1", "sets": []}]}])
        assert err and "no sets" in err

    def test_superset_unequal_sets(self):
        err = _validate_blocks([{
            "type": "Superset",
            "exercises": [
                {"id": "1", "sets": [{"Reps": "8"}, {"Reps": "8"}]},
                {"id": "6", "sets": [{"Reps": "8"}]},
            ],
        }])
        assert err and "same number of sets" in err

    def test_superset_equal_sets_ok(self):
        err = _validate_blocks([{
            "type": "Superset",
            "exercises": [
                {"id": "1", "sets": [{"Reps": "8"}, {"Reps": "8"}]},
                {"id": "6", "sets": [{"Reps": "12"}, {"Reps": "12"}]},
            ],
        }])
        assert err is None


# ── Payload construction ─────────────────────────────────────────────────────


class TestBuildPayload:
    def test_input_format(self):
        assert _input_format("Reps") == "Integer"
        assert _input_format("RepsPerSide") == "Integer"
        assert _input_format("WeightKg") == "Decimal"
        assert _input_format("Duration") == "Decimal"

    def test_structure_and_counts(self):
        blocks = [
            {"type": "WarmUp", "exercises": [{"id": "1", "sets": [{"Reps": "10"}]}]},
            {"type": "Superset", "exercises": [
                {"id": "50", "sets": [{"Reps": "8", "WeightKg": "24"}, {"Reps": "6", "WeightKg": "28"}]},
                {"id": "6", "sets": [{"Reps": "12"}, {"Reps": "12"}]},
            ]},
        ]
        p = _build_payload(999, "2027-01-06", "Day", blocks, "instr")
        assert p["workoutType"] == "StructuredStrength"
        assert p["calendarId"] == 999
        assert p["prescribedDate"] == "2027-01-06"
        assert p["snapshot"] == {"totalBlocks": 2, "completedBlocks": 0, "totalSets": 5, "completedSets": 0}
        assert [b["blockType"] for b in p["blocks"]] == ["WarmUp", "Superset"]
        # exercise.parameters is sent empty (server enriches from its library)
        assert p["blocks"][0]["prescriptions"][0]["exercise"]["parameters"] == []

    def test_prescription_columns_and_format(self):
        blocks = [{"type": "SingleExercise", "exercises": [
            {"id": "50", "sets": [{"Reps": "8", "WeightKg": "24"}]}]}]
        presc = _build_payload(1, "2027-01-06", "x", blocks, None)["blocks"][0]["prescriptions"][0]
        cols = {c["parameter"]: c["inputFormat"] for c in presc["parameters"]}
        assert cols == {"Reps": "Integer", "WeightKg": "Decimal"}
        pv = presc["sets"][0]["parameterValues"]
        assert {v["parameter"]: v["prescribedValue"] for v in pv} == {"Reps": "8", "WeightKg": "24"}
        assert all(v["executedValue"] is None for v in pv)


# ── API-calling tools (mocked) ───────────────────────────────────────────────


class TestCreate:
    @pytest.mark.asyncio
    async def test_success(self):
        blocks = [{"type": "SingleExercise", "exercises": [{"id": "1", "sets": [{"Reps": "10"}]}]}]
        http = _mock_http(200, {"data": {"id": "555", "snapshot": {"totalBlocks": 1, "totalSets": 1}}})
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client()
            with patch("tp_mcp.tools.strength.httpx.AsyncClient") as mh:
                mh.return_value.__aenter__.return_value = http
                r = await tp_create_strength_workout(date="2027-01-06", title="Day", blocks=blocks)
        assert r["workout_id"] == "555"
        assert r["total_sets"] == 1

    @pytest.mark.asyncio
    async def test_unknown_exercise_rejected_after_live_lookup(self):
        blocks = [{"type": "SingleExercise", "exercises": [{"id": "0", "sets": [{"Reps": "8"}]}]}]
        http = _request_http(_resp(200, _LIBRARY))
        r = await _with_api(http, tp_create_strength_workout, date="2027-01-06", title="x", blocks=blocks)
        assert r["error_code"] == "VALIDATION_ERROR"
        http.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_custom_exercise_id(self):
        blocks = [{"type": "SingleExercise", "exercises": [{"id": "655591", "sets": [{"Reps": "10"}]}]}]
        http = _request_http(_resp(200, _LIBRARY))
        http.post.return_value = _resp(200, {"data": {"id": "555"}})
        r = await _with_api(http, tp_create_strength_workout, date="2027-01-06", title="Day", blocks=blocks)
        assert r["workout_id"] == "555"
        sent = http.post.call_args.kwargs["json"]["blocks"][0]["prescriptions"][0]["exercise"]
        assert sent == {"id": "655591", "title": "Seated Calf Raise", "parameters": []}

    @pytest.mark.asyncio
    async def test_built_in_ids_skip_live_lookup(self):
        blocks = [{"type": "SingleExercise", "exercises": [{"id": "1", "sets": [{"Reps": "10"}]}]}]
        http = _mock_http(200, {"data": {"id": "555"}})
        await _with_api(http, tp_create_strength_workout, date="2027-01-06", title="Day", blocks=blocks)
        http.request.assert_not_called()

    @pytest.mark.asyncio
    async def test_api_error_surfaces_server_validation(self):
        blocks = [{"type": "SingleExercise", "exercises": [{"id": "1", "sets": [{"Reps": "10"}]}]}]
        http = _mock_http(400, {"errors": {"blocks[0]": ["bad"]}})
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client()
            with patch("tp_mcp.tools.strength.httpx.AsyncClient") as mh:
                mh.return_value.__aenter__.return_value = http
                r = await tp_create_strength_workout(date="2027-01-06", title="Day", blocks=blocks)
        assert r["error_code"] == "API_ERROR"
        assert "bad" in r["message"]

    @pytest.mark.asyncio
    async def test_auth_failure(self):
        blocks = [{"type": "SingleExercise", "exercises": [{"id": "1", "sets": [{"Reps": "10"}]}]}]
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client(athlete_id=None)
            r = await tp_create_strength_workout(date="2027-01-06", title="Day", blocks=blocks)
        assert r["error_code"] == "AUTH_INVALID"


class TestSummaryAndDelete:
    @pytest.mark.asyncio
    async def test_summary(self):
        http = _mock_http(200, {"data": {"complianceState": "NoCompletion", "totalSets": 6, "completedSets": 2}})
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client()
            with patch("tp_mcp.tools.strength.httpx.AsyncClient") as mh:
                mh.return_value.__aenter__.return_value = http
                r = await tp_get_strength_summary(workout_id="555")
        assert r["compliance_state"] == "NoCompletion"
        assert r["total_sets"] == 6 and r["completed_sets"] == 2

    @pytest.mark.asyncio
    async def test_delete(self):
        http = _mock_http(200, {"data": 555, "errors": {}})
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client()
            with patch("tp_mcp.tools.strength.httpx.AsyncClient") as mh:
                mh.return_value.__aenter__.return_value = http
                r = await tp_delete_strength_workout(workout_id="555")
        assert r["deleted"] is True

    @pytest.mark.asyncio
    async def test_summary_not_found(self):
        http = _mock_http(404, {"message": "nope"})
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client()
            with patch("tp_mcp.tools.strength.httpx.AsyncClient") as mh:
                mh.return_value.__aenter__.return_value = http
                r = await tp_get_strength_summary(workout_id="555")
        assert r["error_code"] == "NOT_FOUND"


# ── Detail projection helpers (pure) ─────────────────────────────────────────


class TestDetailHelpers:
    def test_min_conversion(self):
        assert _min(2400) == 40.0
        assert _min(2612) == 43.5
        assert _min(None) is None
        assert _min("bad") is None

    def test_fmt_set_splits_prescribed_executed(self):
        s = {
            "isComplete": True,
            "parameterValues": [
                {"parameter": "Reps", "prescribedValue": "10", "executedValue": "8"},
                {"parameter": "WeightKg", "prescribedValue": "24", "executedValue": None},
            ],
        }
        out = _fmt_set(s)
        assert out["prescribed"] == {"Reps": "10", "WeightKg": "24"}
        assert out["executed"] == {"Reps": "8"}  # None executed value dropped
        assert out["complete"] is True

    def test_fmt_workout_detail_shape(self):
        data = {
            "id": "22398584",
            "prescribedDate": "2026-07-20",
            "title": "Supersets",
            "workoutType": "StructuredStrength",
            "instructions": None,
            "prescribedDurationInSeconds": 2400,
            "executedDurationInSeconds": 2612,
            "complianceState": "Compliant",
            "compliancePercent": 100.0,
            "rpe": 4,
            "feel": 5,
            "snapshot": {"totalSets": 30, "completedSets": 30},
            "blocks": [
                {
                    "blockType": "Superset",
                    "title": "Superset 1",
                    "coachNotes": None,
                    "compliancePercent": 100.0,
                    "prescriptions": [
                        {
                            "exercise": {"title": "Goblet Squat", "videoUrl": "http://v"},
                            "coachNotes": "go deep",
                            "compliancePercent": 100.0,
                            "sets": [
                                {"isComplete": True, "parameterValues": [
                                    {"parameter": "Reps", "prescribedValue": "10", "executedValue": "10"},
                                    {"parameter": "WeightLb", "prescribedValue": "45", "executedValue": "45"},
                                ]},
                            ],
                        }
                    ],
                }
            ],
        }
        out = _fmt_workout_detail(data)
        assert out["workout_id"] == "22398584"
        assert out["prescribed_duration_min"] == 40.0
        assert out["executed_duration_min"] == 43.5
        assert out["rpe"] == 4 and out["feel"] == 5
        assert out["total_sets"] == 30 and out["completed_sets"] == 30
        block = out["blocks"][0]
        assert block["type"] == "Superset"
        ex = block["exercises"][0]
        assert ex["exercise"] == "Goblet Squat"
        assert ex["video_url"] == "http://v"
        assert ex["sets"][0]["prescribed"] == {"Reps": "10", "WeightLb": "45"}


class TestListAndDetail:
    @pytest.mark.asyncio
    async def test_list_success(self):
        # Endpoint returns a bare JSON array.
        items = [
            {"id": "2", "prescribedDate": "2026-07-20", "title": "B", "workoutType": "StructuredStrength",
             "prescribedDurationInSeconds": 2400, "complianceState": "Compliant", "compliancePercent": 100.0,
             "totalSets": 30, "completedSets": 30,
             "sequenceSummary": [{"title": "Warm Up"}, {"title": "Pull Up"}]},
            {"id": "1", "prescribedDate": "2026-07-13", "title": "A", "workoutType": "StructuredStrength",
             "prescribedDurationInSeconds": 2100, "complianceState": "Compliant", "compliancePercent": 100.0,
             "totalSets": 20, "completedSets": 20, "sequenceSummary": []},
        ]
        http = _mock_http(200, items)
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client()
            with patch("tp_mcp.tools.strength.httpx.AsyncClient") as mh:
                mh.return_value.__aenter__.return_value = http
                r = await tp_get_strength_workouts(start_date="2026-07-01", end_date="2026-07-22")
        assert r["count"] == 2
        # Sorted ascending by date regardless of API order.
        assert [w["date"] for w in r["workouts"]] == ["2026-07-13", "2026-07-20"]
        assert r["workouts"][1]["exercises"] == ["Warm Up", "Pull Up"]
        assert r["workouts"][1]["prescribed_duration_min"] == 40.0

    @pytest.mark.asyncio
    async def test_list_requires_dates(self):
        r = await tp_get_strength_workouts(start_date="", end_date="2026-07-22")
        assert r["error_code"] == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    async def test_list_auth_failure(self):
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client(athlete_id=None)
            r = await tp_get_strength_workouts(start_date="2026-07-01", end_date="2026-07-22")
        assert r["error_code"] == "AUTH_INVALID"

    @pytest.mark.asyncio
    async def test_list_expired_session(self):
        http = _mock_http(401, {})
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client()
            with patch("tp_mcp.tools.strength.httpx.AsyncClient") as mh:
                mh.return_value.__aenter__.return_value = http
                r = await tp_get_strength_workouts(start_date="2026-07-01", end_date="2026-07-22")
        assert r["error_code"] == "AUTH_EXPIRED"

    @pytest.mark.asyncio
    async def test_detail_success(self):
        data = {"id": "22398584", "prescribedDate": "2026-07-20", "title": "Supersets",
                "workoutType": "StructuredStrength", "snapshot": {"totalSets": 30, "completedSets": 30},
                "blocks": []}
        http = _mock_http(200, {"data": data, "errors": {}})
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client()
            with patch("tp_mcp.tools.strength.httpx.AsyncClient") as mh:
                mh.return_value.__aenter__.return_value = http
                r = await tp_get_strength_workout(workout_id="22398584")
        assert r["workout_id"] == "22398584"
        assert r["blocks"] == []

    @pytest.mark.asyncio
    async def test_detail_not_found(self):
        http = _mock_http(404, {"message": "nope"})
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client()
            with patch("tp_mcp.tools.strength.httpx.AsyncClient") as mh:
                mh.return_value.__aenter__.return_value = http
                r = await tp_get_strength_workout(workout_id="999")
        assert r["error_code"] == "NOT_FOUND"

    @pytest.mark.asyncio
    async def test_detail_auth_failure(self):
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client(athlete_id=None)
            r = await tp_get_strength_workout(workout_id="1")
        assert r["error_code"] == "AUTH_INVALID"

    @pytest.mark.asyncio
    async def test_detail_empty_data_is_not_found(self):
        http = _mock_http(200, {"data": None, "errors": {}})
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client()
            with patch("tp_mcp.tools.strength.httpx.AsyncClient") as mh:
                mh.return_value.__aenter__.return_value = http
                r = await tp_get_strength_workout(workout_id="999")
        assert r["error_code"] == "NOT_FOUND"


# ── Update (in-place upsert) ─────────────────────────────────────────────────


class TestCustomExercises:
    @pytest.mark.asyncio
    async def test_list_returns_only_own(self):
        r = await _with_api(_request_http(_resp(200, _LIBRARY)), tp_get_custom_exercises)
        assert r == {"count": 1, "exercises": [
            {"id": "655591", "title": "Seated Calf Raise", "muscle_groups": ["Calves"]}]}

    @pytest.mark.asyncio
    async def test_get(self):
        http = _request_http(_resp(200, {"data": _CUSTOM}))
        r = await _with_api(http, tp_get_custom_exercise, "655591")
        assert r["title"] == "Seated Calf Raise"
        assert r["parameters"] == ["Reps"]
        assert r["custom"] is True
        assert http.request.call_args.args[0] == "GET"
        assert http.request.call_args.args[1].endswith("/rx/activity/v1/exercises/655591")

    @pytest.mark.asyncio
    async def test_get_not_found(self):
        r = await _with_api(_request_http(_resp(404, "Could not find exercise")), tp_get_custom_exercise, "9")
        assert r["error_code"] == "NOT_FOUND"

    @pytest.mark.asyncio
    async def test_create_posts_blank_model_then_puts(self):
        blank = {"id": "0af4067d-uuid", "ownerId": TEST_ATHLETE_ID, "title": "", "videoUrl": "",
                 "instructions": "", "parameters": [], "primaryMuscleGroups": None, "canEdit": True}
        saved = dict(blank, id="735115", title="Cable Chop", parameters=_PARAMETERS,
                     primaryMuscleGroups=["LowerBack"])
        http = _request_http(_resp(200, {"data": blank}), _resp(200, _PARAMETERS), _resp(200, {"data": saved}))
        r = await _with_api(
            http, tp_save_custom_exercise, title=" Cable Chop ",
            parameters=["Reps", "WeightKg"], primary_muscle_groups=["Lower Back"])
        assert r["id"] == "735115" and r["created"] is True
        assert [c.args[:2] for c in http.request.call_args_list] == [
            ("POST", "https://api.peakswaresb.com/rx/activity/v1/exercises"),
            ("GET", "https://api.peakswaresb.com/rx/activity/v1/parameters/exercise"),
            ("PUT", "https://api.peakswaresb.com/rx/activity/v1/exercises"),
        ]
        body = http.request.call_args.kwargs["json"]
        assert body["id"] == "0af4067d-uuid"
        assert body["title"] == "Cable Chop"
        assert body["parameters"] == _PARAMETERS
        assert body["primaryMuscleGroups"] == ["LowerBack"]

    @pytest.mark.asyncio
    async def test_update_changes_only_given_fields(self):
        http = _request_http(_resp(200, {"data": dict(_CUSTOM)}), _resp(200, {"data": _CUSTOM}))
        r = await _with_api(http, tp_save_custom_exercise, exercise_id="655591", instructions="New.")
        assert r["created"] is False
        body = http.request.call_args.kwargs["json"]
        assert body == dict(_CUSTOM, instructions="New.")

    @pytest.mark.asyncio
    async def test_update_keeps_existing_parameter_ids(self):
        http = _request_http(
            _resp(200, {"data": dict(_CUSTOM)}), _resp(200, _PARAMETERS), _resp(200, {"data": _CUSTOM}))
        await _with_api(http, tp_save_custom_exercise, exercise_id="655591", parameters=["WeightKg", "Reps"])
        sent = http.request.call_args.kwargs["json"]["parameters"]
        assert [p.get("id") for p in sent] == [None, "1159979"]

    @pytest.mark.asyncio
    async def test_built_in_exercise_not_editable(self):
        http = _request_http(_resp(200, {"data": dict(_CUSTOM, id="1", canEdit=False)}))
        r = await _with_api(http, tp_save_custom_exercise, exercise_id="1", title="Mine")
        assert r["error_code"] == "VALIDATION_ERROR"
        assert http.request.call_count == 1

    @pytest.mark.asyncio
    async def test_unknown_parameter(self):
        http = _request_http(_resp(200, {"data": dict(_CUSTOM)}), _resp(200, _PARAMETERS))
        r = await _with_api(http, tp_save_custom_exercise, exercise_id="655591", parameters=["Repz"])
        assert r["error_code"] == "VALIDATION_ERROR" and "Repz" in r["message"]

    @pytest.mark.asyncio
    async def test_non_premium_account(self):
        http = _request_http(_resp(200, {"data": dict(_CUSTOM)}), _resp(403, "Forbidden"))
        r = await _with_api(http, tp_save_custom_exercise, exercise_id="655591", title="x")
        assert r["error_code"] == "PREMIUM_REQUIRED"

    @pytest.mark.asyncio
    async def test_server_field_errors_surface(self):
        http = _request_http(
            _resp(200, {"data": dict(_CUSTOM)}),
            _resp(400, {"data": {}, "errors": {"videoUrl": ["URL is invalid"]}}))
        r = await _with_api(http, tp_save_custom_exercise, exercise_id="655591", video_url="nope")
        assert r["error_code"] == "API_ERROR" and "URL is invalid" in r["message"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kwargs", [
        {},
        {"exercise_id": "655591", "title": " "},
        {"title": "x" * 129},
        {"title": "x", "parameters": ["Reps", "WeightKg", "RPE", "Duration"]},
        {"title": "x", "primary_muscle_groups": ["Neck"]},
    ])
    async def test_validation_before_network(self, kwargs):
        r = await tp_save_custom_exercise(**kwargs)
        assert r["error_code"] == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    async def test_delete(self):
        http = _request_http(_resp(200, {"data": 735115, "errors": {}}))
        r = await _with_api(http, tp_delete_custom_exercise, "735115")
        assert r == {"deleted": True, "exercise_id": "735115"}
        assert http.request.call_args.args[0] == "DELETE"

    @pytest.mark.asyncio
    async def test_delete_not_found(self):
        r = await _with_api(_request_http(_resp(404, "Could not find exercise")), tp_delete_custom_exercise, "9")
        assert r["error_code"] == "NOT_FOUND"


class TestExerciseHistory:
    @pytest.mark.asyncio
    async def test_history(self):
        http = _request_http(_resp(200, [{
            "workoutId": 42807992, "title": "Gym B", "prescribedDateTime": "2026-12-19T00:00:00",
            "completedDateTime": "2026-12-19T10:38:54",
            "prescriptions": [{
                "exercise": {"id": "655591", "title": "Seated Calf Raise", "videoUrl": ""},
                "coachNotes": "Pause at the top.", "compliancePercent": 100.0,
                "sets": [{"isComplete": True, "parameterValues": [
                    {"parameter": "Reps", "prescribedValue": "10", "executedValue": "12"}]}],
            }],
        }]))
        r = await _with_api(http, tp_get_exercise_history, "655591", limit=500)
        assert http.request.call_args.args[1].endswith(
            f"/rx/activity/v1/analytics/{TEST_ATHLETE_ID}/exercise/655591?limit=50")
        assert r["count"] == 1
        session = r["sessions"][0]
        assert session["workout_id"] == "42807992" and session["date"] == "2026-12-19T00:00:00"
        assert session["prescriptions"][0]["sets"] == [
            {"prescribed": {"Reps": "10"}, "executed": {"Reps": "12"}, "complete": True}]

    @pytest.mark.asyncio
    async def test_unused_exercise_is_empty(self):
        r = await _with_api(_request_http(_resp(200, [])), tp_get_exercise_history, "1")
        assert r == {"exercise_id": "1", "count": 0, "sessions": []}


def _garmin_doc():
    """A device-synced workout as the live API returns it: telemetry, no blocks.

    Mirrors the real shape observed on a Garmin-synced session — the case the
    update tool exists for.
    """
    return {
        "id": "24373159",
        "calendarId": TEST_ATHLETE_ID,
        "workoutType": "StructuredStrength",
        "title": "Strength",
        "prescribedDate": "2026-08-02",
        "instructions": None,
        "blocks": [],
        "snapshot": {"totalBlocks": 0, "completedBlocks": 0, "totalSets": 0,
                     "completedSets": 0, "totalPrescriptions": 0,
                     "completedPrescriptions": 0},
        "completedTss": 27.0,
        "completedTssSource": "HeartRateTss",
        "completedIntensityFactor": 0.53,
        "completionSource": "DeviceFile",
        "executedDurationInSeconds": 3144,
        "startDateTime": "2026-08-02T18:48:10",
        "completedDateTime": "2026-08-02T19:40:34",
        "files": [{"fileName": "garmin.FIT.gz", "isGarmin": True}],
    }


def _mock_get_then_post(doc, post_status=200, post_json=None):
    """Mock the GET detail → POST save sequence, capturing the posted body."""
    get_resp = MagicMock()
    get_resp.status_code = 200
    get_resp.json.return_value = {"data": doc}
    get_resp.text = "{}"

    post_resp = MagicMock()
    post_resp.status_code = post_status
    post_resp.json.return_value = post_json if post_json is not None else {
        "data": {"id": doc["id"], "snapshot": {"totalBlocks": 1, "totalSets": 2,
                                               "completedSets": 0}}}
    post_resp.text = "{}"

    http = AsyncMock()
    http.get.return_value = get_resp
    http.post.return_value = post_resp
    return http


def _posted(http):
    return http.post.call_args.kwargs["json"]


_BLOCKS = [{"type": "SingleExercise", "title": "Chest",
            "exercises": [{"id": "1", "sets": [{"Reps": "10", "WeightKg": "40"},
                                               {"Reps": "10", "WeightKg": "40"}]}]}]


class TestUpdateStrength:
    async def _run(self, http, **kwargs):
        with patch("tp_mcp.tools.strength.TPClient") as mtp:
            mtp.return_value.__aenter__.return_value = _mock_tp_client()
            with patch("tp_mcp.tools.strength.httpx.AsyncClient") as mh:
                mh.return_value.__aenter__.return_value = http
                return await tp_update_strength_workout(**kwargs)

    @pytest.mark.asyncio
    async def test_replace_blocks_keeps_id(self):
        http = _mock_get_then_post(_garmin_doc())
        r = await self._run(http, workout_id="24373159", blocks=_BLOCKS)
        assert r["workout_id"] == "24373159"
        assert "warning" not in r
        body = _posted(http)
        assert body["id"] == "24373159"
        assert len(body["blocks"]) == 1
        assert body["snapshot"]["totalSets"] == 2

    @pytest.mark.asyncio
    async def test_preserves_garmin_telemetry(self):
        """The whole point: an update must not strip device-derived data."""
        http = _mock_get_then_post(_garmin_doc())
        await self._run(http, workout_id="24373159", blocks=_BLOCKS)
        body = _posted(http)
        assert body["completedTss"] == 27.0
        assert body["completedTssSource"] == "HeartRateTss"
        assert body["completedIntensityFactor"] == 0.53
        assert body["completionSource"] == "DeviceFile"
        assert body["executedDurationInSeconds"] == 3144
        assert body["files"] == [{"fileName": "garmin.FIT.gz", "isGarmin": True}]
        # Required-by-server fields the 400 probe identified must be present.
        assert body["calendarId"] == TEST_ATHLETE_ID
        assert body["workoutType"] == "StructuredStrength"
        assert body["prescribedDate"] == "2026-08-02"

    @pytest.mark.asyncio
    async def test_append_adds_to_existing(self):
        doc = _garmin_doc()
        doc["blocks"] = [{"id": "existing", "blockType": "WarmUp", "prescriptions": []}]
        http = _mock_get_then_post(doc)
        await self._run(http, workout_id="24373159", blocks=_BLOCKS, mode="append")
        body = _posted(http)
        assert len(body["blocks"]) == 2
        assert body["blocks"][0]["id"] == "existing"

    @pytest.mark.asyncio
    async def test_mark_complete_mirrors_executed_values(self):
        http = _mock_get_then_post(_garmin_doc())
        await self._run(http, workout_id="24373159", blocks=_BLOCKS, mark_complete=True)
        body = _posted(http)
        assert body["snapshot"]["completedSets"] == 2
        assert body["snapshot"]["completedBlocks"] == 1
        for blk in body["blocks"]:
            assert blk["isComplete"] is True
            for p in blk["prescriptions"]:
                for s in p["sets"]:
                    assert s["isComplete"] is True
                    for pv in s["parameterValues"]:
                        assert pv["executedValue"] == pv["prescribedValue"]

    @pytest.mark.asyncio
    async def test_mark_complete_does_not_overwrite_existing_executed(self):
        doc = _garmin_doc()
        doc["blocks"] = [{
            "id": "b", "blockType": "SingleExercise",
            "prescriptions": [{"id": "p", "sets": [{
                "id": "s",
                "parameterValues": [{"parameter": "Reps", "prescribedValue": "10",
                                     "executedValue": "7"}],
            }]}],
        }]
        http = _mock_get_then_post(doc)
        await self._run(http, workout_id="24373159", mark_complete=True)
        pv = _posted(http)["blocks"][0]["prescriptions"][0]["sets"][0]["parameterValues"][0]
        assert pv["executedValue"] == "7"

    @pytest.mark.asyncio
    async def test_dry_run_writes_nothing(self):
        http = _mock_get_then_post(_garmin_doc())
        r = await self._run(http, workout_id="24373159", blocks=_BLOCKS, dry_run=True)
        assert r["dry_run"] is True
        assert r["sets_before"] == 0
        assert r["sets_after"] == 2
        http.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_duplicate_id_warns(self):
        http = _mock_get_then_post(
            _garmin_doc(), post_json={"data": {"id": "99999", "snapshot": {}}})
        r = await self._run(http, workout_id="24373159", blocks=_BLOCKS)
        assert "warning" in r
        assert "99999" in r["warning"]

    @pytest.mark.asyncio
    async def test_title_and_instructions_only(self):
        http = _mock_get_then_post(_garmin_doc())
        r = await self._run(http, workout_id="24373159", title="Push Day",
                            instructions="easy")
        body = _posted(http)
        assert body["title"] == "Push Day"
        assert body["instructions"] == "easy"
        assert body["blocks"] == []          # structure untouched
        assert set(r["changed"]) == {"title", "instructions"}

    @pytest.mark.asyncio
    async def test_nothing_to_update_rejected(self):
        r = await tp_update_strength_workout(workout_id="1")
        assert r["error_code"] == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    async def test_bad_mode_rejected(self):
        r = await tp_update_strength_workout(workout_id="1", blocks=_BLOCKS, mode="merge")
        assert r["error_code"] == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    async def test_unknown_exercise_rejected_after_live_lookup(self):
        bad = [{"type": "SingleExercise", "exercises": [{"id": "0", "sets": [{"Reps": "8"}]}]}]
        http = _request_http(_resp(200, _LIBRARY))
        r = await self._run(http, workout_id="1", blocks=bad)
        assert r["error_code"] == "VALIDATION_ERROR"
        http.get.assert_not_called()

    @pytest.mark.asyncio
    async def test_missing_workout_is_not_found(self):
        resp = MagicMock()
        resp.status_code = 404
        resp.json.return_value = {}
        resp.text = "{}"
        http = AsyncMock()
        http.get.return_value = resp
        r = await self._run(http, workout_id="404404", blocks=_BLOCKS)
        assert r["error_code"] == "NOT_FOUND"
        http.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_server_rejection_surfaces_field_errors(self):
        http = _mock_get_then_post(_garmin_doc(), post_status=400,
                                   post_json={"errors": {"blocks[0]": ["bad"]}})
        r = await self._run(http, workout_id="24373159", blocks=_BLOCKS)
        assert r["error_code"] == "API_ERROR"
        assert "bad" in r["message"]

    @pytest.mark.asyncio
    async def test_custom_exercise_id(self):
        http = _mock_get_then_post(_garmin_doc())
        http.request.return_value = _resp(200, _LIBRARY)
        blocks = [{"type": "SingleExercise", "exercises": [{"id": "655591", "sets": [{"Reps": "10"}]}]}]
        r = await self._run(http, workout_id="24373159", blocks=blocks)
        assert "error_code" not in r
        sent = _posted(http)["blocks"][0]["prescriptions"][0]["exercise"]
        assert sent == {"id": "655591", "title": "Seated Calf Raise", "parameters": []}


def _set(done=False, **values):
    return {"id": "s", "isComplete": done, "parameterValues": [
        {"parameter": p, "prescribedValue": v, "executedValue": v if done else None}
        for p, v in values.items()]}


def _planned_doc():
    doc = _garmin_doc()
    doc["blocks"] = [
        {"id": "b0", "blockType": "SingleExercise", "title": "Squat", "prescriptions": [
            {"id": "p0", "exercise": {"id": "1", "title": "Air Squat"}, "coachNotes": "deep",
             "sets": [_set(Reps="5", WeightKg="60"), _set(Reps="5", WeightKg="60")]}]},
        {"id": "b1", "blockType": "Superset", "prescriptions": [
            {"id": "p1", "exercise": {"id": "655591", "title": "Seated Calf Raise"},
             "sets": [_set(Reps="12"), _set(Reps="12")]},
            {"id": "p2", "exercise": {"id": "2", "title": "Hamstring Slide"},
             "sets": [_set(Reps="8"), _set(Reps="8")]}]},
    ]
    return doc


class TestExerciseEdits:
    def test_sets_replaced_for_one_exercise_only(self):
        blocks = _planned_doc()["blocks"]
        assert _apply_exercise_edits(blocks, [{"id": "1", "sets": [{"Reps": 5, "WeightKg": 65}]}]) is None
        squat = blocks[0]["prescriptions"][0]
        assert squat["id"] == "p0" and squat["coachNotes"] == "deep"
        assert [pv["prescribedValue"] for pv in squat["sets"][0]["parameterValues"]] == ["5", "65"]
        assert len(squat["sets"]) == 1
        assert blocks[1]["prescriptions"][0]["sets"][0]["id"] == "s"

    def test_remove_drops_exercise_and_emptied_block(self):
        blocks = _planned_doc()["blocks"]
        assert _apply_exercise_edits(blocks, [{"id": "2", "remove": True}, {"id": "1", "remove": True}]) is None
        assert [b["id"] for b in blocks] == ["b1"]
        assert [p["id"] for p in blocks[0]["prescriptions"]] == ["p1"]

    def test_unknown_exercise(self):
        assert "not in this workout" in _apply_exercise_edits(_planned_doc()["blocks"], [{"id": "999", "remove": True}])

    def test_same_exercise_in_two_blocks_needs_block(self):
        blocks = _planned_doc()["blocks"]
        blocks[1]["prescriptions"][1]["exercise"]["id"] = "1"
        assert "pass `block`" in _apply_exercise_edits(blocks, [{"id": "1", "notes": "x"}])
        assert _apply_exercise_edits(blocks, [{"id": "1", "notes": "x", "block": 1}]) is None
        assert blocks[1]["prescriptions"][1]["coachNotes"] == "x"

    def test_superset_must_keep_equal_sets(self):
        err = _apply_exercise_edits(_planned_doc()["blocks"], [{"id": "2", "sets": [{"Reps": 8}]}])
        assert "same number of sets" in err

    def test_completed_sets_are_not_replaced(self):
        blocks = _planned_doc()["blocks"]
        blocks[0]["prescriptions"][0]["sets"][0]["isComplete"] = True
        assert "completed sets" in _apply_exercise_edits(blocks, [{"id": "1", "sets": [{"Reps": 5}]}])

    def test_bad_parameter_and_empty_edit(self):
        blocks = _planned_doc()["blocks"]
        assert "unknown parameter" in _apply_exercise_edits(blocks, [{"id": "1", "sets": [{"Rep": 5}]}])
        assert "needs sets, notes or remove" in _apply_exercise_edits(blocks, [{"id": "1"}])


class TestUpdateDateAndEdits(TestUpdateStrength):
    @pytest.mark.asyncio
    async def test_date_and_time_move_keeps_structure(self):
        http = _mock_get_then_post(_planned_doc())
        r = await self._run(http, workout_id="24373159", date="2026-12-26", start_time="07:30")
        body = _posted(http)
        assert body["prescribedDate"] == "2026-12-26" and body["prescribedStartTime"] == "07:30:00"
        assert [b["id"] for b in body["blocks"]] == ["b0", "b1"]
        assert r["changed"] == ["date", "start_time"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kwargs", [
        {"date": "26/12/2026"}, {"start_time": "7am"},
        {"blocks": _BLOCKS, "exercise_edits": [{"id": "1", "remove": True}]},
    ])
    async def test_bad_input_rejected_before_network(self, kwargs):
        r = await tp_update_strength_workout(workout_id="1", **kwargs)
        assert r["error_code"] == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    async def test_edit_posts_recounted_document(self):
        http = _mock_get_then_post(_planned_doc())
        await self._run(http, workout_id="24373159", exercise_edits=[{"id": "2", "remove": True}])
        assert _posted(http)["snapshot"]["totalSets"] == 4

    @pytest.mark.asyncio
    async def test_dry_run_echoes_resolved_titles(self):
        http = _mock_get_then_post(_garmin_doc())
        r = await self._run(http, workout_id="24373159", blocks=_BLOCKS, dry_run=True)
        assert r["exercises"] == [{"block": 0, "id": "1", "title": "Air Squat", "sets": 2}]


class TestCopyStrength:
    def test_blocks_as_input_round_trips_to_create_shape(self):
        doc = _planned_doc()
        doc["blocks"][0]["prescriptions"][0]["sets"].append(
            {"id": "extra", "parameterValues": [
                {"parameter": "Reps", "prescribedValue": None, "executedValue": "4"}]})
        blocks, catalogue = _blocks_as_input(doc)
        assert _validate_blocks(blocks, catalogue) is None
        assert blocks[0]["exercises"][0] == {
            "id": "1", "notes": "deep",
            "sets": [{"Reps": "5", "WeightKg": "60"}, {"Reps": "5", "WeightKg": "60"}, {"Reps": "4"}]}
        assert catalogue["655591"]["title"] == "Seated Calf Raise"

    @pytest.mark.asyncio
    async def test_copy_posts_fresh_uncompleted_plan(self):
        source = _planned_doc()
        source["blocks"][0]["prescriptions"][0]["sets"][0] = _set(done=True, Reps="5", WeightKg="60")
        http = _request_http(_resp(200, {"data": source}), _resp(200, {"data": {"id": 777}}))
        r = await _with_api(http, tp_copy_strength_workout, "24373159", "2026-12-28")
        body = http.request.call_args.kwargs["json"]
        assert r["workout_id"] == "777" and r["date"] == "2026-12-28"
        assert body["id"] != "24373159" and body["prescribedDate"] == "2026-12-28"
        assert body["title"] == "Strength" and "completedTss" not in body
        first = body["blocks"][0]["prescriptions"][0]["sets"][0]
        assert "isComplete" not in first
        assert all(pv["executedValue"] is None for pv in first["parameterValues"])
        assert [e["title"] for e in r["exercises"]] == ["Air Squat", "Seated Calf Raise", "Hamstring Slide"]

    @pytest.mark.asyncio
    async def test_copy_rejects_bad_date_and_missing_source(self):
        assert (await tp_copy_strength_workout("1", "soon"))["error_code"] == "VALIDATION_ERROR"
        r = await _with_api(_request_http(_resp(404, {})), tp_copy_strength_workout, "1", "2026-12-28")
        assert r["error_code"] == "NOT_FOUND" and "workout" in r["message"]


class TestDetailExtras:
    @pytest.mark.asyncio
    async def test_detail_carries_exercise_ids_comments_and_note(self):
        http = AsyncMock()
        http.get.side_effect = [
            _resp(200, {"data": _planned_doc()}),
            _resp(200, {"workoutId": 1, "comments": [{"comment": "felt heavy"}], "people": []}),
            _resp(200, {"workoutId": 1, "note": "12 depth jumps"}),
        ]
        r = await _with_api(http, tp_get_strength_workout, "24373159")
        assert r["blocks"][0]["exercises"][0]["exercise_id"] == "1"
        assert r["comments"] == [{"comment": "felt heavy"}]
        assert r["private_note"] == "12 depth jumps"

    @pytest.mark.asyncio
    async def test_detail_survives_missing_note(self):
        http = AsyncMock()
        http.get.side_effect = [_resp(200, {"data": _planned_doc()}), _resp(500, {}), _resp(404, {})]
        r = await _with_api(http, tp_get_strength_workout, "24373159")
        assert r["comments"] == [] and r["private_note"] is None
