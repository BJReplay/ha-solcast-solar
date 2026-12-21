"""Unit tests for Solcast sites cache helper methods."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import UTC, timedelta
import json
import logging
from pathlib import Path
from stat import S_IMODE
from threading import Event
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from custom_components.solcast_solar.const import (
    API_KEY,
    FORECASTS,
    LAST_UPDATED,
    PROXY_ACTUALS_CRON,
    PROXY_CACHE_STATE,
    PROXY_FORECAST_CRON,
    PROXY_MODE,
    PROXY_POLL_DELAY_SECONDS,
    RESOURCE_ID,
    SITE_ATTRIBUTE_AZIMUTH,
    SITE_ATTRIBUTE_LATITUDE,
    SITE_INFO,
    SITES,
    TOTAL_RECORDS,
)
from custom_components.solcast_solar.enums import LoadStatus
from custom_components.solcast_solar.sites_cache import SitesCache
import pytest

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError, write_utf8_file_atomic


class _ExecutorHass:
    """Minimal hass-like object for executor jobs."""

    def __init__(self, fail_copy: bool = False) -> None:
        """Initialise test executor behavior."""
        self.fail_copy = fail_copy

    async def async_add_executor_job(self, func: Any, *args: Any) -> Any:
        """Run an executor job inline for tests."""
        if self.fail_copy and getattr(func, "__name__", "") == "copy2":
            raise OSError("simulated copy failure")
        return func(*args)


def _make_sites_cache(tmp_path: Path, fail_copy: bool = False) -> SitesCache:
    """Create SitesCache with a minimal fake API object."""
    api = SimpleNamespace(config_dir=str(tmp_path), hass=_ExecutorHass(fail_copy=fail_copy))
    return SitesCache(api)  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize(
    ("payload", "failure", "expected_message", "commit_calls"),
    [
        pytest.param(object(), None, "Unable to encode dampened cache", 0, id="encoding"),
        pytest.param(
            None,
            OSError("simulated write failure"),
            "Unable to write dampened cache",
            1,
            id="writing",
        ),
    ],
)
async def test_serialise_data_failure(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    payload: object,
    failure: OSError | None,
    expected_message: str,
    commit_calls: int,
) -> None:
    """Failed encoding or replacing a cache must preserve the previous file."""
    sites_cache = _make_sites_cache(tmp_path)
    filename = tmp_path / "solcast.json"
    previous_data = b'{"previous": true}'
    filename.write_bytes(previous_data)
    sites_cache.api.loaded_data = True
    sites_cache.api.integration_version = "test"
    sites_cache.api.filename = str(filename)
    sites_cache.api.filename_undampened = str(tmp_path / "solcast-undampened.json")
    sites_cache.api.filename_actuals = str(tmp_path / "solcast-actuals.json")
    sites_cache.api.filename_actuals_dampened = str(tmp_path / "solcast-actuals-dampened.json")
    sites_cache.api.filename_generation = str(tmp_path / "solcast-generation.json")
    sites_cache.api.serialise_lock = asyncio.Lock()

    with patch("homeassistant.util.file.AtomicWriter.commit", side_effect=failure) as cache_commit:
        assert await sites_cache.serialise_data({LAST_UPDATED: dt_util.utcnow(), "payload": payload}, str(filename)) is False

    assert cache_commit.call_count == commit_calls
    assert filename.read_bytes() == previous_data
    assert expected_message in caplog.text


@pytest.mark.parametrize("initial_mode", [pytest.param(0o600, id="private"), pytest.param(0o644, id="public")])
async def test_write_json_atomic(hass: HomeAssistant, tmp_path: Path, initial_mode: int) -> None:
    """Replace existing JSON with UTF-8 bytes using an executor job."""
    sites_cache = _make_sites_cache(tmp_path)
    sites_cache.api.hass = hass
    sites_cache.api.serialise_lock = asyncio.Lock()
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    filename = cache_dir / "solcast.json"
    filename.write_bytes(b'{"previous": true}')
    filename.chmod(initial_mode)
    payload = b'{"site": "caf\xc3\xa9"}'

    await sites_cache.write_json_atomic(str(filename), payload)

    assert filename.read_bytes() == payload
    assert S_IMODE(filename.stat().st_mode) == 0o600
    assert list(cache_dir.iterdir()) == [filename]


async def test_write_json_atomic_sync_failure(hass: HomeAssistant, tmp_path: Path) -> None:
    """A failed sync must propagate without replacing the existing JSON."""
    sites_cache = _make_sites_cache(tmp_path)
    sites_cache.api.hass = hass
    sites_cache.api.serialise_lock = asyncio.Lock()
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    filename = cache_dir / "solcast.json"
    previous_data = b'{"previous": true}'
    filename.write_bytes(previous_data)

    with (
        patch("homeassistant.util.file.AtomicWriter.sync", side_effect=OSError("simulated sync failure")),
        pytest.raises(WriteError, match="simulated sync failure"),
    ):
        await sites_cache.write_json_atomic(str(filename), b'{"new": true}')

    assert filename.read_bytes() == previous_data
    assert list(cache_dir.iterdir()) == [filename]


async def test_write_json_atomic_cancellation(hass: HomeAssistant, tmp_path: Path) -> None:
    """Cancellation must not release the lock while the executor is writing."""
    sites_cache = _make_sites_cache(tmp_path)
    sites_cache.api.hass = hass
    sites_cache.api.serialise_lock = asyncio.Lock()
    filename = tmp_path / "solcast.json"
    payload = b'{"new": true}'
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = Event()

    def delayed_write(filename: str, payload: bytes, *, private: bool = False, mode: str = "w") -> None:
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        write_utf8_file_atomic(filename, payload, private=private, mode=mode)

    with patch("custom_components.solcast_solar.sites_cache.write_utf8_file_atomic", new=delayed_write):
        task = asyncio.create_task(sites_cache.write_json_atomic(str(filename), payload))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            task.cancel()
            await asyncio.sleep(0)
            assert sites_cache.api.serialise_lock.locked()
            assert not task.done()
            task.cancel()
            await asyncio.sleep(0)
            assert sites_cache.api.serialise_lock.locked()
            assert not task.done()
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task

    assert filename.read_bytes() == payload
    assert not sites_cache.api.serialise_lock.locked()


async def test_write_json_atomic_worker_cancelled(hass: HomeAssistant, tmp_path: Path) -> None:
    """A cancelled worker future must propagate cancellation without retrying."""
    sites_cache = _make_sites_cache(tmp_path)
    sites_cache.api.hass = hass
    sites_cache.api.serialise_lock = asyncio.Lock()
    write_job: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    write_job.cancel()

    with (
        patch.object(hass, "async_add_executor_job", return_value=write_job),
        pytest.raises(asyncio.CancelledError),
    ):
        await sites_cache.write_json_atomic(str(tmp_path / "solcast.json"), b"{}")

    assert not sites_cache.api.serialise_lock.locked()


async def test_write_json_atomic_failure_after_cancellation(hass: HomeAssistant, tmp_path: Path) -> None:
    """A write failure after caller cancellation must still propagate cancellation."""
    sites_cache = _make_sites_cache(tmp_path)
    sites_cache.api.hass = hass
    sites_cache.api.serialise_lock = asyncio.Lock()
    loop = asyncio.get_running_loop()
    write_job: asyncio.Future[None] = loop.create_future()
    error = WriteError("simulated write failure")

    with (
        patch.object(hass, "async_add_executor_job", return_value=write_job),
        patch.object(loop, "call_exception_handler") as exception_handler,
    ):
        task = asyncio.create_task(sites_cache.write_json_atomic(str(tmp_path / "solcast.json"), b"{}"))
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)

        assert sites_cache.api.serialise_lock.locked()
        assert not task.done()

        write_job.set_exception(error)
        with pytest.raises(asyncio.CancelledError):
            await task

        exception_handler.assert_called_once()
        assert exception_handler.call_args.args[0]["exception"] is error

    assert not sites_cache.api.serialise_lock.locked()


def test_site_transfer_signature_none_missing_fields(tmp_path: Path) -> None:
    """Signature should be None when required fields are absent."""
    sites_cache = _make_sites_cache(tmp_path)

    assert sites_cache._site_transfer_signature({"capacity_dc": 4.2, "tilt": 30}) is None


def test_site_transfer_signature_none_capacity_not_numeric(tmp_path: Path) -> None:
    """Signature should be None when numeric conversion fails."""
    sites_cache = _make_sites_cache(tmp_path)

    assert sites_cache._site_transfer_signature({"name": "Site", "capacity_dc": "bad", "tilt": 30}) is None


def test_infer_site_transfer_map_returns_empty_on_invalid_extant_site(tmp_path: Path) -> None:
    """Invalid extant metadata should abort transfer inference."""
    sites_cache = _make_sites_cache(tmp_path)

    extant_sites = [{RESOURCE_ID: None, "name": "Second Site", "capacity_dc": 4.2, "tilt": 30}]
    api_sites = [{RESOURCE_ID: "7777-7777-7777-7777", "name": "Second Site", "capacity_dc": 4.2, "tilt": 30}]

    assert sites_cache._infer_site_transfer_map(api_sites, extant_sites) == {}


def test_infer_site_transfer_map_returns_empty_invalid_site(tmp_path: Path) -> None:
    """Invalid API metadata should aborrt transfer inference."""
    sites_cache = _make_sites_cache(tmp_path)

    extant_sites = [{RESOURCE_ID: "2222-2222-2222-2222", "name": "Second Site", "capacity_dc": 4.2, "tilt": 30}]
    api_sites = [{RESOURCE_ID: None, "name": "Second Site", "capacity_dc": 4.2, "tilt": 30}]

    assert sites_cache._infer_site_transfer_map(api_sites, extant_sites) == {}


def test_apply_site_transfer_false_site_info_not_dict(tmp_path: Path) -> None:
    """No migration should occur when SITE_INFO is not a dict."""
    sites_cache = _make_sites_cache(tmp_path)

    data: dict[str, Any] = {SITE_INFO: []}

    assert sites_cache._apply_site_transfer_to_cached_data(data, {"old": "new"}) is False


def test_apply_site_transfer_merges_forecasts(tmp_path: Path) -> None:
    """Transfer should merge old forecasts into extant new-site forecasts."""
    sites_cache = _make_sites_cache(tmp_path)

    old_site_id = "2222-2222-2222-2222"
    new_site_id = "7777-7777-7777-7777"
    data: dict[str, Any] = {
        SITE_INFO: {
            old_site_id: {FORECASTS: [{"k": 1}, {"k": 2}]},
            new_site_id: {FORECASTS: [{"k": 2}, {"k": 3}]},
        }
    }

    changed = sites_cache._apply_site_transfer_to_cached_data(data, {old_site_id: new_site_id})

    assert changed is True
    assert old_site_id not in data[SITE_INFO]
    assert data[SITE_INFO][new_site_id][FORECASTS] == [{"k": 2}, {"k": 3}, {"k": 1}]


def test_match_site_set_against_combined_extant_handles_key_collapse(tmp_path: Path) -> None:
    """Combined extant site matching should recognise a transferred site when keys collapse."""
    sites_cache = _make_sites_cache(tmp_path)

    api_sites = [
        {RESOURCE_ID: "1111-1111-1111-1111", "name": "First Site", "capacity_dc": 6.2, "tilt": 30},
        {RESOURCE_ID: "2222-2222-2222-2222", "name": "Second Site", "capacity_dc": 4.2, "tilt": 30},
        {RESOURCE_ID: "3333-3333-3333-3333", "name": "Third Site", "capacity_dc": 3.5, "tilt": 30},
    ]
    extant_sites = [
        {RESOURCE_ID: "1111-1111-1111-1111", "name": "First Site", "capacity_dc": 6.2, "tilt": 30},
        {RESOURCE_ID: "7777-7777-7777-7777", "name": "Second Site", "capacity_dc": 4.2, "tilt": 30},
        {RESOURCE_ID: "3333-3333-3333-3333", "name": "Third Site", "capacity_dc": 3.5, "tilt": 30},
    ]

    assert sites_cache._match_site_set_against_extant(api_sites, extant_sites) == {"7777-7777-7777-7777": "2222-2222-2222-2222"}


def test_match_site_set_against_extant_returns_none_without_api_site_ids(tmp_path: Path) -> None:
    """Matching should fail when API sites contain no valid resource ids."""
    sites_cache = _make_sites_cache(tmp_path)

    api_sites = [{RESOURCE_ID: None, "name": "First Site", "capacity_dc": 6.2, "tilt": 30}]
    extant_sites = [{RESOURCE_ID: "1111-1111-1111-1111", "name": "First Site", "capacity_dc": 6.2, "tilt": 30}]

    assert sites_cache._match_site_set_against_extant(api_sites, extant_sites) is None


@pytest.mark.asyncio
async def test_backup_caches_prunes_old_creates_current(tmp_path: Path) -> None:
    """Backup helper should prune old dated backups and create today's backup."""
    sites_cache = _make_sites_cache(tmp_path)

    cache_file = tmp_path / "solcast.json"
    cache_file.write_text("{}", encoding="utf-8")

    old_day = (dt_util.now(UTC) - timedelta(days=1)).strftime("%y%m%d")
    today = dt_util.now(UTC).strftime("%y%m%d")
    old_backup = tmp_path / f"solcast-{old_day}.json.bak"
    old_backup.write_text("{}", encoding="utf-8")
    legacy_backup = tmp_path / f"solcast-{today}-auto_backup.json"
    legacy_backup.write_text("{}", encoding="utf-8")

    await sites_cache._backup_json_caches()

    assert not old_backup.exists()
    assert not legacy_backup.exists()
    assert (tmp_path / f"solcast-{today}.json.bak").is_file()


@pytest.mark.asyncio
async def test_backup_caches_handles_errors(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Backup helper should tolerate copy failures and log a warning."""
    sites_cache = _make_sites_cache(tmp_path, fail_copy=True)
    caplog.set_level(logging.WARNING)

    cache_file = tmp_path / "solcast.json"
    cache_file.write_text("{}", encoding="utf-8")

    await sites_cache._backup_json_caches()

    assert "Could not create backup" in caplog.text


@pytest.mark.asyncio
async def test_sites_data_uses_combined_extant_match_for_key_collapse(tmp_path: Path) -> None:
    """_sites_data should fall back to combined extant sites when keys collapse."""

    api = SimpleNamespace(
        config_dir=str(tmp_path),
        options=SimpleNamespace(api_key="newkey"),
        entry_options={API_KEY: "newkey"},
        sites_status=LoadStatus.OK,
        sites=[],
        http_status_translate=lambda status: f"{status}",
        entry=None,
    )
    sites_cache = SitesCache(api)  # pyright: ignore[reportArgumentType]
    sites_cache._extant_sites = defaultdict(
        list,
        {
            "newkey": [
                {
                    RESOURCE_ID: "1111-1111-1111-1111",
                    "name": "First Site",
                    "capacity_dc": 6.2,
                    "tilt": 30,
                }
            ]
        },
    )

    response_json = {
        SITES: [
            {
                RESOURCE_ID: "1111-1111-1111-1111",
                "name": "First Site",
                "capacity_dc": 6.2,
                "tilt": 30,
                SITE_ATTRIBUTE_LATITUDE: -11.11111,
                SITE_ATTRIBUTE_AZIMUTH: 66,
            },
            {
                RESOURCE_ID: "3333-3333-3333-3333",
                "name": "Third Site",
                "capacity_dc": 3.5,
                "tilt": 30,
                SITE_ATTRIBUTE_LATITUDE: -11.11111,
                SITE_ATTRIBUTE_AZIMUTH: 66,
            },
        ],
        TOTAL_RECORDS: 2,
    }
    (tmp_path / "solcast-sites.json").write_text(json.dumps(response_json), encoding="utf-8")

    sites_cache._extant_sites = defaultdict(
        list,
        {
            "old-key-a": [
                {RESOURCE_ID: "1111-1111-1111-1111", "name": "First Site", "capacity_dc": 6.2, "tilt": 30},
                {RESOURCE_ID: "2222-2222-2222-2222", "name": "Second Site", "capacity_dc": 4.2, "tilt": 30},
            ],
            "old-key-b": [
                {RESOURCE_ID: "1111-1111-1111-1111", "name": "First Site", "capacity_dc": 6.2, "tilt": 30},
            ],
            "old-key-c": [
                {RESOURCE_ID: "3333-3333-3333-3333", "name": "Third Site", "capacity_dc": 3.5, "tilt": 30},
            ],
        },
    )

    match_calls: list[list[dict[str, Any]]] = []
    original_match = sites_cache._match_site_set_against_extant

    def tracking_match(api_sites: list[dict[str, Any]], extant_sites: list[dict[str, Any]]) -> dict[str, str] | None:
        match_calls.append(extant_sites)
        return original_match(api_sites, extant_sites)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sites_cache, "_old_api_key_for_comparison", lambda: "old-key-a,old-key-b,old-key-c")
        mp.setattr(sites_cache, "_match_site_set_against_extant", tracking_match)
        status, _, _ = await sites_cache._sites_data(prior_crash=True, use_cache=True)

    assert status == 200
    assert api.sites_status is LoadStatus.OK
    assert len(api.sites) == 2
    assert all(site[API_KEY] == "newkey" for site in api.sites)

    assert len(match_calls) == 4
    assert [site[RESOURCE_ID] for site in match_calls[-1]] == [
        "1111-1111-1111-1111",
        "2222-2222-2222-2222",
        "3333-3333-3333-3333",
    ]


@pytest.mark.asyncio
async def test_sites_data_restores_proxy_mode_from_cache_metadata(tmp_path: Path) -> None:
    """Cache-only startup should restore proxy mode from saved site metadata."""

    api = SimpleNamespace(
        config_dir=str(tmp_path),
        options=SimpleNamespace(api_key="newkey"),
        entry_options={API_KEY: "newkey"},
        sites_status=LoadStatus.OK,
        sites=[],
        proxy_mode=False,
        proxy_poll_delay_seconds=5,
        proxy_forecast_cron=None,
        proxy_actuals_cron=None,
        proxy_forecast_mode=None,
        http_status_translate=lambda status: f"{status}",
        entry=None,
    )

    async def _set_proxy_mode(enabled: bool, source: str = "") -> None:
        api.proxy_mode = enabled

    async def _set_proxy_delay(delay_seconds: int, source: str = "") -> None:
        api.proxy_poll_delay_seconds = delay_seconds

    async def _set_proxy_cron(cron: str | None, source: str = "") -> None:
        api.proxy_forecast_cron = cron

    async def _set_proxy_actuals_cron(cron: str | None, source: str = "") -> None:
        api.proxy_actuals_cron = cron

    api.async_set_proxy_mode = _set_proxy_mode
    api.async_set_proxy_poll_delay = _set_proxy_delay
    api.async_set_proxy_forecast_cron = _set_proxy_cron
    api.async_set_proxy_actuals_cron = _set_proxy_actuals_cron

    sites_cache = SitesCache(api)  # pyright: ignore[reportArgumentType]
    sites_cache._extant_sites = defaultdict(
        list,
        {
            "newkey": [
                {
                    RESOURCE_ID: "1111-1111-1111-1111",
                    "name": "First Site",
                    "capacity_dc": 6.2,
                    "tilt": 30,
                }
            ]
        },
    )

    response_json = {
        SITES: [
            {
                RESOURCE_ID: "1111-1111-1111-1111",
                "name": "First Site",
                "capacity_dc": 6.2,
                "tilt": 30,
                SITE_ATTRIBUTE_LATITUDE: -11.11111,
                SITE_ATTRIBUTE_AZIMUTH: 66,
            }
        ],
        TOTAL_RECORDS: 1,
        PROXY_CACHE_STATE: {
            PROXY_MODE: True,
            PROXY_POLL_DELAY_SECONDS: 9,
            PROXY_FORECAST_CRON: "*/10 * * * *",
            PROXY_ACTUALS_CRON: "55 23 * * *",
        },
    }
    (tmp_path / "solcast-sites.json").write_text(json.dumps(response_json), encoding="utf-8")

    status, _, _ = await sites_cache._sites_data(prior_crash=True, use_cache=True)

    assert status == 200
    assert api.sites_status is LoadStatus.OK
    assert api.proxy_mode is True
    assert api.proxy_poll_delay_seconds == 9
    assert api.proxy_forecast_cron == "*/10 * * * *"
    assert api.proxy_actuals_cron == "55 23 * * *"
