"""Regrese částečného posledního dne portálu při obnově historie."""

from __future__ import annotations

import asyncio
import importlib.util
import unittest
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo


@unittest.skipUnless(
    importlib.util.find_spec("homeassistant"), "Home Assistant is required"
)
class HistoryBackfillTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from custom_components.vschrudim_watermeter import coordinator as module
        from custom_components.vschrudim_watermeter import history, models

        self.module = module
        self.history = history
        self.scan_start = date(2026, 7, 23)
        self.overlap = date(2026, 8, 1)
        self.today = date(2026, 8, 31)
        self.now = datetime(2026, 8, 31, 12, tzinfo=ZoneInfo("Europe/Prague"))
        first = datetime(2026, 7, 31, 23)
        # 26 souvislých hodin po 0,001 m³. Starší odpověď umí na posledním
        # dni vrátit jen půlnoc a 01:00, stejně jako v Romanově scénáři.
        self.readings = tuple(
            models.MeterReading(first + timedelta(hours=i), 100 + i / 1000)
            for i in range(26)
        )
        self.series = {}
        self.saved = {}
        self.portal = AsyncMock(side_effect=self.portal_history)
        for patcher in (
            patch.object(module, "_three_years_ago", return_value=self.scan_start),
            patch.object(module, "_BACKFILL_REQUEST_DELAY", 0),
            patch.object(module.dt_util, "now", return_value=self.now),
            patch.object(module, "async_dismiss"),
            patch.object(
                history, "async_add_external_statistics", self.write_statistics
            ),
            patch.object(
                module,
                "get_instance",
                return_value=SimpleNamespace(
                    async_add_executor_job=self.read_statistics,
                ),
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_ranges_overlap_across_months_and_validate_size(self):
        ranges = self.history.history_ranges_backwards
        start, stop = date(2026, 7, 30), date(2026, 8, 3)
        self.assertEqual(
            ranges(start, stop, days_per_request=3),
            ((date(2026, 8, 1), stop), (start, date(2026, 8, 1))),
        )
        self.assertEqual(ranges(stop, stop), ((stop, stop),))
        self.assertEqual(ranges(stop, start), ())
        self.assertEqual(ranges(date.min, date.min), ((date.min, date.min),))
        for size in (0, -1):
            with self.subTest(size=size), self.assertRaises(ValueError):
                ranges(start, stop, days_per_request=size)

    def test_single_day_chunks_make_progress(self):
        start, stop = date(2026, 7, 31), date(2026, 8, 2)
        # Vadná smyčka spotřebuje tento rozpočet místo zablokování testů.
        interval_calls = [timedelta(days=0), timedelta(days=1)] * 5
        with patch.object(self.history, "timedelta", side_effect=interval_calls):
            result = self.history.history_ranges_backwards(
                start, stop, days_per_request=1
            )
        self.assertEqual(
            result, tuple((day, day) for day in (stop, date(2026, 8, 1), start))
        )

    async def portal_history(self, _place, start, end):
        """Napodobit zdroj bez sítě. Poslední den může být neúplný."""
        return tuple(
            row
            for row in self.readings
            if start <= row.timestamp.date() <= end
            and (row.timestamp.date() != end or row.timestamp.hour < 2)
        )

    def write_statistics(self, _hass, metadata, rows):
        """Napodobit klíč Recorderu. Opakované hodiny nahrazují staré body."""
        series = self.series.setdefault(metadata["statistic_id"], {})
        self.assertEqual(len(rows), len({row["start"] for row in rows}))
        for row in rows:
            series[row["start"]] = row

    async def read_statistics(self, _worker, _hass, start, end, ids, *_args):
        return {
            series_id: [
                {**row, "start": hour.timestamp()}
                for hour, row in self.series.get(series_id, {}).items()
                if start <= hour and (end is None or hour < end)
            ]
            for series_id in ids
        }

    async def save_history(self, payload):
        self.saved = payload.copy()

    def make_coordinator(self):
        """Použít skutečný koordinátor a výpočty, nahradit I/O a registry HA."""
        module = self.module
        coordinator = object.__new__(module.VsChrudimCoordinator)
        coordinator.hass = SimpleNamespace(
            config=SimpleNamespace(time_zone="Europe/Prague")
        )
        coordinator.entry = SimpleNamespace(
            entry_id="test", options={module.CONF_PRICE_PER_M3: 120.0}
        )
        coordinator.place = Mock()
        coordinator.client = SimpleNamespace(async_get_history=self.portal)
        coordinator._api_lock = asyncio.Lock()
        coordinator._known_readings = ()
        coordinator._statistics_writes_paused = False

        coordinator._statistics_operation_lock = asyncio.Lock()
        coordinator._async_load_notification_state = AsyncMock()
        coordinator._async_load_statistics_state = AsyncMock()
        coordinator._attempt_store = SimpleNamespace(
            async_load=AsyncMock(return_value=None)
        )
        coordinator._history_store = SimpleNamespace(
            async_load=AsyncMock(return_value=self.saved.copy()),
            async_save=AsyncMock(side_effect=self.save_history),
        )
        coordinator._async_save_statistics_state = AsyncMock()
        coordinator._async_verify_statistics_points = AsyncMock(return_value=True)
        coordinator.async_check_energy_statistics = AsyncMock()
        coordinator.async_update_listeners = Mock()
        coordinator.history_backfill_status = "running"
        coordinator.history_backfill_error = None
        coordinator.history_backfill_started_at = self.now
        coordinator.history_backfill_completed_at = None
        coordinator.history_backfill_scan_start = self.scan_start
        coordinator.history_backfill_cursor = self.today
        coordinator.history_earliest_date = None
        coordinator.history_backfill_imported_hours = 0
        coordinator.history_backfill_processed_chunks = 0
        coordinator.history_backfill_total_chunks = 2
        return coordinator

    def assert_full_consumption(self, coordinator):
        expected_hours = [
            row.timestamp.replace(tzinfo=self.now.tzinfo) for row in self.readings
        ]
        meter = self.series[coordinator.consumption_statistic_id]
        cost = self.series[coordinator.cost_statistic_id]
        self.assertEqual(sorted(meter), expected_hours)
        self.assertEqual(sorted(cost), expected_hours)
        for index, hour in enumerate(expected_hours):
            self.assertEqual(meter[hour]["state"], self.readings[index].meter_state_m3)
            self.assertAlmostEqual(meter[hour]["sum"], index * 0.001)
            self.assertAlmostEqual(cost[hour]["sum"], index * 0.12)
            self.assertAlmostEqual(cost[hour]["state"], 0.12 if index else 0.0)

    def requested_ranges(self):
        return [call.args[1:] for call in self.portal.await_args_list]

    async def test_rebuild_keeps_every_hour_of_the_shared_day(self):
        coordinator = self.make_coordinator()
        # Dřívější bloky bez překryvu ztratily 22 hodin na hranici a až
        # příští půlnoc zaznamenala souhrnný přírůstek 0,023 m³.
        older = await self.portal_history(None, self.scan_start, self.overlap)
        newer = await self.portal_history(
            None, self.overlap + timedelta(days=1), self.today
        )
        self.assertEqual(len(older + newer), 4)
        old_statistics = self.history.meter_statistics(
            older + newer, local_tz=self.now.tzinfo, now=self.now
        )
        self.assertAlmostEqual(
            old_statistics[-1]["sum"] - old_statistics[-2]["sum"], 0.023
        )
        self.assertEqual(
            await coordinator._async_fetch_complete_source_data(), self.readings
        )
        self.assertEqual(
            self.requested_ranges(),
            [(self.overlap, self.today), (self.scan_start, self.overlap)],
        )

    async def test_backfill_imports_historical_hours_without_restart(self):
        coordinator = self.make_coordinator()
        await coordinator._async_backfill_history()
        self.assertEqual(self.saved["status"], "completed")
        self.assert_full_consumption(coordinator)

    async def test_restart_continues_overlap_and_preserves_hourly_totals(self):
        coordinator = self.make_coordinator()
        # Přerušit meziblokovou prodlevu až po uložení a ověření novějšího bloku.
        with patch.object(
            self.module.asyncio, "sleep", side_effect=asyncio.CancelledError
        ):
            with self.assertRaises(asyncio.CancelledError):
                await coordinator._async_backfill_history()
        self.assertEqual(self.saved["cursor"], self.overlap.isoformat())
        self.assertEqual(self.saved["status"], "paused")
        self.assertEqual(self.saved["processed_chunks"], 1)
        resumed = self.make_coordinator()
        await resumed.async_initialize()
        await resumed._async_backfill_history()
        self.assertEqual(
            self.requested_ranges(),
            [(self.overlap, self.today), (self.scan_start, self.overlap)],
        )
        self.assertEqual(self.saved["status"], "completed")
        self.assert_full_consumption(resumed)

    async def test_old_checkpoint_regains_overlap_without_repeating_newer_block(self):
        coordinator = self.make_coordinator()
        with patch.object(
            self.module.asyncio, "sleep", side_effect=asyncio.CancelledError
        ):
            with self.assertRaises(asyncio.CancelledError):
                await coordinator._async_backfill_history()
        # Starší verze uložila předchozí den a původní plán bez překryvu.
        self.saved["cursor"] = "2026-07-31"
        self.saved["total_chunks"] = 6
        resumed = self.make_coordinator()
        await resumed.async_initialize()
        await resumed._async_backfill_history()
        self.assertEqual(self.requested_ranges()[-1], (self.scan_start, self.overlap))
        self.assertEqual(self.saved["processed_chunks"], 2)
        self.assertEqual(self.saved["total_chunks"], 2)
        self.assert_full_consumption(resumed)

    async def test_restart_after_final_checkpoint_does_not_repeat_oldest_day(self):
        coordinator = self.make_coordinator()
        coordinator.async_check_energy_statistics.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await coordinator._async_backfill_history()
        self.assertEqual(self.saved["status"], "paused")
        self.assertLess(date.fromisoformat(self.saved["cursor"]), self.scan_start)
        resumed = self.make_coordinator()
        await resumed.async_initialize()
        await resumed._async_backfill_history()
        self.assertEqual(self.portal.await_count, 2)
        self.assertEqual(self.saved["status"], "completed")
        self.assert_full_consumption(resumed)
