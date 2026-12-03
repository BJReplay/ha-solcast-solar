"""Test forecasts update retry mechanism."""

import asyncio
from datetime import UTC, datetime as dt, timedelta
import json
import logging
from typing import Any, cast
from unittest import mock
from zoneinfo import ZoneInfo

from aiohttp import ClientConnectorDNSError
from aiohttp.client_reqrep import ConnectionKey
from custom_components.solcast_solar.const import (
    ADVANCED_DNS_TIMEOUT_RETRIES,
    ADVANCED_LOG_UPDATE_FAILURE_ONLY,
    ADVANCED_TRIGGER_ON_API_AVAILABLE,
    ADVANCED_TRIGGER_ON_API_UNAVAILABLE,
    API_KEY,
    DOMAIN,
    DT_DATE_FORMAT,
    DT_TIME_FORMAT,
    ESTIMATED_ACTUALS,
    FORECASTS,
    ISSUE_API_UNAVAILABLE,
    LAST_UPDATED,
    RESOURCE_ID,
    SERVICE_FORCE_UPDATE_FORECASTS,
    TASK_FORECASTS_FETCH_IMMEDIATE,
    TASK_NEW_DAY_ACTUALS,
)
from custom_components.solcast_solar.enums import UpdateOutcome, UpdateResult
from custom_components.solcast_solar.fetcher import Fetcher, _DataCallStatus
from freezegun.api import FrozenDateTimeFactory
import pytest

from homeassistant.components.recorder import Recorder
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

from . import (
    DEFAULT_INPUT1,
    MOCK_BUSY,
    async_cleanup_integration_tests,
    async_init_integration,
    session_clear,
    session_set,
    write_advanced_options,
)


class AsyncMockDoNothing(mock.MagicMock):
    """Do nothing. Used to replace asyncio sleep."""

    async def __call__(self, *args: Any, **kwargs: Any) -> None:
        """Do nothing."""
        return super().__call__(*args, **kwargs)


@pytest.fixture(autouse=True)
def frozen_time() -> None:
    """Override autouse fixture for this module.

    Using other mock times.
    """
    return


_LOGGER = logging.getLogger(__name__)


def _dns_connector_error(message: str) -> ClientConnectorDNSError:
    """Build a DNS connector error with a concrete connection key."""

    return ClientConnectorDNSError(
        ConnectionKey(
            host="api.solcast.com.au",
            port=443,
            is_ssl=True,
            ssl=True,
            proxy=None,
            proxy_auth=None,
            proxy_headers_hash=None,
            server_hostname=None,
        ),
        OSError(message),
    )


@pytest.mark.parametrize(
    ("headers", "fallback_delay", "expected"),
    [
        pytest.param(
            {
                "x-proxy-forecast-mode": "daylight",
                "x-proxy-poll-delay-seconds": "61",
                "x-proxy-observed-tick-second-p90": "46",
            },
            61,
            15,
            id="adaptive",
        ),
        pytest.param(
            {
                "x-proxy-forecast-mode": "daylight",
                "x-proxy-poll-delay-seconds": "61.5",
                "x-proxy-observed-tick-second-p90": "46.5",
            },
            61,
            15,
            id="fractional-tick",
        ),
        pytest.param(
            {
                "x-proxy-forecast-mode": "all_day",
                "x-proxy-poll-delay-seconds": "66",
                "x-proxy-observed-tick-second-p90": "46",
            },
            61,
            20,
            id="custom-grace",
        ),
        pytest.param(
            {
                "x-proxy-forecast-mode": "cron",
                "x-proxy-poll-delay-seconds": "30",
                "x-proxy-observed-tick-second-p90": "46",
            },
            61,
            30,
            id="cron",
        ),
        pytest.param(
            {
                "x-proxy-forecast-mode": "daylight",
                "x-proxy-poll-delay-seconds": "15",
                "x-proxy-observed-tick-second-p90": "",
            },
            61,
            15,
            id="no-tick-samples",
        ),
        pytest.param({}, 61, 61, id="legacy-proxy"),
        pytest.param({"x-proxy-poll-delay-seconds": "invalid"}, 61, 61, id="invalid-delay"),
        pytest.param(
            {
                "x-proxy-forecast-mode": "daylight",
                "x-proxy-poll-delay-seconds": "61",
                "x-proxy-observed-tick-second-p90": "invalid",
            },
            61,
            61,
            id="invalid-tick",
        ),
        pytest.param({"x-proxy-poll-delay-seconds": "inf"}, 61, 61, id="nonfinite-delay"),
        pytest.param({}, 0, 1, id="minimum-delay"),
    ],
)
def test_proxy_retry_follow_delay(headers: dict[str, str], fallback_delay: int, expected: int) -> None:
    """Retry alarms use fetch grace rather than the scheduled tick-phase allowance."""
    assert Fetcher._proxy_retry_follow_delay(headers, fallback_delay) == expected


def test_dns_error_message_falls_back_to_class_name() -> None:
    """The DNS error helper should tolerate connector errors without an os_error."""

    class DummyConnectorDNSError:
        """Synthetic DNS error without an os_error attribute."""

        os_error = None

    assert Fetcher._dns_error_message(cast(ClientConnectorDNSError, DummyConnectorDNSError())) == "DummyConnectorDNSError"


@pytest.mark.usefixtures("recorder_mock")
@pytest.mark.parametrize("path", [FORECASTS, ESTIMATED_ACTUALS])
@pytest.mark.parametrize(
    ("proxy_mode", "bootstrap", "expected_parameter"),
    [
        pytest.param(True, True, "true", id="proxy-bootstrap"),
        pytest.param(True, False, None, id="proxy-cache-read"),
        pytest.param(False, True, None, id="direct-seeding"),
        pytest.param(False, False, None, id="direct-update"),
    ],
)
async def test_bootstrap_query_parameter(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    path: str,
    proxy_mode: bool,
    bootstrap: bool,
    expected_parameter: str | None,
) -> None:
    """Only explicit proxy initialization requests carry the bootstrap flag."""
    try:
        freezer.move_to("2026-11-15 08:37:01")
        entry = await async_init_integration(hass, DEFAULT_INPUT1)
        solcast = entry.runtime_data.coordinator.solcast
        await entry.runtime_data.coordinator.tasks_cancel()
        await solcast.tasks_cancel()
        solcast.proxy_mode = proxy_mode
        response = mock.MagicMock(
            status=200, headers={}, url="https://proxy.test/resource"
        )
        response.text = mock.AsyncMock(return_value=json.dumps({path: []}))
        session = mock.MagicMock()
        session.get = mock.AsyncMock(return_value=response)
        with mock.patch.object(solcast, "aiohttp_session", session):
            result = await solcast.fetcher.fetch_data(
                hours=168,
                path=path,
                site=solcast.sites[0][RESOURCE_ID],
                api_key=solcast.sites[0][API_KEY],
                force=True,
                bootstrap=bootstrap,
            )
        assert result == {path: []}
        session.get.assert_awaited_once()
        params = session.get.call_args.kwargs["params"]
        assert params.get("bootstrap") == expected_parameter
        assert "force" not in params
    finally:
        await async_cleanup_integration_tests(hass)


@pytest.mark.usefixtures("recorder_mock")
@pytest.mark.parametrize(
    ("history_hours", "expected_calls"),
    [
        pytest.param(
            168, [(ESTIMATED_ACTUALS, True), (FORECASTS, True)], id="history-seeding"
        ),
        pytest.param(0, [(FORECASTS, False)], id="routine-update"),
    ],
)
async def test_history_seeding_requests_bootstrap(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    history_hours: int,
    expected_calls: list[tuple[str, bool]],
) -> None:
    """History initialization marks both resources, unlike routine refreshes."""
    try:
        freezer.move_to("2026-11-15 08:37:01")
        entry = await async_init_integration(hass, DEFAULT_INPUT1)
        solcast = entry.runtime_data.coordinator.solcast
        await entry.runtime_data.coordinator.tasks_cancel()
        await solcast.tasks_cancel()
        with mock.patch.object(
            solcast.fetcher,
            "fetch_data",
            new_callable=mock.AsyncMock,
            return_value={ESTIMATED_ACTUALS: [], FORECASTS: []},
        ) as fetch:
            status, reason = await solcast.fetcher.http_data_call(
                site=solcast.sites[0][RESOURCE_ID],
                api_key=solcast.sites[0][API_KEY],
                do_past_hours=history_hours,
                force=True,
            )
        assert status == _DataCallStatus.SUCCESS
        assert reason == ""
        assert [
            (call.kwargs["path"], call.kwargs["bootstrap"])
            for call in fetch.call_args_list
        ] == expected_calls
    finally:
        await async_cleanup_integration_tests(hass)


@pytest.mark.usefixtures("recorder_mock")
@pytest.mark.parametrize(
    ("mode", "poll_delay", "expected_delay", "expected_grace"),
    [
        pytest.param("daylight", 61, 56, 15, id="adaptive"),
        pytest.param("all_day", 66, 61, 20, id="custom-grace"),
        pytest.param("cron", 30, 71, 30, id="cron"),
    ],
)
@pytest.mark.parametrize(
    ("sleep_error", "expected_result", "expected_calls"),
    [
        pytest.param(None, {FORECASTS: []}, 2, id="retry-success"),
        pytest.param(TimeoutError(), "Forecast fetch timed out after 900 seconds", 1, id="retry-timeout"),
    ],
)
async def test_proxy_retry_uses_fetch_follow_grace(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    mode: str,
    poll_delay: int,
    expected_delay: int,
    expected_grace: int,
    sleep_error: TimeoutError | None,
    expected_result: dict[str, list[object]] | str,
    expected_calls: int,
) -> None:
    """The fetch loop follows retry alarms without adding a scheduled tick phase."""
    try:
        freezer.move_to("2026-11-15 08:37:01.338000")
        entry = await async_init_integration(hass, DEFAULT_INPUT1)
        solcast = entry.runtime_data.coordinator.solcast
        await entry.runtime_data.coordinator.tasks_cancel()
        await solcast.tasks_cancel()
        solcast.proxy_poll_delay_seconds = 61
        site_id = solcast.sites[0][RESOURCE_ID]
        api_key = solcast.sites[0][API_KEY]
        url = f"https://proxy.test/rooftop_sites/{site_id}/forecasts"
        retry_response = mock.MagicMock(
            status=429,
            url=url,
            headers={
                "x-proxy-upstream-status": "429",
                "x-proxy-last-fetch-status": "retrying",
                "x-proxy-next-attempt-at": "2026-11-15T08:37:42.081+00:00",
                "x-proxy-forecast-mode": mode,
                "x-proxy-poll-delay-seconds": str(poll_delay),
                "x-proxy-observed-tick-second-p90": "46",
            },
        )
        success_response = mock.MagicMock(
            status=200,
            url=url,
            headers={
                "x-proxy-upstream-status": "200",
                "x-proxy-last-fetch-status": "retry_success",
            },
        )
        success_response.text = mock.AsyncMock(return_value=json.dumps({FORECASTS: []}))
        mock_session = mock.MagicMock()
        mock_session.get = mock.AsyncMock(side_effect=[retry_response, success_response])
        caplog.set_level(logging.DEBUG)

        with (
            mock.patch.object(solcast, "aiohttp_session", mock_session),
            mock.patch.object(solcast.fetcher, "_sleep", new_callable=mock.AsyncMock, side_effect=sleep_error) as sleep,
        ):
            result = await solcast.fetcher.fetch_data(hours=48, path=FORECASTS, site=site_id, api_key=api_key, force=True)

        assert result == expected_result
        assert mock_session.get.await_count == expected_calls
        sleep.assert_awaited_once_with(expected_delay)
        assert solcast.proxy_poll_delay_seconds == 61
        assert f"polling in {expected_delay} seconds (fetch follow delay {expected_grace} seconds)" in caplog.text
    finally:
        await async_cleanup_integration_tests(hass)


@pytest.mark.parametrize(
    ("next_attempt", "halted", "expected_time", "message_format"),
    [
        pytest.param(
            "2026-11-01T09:10:00+00:00",
            False,
            dt(2026, 11, 1, 9, 10, tzinfo=UTC),
            f", next auto update at {DT_TIME_FORMAT}",
            id="recovered",
        ),
        pytest.param(
            "2026-11-02T09:10:00+00:00",
            False,
            dt(2026, 11, 2, 9, 10, tzinfo=UTC),
            f", next auto update at {DT_DATE_FORMAT}",
            id="next-day",
        ),
        pytest.param("", False, dt(2026, 11, 1, 9, 10, tzinfo=UTC), "", id="unknown"),
        pytest.param(
            "2026-11-01T09:10:00+00:00",
            True,
            dt(2026, 11, 1, 9, 10, tzinfo=UTC),
            "",
            id="halted",
        ),
    ],
)
async def test_proxy_completion_reports_latest_header_time(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    next_attempt: str,
    halted: bool,
    expected_time: dt,
    message_format: str,
) -> None:
    """Completion uses recovery headers rather than the pre-fetch display string."""
    try:
        freezer.move_to("2026-11-01 09:06:00")
        entry = await async_init_integration(hass, DEFAULT_INPUT1)
        solcast = entry.runtime_data.coordinator.solcast
        await entry.runtime_data.coordinator.tasks_cancel()
        await solcast.tasks_cancel()
        solcast.data[LAST_UPDATED] = dt(2026, 11, 1, 8, 0, tzinfo=UTC)
        solcast.fetcher.set_next_update("20:00:05")

        async def recovered_call(**kwargs: Any) -> tuple[_DataCallStatus, str]:
            await solcast.fetcher._apply_proxy_resource_headers(
                {
                    "x-proxy-upstream-status": "200",
                    "x-proxy-last-fetch-status": "retry_success",
                    "x-proxy-next-attempt-at": next_attempt,
                    "x-proxy-halted": str(halted).lower(),
                    "x-proxy-fetch-in-progress": "false",
                }
            )
            return _DataCallStatus.SUCCESS, ""

        caplog.clear()
        with (
            mock.patch.object(solcast.fetcher, "http_data_call", side_effect=recovered_call),
            mock.patch.object(solcast.dampening, "refresh_granular_data", new=mock.AsyncMock()),
            mock.patch.object(solcast.dampening, "apply_forward", new=mock.AsyncMock()),
            mock.patch.object(solcast, "build_forecast_data", new=mock.AsyncMock(return_value=True)),
            mock.patch.object(solcast.sites_cache, "serialise_data", new=mock.AsyncMock(return_value=True)),
        ):
            result = await solcast.fetcher.get_forecast_update()

        assert result.outcome == UpdateOutcome.SUCCESS
        follow_at = (expected_time + timedelta(seconds=solcast.proxy_poll_delay_seconds)).astimezone(solcast.tz)
        suffix = follow_at.strftime(message_format)
        assert f"Forecast update completed successfully{suffix}" in caplog.messages
        assert "Forecast update completed successfully, next auto update at 20:00:05" not in caplog.messages
    finally:
        await async_cleanup_integration_tests(hass)


def _occurs_in_log(caplog: pytest.LogCaptureFixture, text: str, occurrences: int) -> None:
    occurs = 0
    for entry in caplog.messages:
        if text in entry:
            occurs += 1
    assert occurrences == occurs, f"Expected {text!r} to occur {occurrences} times in the log, found {occurs}"


def _log_level_for(caplog: pytest.LogCaptureFixture, text: str) -> int:
    """Return the level of the first caplog record whose message contains text."""
    for record in caplog.records:
        if text in record.getMessage():
            return record.levelno
    raise AssertionError(f"No log record found containing: {text!r}")


async def _wait_for_log(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    freezer: FrozenDateTimeFactory,
    text: str,
    timeout: float = 10,
) -> None:
    """Wait for a log message while advancing frozen time."""

    last_record = 0
    async with asyncio.timeout(timeout):
        while True:
            records = caplog.records
            if any(text in r.getMessage() for r in records[last_record:]):
                return
            last_record = len(records)
            freezer.tick(0.1)
            await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_forecast_retry(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Test retry mechanism."""

    try:
        freezer.move_to("2025-01-11 00:00:00")  # A pending update will be queued for 00:00:09 UTC

        write_advanced_options(
            hass.config.config_dir,
            {
                ADVANCED_TRIGGER_ON_API_UNAVAILABLE: "Automation unavailable",
                ADVANCED_TRIGGER_ON_API_AVAILABLE: "Automation available",
            },
        )

        entry = await async_init_integration(hass, DEFAULT_INPUT1)
        coordinator = entry.runtime_data.coordinator
        solcast = coordinator.solcast

        assert await async_setup_component(
            hass,
            "automation",
            {
                "automation": [
                    {
                        "id": "automation_available",
                        "alias": "Automation available",
                        "trigger": {"platform": "event", "event_type": "test_event"},
                        "action": {"service": "persistent_notification.create"},
                    },
                    {
                        "id": "automation_unavailable",
                        "alias": "Automation unavailable",
                        "trigger": {"platform": "event", "event_type": "test_event"},
                        "action": {"service": "persistent_notification.create"},
                    },
                ]
            },
        ), "Automation component setup failed"
        await hass.async_block_till_done()

        session_set(MOCK_BUSY)
        caplog.clear()

        solcast.data[LAST_UPDATED] -= timedelta(minutes=20)
        with mock.patch("custom_components.solcast_solar.fetcher.Fetcher._sleep", new_callable=AsyncMockDoNothing):
            await _wait_for_log(hass, caplog, freezer, "Raise issue for api_unavailable")

        assert "API was tried 10 times, but all attempts failed" in caplog.text
        _occurs_in_log(caplog, "Call status 429/Try again later", 10)
        assert "Forecast has not been updated: 429/Try again later after 10 attempts, next auto update at" in caplog.text
        assert "Completed task pending_update_009" in caplog.text
        assert "Raise issue for api_unavailable" in caplog.text
        assert issue_registry.async_get_issue(DOMAIN, ISSUE_API_UNAVAILABLE) is not None, "Issue ISSUE_API_UNAVAILABLE should exist"
        await solcast.tasks_cancel()
        await coordinator.tasks_cancel()

        session_clear(MOCK_BUSY)
        caplog.clear()
        await hass.services.async_call(DOMAIN, SERVICE_FORCE_UPDATE_FORECASTS, {}, blocking=True)
        await _wait_for_log(hass, caplog, freezer, "Remove issue for api_unavailable", timeout=30)
        assert "Remove issue for api_unavailable" in caplog.text
        assert issue_registry.async_get_issue(DOMAIN, ISSUE_API_UNAVAILABLE) is None, "Issue ISSUE_API_UNAVAILABLE should be removed"
        await solcast.tasks_cancel()
        await coordinator.tasks_cancel()

    finally:
        await async_cleanup_integration_tests(hass)


@pytest.mark.asyncio
async def test_log_update_failure_only_enabled(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test retry mechanism with log_update_failure_only enabled.

    Retry messages must be at DEBUG level, and the only forecast-update
    warning must be the final summary containing the failure reason.
    """

    try:
        freezer.move_to("2025-01-11 00:00:00")

        write_advanced_options(
            hass.config.config_dir,
            {
                ADVANCED_TRIGGER_ON_API_UNAVAILABLE: "Automation unavailable",
                ADVANCED_TRIGGER_ON_API_AVAILABLE: "Automation available",
                ADVANCED_LOG_UPDATE_FAILURE_ONLY: True,
            },
        )

        entry = await async_init_integration(hass, DEFAULT_INPUT1)
        coordinator = entry.runtime_data.coordinator
        solcast = coordinator.solcast

        session_set(MOCK_BUSY)
        caplog.clear()
        caplog.set_level(logging.DEBUG)

        solcast.data[LAST_UPDATED] -= timedelta(minutes=20)
        with mock.patch("custom_components.solcast_solar.fetcher.Fetcher._sleep", new_callable=AsyncMockDoNothing):
            await _wait_for_log(hass, caplog, freezer, "Raise issue for api_unavailable")

        # Retry-related messages must be logged at DEBUG (not WARNING).
        assert _log_level_for(caplog, "Call status 429/Try again later, pausing") == logging.DEBUG
        # API usage status must not be logged as ERROR when enabled.
        assert _log_level_for(caplog, "Call status 429/Try again later, API used is") == logging.DEBUG
        # Retry exhaustion should not produce an extra log line when enabled.
        assert "API was tried 10 times, but all attempts failed" not in caplog.text
        # The overall forecast-not-updated summary stays WARNING and carries the reason.
        assert (
            _log_level_for(
                caplog,
                "Forecast has not been updated: 429/Try again later after 10 attempts, next auto update at",
            )
            == logging.WARNING
        )

        await solcast.tasks_cancel()
        await coordinator.tasks_cancel()

    finally:
        await async_cleanup_integration_tests(hass)


@pytest.mark.asyncio
async def test_forecast_abort_does_not_build_actuals(
    recorder_mock: Recorder,
    hass: HomeAssistant,
) -> None:
    """Ensure aborted forecast updates do not rebuild estimated actual data."""

    try:
        entry = await async_init_integration(hass, DEFAULT_INPUT1)
        coordinator = entry.runtime_data.coordinator

        with (
            mock.patch.object(
                coordinator.solcast.fetcher,
                "get_forecast_update",
                new=mock.AsyncMock(return_value=UpdateResult(UpdateOutcome.ABORTED, "Forecast update aborted")),
            ),
            mock.patch.object(
                coordinator.solcast,
                "build_actual_data",
                new=mock.AsyncMock(return_value=True),
            ) as build_actual_data,
        ):
            await coordinator._updater.forecast_update(completion="Completed task update")

        build_actual_data.assert_not_awaited()

    finally:
        await async_cleanup_integration_tests(hass)


@pytest.mark.asyncio
async def test_dns_timeout_retries_then_succeeds(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Retry DNS resolution timeouts immediately before failing the fetch."""

    try:
        write_advanced_options(hass.config.config_dir, {ADVANCED_DNS_TIMEOUT_RETRIES: 2})

        entry = await async_init_integration(hass, DEFAULT_INPUT1)
        coordinator = entry.runtime_data.coordinator
        solcast = coordinator.solcast
        site_id = solcast.sites[0][RESOURCE_ID]
        api_key = solcast.sites[0][API_KEY]

        dns_timeout = _dns_connector_error("Timeout while contacting DNS servers")
        response = mock.MagicMock(status=200, url=f"https://api.solcast.com.au/rooftop_sites/{site_id}/forecasts")
        response.text = mock.AsyncMock(return_value=json.dumps({FORECASTS: []}))

        original_session = solcast.aiohttp_session
        mock_session = mock.MagicMock()
        mock_session.get = mock.AsyncMock(side_effect=[dns_timeout, dns_timeout, response])
        solcast.aiohttp_session = mock_session
        caplog.set_level(logging.DEBUG)

        try:
            result = await solcast.fetcher.fetch_data(hours=48, path=FORECASTS, site=site_id, api_key=api_key, force=True)
        finally:
            solcast.aiohttp_session = original_session

        assert result == {FORECASTS: []}
        assert mock_session.get.await_count == 3
        assert "DNS resolution timeout fetching path forecasts for site" in caplog.text
        _occurs_in_log(caplog, "retry 1/2", 1)
        _occurs_in_log(caplog, "retry 2/2", 1)

        await solcast.tasks_cancel()
        await coordinator.tasks_cancel()

    finally:
        await async_cleanup_integration_tests(hass)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dns_timeout_retries", "expected_reason", "expected_calls", "expected_retry_logs"),
    [
        pytest.param(2, "DNS resolution timeout after 2 retries", 3, 2, id="retries-exhausted"),
        pytest.param(0, "DNS resolution timeout", 1, 0, id="zero-retries"),
    ],
)
async def test_dns_timeout_retries_exhausted_terminal_failure(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    dns_timeout_retries: int,
    expected_reason: str,
    expected_calls: int,
    expected_retry_logs: int,
) -> None:
    """Exhausted DNS retries return a clear failure reason and do not enter backoff."""

    try:
        write_advanced_options(hass.config.config_dir, {ADVANCED_DNS_TIMEOUT_RETRIES: dns_timeout_retries})

        entry = await async_init_integration(hass, DEFAULT_INPUT1)
        coordinator = entry.runtime_data.coordinator
        solcast = coordinator.solcast
        site_id = solcast.sites[0][RESOURCE_ID]
        api_key = solcast.sites[0][API_KEY]

        dns_timeout = _dns_connector_error("Timeout while contacting DNS servers")

        original_session = solcast.aiohttp_session
        mock_session = mock.MagicMock()
        mock_session.get = mock.AsyncMock(side_effect=[dns_timeout] * expected_calls)
        solcast.aiohttp_session = mock_session
        caplog.set_level(logging.DEBUG)

        sleep_mock = mock.AsyncMock()
        with mock.patch.object(solcast.fetcher, "_sleep", sleep_mock):
            try:
                result = await solcast.fetcher.fetch_data(hours=48, path=FORECASTS, site=site_id, api_key=api_key, force=True)
            finally:
                solcast.aiohttp_session = original_session

        assert result == expected_reason
        assert mock_session.get.await_count == expected_calls
        sleep_mock.assert_not_awaited()
        _occurs_in_log(caplog, "DNS resolution timeout fetching path forecasts for site", expected_retry_logs)
        assert "pausing" not in caplog.text

        await solcast.tasks_cancel()
        await coordinator.tasks_cancel()

    finally:
        await async_cleanup_integration_tests(hass)


@pytest.mark.asyncio
async def test_force_update_unload_cancels_update_task(
    recorder_mock: Recorder,
    hass: HomeAssistant,
) -> None:
    """Ensure unload cancels an in-progress immediate forecast update task."""

    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def blocked_forecast_update(*_args: Any, **_kwargs: Any) -> None:
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    try:
        entry = await async_init_integration(hass, DEFAULT_INPUT1)
        coordinator = entry.runtime_data.coordinator

        with mock.patch.object(coordinator._updater, "forecast_update", side_effect=blocked_forecast_update):
            await hass.services.async_call(DOMAIN, SERVICE_FORCE_UPDATE_FORECASTS, {}, blocking=False)

            async with asyncio.timeout(10):
                while not entered.is_set() or TASK_FORECASTS_FETCH_IMMEDIATE not in coordinator.tasks:
                    await hass.async_block_till_done()

            assert await hass.config_entries.async_unload(entry.entry_id), "Config entry unload failed"
            await hass.async_block_till_done()

            assert TASK_FORECASTS_FETCH_IMMEDIATE not in coordinator.tasks
            assert cancelled.is_set(), "Expected in-progress immediate task to be cancelled on unload"

    finally:
        await async_cleanup_integration_tests(hass)


@pytest.mark.asyncio
async def test_retry_recovery_then_schedule_deferred_actuals(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    issue_registry: ir.IssueRegistry,
) -> None:
    """After retry failure and recovery, schedule estimated actuals when midnight window was missed."""

    try:
        freezer.move_to("2025-01-11 00:00:00")

        write_advanced_options(
            hass.config.config_dir,
            {
                ADVANCED_TRIGGER_ON_API_UNAVAILABLE: "Automation unavailable",
                ADVANCED_TRIGGER_ON_API_AVAILABLE: "Automation available",
            },
        )

        entry = await async_init_integration(hass, DEFAULT_INPUT1)
        coordinator = entry.runtime_data.coordinator
        solcast = coordinator.solcast

        session_set(MOCK_BUSY)
        caplog.clear()
        solcast.data[LAST_UPDATED] -= timedelta(minutes=20)

        with mock.patch("custom_components.solcast_solar.fetcher.Fetcher._sleep", new_callable=AsyncMockDoNothing):
            await _wait_for_log(hass, caplog, freezer, "Raise issue for api_unavailable")

        assert issue_registry.async_get_issue(DOMAIN, ISSUE_API_UNAVAILABLE) is not None

        session_clear(MOCK_BUSY)
        caplog.clear()
        await hass.services.async_call(DOMAIN, SERVICE_FORCE_UPDATE_FORECASTS, {}, blocking=True)
        await _wait_for_log(hass, caplog, freezer, "Remove issue for api_unavailable", timeout=30)
        assert issue_registry.async_get_issue(DOMAIN, ISSUE_API_UNAVAILABLE) is None

        freezer.move_to("2025-01-11 00:30:00")

        # Emulate no estimated-actuals update yet today so scheduling path is exercised.
        tz = ZoneInfo("Australia/Brisbane")
        solcast.data_actuals[LAST_UPDATED] = dt(2025, 1, 10, 12, 0, 0, tzinfo=tz).astimezone(solcast.tz)

        caplog.clear()
        scheduled = await coordinator._updater.check_estimated_actuals_fetch()
        assert scheduled is True
        assert TASK_NEW_DAY_ACTUALS in coordinator.tasks
        assert "Estimated actuals update window was missed, scheduling at" in caplog.text

        await coordinator.tasks_cancel_specific(TASK_NEW_DAY_ACTUALS)

    finally:
        await async_cleanup_integration_tests(hass)
