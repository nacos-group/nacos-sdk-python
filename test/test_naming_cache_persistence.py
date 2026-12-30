import asyncio
import errno
import json
import os
import tempfile
import unittest
from itertools import permutations
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import quote

from v2.nacos.common.client_config import ClientConfig
from v2.nacos.naming.cache.service_info_cache import ServiceInfoCache
from v2.nacos.naming.cache.service_info_updater import ServiceInfoUpdater
from v2.nacos.naming.cache.subscribe_callback_wrapper import (
    ClusterSelector,
    SubscribeCallbackFuncWrapper,
)
from v2.nacos.naming.model.instance import Instance
from v2.nacos.naming.model.naming_param import ListInstanceParam
from v2.nacos.naming.model.naming_request import NotifySubscriberRequest
from v2.nacos.naming.model.service import Service
from v2.nacos.naming.nacos_naming_service import NacosNamingService
from v2.nacos.naming.remote.naming_grpc_client_proxy import NamingGRPCClientProxy
from v2.nacos.naming.remote.naming_push_request_handler import NamingPushRequestHandler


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

    async def register_listener(self, service, callback):
        await self.cache.register_callback(
            service.groupName + "@@" + service.name,
            service.clusters,
            SubscribeCallbackFuncWrapper(ClusterSelector([]), callback),
        )

    async def capture_notifications(self, service):
        notifications = []

        async def callback(instances):
            notifications.append(instances)

        await self.register_listener(service, callback)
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

    async def test_listener_can_list_instances_without_replaying_a_cache_hit(self):
        await self.check_listener_lookup(refresh=False)

    async def test_resubscription_notifies_after_the_current_revision(self):
        await self.check_listener_lookup(refresh=True)

    async def check_listener_lookup(self, refresh):
        service = self.make_service(version=2)
        newer = self.make_service(version=3)
        proxy = NamingGRPCClientProxy.__new__(NamingGRPCClientProxy)
        proxy.service_info_cache = self.cache
        proxy.redo_service = AsyncMock()
        proxy.redo_service.is_subscribe_registered.return_value = not refresh
        proxy.do_subscribe = AsyncMock(return_value=newer)
        naming = NacosNamingService.__new__(NacosNamingService)
        naming.grpc_client_proxy = proxy
        observed = []

        async def callback(instances):
            if instances == service.hosts:
                request = ListInstanceParam(service_name=service.name, subscribe=True, healthy_only=None)
                result = await naming.list_instances(request)
                self.assertEqual(result, newer.hosts if refresh else service.hosts)
            observed.append(instances)

        await self.register_listener(service, callback)
        second = await self.capture_notifications(service)
        await asyncio.wait_for(self.cache.process_service(service), timeout=5)
        expected = [service.hosts, newer.hosts] if refresh else [service.hosts]
        self.assertEqual(observed, expected)
        self.assertEqual(second, expected)

    async def test_refresh_during_push_preserves_listener_order_per_service(self):
        pushed = self.make_service(version=2)
        refreshed = self.make_service(version=3)
        started = asyncio.Event()
        resume = asyncio.Event()
        completed = []

        async def slow_listener(instances):
            if instances == pushed.hosts:
                started.set()
                await resume.wait()
            completed.append(instances)

        await self.register_listener(pushed, slow_listener)
        second = await self.capture_notifications(pushed)
        handler = NamingPushRequestHandler(self.cache.logger, self.cache)
        proxy = NamingGRPCClientProxy.__new__(NamingGRPCClientProxy)
        proxy.query_instance_of_service = AsyncMock(return_value=refreshed)
        updater = ServiceInfoUpdater(self.cache, 1, proxy)
        task = asyncio.create_task(handler.request_reply(NotifySubscriberRequest(serviceInfo=pushed)))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            other = self.make_service(name="other")
            unrelated = await self.capture_notifications(other)
            await asyncio.wait_for(self.cache.process_service(other), timeout=5)
            self.assertEqual(unrelated, [other.hosts])
            key = (pushed.name, pushed.groupName, pushed.clusters)
            await asyncio.wait_for(updater.update_service_now(*key), timeout=5)
            self.assertEqual(await self.cache.get_service_info(*key), refreshed)
        finally:
            resume.set()
            await asyncio.wait_for(task, timeout=5)

        self.assertEqual(completed, [pushed.hosts, refreshed.hosts])
        self.assertEqual(second, completed)

    async def test_cancelling_query_does_not_discard_acknowledged_pushes(self):
        initial, query, third, fourth = [self.make_service(version=v) for v in range(1, 5)]
        await self.cache.process_service(initial)
        proxy = NamingGRPCClientProxy.__new__(NamingGRPCClientProxy)
        proxy.service_info_cache = self.cache
        proxy.redo_service = AsyncMock()
        proxy.redo_service.is_subscribe_registered.return_value = False
        proxy.do_subscribe = AsyncMock(return_value=query)
        naming = NacosNamingService.__new__(NacosNamingService)
        naming.grpc_client_proxy = proxy
        handler = NamingPushRequestHandler(self.cache.logger, self.cache)
        entered, resume, draining, finish, delivered = [asyncio.Event() for _ in range(5)]
        first, second = [], []

        async def slow_listener(instances):
            if instances == query.hosts:
                entered.set()
                await resume.wait()
            elif instances == third.hosts:
                draining.set()
                await finish.wait()
            first.append(instances)

        async def observer(instances):
            second.append(instances)
            if instances == fourth.hosts:
                delivered.set()

        await self.register_listener(query, slow_listener)
        await self.register_listener(query, observer)
        request = ListInstanceParam(service_name=query.name, subscribe=True, healthy_only=None)
        task = asyncio.create_task(naming.list_instances(request))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            for service in (third, fourth):
                await asyncio.wait_for(handler.request_reply(NotifySubscriberRequest(serviceInfo=service)), timeout=5)
            resume.set()
            await asyncio.wait_for(draining.wait(), timeout=5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
        finally:
            resume.set()
            finish.set()

        await asyncio.wait_for(delivered.wait(), timeout=5)
        self.assertFalse(self.cache._pending_notifications)
        await handler.request_reply(NotifySubscriberRequest(serviceInfo=fourth))
        self.assertEqual(first, [query.hosts, third.hosts, fourth.hosts])
        self.assertEqual(second, first)

    def naming_client(self):
        naming = NacosNamingService.__new__(NacosNamingService)
        naming.service_info_holder = self.cache
        naming.grpc_client_proxy = AsyncMock(spec=NamingGRPCClientProxy)
        naming.service_info_updater = ServiceInfoUpdater(self.cache, 1, naming.grpc_client_proxy)
        return naming

    async def test_shutdown_stops_blocked_listener_without_starting_queued_callbacks(self):
        naming = self.naming_client()
        first, second, third, fourth = [self.make_service(version=v) for v in range(1, 5)]
        queue = asyncio.Queue(maxsize=1)
        blocked = asyncio.Event()
        started = []

        async def callback(instances):
            started.append(instances)
            if queue.full():
                blocked.set()
            await queue.put(instances)

        await self.register_listener(first, callback)
        await self.cache.process_service(first)
        query = asyncio.create_task(self.cache.process_service(second))
        await asyncio.wait_for(blocked.wait(), timeout=5)
        query.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await query
        handler = NamingPushRequestHandler(self.cache.logger, self.cache)
        await handler.request_reply(NotifySubscriberRequest(serviceInfo=third))
        dispatchers = set(self.cache._notification_tasks)
        self.assertEqual(len(dispatchers), 1)
        try:
            await asyncio.wait_for(naming.shutdown(), timeout=5)
            self.assertTrue(all(task.done() for task in dispatchers))
            self.assertFalse(self.cache._notification_tasks)
            self.assertFalse(self.cache._pending_notifications)
            await asyncio.wait_for(self.cache.process_service(fourth), timeout=2)
            self.assertEqual(started, [first.hosts, second.hosts])
        finally:
            # A failing assertion must not leave a blocked callback at loop teardown.
            queue.get_nowait()
            for task in dispatchers:
                task.cancel()
            await asyncio.gather(*dispatchers, return_exceptions=True)

    async def test_shutdown_from_listener_does_not_wait_for_itself_or_call_next_listener(self):
        naming = self.naming_client()
        service = self.make_service()
        calls = []

        async def stop(instances):
            await self.cache.process_service(self.make_service(version=2))
            await naming.shutdown()
            calls.append(instances)

        await self.register_listener(service, stop)
        await self.register_listener(service, AsyncMock(side_effect=calls.append))
        await asyncio.wait_for(self.cache.process_service(service), timeout=5)
        self.assertEqual(calls, [service.hosts])
        self.assertFalse(self.cache._notification_tasks)
        self.assertFalse(self.cache._pending_notifications)

    async def test_shutdown_allows_accepted_notifications_to_finish(self):
        naming = self.naming_client()
        first, second = self.make_service(), self.make_service(version=2)
        entered, resume = asyncio.Event(), asyncio.Event()
        calls = []

        async def callback(instances):
            entered.set()
            await resume.wait()
            calls.append(instances)

        await self.register_listener(first, callback)
        query = asyncio.create_task(self.cache.process_service(first))
        await asyncio.wait_for(entered.wait(), timeout=5)
        await self.cache.process_service(second)
        asyncio.get_running_loop().call_soon(resume.set)
        await naming.shutdown()
        self.assertEqual(calls, [first.hosts, second.hosts])
        await query

    async def test_shutdown_during_cache_write_does_not_schedule_a_dispatcher(self):
        naming = self.naming_client()
        service = self.make_service()
        notifications = await self.capture_notifications(service)
        writing, resume = asyncio.Event(), asyncio.Event()

        async def slow_write(*args):
            writing.set()
            await resume.wait()

        with patch("v2.nacos.naming.cache.service_info_cache.write_to_file", slow_write):
            update = asyncio.create_task(self.cache.process_service(service))
            await asyncio.wait_for(writing.wait(), timeout=5)
            try:
                await asyncio.wait_for(naming.shutdown(), timeout=5)
            finally:
                resume.set()
            await asyncio.wait_for(update, timeout=5)
        self.assertEqual(notifications, [])
        self.assertFalse(self.cache._notification_tasks)
        self.assertFalse(self.cache._pending_notifications)

    async def test_detached_listener_error_is_reported_after_cancellation(self):
        service = self.make_service()
        started, resume, reported = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def callback(instances):
            started.set()
            await resume.wait()
            raise OSError("listener failed")

        await self.register_listener(service, callback)
        task = asyncio.create_task(self.cache.process_service(service))
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        with patch.object(self.cache.logger, "error", side_effect=lambda *a, **kw: reported.set()) as log:
            resume.set()
            await asyncio.wait_for(reported.wait(), timeout=5)
        self.assertIsInstance(log.call_args.kwargs["exc_info"], OSError)
        self.assertFalse(self.cache._pending_notifications)
        self.assertFalse(self.cache._notification_tasks)

    async def test_queued_listener_failure_does_not_strand_later_updates(self):
        first, second, third = [self.make_service(version=v) for v in (1, 2, 3)]

        async def callback(instances):
            if instances == first.hosts:
                await self.cache.process_service(second)
                await self.cache.process_service(third)
            elif instances == second.hosts:
                raise OSError("queued listener failed")

        await self.register_listener(first, callback)
        observed = await self.capture_notifications(first)
        with self.assertLogs(self.cache.logger, level="ERROR"):
            await asyncio.wait_for(self.cache.process_service(first), timeout=5)
        self.assertEqual(observed, [first.hosts, third.hosts])

    async def test_callback_oserror_is_not_swallowed(self):
        service = self.make_service()
        error = OSError("listener failed")

        async def callback(instances):
            raise error

        await self.register_listener(service, callback)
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
