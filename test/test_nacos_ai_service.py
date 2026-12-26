import asyncio
import unittest
from unittest.mock import AsyncMock

from v2.nacos.ai.model.a2a.a2a import AgentCardDetailInfo
from v2.nacos.ai.model.ai_param import GetAgentCardParam, SubscribeAgentCardParam, SubscribeMcpServerParam
from v2.nacos.ai.model.cache.agent_info_cache import AgentInfoCacheHolder
from v2.nacos.ai.model.cache.agent_subscribe_manager import AgentSubscribeManager
from v2.nacos.ai.model.cache.mcp_server_info_cache import McpServerInfoCacheHolder
from v2.nacos.ai.model.cache.mcp_server_subscribe_manager import McpServerSubscribeManager
from v2.nacos.ai.model.mcp.mcp import McpServerDetailInfo
from v2.nacos.ai.nacos_ai_service import NacosAIService
from v2.nacos.ai.remote.ai_grpc_client_proxy import AIGRPCClientProxy


class RecordingAgentCardProxy:
	async def get_agent_card(self, agent_name, version, registration_type):
		return agent_name, version, registration_type


class TestNacosAIService(unittest.IsolatedAsyncioTestCase):
	async def test_get_agent_card_preserves_version_and_registration_type(self):
		service = object.__new__(NacosAIService)
		service.grpc_client_proxy = RecordingAgentCardProxy()

		result = await service.get_agent_card(GetAgentCardParam(
			agent_name="demo-agent",
			version="1.2.3",
			registration_type="url",
		))

		self.assertEqual(("demo-agent", "1.2.3", "url"), result)


class TestAIResubscription(unittest.IsolatedAsyncioTestCase):
	def setUp(self):
		self.service = object.__new__(NacosAIService)
		self.proxy = object.__new__(AIGRPCClientProxy)
		self.service.grpc_client_proxy = self.proxy
		self.proxy.is_ability_supported_by_server = lambda _: True
		self.service.agent_subscribe_manager = AgentSubscribeManager()
		self.service.mcp_server_subscribe_manager = McpServerSubscribeManager()
		self.proxy.agent_cache_holder = AgentInfoCacheHolder(self.service.agent_subscribe_manager, self.proxy)
		self.proxy.cache_holder = McpServerInfoCacheHolder(self.service.mcp_server_subscribe_manager, self.proxy)
		self.addAsyncCleanup(self.proxy.agent_cache_holder.shutdown)
		self.addAsyncCleanup(self.proxy.cache_holder.shutdown)
		self.mcp = McpServerDetailInfo(
			name="tools", versionDetail={"version": "1.0", "is_latest": True}, description="initial",
		)
		self.changes = asyncio.Queue()

	async def on_change(self, *args):
		self.changes.put_nowait(args[-1].description)

	async def test_agent_card_resumes_polling_after_unsubscribe(self):
		self.proxy.get_agent_card = AsyncMock(return_value=AgentCardDetailInfo(
			name="agent", version="1.0", description="initial", url="http://localhost/",
			capabilities={}, skills=[], default_input_modes=["text"], default_output_modes=["text"],
		))
		param = SubscribeAgentCardParam(agent_name="agent", version="1.0", subscribe_callback=self.on_change)
		await self.check_resubscription(
			self.proxy.agent_cache_holder, self.proxy.get_agent_card, param,
			self.service.subscribe_agent_card, self.service.unsubscribe_agent_card,
		)

	async def test_mcp_server_resumes_polling_after_unsubscribe(self):
		self.proxy.query_mcp_server = AsyncMock(return_value=self.mcp)
		param = SubscribeMcpServerParam(mcp_name="tools", subscribe_callback=self.on_change)
		await self.check_resubscription(
			self.proxy.cache_holder, self.proxy.query_mcp_server, param,
			self.service.subscribe_mcp_server, self.service.unsubscribe_mcp_server,
		)

	async def check_resubscription(self, holder, query, param, subscribe, unsubscribe):
		initial = await subscribe(param)
		self.assertEqual("initial", self.changes.get_nowait())
		await unsubscribe(param)
		self.assertFalse(holder.task)

		# The cached value is returned immediately. Polling must still deliver the change.
		query.return_value = initial.model_copy(update={"description": "updated"})
		self.assertIs(initial, await subscribe(param))
		self.assertEqual(1, len(holder.task))
		self.assertEqual("updated", await asyncio.wait_for(self.changes.get(), 2))

		other = param.model_copy(update={"subscribe_callback": AsyncMock()})
		await subscribe(other)
		await unsubscribe(param)
		self.assertEqual(1, len(holder.task))

		# A new listener can arrive while the last unsubscribe awaits cancellation.
		await asyncio.gather(unsubscribe(other), subscribe(param))
		self.assertEqual(1, len(holder.task))
		await unsubscribe(param)
		self.assertFalse(holder.task)

	async def test_unsubscribe_from_initial_callback_does_not_start_poller(self):
		async def stop(*args):
			await self.service.unsubscribe_mcp_server(param)

		param = SubscribeMcpServerParam(mcp_name="tools", subscribe_callback=stop)
		self.proxy.query_mcp_server = AsyncMock(return_value=self.mcp)
		await self.service.subscribe_mcp_server(param)
		self.assertFalse(self.proxy.cache_holder.task)

	async def test_unsubscribe_from_update_callback_stops_poller(self):
		async def stop_on_change(*args):
			if args[-1].description == "updated":
				await self.service.unsubscribe_mcp_server(param)
				await asyncio.sleep(0)  # The callback itself must be able to finish.
				self.changes.put_nowait("done")

		param = SubscribeMcpServerParam(mcp_name="tools", subscribe_callback=stop_on_change)
		updated = self.mcp.model_copy(update={"description": "updated"})
		self.proxy.query_mcp_server = AsyncMock(side_effect=[self.mcp, updated])
		await self.service.subscribe_mcp_server(param)
		poller, = self.proxy.cache_holder.task.values()
		self.assertEqual("done", await asyncio.wait_for(self.changes.get(), 2))
		self.assertFalse(self.proxy.cache_holder.task)
		self.assertTrue(poller.done())
