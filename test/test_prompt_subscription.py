import asyncio
import unittest
from unittest.mock import AsyncMock

from v2.nacos.ai.model.ai_param import SubscribePromptParam
from v2.nacos.ai.model.cache.prompt_cache_holder import PromptCacheHolder
from v2.nacos.ai.model.cache.prompt_subscribe_manager import PromptSubscribeManager
from v2.nacos.ai.model.prompt.prompt import Prompt
from v2.nacos.ai.nacos_ai_service import NacosAIService
from v2.nacos.common.nacos_exception import NacosException, NOT_FOUND, SERVER_ERROR


class TestPromptSubscription(unittest.IsolatedAsyncioTestCase):
	def setUp(self):
		self.proxy = AsyncMock()
		self.service = object.__new__(NacosAIService)
		self.manager = PromptSubscribeManager()
		self.service.prompt_subscribe_manager = self.manager
		self.holder = PromptCacheHolder(self.manager, self.proxy)
		self.service.prompt_cache_holder = self.holder
		self.addAsyncCleanup(self.holder.shutdown)
		self.callback = AsyncMock()
		self.param = SubscribePromptParam(
			prompt_key="greeting", label="prod", subscribe_callback=self.callback)

	async def test_retry_after_failed_lookup_notifies_once(self):
		prompt = Prompt(promptKey="greeting", template="Hello")
		self.proxy.query_prompt.side_effect = [NacosException(SERVER_ERROR, "offline"), prompt]
		with self.assertRaises(NacosException):
			await self.service.subscribe_prompt(self.param)

		self.assertIs(await self.service.subscribe_prompt(self.param), prompt)
		await asyncio.sleep(0)
		self.callback.assert_awaited_once_with("greeting", prompt)
		await self.service.unsubscribe_prompt(self.param)
		self.assertFalse(self.holder.tasks)

	async def test_cancelled_lookup_does_not_leave_a_listener(self):
		self.proxy.query_prompt.side_effect = asyncio.CancelledError()
		with self.assertRaises(asyncio.CancelledError):
			await self.service.subscribe_prompt(self.param)
		self.assertFalse(self.manager.is_subscribed("greeting", None, "prod"))
		self.assertFalse(self.holder.tasks)

	async def test_failed_resubscription_preserves_existing_listener(self):
		prompt = Prompt(promptKey="greeting", template="Hello")
		self.proxy.query_prompt.side_effect = [prompt, NacosException(SERVER_ERROR, "offline")]
		await self.service.subscribe_prompt(self.param)
		with self.assertRaises(NacosException):
			await self.service.subscribe_prompt(self.param)

		self.assertEqual(list(self.manager.subscribers.values()), [[self.callback]])
		self.assertIs(self.holder.get_cached_prompt("greeting", None, "prod"), prompt)
		self.assertEqual(len(self.holder.tasks), 1)

	async def test_missing_prompt_still_subscribes_for_creation(self):
		self.proxy.query_prompt.side_effect = NacosException(NOT_FOUND, "missing")
		self.assertIsNone(await self.service.subscribe_prompt(self.param))
		self.assertTrue(self.manager.is_subscribed("greeting", None, "prod"))
		self.assertEqual(len(self.holder.tasks), 1)
