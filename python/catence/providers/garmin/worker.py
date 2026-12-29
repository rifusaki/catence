from __future__ import annotations

from concurrent import futures
from datetime import date, timedelta
from pathlib import Path
import hashlib
import json
import random
import threading
import time
from typing import Any, Callable, Mapping

from .progress import ProgressReporter
from .registry import GARMIN_READ_METHODS, assert_read_only_registry
from .staging import StagingWriter, safe_segment
from .streams import SAMPLE_COLUMNS, activity_details_to_samples, activity_power_bests, fit_archive_to_samples, fit_archive_to_swim_lengths, write_parquet


class WorkerInterrupted(Exception):
    """Raised between extraction steps when the run is asked to stop."""


def as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {"value": value}


def as_items(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [as_dict(item) for item in value]
    if isinstance(value, dict):
        for key in ("activityList", "routeList", "courseList", "items", "data", "meals", "foodLogEntries", "hrvSummaries", "individualStats", "results", "values", "events", "racePredictions", "predictions", "dailyPredictions"):
            if isinstance(value.get(key), list):
                return [as_dict(item) for item in value[key]]
        return [value]
    return []


def route_items(value: Any) -> list[dict[str, Any]] | None:
    """Parse the saved-route listing, which may be a bare list or a wrapper.

    Returning ``None`` for an unrecognized shape lets the caller record a
    fail-closed extraction error instead of staging the wrapper as one route.
    """
    if isinstance(value, list):
        return [as_dict(item) for item in value]
    if isinstance(value, dict):
        for key in ("routeList", "courseList", "routes"):
            nested = value.get(key)
            if isinstance(nested, list):
                return [as_dict(item) for item in nested]
        if any(key in value for key in ("routeId", "courseId", "routeName", "courseName", "id", "name")):
            return [value]
    return None


def functional_threshold_power_items(value: Any) -> list[dict[str, Any]]:
    """Extract records from the undocumented threshold-power range response."""
    if isinstance(value, list):
        return [as_dict(item) for item in value]
    if isinstance(value, dict):
        for key in ("items", "data", "results", "stats", "series", "values"):
            nested = value.get(key)
            if isinstance(nested, list):
                return [as_dict(item) for item in nested]
        return [value]
    return []


def threshold_range_items(value: Any) -> list[dict[str, Any]]:
    """Extract dated points from a lactate-threshold range series response."""
    items = functional_threshold_power_items(value)
    return [item for item in items if isinstance(item.get("value"), (int, float)) and not isinstance(item.get("value"), bool)]


def lactate_threshold_days(payload: Any) -> dict[str, dict[str, float]]:
    """Combine speed/heart-rate and power range series into per-day thresholds.

    The range responses carry no weight or power-to-weight fields; deriving
    W/kg is left to downstream joins against daily weight history.
    """
    combined: dict[str, dict[str, float]] = {}
    if not isinstance(payload, Mapping):
        return combined
    for block, key in (("speed", "speed"), ("heart_rate", "heartRate")):
        for item in threshold_range_items(payload.get(block)):
            day = ftp_history_date(item)
            if day:
                combined.setdefault(day, {})[key] = float(item["value"])
    for item in threshold_range_items(payload.get("power")):
        day = ftp_history_date(item)
        if day:
            combined.setdefault(day, {})["functionalThresholdPower"] = float(item["value"])
    return combined


def lactate_threshold_payload(day: str, threshold: Mapping[str, float]) -> dict[str, Any]:
    """Compose a singleton-shaped payload the normalizer already understands."""
    observed_at = f"{day}T12:00:00"
    payload: dict[str, Any] = {"calendarDate": observed_at}
    speed = threshold.get("speed")
    heart_rate = threshold.get("heartRate")
    power = threshold.get("functionalThresholdPower")
    if speed is not None or heart_rate is not None:
        speed_and_heart_rate: dict[str, Any] = {"calendarDate": observed_at}
        if speed is not None:
            speed_and_heart_rate["speed"] = speed
        if heart_rate is not None:
            speed_and_heart_rate["heartRate"] = heart_rate
        payload["speed_and_heart_rate"] = speed_and_heart_rate
    if power is not None:
        payload["power"] = {"calendarDate": observed_at, "functionalThresholdPower": power, "origin": "RUNNING"}
    return payload


def ftp_history_date(payload: Mapping[str, Any]) -> str | None:
    for key in ("until", "calendarDate", "date", "updatedDate", "from"):
        value = payload.get(key)
        if not isinstance(value, str) or len(value) < 10:
            continue
        try:
            return date.fromisoformat(value[:10]).isoformat()
        except ValueError:
            continue
    return None


def remote_id(payload: dict[str, Any], fallback: str) -> str:
    for key in ("activityId", "workoutId", "scheduleId", "routeId", "courseId", "id", "calendarDate", "date", "uuid"):
        if payload.get(key) is not None:
            return str(payload[key])
    return fallback


# Scheduled workouts are tiny calendar payloads (one GET per month), so a year
# of lookahead costs little next to a normal Garmin sync. Months back keep
# recently completed schedules associatable with their finished activities.
SCHEDULED_WORKOUTS_MONTHS_BACK = 3
SCHEDULED_WORKOUTS_MONTHS_AHEAD = 12

# Regular syncs reach back only far enough to associate recently finished
# events with their activities; deeper history arrives via the automatic
# coverage backfill (the parent passes --events-from when the store's own
# window predates this span).
EVENTS_PAST_DAYS = 30

# Garmin answers data-fetch bursts with HTTP 429. Back off cooperatively: a
# rate-limit hit parks every in-flight request until a jittered deadline, and
# the same call is retried on an escalating schedule before it fails.
RATE_LIMIT_BACKOFF_SECONDS = (5.0, 15.0, 45.0)


def shift_month(base: date, offset: int) -> date:
    """Return the first day of the month `offset` months from `base`'s month."""
    total = base.year * 12 + (base.month - 1) + offset
    return date(total // 12, total % 12 + 1, 1)


def payload_date(payload: Mapping[str, Any]) -> str | None:
    """Return the first ISO calendar day exposed by a Garmin payload."""
    for key in ("calendarDate", "date", "until", "from", "timestamp", "timestampLocal", "startTimestampGMT"):
        value = payload.get(key)
        if not isinstance(value, str) or len(value) < 10:
            continue
        try:
            return date.fromisoformat(value[:10]).isoformat()
        except ValueError:
            continue
    for key in ("generic", "cycling", "heatAltitudeAcclimation", "hrvSummary"):
        nested = payload.get(key)
        if isinstance(nested, Mapping):
            nested_date = payload_date(nested)
            if nested_date:
                return nested_date
    return None


class GarminStagingWorker:
    """Extract Garmin data through the explicit read-only registry into JSONL/Parquet staging."""

    def __init__(
        self,
        api: Any,
        writer: StagingWriter,
        data_dir: Path,
        known_activity_hashes: Mapping[str, str] | None = None,
        progress: ProgressReporter | None = None,
        concurrency: int = 1,
    ) -> None:
        self.api = api
        self.writer = writer
        self.data_dir = data_dir
        self.known_activity_hashes = dict(known_activity_hashes or {})
        self.progress = progress
        self.concurrency = max(1, concurrency)
        self._interrupted = False
        self._executor: futures.ThreadPoolExecutor | None = None
        self._rate_limit_lock = threading.Lock()
        self._rate_limit_until = 0.0
        self._counts_lock = threading.Lock()
        self._capture_counts: dict[str, int] = {}
        self._capture_errors: dict[str, int] = {}

    def request_interrupt(self) -> None:
        """Ask the worker to stop at the next safe boundary."""
        self._interrupted = True

    def _check_interrupted(self) -> None:
        if self._interrupted:
            if self.progress is not None:
                self.progress.finish("interrupted")
            raise WorkerInterrupted("Sync run interrupted between extraction steps")

    def _wait_for_rate_limit(self) -> None:
        """Block until any shared 429 cooldown expires, staying interrupt-aware."""
        while True:
            with self._rate_limit_lock:
                remaining = self._rate_limit_until - time.monotonic()
            if remaining <= 0:
                return
            if self._interrupted:
                self._check_interrupted()
            time.sleep(min(0.25, remaining))

    @staticmethod
    def _is_rate_limit(error: Exception) -> bool:
        if "TooManyRequests" in type(error).__name__:
            return True
        if getattr(error, "status_code", None) == 429:
            return True
        try:
            from garminconnect import GarminConnectTooManyRequestsError
        except Exception:  # garminconnect is optional in lightweight test contexts.
            return False
        return isinstance(error, GarminConnectTooManyRequestsError)

    def _request(self, action: Callable[[], Any]) -> Any:
        """Run one Garmin API call with cooperative 429 handling."""
        attempt = 0
        while True:
            self._wait_for_rate_limit()
            try:
                return action()
            except Exception as error:
                if not self._is_rate_limit(error) or attempt >= len(RATE_LIMIT_BACKOFF_SECONDS):
                    raise
                delay = RATE_LIMIT_BACKOFF_SECONDS[attempt] * random.uniform(0.5, 1.5)
                with self._rate_limit_lock:
                    self._rate_limit_until = max(self._rate_limit_until, time.monotonic() + delay)
                attempt += 1

    def _note_capture(self, endpoint: str, failed: bool) -> None:
        with self._counts_lock:
            target = self._capture_errors if failed else self._capture_counts
            target[endpoint] = target.get(endpoint, 0) + 1

    def capture_summary(self) -> dict[str, dict[str, int]]:
        """Per-endpoint capture counts for the CLI's stage-timing summary."""
        with self._counts_lock:
            return {"captures": dict(self._capture_counts), "captureErrors": dict(self._capture_errors)}

    def _ensure_executor(self) -> futures.ThreadPoolExecutor:
        if self._executor is None:
            self._executor = futures.ThreadPoolExecutor(max_workers=self.concurrency, thread_name_prefix="garmin-sync")
        return self._executor

    def close(self) -> None:
        """Release the request pool once a sync run ends."""
        executor, self._executor = self._executor, None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    def _map(self, items: list[Any], worker: Callable[[Any], None], on_done: Callable[[], None] | None = None) -> None:
        """Run `worker` over `items`, bounded-parallel when configured.

        The serial path (the default) preserves the original in-order request
        flow exactly; concurrency > 1 keeps at most `concurrency` calls in
        flight and reacts as soon as the first one completes.
        """
        if self.concurrency <= 1:
            for item in items:
                self._check_interrupted()
                worker(item)
                if on_done is not None:
                    on_done()
            return
        executor = self._ensure_executor()
        pending: set[futures.Future[None]] = set()
        iterator = iter(items)
        try:
            while True:
                while len(pending) < self.concurrency:
                    try:
                        item = next(iterator)
                    except StopIteration:
                        break
                    pending.add(executor.submit(worker, item))
                if not pending:
                    return
                done, _ = futures.wait(pending, timeout=0.5, return_when=futures.FIRST_COMPLETED)
                for future in done:
                    pending.discard(future)
                    future.result()
                    if on_done is not None:
                        on_done()
                if self._interrupted:
                    raise WorkerInterrupted("Sync run interrupted between extraction steps")
        except BaseException:
            for future in pending:
                future.cancel()
            raise

    def sync(
        self,
        daily_from_date: date | None,
        activity_from_date: date | None,
        to_date: date | None = None,
        daily_to_date: date | None = None,
        activity_to_date: date | None = None,
        include_non_historical: bool = True,
        lactate_threshold_history_from: date | None = None,
        events_from: str | None = None,
    ) -> None:
        assert_read_only_registry()
        try:
            end = to_date or date.today()
            daily_end = daily_to_date or end
            activity_end = activity_to_date or end
            if include_non_historical:
                self._check_interrupted()
                self._singletons()
            if daily_from_date and daily_from_date <= daily_end:
                self._check_interrupted()
                self._daily(daily_from_date, daily_end)
                self._check_interrupted()
                self._range(daily_from_date, daily_end)
                self._check_interrupted()
                self._cycling_ftp_history(daily_from_date, daily_end)
                self._check_interrupted()
                self._max_metrics_history(daily_from_date, daily_end)
                self._check_interrupted()
                self._hrv_history(daily_from_date, daily_end)
                self._check_interrupted()
                self._score_history(daily_from_date, daily_end)
            # Lactate-threshold history uses the widest requested window so a
            # single sync can catch stores up that were created before per-day
            # LT capture existed; runs even when the daily window is skipped.
            lt_windows = [window for window in (daily_from_date, lactate_threshold_history_from) if window is not None]
            lt_start = min(lt_windows) if lt_windows else None
            if lt_start is not None and lt_start <= daily_end:
                self._check_interrupted()
                self._lactate_threshold_history(lt_start, daily_end)
            if activity_from_date and activity_from_date <= activity_end:
                self._check_interrupted()
                self._activities(activity_from_date, activity_end)
            if include_non_historical:
                self._check_interrupted()
                self._collections(events_from=events_from)
        finally:
            self.close()

    def _capture(self, endpoint: str, action: Callable[[], Any], remote_id_value: str | None = None, scope: dict[str, Any] | None = None) -> tuple[Any | None, str | None]:
        try:
            payload = self._request(action)
            raw_hash = self.writer.archive_json(endpoint, remote_id_value, payload, scope)
            self._note_capture(endpoint, False)
            return payload, raw_hash
        except WorkerInterrupted:
            raise
        except Exception as error:  # Provider availability is intentionally isolated per operation.
            self._note_capture(endpoint, True)
            self.writer.error(endpoint, str(error), remote_id_value)
            return None, None

    def _entity(
        self,
        endpoint: str,
        entity_type: str,
        payload: Any,
        raw_hash: str | None,
        occurred_on: str | None = None,
        parent_remote_id: str | None = None,
        fallback_scope: str | None = None,
    ) -> None:
        """Stage source entities without allowing date-scoped calls to collide."""
        for index, item in enumerate(as_items(payload)):
            item_day = occurred_on or payload_date(item)
            if occurred_on:
                discriminator = str(item.get("id") or item.get("uuid") or item.get("timestamp") or item.get("inputContext") or index)
                item_id = f"{endpoint}:{occurred_on}:{discriminator}"
            else:
                item_id = remote_id(item, f"{endpoint}:{fallback_scope or item_day or 'undated'}:{index}")
            self.writer.source_entity(entity_type, item_id, item, raw_hash, parent_remote_id, item_day)

    def _singletons(self) -> None:
        calls = {
            "user_profile": ("get_user_profile", "profile"),
            "userprofile_settings": ("get_userprofile_settings", "profile_setting"),
            "devices": ("get_devices", "device"),
            "device_last_used": ("get_device_last_used", "device"),
            "device_alarms": ("get_device_alarms", "device_alarm"),
            "lactate_threshold": ("get_lactate_threshold", "lactate_threshold"),
            "heart_rate_zones": ("get_heart_rate_zones", "activity_zone"),
            "power_zones": ("get_power_zones", "activity_zone"),
            "cycling_ftp": ("get_cycling_ftp", "training_metric"),
            "personal_record": ("get_personal_record", "personal_record"),
            "earned_badges": ("get_earned_badges", "badge"),
            "available_badges": ("get_available_badges", "badge"),
            "in_progress_badges": ("get_in_progress_badges", "badge"),
            "training_plans": ("get_training_plans", "training_plan"),
            "pregnancy_summary": ("get_pregnancy_summary", "pregnancy_summary"),
            "golf_user_stats": ("get_golf_user_stats", "golf_user_stat"),
            "golf_club_stats": ("get_golf_club_stats", "golf_club_stat"),
        }
        if self.progress is not None:
            self.progress.set_stage("singletons")
            self.progress.advance(total=len(calls))
        completed = 0

        def done() -> None:
            nonlocal completed
            completed += 1
            if self.progress is not None:
                self.progress.advance(completed=completed)

        def fetch(item: tuple[str, tuple[str, str]]) -> None:
            endpoint, (method, entity_type) = item
            if self.progress is not None:
                self.progress.advance(step=endpoint)
            payload, raw_hash = self._capture(endpoint, lambda method=method: getattr(self.api, method)())
            if payload is not None:
                self._entity(endpoint, entity_type, payload, raw_hash)

        self._map(list(calls.items()), fetch, done)

    def _daily(self, from_date: date, to_date: date) -> None:
        calls = {
            "stats": ("get_stats", "daily_health"), "user_summary": ("get_user_summary", "daily_health"),
            "floors": ("get_floors", "daily_health"), "intensity_minutes": ("get_intensity_minutes_data", "daily_health"),
            "steps": ("get_steps_data", "daily_health"), "heart_rates": ("get_heart_rates", "daily_health"),
            "sleep": ("get_sleep_data", "daily_health"), "stress": ("get_stress_data", "daily_health"),
            "all_day_stress": ("get_all_day_stress", "daily_health"), "body_battery_events": ("get_body_battery_events", "daily_health"),
            "respiration": ("get_respiration_data", "daily_health"), "spo2": ("get_spo2_data", "daily_health"),
            "all_day_events": ("get_all_day_events", "health_event"),
            "training_readiness": ("get_training_readiness", "daily_health"),
            "morning_training_readiness": ("get_morning_training_readiness", "daily_health"), "training_status": ("get_training_status", "training_status"),
            "fitness_age": ("get_fitnessage_data", "fitness_age"), "endurance_score": ("get_endurance_score", "endurance_score"),
            "hydration": ("get_hydration_data", "nutrition_log"), "menstrual": ("get_menstrual_data_for_date", "menstrual"),
            "nutrition_food_log": ("get_nutrition_daily_food_log", "nutrition_log"), "nutrition_meals": ("get_nutrition_daily_meals", "nutrition_log"),
            "nutrition_settings": ("get_nutrition_daily_settings", "nutrition_setting"),
        }
        tasks: list[tuple[str, str, str, str]] = []
        current = from_date
        while current <= to_date:
            day = current.isoformat()
            for endpoint, (method, entity_type) in calls.items():
                tasks.append((day, endpoint, method, entity_type))
            current += timedelta(days=1)
        if self.progress is not None:
            self.progress.set_stage("daily")
            self.progress.advance(total=len(tasks))
        completed = 0

        def done() -> None:
            nonlocal completed
            completed += 1
            if self.progress is not None:
                self.progress.advance(completed=completed)

        def fetch(task: tuple[str, str, str, str]) -> None:
            day, endpoint, method, entity_type = task
            if self.progress is not None:
                self.progress.advance(step=f"{day} {endpoint}")
            payload, raw_hash = self._capture(endpoint, lambda method=method, day=day: getattr(self.api, method)(day), day, {"date": day})
            if payload is not None:
                self._entity(endpoint, entity_type, payload, raw_hash, day)

        self._map(tasks, fetch, done)

    def _range(self, from_date: date, to_date: date) -> None:
        calls = {
            "daily_steps": ("get_daily_steps", "daily_health"), "body_battery": ("get_body_battery", "daily_health"),
            "blood_pressure": ("get_blood_pressure", "blood_pressure"), "weigh_ins": ("get_weigh_ins", "body_composition"),
            "progress_summary": ("get_progress_summary_between_dates", "progress_summary"), "menstrual_calendar": ("get_menstrual_calendar_data", "menstrual"),
        }
        if self.progress is not None:
            self.progress.set_stage("range")
        tasks: list[tuple[str, str, str, str, str]] = []
        for endpoint, (method, entity_type) in calls.items():
            # Garmin rejects broad body-battery and menstrual-calendar ranges.
            # Keep every request inside the provider's 92-day limit.
            window_start = from_date
            # Garmin rejects the Body Battery endpoint's larger historical
            # ranges. Keep it deliberately small; the captures are
            # content-addressed so overlapping retry windows are harmless.
            window_days = 7 if endpoint == "body_battery" else (90 if endpoint == "menstrual_calendar" else (to_date - from_date).days + 1)
            while window_start <= to_date:
                window_end = min(to_date, window_start + timedelta(days=window_days - 1))
                tasks.append((endpoint, method, entity_type, window_start.isoformat(), window_end.isoformat()))
                window_start = window_end + timedelta(days=1)
        if self.progress is not None:
            self.progress.advance(total=len(tasks))
        completed = 0

        def done() -> None:
            nonlocal completed
            completed += 1
            if self.progress is not None:
                self.progress.advance(completed=completed)

        def fetch(task: tuple[str, str, str, str, str]) -> None:
            endpoint, method, entity_type, start, end = task
            if self.progress is not None:
                self.progress.advance(step=endpoint)
            payload, raw_hash = self._capture(endpoint, lambda method=method, start=start, end=end: getattr(self.api, method)(start, end), None, {"from": start, "to": end})
            if payload is not None:
                self._entity(endpoint, entity_type, payload, raw_hash, fallback_scope=start)

        self._map(tasks, fetch, done)

    def _cycling_ftp_history(self, from_date: date, to_date: date) -> None:
        """Stage daily cycling FTP setting history from Garmin's range endpoint."""
        endpoint = "functional_threshold_power_range"
        windows: list[tuple[str, str]] = []
        window_start = from_date
        while window_start <= to_date:
            # This private Connect endpoint is not documented with a maximum
            # range. Keep requests aligned with other conservative range calls.
            window_end = min(to_date, window_start + timedelta(days=89))
            windows.append((window_start.isoformat(), window_end.isoformat()))
            window_start = window_end + timedelta(days=1)
        if self.progress is not None:
            self.progress.set_stage("ftp_history")
            self.progress.advance(total=len(windows))
        completed = 0

        def done() -> None:
            nonlocal completed
            completed += 1
            if self.progress is not None:
                self.progress.advance(completed=completed)

        def fetch(window: tuple[str, str]) -> None:
            start, end = window
            if self.progress is not None:
                self.progress.advance(step=start)
            payload, raw_hash = self._capture(
                endpoint,
                lambda start=start, end=end: self.api.get_functional_threshold_power_range(
                    start, end, sport="CYCLING"
                ),
                None,
                {"from": start, "to": end, "sport": "CYCLING", "aggregation": "daily"},
            )
            if payload is not None:
                for item in functional_threshold_power_items(payload):
                    series = str(item.get("series") or item.get("sport") or "").upper()
                    value = item.get("value", item.get("functionalThresholdPower"))
                    occurred_on = ftp_history_date(item)
                    if series != "CYCLING" or isinstance(value, bool) or not isinstance(value, (int, float)) or occurred_on is None:
                        continue
                    normalized = {
                        **item,
                        "sport": "CYCLING",
                        "calendarDate": occurred_on,
                        "functionalThresholdPower": value,
                    }
                    self.writer.source_entity(
                        "functional_threshold_power",
                        f"cycling:{occurred_on}",
                        normalized,
                        raw_hash,
                        occurred_on=occurred_on,
                    )

        self._map(windows, fetch, done)

    def _lactate_threshold_history(self, from_date: date, to_date: date) -> None:
        """Stage daily running lactate-threshold history from Garmin's range endpoints."""
        windows: list[tuple[str, str]] = []
        window_start = from_date
        while window_start <= to_date:
            # Garmin rejects range windows longer than 366 days.
            window_end = min(to_date, window_start + timedelta(days=365))
            windows.append((window_start.isoformat(), window_end.isoformat()))
            window_start = window_end + timedelta(days=1)
        if self.progress is not None:
            self.progress.set_stage("lt_history")
            self.progress.advance(total=len(windows))
        completed = 0

        def done() -> None:
            nonlocal completed
            completed += 1
            if self.progress is not None:
                self.progress.advance(completed=completed)

        def fetch(window: tuple[str, str]) -> None:
            start, end = window
            if self.progress is not None:
                self.progress.advance(step=start)
            payload, raw_hash = self._capture(
                "lactate_threshold_range",
                lambda start=start, end=end: self.api.get_lactate_threshold(latest=False, start_date=start, end_date=end, aggregation="daily"),
                None,
                {"from": start, "to": end, "aggregation": "daily"},
            )
            if payload is not None and raw_hash is not None:
                for item_day, threshold in lactate_threshold_days(payload).items():
                    self.writer.source_entity(
                        "lactate_threshold",
                        f"daily:{item_day}",
                        lactate_threshold_payload(item_day, threshold),
                        raw_hash,
                        occurred_on=item_day,
                    )

        self._map(windows, fetch, done)

    def _max_metrics_history(self, from_date: date, to_date: date) -> None:
        """Stage range max-metric responses by their actual calendar date."""
        windows: list[tuple[str, str]] = []
        window_start = from_date
        while window_start <= to_date:
            window_end = min(to_date, window_start + timedelta(days=89))
            windows.append((window_start.isoformat(), window_end.isoformat()))
            window_start = window_end + timedelta(days=1)
        if self.progress is not None:
            self.progress.set_stage("max_metrics")
            self.progress.advance(total=len(windows))
        completed = 0
        observed_by_window: list[set[str]] = [set() for _ in windows]

        def done() -> None:
            nonlocal completed
            completed += 1
            if self.progress is not None:
                self.progress.advance(completed=completed)

        def fetch_range(task: tuple[int, tuple[str, str]]) -> None:
            index, (start, end) = task
            if self.progress is not None:
                self.progress.advance(step=start)
            payload, raw_hash = self._capture(
                "max_metrics_range",
                lambda start=start, end=end: self.api.get_max_metrics_range(start, end),
                None,
                {"from": start, "to": end},
            )
            if payload is not None:
                for item in as_items(payload):
                    item_day = payload_date(item)
                    if item_day:
                        observed_by_window[index].add(item_day)
                        self.writer.source_entity("max_metric", f"max_metrics:{item_day}", item, raw_hash, occurred_on=item_day)

        self._map(list(enumerate(windows)), fetch_range, done)

        # Days the provider omitted from a range response are retried one by
        # one; a missing range day is authoritative for that window only.
        fallback_days: list[str] = []
        for (start, end), observed in zip(windows, observed_by_window):
            current = date.fromisoformat(start)
            window_end = date.fromisoformat(end)
            while current <= window_end:
                day = current.isoformat()
                if day not in observed:
                    fallback_days.append(day)
                current += timedelta(days=1)
        if self.progress is not None:
            self.progress.advance(total=len(windows) + len(fallback_days))

        def fetch_fallback(day: str) -> None:
            fallback, fallback_hash = self._capture(
                "max_metrics",
                lambda day=day: self.api.get_max_metrics(day),
                day,
                {"date": day, "fallback": "range-missing"},
            )
            if fallback is not None:
                for item in as_items(fallback):
                    self.writer.source_entity("max_metric", f"max_metrics:{day}", item, fallback_hash, occurred_on=day)

        self._map(fallback_days, fetch_fallback, done)

    def _hrv_history(self, from_date: date, to_date: date) -> None:
        """Stage the PR-402 HRV range API, retaining daily fallback coverage."""
        windows: list[tuple[str, str]] = []
        window_start = from_date
        while window_start <= to_date:
            window_end = min(to_date, window_start + timedelta(days=89))
            windows.append((window_start.isoformat(), window_end.isoformat()))
            window_start = window_end + timedelta(days=1)
        if self.progress is not None:
            self.progress.set_stage("hrv_history")
            self.progress.advance(total=len(windows))
        completed = 0
        observed_by_window: list[set[str]] = [set() for _ in windows]

        def done() -> None:
            nonlocal completed
            completed += 1
            if self.progress is not None:
                self.progress.advance(completed=completed)

        def fetch_range(task: tuple[int, tuple[str, str]]) -> None:
            index, (start, end) = task
            if self.progress is not None:
                self.progress.advance(step=start)
            payload, raw_hash = self._capture(
                "hrv_range",
                lambda start=start, end=end: self.api.get_hrv_data_range(start, end),
                None,
                {"from": start, "to": end},
            )
            if payload is not None:
                for item in as_items(payload):
                    item_day = payload_date(item)
                    if item_day:
                        observed_by_window[index].add(item_day)
                        self.writer.source_entity("daily_health", f"hrv:{item_day}", item, raw_hash, occurred_on=item_day)

        self._map(list(enumerate(windows)), fetch_range, done)

        fallback_days: list[str] = []
        for (start, end), observed in zip(windows, observed_by_window):
            current = date.fromisoformat(start)
            window_end = date.fromisoformat(end)
            while current <= window_end:
                day = current.isoformat()
                if day not in observed:
                    fallback_days.append(day)
                current += timedelta(days=1)
        if self.progress is not None:
            self.progress.advance(total=len(windows) + len(fallback_days))

        def fetch_fallback(day: str) -> None:
            fallback, fallback_hash = self._capture("hrv", lambda day=day: self.api.get_hrv_data(day), day, {"date": day, "fallback": "range-missing"})
            if fallback is not None:
                self.writer.source_entity("daily_health", f"hrv:{day}", as_dict(fallback), fallback_hash, occurred_on=day)

        self._map(fallback_days, fetch_fallback, done)

    def _score_history(self, from_date: date, to_date: date) -> None:
        """Stage daily-capable endurance-adjacent metrics from range endpoints."""
        windows: list[tuple[str, str]] = []
        window_start = from_date
        while window_start <= to_date:
            window_end = min(to_date, window_start + timedelta(days=89))
            windows.append((window_start.isoformat(), window_end.isoformat()))
            window_start = window_end + timedelta(days=1)
        tasks = [(endpoint, start, end) for start, end in windows for endpoint in ("hill_score", "running_tolerance")]
        if self.progress is not None:
            self.progress.set_stage("scores")
            self.progress.advance(total=len(tasks))
        completed = 0

        def done() -> None:
            nonlocal completed
            completed += 1
            if self.progress is not None:
                self.progress.advance(completed=completed)

        def fetch(task: tuple[str, str, str]) -> None:
            endpoint, start, end = task
            if self.progress is not None:
                self.progress.advance(step=start)
            if endpoint == "hill_score":
                method = lambda start=start, end=end: self.api.get_hill_score(start, end)
                entity_type = "hill_score"
            else:
                method = lambda start=start, end=end: self.api.get_running_tolerance(start, end, aggregation="daily")
                entity_type = "running_tolerance"
            payload, raw_hash = self._capture(endpoint, method, None, {"from": start, "to": end, "aggregation": "daily"})
            if payload is not None:
                for index, item in enumerate(as_items(payload)):
                    item_day = payload_date(item)
                    if item_day:
                        self.writer.source_entity(entity_type, f"{endpoint}:{item_day}:{index}", item, raw_hash, occurred_on=item_day)

        self._map(tasks, fetch, done)

        # Garmin limits daily race-prediction windows to one year.
        race_windows: list[tuple[str, str]] = []
        window_start = from_date
        while window_start <= to_date:
            window_end = min(to_date, window_start + timedelta(days=365))
            race_windows.append((window_start.isoformat(), window_end.isoformat()))
            window_start = window_end + timedelta(days=1)
        if self.progress is not None:
            self.progress.advance(total=len(tasks) + len(race_windows))

        def fetch_race(window: tuple[str, str]) -> None:
            start, end = window
            if self.progress is not None:
                self.progress.advance(step=start)
            payload, raw_hash = self._capture("race_predictions", lambda start=start, end=end: self.api.get_race_predictions(start, end, "daily"), None, {"from": start, "to": end, "aggregation": "daily"})
            if payload is not None:
                for index, item in enumerate(as_items(payload)):
                    item_day = payload_date(item) or start
                    self.writer.source_entity("race_prediction", f"race_prediction:{item_day}:{index}", item, raw_hash, occurred_on=item_day)

        self._map(race_windows, fetch_race, done)

    def _activities(self, from_date: date, to_date: date) -> None:
        start, end = from_date.isoformat(), to_date.isoformat()
        if self.progress is not None:
            self.progress.set_stage("activities")
        payload, raw_hash = self._capture("activities", lambda: self.api.get_activities_by_date(start, end), None, {"from": start, "to": end})
        if payload is None:
            return
        self._entity("activities", "activity", payload, raw_hash)
        summaries = as_items(payload)
        if self.progress is not None:
            self.progress.advance(total=len(summaries))
        completed = 0

        def done() -> None:
            nonlocal completed
            completed += 1
            if self.progress is not None:
                self.progress.advance(completed=completed)

        def fetch(summary: dict[str, Any]) -> None:
            activity_id = remote_id(summary, "unknown")
            if self.progress is not None:
                self.progress.advance(step=activity_id)
            summary_hash = hashlib.sha256(json.dumps(summary, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
            details_fetched = self.known_activity_hashes.get(activity_id) != summary_hash
            if details_fetched:
                self._activity_details(activity_id, summary)
            self.writer.activity_sync_state(activity_id, summary_hash, details_fetched)

        self._map(summaries, fetch, done)

    def _multisport_children(self, parent_activity_id: str, activity: dict[str, Any]) -> None:
        if not activity.get("isMultiSportParent"):
            return
        metadata = as_dict(activity.get("metadataDTO"))
        child_ids = metadata.get("childIds")
        if not isinstance(child_ids, list):
            return
        for child_id in dict.fromkeys(str(value) for value in child_ids if value is not None and str(value) != parent_activity_id):
            payload, raw_hash = self._capture("activity", lambda child_id=child_id: self.api.get_activity(child_id), child_id, {"parentActivityId": parent_activity_id})
            if isinstance(payload, dict):
                self.writer.source_entity("activity", child_id, payload, raw_hash, parent_remote_id=parent_activity_id)

    def _is_swim_activity(self, summary: dict[str, Any], activity: dict[str, Any] | None, details: dict[str, Any] | None) -> bool:
        """Return True when any of the Garmin sport/type fields indicates a swim."""
        candidates: list[str] = []
        # Direct sport string fields on the list summary (including flat activityType string).
        for key in ("sport", "sportType", "sport_type", "activityType", "activityTypeKey"):
            value = summary.get(key)
            if isinstance(value, str) and value:
                candidates.append(value)
        # Nested activityType shapes on the list summary.
        for key in ("activityType", "activityTypeDTO"):
            nested = summary.get(key)
            if isinstance(nested, dict):
                type_key = nested.get("typeKey") or nested.get("type_key") or nested.get("type") or nested.get("key")
                if isinstance(type_key, str) and type_key:
                    candidates.append(type_key)
        # Detailed payloads provide the authoritative typeKey.
        for payload in (activity, details):
            if not isinstance(payload, dict):
                continue
            for key in ("activityType", "activityTypeDTO"):
                nested = payload.get(key)
                if isinstance(nested, dict):
                    type_key = nested.get("typeKey")
                    if isinstance(type_key, str) and type_key:
                        candidates.append(type_key)
            for key in ("sport", "sportType"):
                value = payload.get(key)
                if isinstance(value, str) and value:
                    candidates.append(value)
            summary_dto = payload.get("summaryDTO")
            if isinstance(summary_dto, dict):
                for key in ("activityType", "activityTypeDTO"):
                    nested = summary_dto.get(key)
                    if isinstance(nested, dict):
                        type_key = nested.get("typeKey")
                        if isinstance(type_key, str) and type_key:
                            candidates.append(type_key)
        for candidate in candidates:
            lowered = candidate.lower()
            if lowered == "lap_swimming" or "swim" in lowered:
                return True
        return False

    def _activity_details(self, activity_id: str, summary: dict[str, Any]) -> None:
        calls = {
            "activity": ("get_activity", "activity_detail"), "activity_details": ("get_activity_details", "activity_detail"),
            "activity_splits": ("get_activity_splits", "activity_interval"), "activity_typed_splits": ("get_activity_typed_splits", "activity_interval"),
            "activity_split_summaries": ("get_activity_split_summaries", "activity_interval"), "activity_weather": ("get_activity_weather", "activity_weather"),
            "activity_hr_zones": ("get_activity_hr_in_timezones", "activity_zone"), "activity_power_zones": ("get_activity_power_in_timezones", "activity_zone"),
            "activity_exercise_sets": ("get_activity_exercise_sets", "activity_exercise_set"), "activity_gear": ("get_activity_gear", "activity_gear"),
        }
        details: dict[str, Any] | None = None
        activity_payload: dict[str, Any] | None = None
        for endpoint, (method, entity_type) in calls.items():
            payload, raw_hash = self._capture(endpoint, lambda method=method: getattr(self.api, method)(activity_id), activity_id)
            if payload is not None:
                self._entity(endpoint, entity_type, payload, raw_hash, parent_remote_id=activity_id)
                if endpoint == "activity" and isinstance(payload, dict):
                    activity_payload = payload
                    self._multisport_children(activity_id, payload)
                if endpoint == "activity_details" and isinstance(payload, dict):
                    details = payload
        self._activity_files(activity_id, summary, activity_payload, details)

    def _activity_files(self, activity_id: str, summary: dict[str, Any], activity: dict[str, Any] | None, details: dict[str, Any] | None) -> None:
        try:
            from garminconnect import Garmin
            original_format = Garmin.ActivityDownloadFormat.ORIGINAL
        except ImportError as error:
            self.writer.error("activity_files", str(error), activity_id, False)
            return
        original_path: Path | None = None
        original_hash: str | None = None
        # Only the ORIGINAL archive (.FIT inside a zip) is retained: streams and
        # swim lengths come from it, and the TCX/GPX/KML/CSV renderings add four
        # requests per changed activity without feeding any importer path.
        try:
            contents = self._request(lambda: self.api.download_activity(activity_id, original_format))
            original_hash = self.writer.archive_bytes("activity_original", activity_id, contents, "zip")
            original_path = self.data_dir / "raw" / "garmin" / "activity_original" / activity_id / f"{original_hash}.zip"
            self._note_capture("activity_original", False)
        except WorkerInterrupted:
            raise
        except Exception as error:
            self._note_capture("activity_original", True)
            self.writer.error("activity_original", str(error), activity_id)
        samples = activity_details_to_samples(f"garmin:{activity_id}", details or {})
        if not samples and original_path and original_path.exists():
            samples = fit_archive_to_samples(f"garmin:{activity_id}", original_path)
        if samples:
            start_date = str(summary.get("startTimeLocal") or summary.get("startTimeGMT") or date.today().isoformat())
            destination, digest, row_count = write_parquet(self.data_dir, activity_id, start_date, samples)
            self.writer.emit({
                "kind": "stream_manifest", "provider": "garmin", "activityRemoteId": activity_id,
                "relativePath": str(destination.relative_to(self.data_dir)), "contentHash": digest, "rowCount": row_count,
                "startAt": samples[0].get("timestamp_utc"), "endAt": samples[-1].get("timestamp_utc"),
                "columns": SAMPLE_COLUMNS, "rawObjectHash": None,
            })
            for duration, best_power in activity_power_bests(samples).items():
                self.writer.source_entity(
                    "activity_power_best",
                    f"{activity_id}:{duration}",
                    {"durationSeconds": duration, "bestPowerWatts": best_power, "sourceType": "garmin_fit_derived"},
                    original_hash,
                    parent_remote_id=activity_id,
                    occurred_on=start_date[:10],
                )
        if original_path and original_path.exists():
            if self._is_swim_activity(summary, activity, details):
                lengths = fit_archive_to_swim_lengths(f"garmin:{activity_id}", original_path)
                if lengths:
                    start_date = str(summary.get("startTimeLocal") or summary.get("startTimeGMT") or date.today().isoformat())
                    self.writer.source_entity(
                        "activity_swim_lengths",
                        f"{activity_id}:fit",
                        {"lengths": lengths},
                        original_hash,
                        parent_remote_id=activity_id,
                        occurred_on=start_date[:10],
                    )

    def _collections(self, events_from: str | None = None) -> None:
        today = date.today()
        calls = {
            "workouts": ("get_workouts", (), "workout"),
            "goals": ("get_goals", (), "goal"), "golf_summary": ("get_golf_summary", (), "golf_scorecard"),
        }
        # Saved routes: garminconnect 0.3.x has no first-class route listing, so
        # the raw Connect API is used like stage_course does for courses.
        # Garmin exposes saved courses/routes at course-service/course; the
        # route-service namespace returns 404 for this account.
        def fetch_routes(_: str) -> None:
            payload, raw_hash = self._capture(
                "routes",
                lambda: self.api.connectapi("course-service/course"),
                scope={"endpoint": "course-service/course"},
            )
            if payload is None:
                return
            items = route_items(payload)
            if items is None:
                self.writer.error("routes", "Garmin returned an unrecognized saved-route listing payload.")
                return
            if any(remote_id(item, "") == "" for item in items):
                self.writer.error("routes", "Garmin returned a saved route without an identifier.")
                return
            self._entity("routes", "route", items, raw_hash)
        months = [shift_month(today, offset) for offset in range(-SCHEDULED_WORKOUTS_MONTHS_BACK, SCHEDULED_WORKOUTS_MONTHS_AHEAD + 1)]
        events_start = events_from or (today - timedelta(days=EVENTS_PAST_DAYS)).isoformat()
        if self.progress is not None:
            self.progress.set_stage("collections")
            self.progress.advance(total=len(calls) + len(months) + 2)
        completed = 0

        def done() -> None:
            nonlocal completed
            completed += 1
            if self.progress is not None:
                self.progress.advance(completed=completed)

        def fetch_call(item: tuple[str, tuple[str, tuple[Any, ...], str]]) -> None:
            endpoint, (method, arguments, entity_type) = item
            if self.progress is not None:
                self.progress.advance(step=endpoint)
            payload, raw_hash = self._capture(endpoint, lambda method=method, arguments=arguments: getattr(self.api, method)(*arguments))
            if payload is not None:
                self._entity(endpoint, entity_type, payload, raw_hash)

        self._map(list(calls.items()), fetch_call, done)
        self._map(["routes"], fetch_routes, done)
        # Scheduled workouts span past-to-future months so upcoming sessions
        # surface ahead of time and recently completed ones stay associatable
        # with their finished activities. The calendar service answers each
        # month with a grid wrapper whose items live under `calendarItems`;
        # empty months must stage nothing, and real items stage one row each
        # with their own calendar date.
        def fetch_month(month: date) -> None:
            payload, raw_hash = self._capture(
                "scheduled_workouts",
                lambda month=month: self.api.get_scheduled_workouts(month.year, month.month),
                scope={"month": month.isoformat()},
            )
            items = payload.get("calendarItems") if isinstance(payload, Mapping) else payload
            # itemType 'activity' entries are echoes of already-recorded
            # activities (the activities endpoint owns those); only true
            # scheduled workout templates belong in this entity family.
            if items:
                items = [item for item in items if isinstance(item, Mapping) and item.get("itemType") == "workout"]
            if items:
                self._entity("scheduled_workouts", "scheduled_workout", items, raw_hash)

        self._map(months, fetch_month, done)
        # Joined events (races etc.) look back only far enough to associate
        # finished activities; the parent widens start_date into a one-time
        # coverage backfill when the store predates this span.
        if self.progress is not None:
            self.progress.advance(step="garmin_events")

        def fetch_events(_: str) -> None:
            self._fetch_garmin_events(events_start)

        self._map([events_start], fetch_events, done)

    def stage_course(self, course_id: str) -> None:
        """Fetch one Garmin course by id and stage it as a source entity.

        garminconnect 0.3.x exposes no first-class course method, so this uses
        the authenticated Connect API directly:
        ``connectapi("course-service/course/{course_id}")``. Validated against a
        live account (returns course metadata plus a ``geoPoints`` geometry array).
        Failures are captured per call and reported as extraction errors without
        aborting the rest of the sync.

        The course is staged with remote_id == course_id (not an auto-derived
        id) so event resolution can match the courseId an event references.
        """
        payload, raw_hash = self._capture(
            "course",
            lambda course_id=course_id: self.api.connectapi(f"course-service/course/{course_id}"),
            course_id,
        )
        if payload is not None:
            self.writer.source_entity("course", course_id, payload, raw_hash, course_id)

    def _fetch_garmin_events(self, start_date: str) -> None:
        """Fetch calendar events from start_date, following pagination.

        Any event that references a Garmin course (``courseId``/``course_id``)
        triggers an automatic course fetch via stage_course, so a race's
        geometry is synced without a manual recon run. Already-archived courses
        are skipped to avoid re-fetching unchanged geometry every sync.
        """
        page = 1
        discovered_course_ids: set[str] = set()
        while True:
            payload, raw_hash = self._capture(
                "garmin_events",
                lambda page=page: self.api.connectapi(
                    "/calendar-service/events",
                    params={
                        "startDate": start_date,
                        "pageIndex": str(int(page)),
                        "limit": "100",
                        "sortOrder": "eventDate_asc",
                    },
                ),
                scope={"startDate": start_date, "page": page},
            )
            items = payload if isinstance(payload, list) else []
            if items:
                self._entity("garmin_events", "event", items, raw_hash)
                for item in items:
                    if isinstance(item, Mapping):
                        course_id = item.get("courseId") or item.get("course_id")
                        if course_id:
                            discovered_course_ids.add(str(course_id))
            if len(items) < 100:
                break
            page += 1
        for course_id in sorted(discovered_course_ids):
            self._check_interrupted()
            if not self._course_archived(course_id):
                self.stage_course(course_id)

    def _course_archived(self, course_id: str) -> bool:
        """True when a course archive already exists under raw/garmin/course/{id}."""
        directory = self.data_dir / "raw" / "garmin" / "course" / safe_segment(course_id)
        return directory.is_dir() and any(directory.glob("*.json"))
