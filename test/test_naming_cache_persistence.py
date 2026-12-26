import asyncio
import errno
import json
import os
import tempfile
import unittest
from itertools import permutations
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

from v2.nacos.common.client_config import ClientConfig
from v2.nacos.naming.cache.service_info_cache import ServiceInfoCache
from v2.nacos.naming.cache.subscribe_callback_wrapper import (
    ClusterSelector,
    SubscribeCallbackFuncWrapper,
)
from v2.nacos.naming.model.instance import Instance
from v2.nacos.naming.model.service import Service


class TestNamingCachePersistence(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = ClientConfig(namespace_id="test-namespace")
        self.config.set_cache_dir(directory.name).set_load_cache_at_start(False)
        self.cache = ServiceInfoCache(self.config)

    def make_service(self, name="demo-service", group="DEFAULT_GROUP", clusters="", version=1):
        return Service(
            name=name,
            groupName=group,
            clusters=clusters,
            lastRefTime=version,
            hosts=[Instance(ip="127.0.0.1", port=8848, metadata={"version": str(version)})],
        )

    async def capture_notifications(self, service):
        notifications = []

        async def callback(instances):
            notifications.append(instances)

        await self.cache.register_callback(
            service.groupName + "@@" + service.name,
            service.clusters,
            SubscribeCallbackFuncWrapper(ClusterSelector([]), callback),
        )
        return notifications

    async def assert_persists(self, service):
        notifications = await self.capture_notifications(service)
        await self.cache.process_service(service)

        # Exercise the actual files, including Windows alternate data streams:
        # a colon can appear to write successfully while leaving an empty file.
        files = list(Path(self.cache.cache_dir).iterdir())
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].is_file())
        # Bound the ASCII leaf independently of the logical key's length.
        self.assertLessEqual(len(files[0].name.encode("ascii")), 80)
        self.assertEqual(json.loads(files[0].read_text(encoding="utf-8")), service.model_dump())
        self.assertEqual(notifications, [service.hosts])
        self.assertEqual(
            await self.cache.get_service_info(service.name, service.groupName, service.clusters),
            service,
        )

        restored = ServiceInfoCache(self.config)
        await restored.load_cache_from_disk()
        self.assertEqual(
            await restored.get_service_info(service.name, service.groupName, service.clusters),
            service,
        )

    async def test_service_with_colons_round_trips(self):
        await self.assert_persists(self.make_service(name="providers:com.example.DemoService:1.0"))

    async def test_single_colon_is_not_an_alternate_data_stream(self):
        await self.assert_persists(self.make_service(name="providers:com.example.DemoService"))

    async def test_service_with_forward_slash_round_trips(self):
        await self.assert_persists(self.make_service(name="api/orders"))

    async def test_service_with_backslash_round_trips(self):
        await self.assert_persists(self.make_service(name=r"api\orders"))

    async def test_group_and_clusters_with_reserved_characters_round_trip(self):
        await self.assert_persists(self.make_service(group="group:blue", clusters="cluster:one"))

    async def test_plain_service_round_trips(self):
        await self.assert_persists(self.make_service())

    async def test_unicode_service_round_trips(self):
        await self.assert_persists(self.make_service(name="订单服务"))

    async def test_long_unicode_service_round_trips(self):
        await self.assert_persists(self.make_service(name="订" * 27))

    async def test_long_ascii_service_round_trips(self):
        await self.assert_persists(self.make_service(name="a" * 238))

    async def test_long_group_round_trips(self):
        await self.assert_persists(self.make_service(group="组" * 27))

    async def test_long_cluster_round_trips(self):
        await self.assert_persists(self.make_service(clusters="集" * 27))

    async def assert_distinct_snapshots(self, services):
        for service in services:
            await self.cache.process_service(service)

        files = list(Path(self.cache.cache_dir).iterdir())
        self.assertEqual(len(files), 2)
        self.assertTrue(all(path.is_file() for path in files))
        restored = ServiceInfoCache(self.config)
        await restored.load_cache_from_disk()
        for service in services:
            self.assertEqual(
                await restored.get_service_info(service.name, service.groupName, service.clusters),
                service,
            )

    async def test_literal_percent_escape_does_not_collide(self):
        await self.assert_distinct_snapshots([
            self.make_service(name="api/orders"),
            self.make_service(name="api%2Forders"),
        ])

    async def test_long_keys_with_shared_prefix_do_not_collide(self):
        await self.assert_distinct_snapshots([
            self.make_service(name="订" * 27 + "-one"),
            self.make_service(name="订" * 27 + "-two"),
        ])

    async def test_case_distinct_keys_do_not_collide(self):
        await self.assert_distinct_snapshots([
            self.make_service(name="orders"),
            self.make_service(name="ORDERS"),
        ])

    async def test_legacy_filename_still_loads(self):
        service = self.make_service()
        os.makedirs(self.cache.cache_dir)
        path = Path(self.cache.cache_dir) / "DEFAULT_GROUP@@demo-service"
        path.write_text(service.model_dump_json(), encoding="utf-8")

        await self.cache.load_cache_from_disk()

        self.assertEqual(await self.cache.get_service_info(service.name, service.groupName, ""), service)

    async def test_startup_load_preserves_services_received_during_disk_read(self):
        stale = self.make_service(version=1)
        live = self.make_service(version=2)
        live_only = self.make_service(name="live-only")
        disk_only = self.make_service(name="disk-only")
        notifications = await self.capture_notifications(live)
        started = asyncio.Event()
        resume = asyncio.Event()

        async def read_snapshots(*args):
            started.set()
            await resume.wait()
            return {s.name: s.model_dump_json() for s in (stale, disk_only)}

        with patch("v2.nacos.naming.cache.service_info_cache.read_all_files_in_dir", read_snapshots):
            loading = asyncio.create_task(self.cache.load_cache_from_disk())
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                for service in (live, live_only):
                    await asyncio.wait_for(self.cache.process_service(service), timeout=5)
            finally:
                resume.set()
                await asyncio.wait_for(loading, timeout=5)

        for service in (live, live_only, disk_only):
            with self.subTest(name=service.name):
                self.assertEqual(await self.cache.get_service_info(service.name, service.groupName, ""), service)
        self.assertEqual(notifications, [live.hosts])

    async def test_newest_snapshot_wins_regardless_of_filename_order(self):
        services = [self.make_service(version=version) for version in (1, 2, 3)]
        await self.cache.process_service(services[-1])
        cache_dir = Path(self.cache.cache_dir)
        new_path, = cache_dir.iterdir()
        legacy_name = "DEFAULT_GROUP@@demo-service"
        paths = [cache_dir / legacy_name, cache_dir / quote(legacy_name, safe=""), new_path]
        self.assertEqual(len(set(paths)), 3)

        # Read real files for all three formats. Control only directory order;
        # neither a preferred filename nor enumeration order may pick stale data.
        for snapshots in permutations(services):
            for path, service in zip(paths, snapshots):
                path.write_text(service.model_dump_json(), encoding="utf-8")
            for order in (paths, list(reversed(paths))):
                with self.subTest(versions=[s.lastRefTime for s in snapshots], first=order[0].name):
                    with patch("v2.nacos.utils.file_util.os.listdir", return_value=[p.name for p in order]):
                        restored = ServiceInfoCache(self.config)
                        await restored.load_cache_from_disk()
                    self.assertEqual(
                        await restored.get_service_info("demo-service", "DEFAULT_GROUP", ""),
                        services[-1],
                    )

    async def test_failed_write_does_not_block_or_duplicate_notifications(self):
        service = self.make_service()
        notifications = await self.capture_notifications(service)
        error = OSError(errno.ENOSPC, "cache disk is full")
        with patch("v2.nacos.naming.cache.service_info_cache.write_to_file", side_effect=error) as write:
            with self.assertLogs(self.cache.logger, level="WARNING"):
                await self.cache.process_service(service)
                # A replay and a newer timestamp with identical hosts do not
                # duplicate the notification or introduce persistence retries.
                await self.cache.process_service(service)
                unchanged_hosts = service.model_copy(update={"lastRefTime": 2})
                await self.cache.process_service(unchanged_hosts)
            write.assert_awaited_once()
        self.assertEqual(notifications, [service.hosts])
        self.assertEqual(await self.cache.get_service_info(service.name, service.groupName, ""), unchanged_hosts)
        self.assertIn("DEFAULT_GROUP@@demo-service", self.cache.update_time_map)

        # A later host change can persist again and is delivered once.
        recovered = self.make_service(version=3)
        await self.cache.process_service(recovered)
        self.assertEqual(notifications, [service.hosts, recovered.hosts])
        restored = ServiceInfoCache(self.config)
        await restored.load_cache_from_disk()
        self.assertEqual(await restored.get_service_info(service.name, service.groupName, ""), recovered)

    async def test_invalid_cache_directory_does_not_block_delivery(self):
        blocker = Path(self.config.cache_dir) / "not-a-directory"
        blocker.write_text("file", encoding="utf-8")
        for directory in (blocker / "naming", Path(self.config.cache_dir) / ("d" * 256)):
            with self.subTest(directory=directory.name):
                self.cache = ServiceInfoCache(self.config)
                self.cache.cache_dir = str(directory)
                service = self.make_service()
                notifications = await self.capture_notifications(service)
                with self.assertLogs(self.cache.logger, level="WARNING"):
                    await self.cache.process_service(service)
                self.assertEqual(notifications, [service.hosts])
                self.assertEqual(await self.cache.get_service_info(service.name, service.groupName, ""), service)

    async def test_callback_can_read_and_reprocess_the_cached_service(self):
        service = self.make_service()
        observed = []

        async def callback(instances):
            # A subscribed list_instances call reads and reprocesses the cache hit.
            cached = await self.cache.get_service_info(service.name, service.groupName, service.clusters)
            observed.append((instances, cached))
            await self.cache.process_service(cached)

        await self.cache.register_callback(
            service.groupName + "@@" + service.name,
            service.clusters,
            SubscribeCallbackFuncWrapper(ClusterSelector([]), callback),
        )
        await asyncio.wait_for(self.cache.process_service(service), timeout=2)
        self.assertEqual(observed, [(service.hosts, service)])

    async def test_callback_oserror_is_not_swallowed(self):
        service = self.make_service()
        error = OSError("listener failed")

        async def callback(instances):
            raise error

        await self.cache.register_callback(
            service.groupName + "@@" + service.name,
            service.clusters,
            SubscribeCallbackFuncWrapper(ClusterSelector([]), callback),
        )
        with self.assertRaises(OSError) as raised:
            await self.cache.process_service(service)
        self.assertIs(raised.exception, error)

    async def test_unexpected_write_error_propagates(self):
        service = self.make_service()
        notifications = await self.capture_notifications(service)
        error = RuntimeError("unexpected writer failure")
        with patch("v2.nacos.naming.cache.service_info_cache.write_to_file", side_effect=error):
            with self.assertRaises(RuntimeError) as raised:
                await self.cache.process_service(service)
        self.assertIs(raised.exception, error)
        self.assertEqual(notifications, [])

    async def test_cancelling_write_propagates_and_releases_lock(self):
        service = self.make_service()
        notifications = await self.capture_notifications(service)
        started = asyncio.Event()
        blocked = asyncio.Event()

        async def write(*args):
            started.set()
            await blocked.wait()

        with patch("v2.nacos.naming.cache.service_info_cache.write_to_file", side_effect=write):
            task = asyncio.create_task(self.cache.process_service(service))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(notifications, [])
        recovered = self.make_service(version=2)
        await self.cache.process_service(recovered)
        self.assertEqual(notifications, [recovered.hosts])


if __name__ == "__main__":
    unittest.main()
