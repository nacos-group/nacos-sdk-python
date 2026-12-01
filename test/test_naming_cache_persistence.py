import json
import os
import tempfile
import unittest
from pathlib import Path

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

    async def assert_persists(self, service):
        notifications = []

        async def callback(instances):
            notifications.append(instances)

        await self.cache.register_callback(
            service.groupName + "@@" + service.name,
            service.clusters,
            SubscribeCallbackFuncWrapper(ClusterSelector([]), callback),
        )
        await self.cache.process_service(service)

        # Exercise the actual files, including Windows alternate data streams:
        # a colon can appear to write successfully while leaving an empty file.
        files = list(Path(self.cache.cache_dir).iterdir())
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].is_file())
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

    async def test_literal_percent_escape_does_not_collide(self):
        services = [
            self.make_service(name="api/orders"),
            self.make_service(name="api%2Forders"),
        ]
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

    async def test_legacy_filename_still_loads(self):
        service = self.make_service()
        os.makedirs(self.cache.cache_dir)
        path = Path(self.cache.cache_dir) / "DEFAULT_GROUP@@demo-service"
        path.write_text(service.model_dump_json(), encoding="utf-8")

        await self.cache.load_cache_from_disk()

        self.assertEqual(await self.cache.get_service_info(service.name, service.groupName, ""), service)

    async def test_newest_snapshot_wins_regardless_of_filename_order(self):
        # Encoding changes the on-disk name. An old unencoded file may remain
        # alongside it, so directory enumeration order must not pick stale data.
        os.makedirs(self.cache.cache_dir)
        paths = [Path(self.cache.cache_dir) / "a-cache", Path(self.cache.cache_dir) / "z-cache"]
        services = [self.make_service(version=1), self.make_service(version=2)]
        for snapshots in (services, list(reversed(services))):
            with self.subTest(versions=[service.lastRefTime for service in snapshots]):
                for path, service in zip(paths, snapshots):
                    path.write_text(service.model_dump_json(), encoding="utf-8")
                restored = ServiceInfoCache(self.config)
                await restored.load_cache_from_disk()
                self.assertEqual(
                    await restored.get_service_info("demo-service", "DEFAULT_GROUP", ""),
                    services[1],
                )


if __name__ == "__main__":
    unittest.main()
