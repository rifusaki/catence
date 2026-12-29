from __future__ import annotations

import json
import stat
from argparse import Namespace
from pathlib import Path

from python.catence.providers.strava.cli import SCOPES, StravaConnectionError, StravaReader, matches_activity, read_secret, stage_activity, stage_segment_history, write_secret
from python.catence.providers.strava.staging import StravaStagingWriter


def test_secret_is_owner_only_and_never_enters_staging(tmp_path: Path) -> None:
    write_secret(tmp_path, {"client_id": "id", "client_secret": "secret", "access_token": "token"})
    secret = tmp_path / "secrets" / "strava.json"
    assert read_secret(tmp_path)["access_token"] == "token"
    assert stat.S_IMODE(secret.stat().st_mode) == 0o600

    output = tmp_path / "staging" / "strava" / "test.jsonl"
    writer = StravaStagingWriter(tmp_path, output)
    writer.manifest("00000000-0000-4000-8000-000000000000", "2026-02-01")
    writer.archive_json("athlete", "1", {"id": 1})
    contents = output.read_text()
    assert "access_token" not in contents
    assert "client_secret" not in contents


def test_matcher_uses_elapsed_time_and_normalized_sport_families() -> None:
    candidate = {"id": 1, "start_date": "2026-02-01T10:01:00Z", "sport_type": "Ride", "distance": 40_100, "elapsed_time": 7_180}
    matched, evidence = matches_activity(candidate, "2026-02-01T10:00:00Z", "cycling", 40_000, 7_200)
    assert matched is True
    assert evidence["startDeltaSeconds"] == 60
    virtual = {**candidate, "sport_type": "VirtualRide"}
    matched_virtual, _ = matches_activity(virtual, "2026-02-01T10:00:00Z", "road_biking", 40_000, 7_200)
    assert matched_virtual is True
    strength = {**candidate, "sport_type": "WeightTraining", "distance": 0, "elapsed_time": 3_600}
    assert matches_activity(strength, "2026-02-01T10:00:00Z", "strength_training", 0, 3_600)[0] is True
    outside, _ = matches_activity({**candidate, "start_date": "2026-02-01T10:01:31Z"}, "2026-02-01T10:00:00Z", "Ride", 40_000, 7_200)
    assert outside is False


def test_segment_history_resumes_and_returns_a_partial_rate_limited_state(tmp_path: Path) -> None:
    output = tmp_path / "stage.jsonl"
    writer = StravaStagingWriter(tmp_path, output)
    calls: list[tuple[str, int | None]] = []

    class Reader:
        observed_headers = {"x-ratelimit-limit": "100,1000"}

        def get(self, endpoint: str, _path: str, **params: object) -> object:
            calls.append((endpoint, params.get("page") if isinstance(params.get("page"), int) else None))
            if endpoint == "segment":
                return {"id": "42", "name": "Climb", "starred": True}
            raise StravaConnectionError("Strava rate limited this request (HTTP 429).")

    result = stage_segment_history(Reader(), writer, Namespace(segment_id="42", start_page=3))
    assert result["status"] == "partial"
    assert result["continuationPage"] == 3
    assert calls == [("segment", None), ("segment_efforts", 3)]


def test_segment_history_continues_past_short_pages_and_fails_closed_on_repeat(tmp_path: Path) -> None:
    writer = StravaStagingWriter(tmp_path, tmp_path / "stage.jsonl")
    pages: list[int] = []

    class ShortPageReader:
        observed_headers: dict[str, str] = {}

        def get(self, endpoint: str, _path: str, **params: object) -> object:
            if endpoint == "segment":
                return {"id": "42", "name": "Climb"}
            page = int(params["page"])  # type: ignore[arg-type]
            pages.append(page)
            if page == 1:
                return [{"id": 1001, "start_date": "2026-01-01T10:00:00Z"}]
            if page == 2:
                return [{"id": 1002, "start_date": "2026-01-02T10:00:00Z"}]
            return []

    result = stage_segment_history(ShortPageReader(), writer, Namespace(segment_id="42", start_page=1))
    assert result["status"] == "completed"
    assert result["effortCount"] == 2
    assert result["lastCompletedPage"] == 2
    assert pages == [1, 2, 3]

    repeat_writer = StravaStagingWriter(tmp_path, tmp_path / "repeat.jsonl")

    class RepeatReader:
        observed_headers: dict[str, str] = {}

        def get(self, endpoint: str, _path: str, **_params: object) -> object:
            if endpoint == "segment":
                return {"id": "42", "name": "Climb"}
            return [{"id": 1001, "start_date": "2026-01-01T10:00:00Z"}]

    try:
        stage_segment_history(RepeatReader(), repeat_writer, Namespace(segment_id="42", start_page=1))
    except StravaConnectionError as error:
        assert "did not advance" in str(error)
    else:
        raise AssertionError("expected repeated segment-effort page to fail closed")


def test_rate_header_capture_preserves_the_stravalib_limiter() -> None:
    reader = object.__new__(StravaReader)
    reader.observed_headers = {}
    delegated: list[tuple[dict[str, str], str]] = []
    reader._delegate_rate_limiter = lambda headers, method: delegated.append((headers, method))

    reader._capture_rate_headers({"X-RateLimit-Limit": "100,1000", "x-ratelimit-usage": "2,20", "Content-Type": "application/json"}, "GET")

    assert reader.observed_headers == {"x-ratelimit-limit": "100,1000", "x-ratelimit-usage": "2,20"}
    assert delegated == [({"X-RateLimit-Limit": "100,1000", "x-ratelimit-usage": "2,20", "Content-Type": "application/json"}, "GET")]


def test_activity_hydration_uses_the_provider_supplied_strava_id_directly(tmp_path: Path) -> None:
    output = tmp_path / "stage.jsonl"
    writer = StravaStagingWriter(tmp_path, output)
    calls: list[tuple[str, str]] = []

    class Reader:
        observed_headers = {"x-ratelimit-limit": "100,1000"}

        def get(self, endpoint: str, path: str, **_params: object) -> object:
            calls.append((endpoint, path))
            if endpoint == "activity_detail":
                return {"id": 23408388054, "gear_id": "bike-1", "segment_efforts": []}
            return {"id": "bike-1", "name": "Road bike"}

    result = stage_activity(Reader(), writer, Namespace(activity_id="intervals:i162943791", strava_activity_id="23408388054", strava_match_method="source_strava_id", started_at=None, sport=None, distance_m=None, elapsed_s=None))

    assert result["status"] == "completed"
    assert result["matchEvidence"] == {"method": "source_strava_id", "stravaActivityId": "23408388054"}
    assert calls == [("activity_detail", "/activities/23408388054"), ("gear", "/gear/bike-1")]


def test_activity_hydration_falls_back_to_timestamp_matching_after_a_missing_strava_id(tmp_path: Path) -> None:
    output = tmp_path / "stage.jsonl"
    writer = StravaStagingWriter(tmp_path, output)
    calls: list[tuple[str, str]] = []

    class Reader:
        observed_headers: dict[str, str] = {}

        def get(self, endpoint: str, path: str, **_params: object) -> object:
            calls.append((endpoint, path))
            if path == "/activities/22995929424":
                raise StravaConnectionError("Not Found: Record Not Found: []")
            if endpoint == "activity_candidates":
                return [{"id": 18635626846, "start_date": "2026-05-24T12:24:15Z", "sport_type": "Ride", "distance": 7_000, "elapsed_time": 670}]
            return {"id": 18635626846, "segment_efforts": []}

    result = stage_activity(Reader(), writer, Namespace(activity_id="intervals:i151098464", strava_activity_id="22995929424", strava_match_method="linked_strava_source", started_at="2026-05-24T12:24:15Z", sport="Ride", distance_m=7_000, elapsed_s=670))

    assert result["status"] == "completed"
    assert result["stravaActivityId"] == "18635626846"
    assert calls == [("activity_detail", "/activities/22995929424"), ("activity_candidates", "/athlete/activities"), ("activity_detail", "/activities/18635626846")]


def test_source_strava_id_does_not_fall_back_to_a_different_activity(tmp_path: Path) -> None:
    writer = StravaStagingWriter(tmp_path, tmp_path / "stage.jsonl")

    class Reader:
        observed_headers: dict[str, str] = {}

        def get(self, _endpoint: str, _path: str, **_params: object) -> object:
            raise StravaConnectionError("Not Found: Record Not Found: []")

    result = stage_activity(Reader(), writer, Namespace(activity_id="intervals:i151098464", strava_activity_id="18635626894", strava_match_method="source_strava_id", started_at="2026-05-24T13:00:57Z", sport="Ride", distance_m=21_064, elapsed_s=2_170))

    assert result["status"] == "not_found"
    assert result["stravaActivityId"] == "18635626894"


def test_activity_hydration_reports_a_search_window_when_strava_returns_no_candidates(tmp_path: Path) -> None:
    writer = StravaStagingWriter(tmp_path, tmp_path / "stage.jsonl")

    class Reader:
        observed_headers: dict[str, str] = {}

        def get(self, endpoint: str, _path: str, **_params: object) -> object:
            assert endpoint == "activity_candidates"
            return []

    result = stage_activity(Reader(), writer, Namespace(activity_id="garmin:1", strava_activity_id=None, strava_match_method=None, started_at="2026-05-24T13:00:57Z", sport="Ride", distance_m=21_064, elapsed_s=2_170))

    assert result["status"] == "not_found"
    assert result["candidateCount"] == 0
    assert result["matchDiagnostics"] == {
        "strategy": "time_sport_distance",
        "searchWindow": {"startAt": "2026-05-24T12:59:27Z", "endAt": "2026-05-24T13:02:27Z"},
        "returnedCandidateCount": 0,
        "qualifiedCandidateCount": 0,
        "rejectionCounts": {},
        "directLookupUnavailable": False,
        "likelyReasons": [
            "Strava returned no activities in the exact ±90-second search window.",
            "Confirm that Catence is connected to the same Strava athlete and that activity:read_all access includes the activity.",
            "A private, deleted, or differently timestamped Strava activity cannot be matched from this result.",
        ],
    }


def test_scope_set_is_the_minimum_requested_for_targeted_enrichment() -> None:
    assert SCOPES == ["read", "activity:read_all", "read_all"]


def test_stage_routes_paginates_the_athletes_saved_routes_and_hydrates_segments(tmp_path: Path, monkeypatch: object) -> None:
    from python.catence.providers.strava import cli

    monkeypatch.setattr(cli, "ROUTES_PAGE_SIZE", 2)  # type: ignore[attr-defined]
    writer = StravaStagingWriter(tmp_path, tmp_path / "stage.jsonl")
    writer.manifest("00000000-0000-4000-8000-000000000000", "2026-02-01")
    calls: list[tuple[str, str, dict[str, object]]] = []

    class Reader:
        observed_headers = {"x-ratelimit-limit": "100,1000"}

        def get(self, endpoint: str, path: str, **params: object) -> object:
            calls.append((endpoint, path, params))
            if endpoint == "athlete":
                return {"id": 42}
            if endpoint == "routes":
                assert path == "/athletes/42/routes"
                page = params["page"]
                assert params["per_page"] == 2
                if page == 1:
                    # A short page is not authoritative: Strava can return one
                    # before the final page, so pagination must continue.
                    return [{"id": 555, "name": "Morning Loop"}]
                if page == 2:
                    return [{"id": 556, "name": "Evening Ride"}, {"id": 557, "name": "Recovery Spin"}]
                return []
            if endpoint == "route_segments":
                route_id = int(path.rsplit("/", 1)[1])
                segments = [{"id": 101, "name": "Hill Climb"}] if route_id == 555 else []
                return {"id": route_id, "segments": segments}
            raise AssertionError(f"unexpected call {endpoint} {path}")

    result = cli.stage_routes(Reader(), writer)

    assert result["status"] == "completed"
    assert result["routeCount"] == 3
    assert result["segmentCount"] == 1
    assert [call[:2] for call in calls] == [
        ("athlete", "/athlete"),
        ("routes", "/athletes/42/routes"),
        ("routes", "/athletes/42/routes"),
        ("routes", "/athletes/42/routes"),
        ("route_segments", "/routes/555"),
        ("route_segments", "/routes/556"),
        ("route_segments", "/routes/557"),
    ]

    lines = [json.loads(line) for line in (tmp_path / "stage.jsonl").read_text().splitlines() if line.strip()]
    route_entities = [line for line in lines if line.get("kind") == "source_entity" and line.get("entityType") == "route"]
    assert [entity["remoteId"] for entity in route_entities] == ["555", "556", "557"]
    assert route_entities[0]["payload"]["segments"] == [{"id": 101, "name": "Hill Climb"}]


def test_stage_routes_fails_closed_when_pagination_repeats_a_page(tmp_path: Path, monkeypatch: object) -> None:
    from python.catence.providers.strava import cli

    monkeypatch.setattr(cli, "ROUTES_PAGE_SIZE", 2)  # type: ignore[attr-defined]
    writer = StravaStagingWriter(tmp_path, tmp_path / "stage.jsonl")

    class Reader:
        observed_headers: dict[str, str] = {}

        def get(self, endpoint: str, _path: str, **_params: object) -> object:
            if endpoint == "athlete":
                return {"id": 42}
            return [{"id": 555, "name": "Morning Loop"}]

    try:
        cli.stage_routes(Reader(), writer)
    except StravaConnectionError as error:
        assert "did not advance" in str(error)
    else:
        raise AssertionError("expected repeated pagination to fail closed")


def test_stage_routes_requires_the_authenticated_athlete_id(tmp_path: Path) -> None:
    from python.catence.providers.strava.cli import stage_routes

    writer = StravaStagingWriter(tmp_path, tmp_path / "stage.jsonl")

    class Reader:
        observed_headers: dict[str, str] = {}

        def get(self, endpoint: str, _path: str, **_params: object) -> object:
            if endpoint == "athlete":
                return {}
            raise AssertionError("routes must not be requested without an athlete id")

    try:
        stage_routes(Reader(), writer)
    except StravaConnectionError as error:
        assert "athlete ID" in str(error)
    else:
        raise AssertionError("expected a missing athlete id to fail closed")


def test_stage_routes_rejects_a_route_without_an_identifier(tmp_path: Path) -> None:
    from python.catence.providers.strava.cli import stage_routes

    writer = StravaStagingWriter(tmp_path, tmp_path / "stage.jsonl")

    class Reader:
        observed_headers: dict[str, str] = {}

        def get(self, endpoint: str, _path: str, **params: object) -> object:
            if endpoint == "athlete":
                return {"id": 42}
            if endpoint == "routes":
                return [{"name": "No ID"}] if params.get("page") == 1 else []
            raise AssertionError("route details must not be requested for an unidentified route")

    try:
        stage_routes(Reader(), writer)
    except StravaConnectionError as error:
        assert "without an identifier" in str(error)
    else:
        raise AssertionError("expected an unidentified route to fail closed")


def test_stage_routes_rejects_a_mismatched_route_id(tmp_path: Path) -> None:
    from python.catence.providers.strava.cli import stage_routes

    writer = StravaStagingWriter(tmp_path, tmp_path / "stage.jsonl")

    class Reader:
        observed_headers: dict[str, str] = {}

        def get(self, endpoint: str, _path: str, **params: object) -> object:
            if endpoint == "athlete":
                return {"id": 42}
            if endpoint == "routes":
                return [{"id": 555, "name": "Morning Loop"}] if params.get("page") == 1 else []
            return {"id": 999, "name": "Something Else", "segments": []}

    try:
        stage_routes(Reader(), writer)
    except StravaConnectionError as error:
        assert "did not match" in str(error)
    else:
        raise AssertionError("expected a mismatched route id to fail closed")
