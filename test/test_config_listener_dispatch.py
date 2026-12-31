import asyncio
import logging
import unittest
from unittest.mock import AsyncMock

from v2.nacos.config.cache.config_subscribe_manager import ConfigSubscribeManager
from v2.nacos.config.filter.config_filter import ConfigFilterChainManager


class TestConfigListenerDispatch(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        cache = AsyncMock()
        cache.get_config_cache.return_value = ("initial", "")
        self.manager = ConfigSubscribeManager(
            logging.getLogger(__name__), cache, "ns", ConfigFilterChainManager(), asyncio.Queue()
        )
        self.key = ("data", "group", "ns")

    async def update(self, content):
        await asyncio.wait_for(
            self.manager.update_subscribe_cache(*self.key, content, ""), timeout=2
        )

    async def test_listener_can_replace_itself(self):
        seen = []

        async def replacement(tenant, group, data_id, content):
            seen.append(("replacement", content))

        async def original(tenant, group, data_id, content):
            seen.append(("original", content))
            await self.manager.remove_listener(*self.key, original)
            await self.manager.add_listener(*self.key, replacement)

        await self.manager.add_listener(*self.key, original)
        await self.update("one")
        await self.update("one")
        await self.update("two")
        self.assertEqual(seen, [("original", "one"), ("replacement", "two")])

    async def test_removing_another_listener_skips_its_pending_call(self):
        other = AsyncMock()

        async def first(*args):
            await self.manager.remove_listener(*self.key, other)

        await self.manager.add_listener(*self.key, first)
        await self.manager.add_listener(*self.key, other)
        await self.update("changed")
        other.assert_not_awaited()

    async def test_overlapping_updates_deliver_consistent_revisions_in_order(self):
        entered = asyncio.Event()
        release = asyncio.Event()
        seen = []

        async def first(tenant, group, data_id, content):
            seen.append(("first", content))
            if content == "one":
                entered.set()
                await release.wait()

        async def second(tenant, group, data_id, content):
            seen.append(("second", content))

        await self.manager.add_listener(*self.key, first)
        await self.manager.add_listener(*self.key, second)
        first_update = asyncio.create_task(self.update("one"))
        await asyncio.wait_for(entered.wait(), timeout=2)
        next_update = asyncio.create_task(
            self.manager.update_subscribe_cache(*self.key, "two", "")
        )
        try:
            await asyncio.sleep(0)
            self.assertEqual(seen, [("first", "one")])
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(first_update, next_update), timeout=2)
        self.assertEqual(seen, [
            ("first", "one"), ("second", "one"),
            ("first", "two"), ("second", "two"),
        ])
