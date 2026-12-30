import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from v2.nacos.ai.model.a2a.a2a import AgentCardDetailInfo
from v2.nacos.ai.model.ai_param import GetAgentCardParam, SubscribeAgentCardParam, SubscribeMcpServerParam
from v2.nacos.ai.model.cache.agent_info_cache import AgentInfoCacheHolder
from v2.nacos.ai.model.cache.agent_subscribe_manager import AgentSubscribeManager
from v2.nacos.ai.model.cache.mcp_server_info_cache import McpServerInfoCacheHolder
from v2.nacos.ai.model.cache.mcp_server_subscribe_manager import McpServerSubscribeManager
from v2.nacos.ai.model.cache.prompt_cache_holder import PromptCacheHolder
from v2.nacos.ai.model.cache.prompt_subscribe_manager import PromptSubscribeManager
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


class AIServiceTestCase(unittest.IsolatedAsyncioTestCase):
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
		self.agent = AgentCardDetailInfo(
			name="agent", version="1.0", description="initial", url="http://localhost/",
			capabilities={}, skills=[], default_input_modes=["text"], default_output_modes=["text"],
		)
		self.mcp = McpServerDetailInfo(
			name="tools", versionDetail={"version": "1.0", "is_latest": True}, description="initial",
		)


class TestAIResubscription(AIServiceTestCase):
	def setUp(self):
		super().setUp()
		self.changes = asyncio.Queue()

	async def on_change(self, *args):
		self.changes.put_nowait(args[-1].description)

	async def test_agent_card_resumes_polling_after_unsubscribe(self):
		self.proxy.get_agent_card = AsyncMock(return_value=self.agent)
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


class PollingRaceTests:
	async def start_exact_delivery(self, callback):
		started = asyncio.Event()

		async def on_exact(*args):
			started.set()
			await callback()

		await self.subscribe(None, AsyncMock())
		self.query.side_effect = lambda name, version, *args: self.updated if version else self.initial
		self.assertIs(self.initial, await self.subscribe("1.0", on_exact))
		await asyncio.wait_for(started.wait(), 2)
		return on_exact

	@staticmethod
	async def fail_on_cancel():
		try:
			await asyncio.Event().wait()
		finally:
			raise OSError("callback cleanup failed")

	async def test_shutdown_continues_after_delivery_cleanup_fails(self):
		self.proxy.close_client = AsyncMock()
		self.service.mcp_server_cache_holder = self.proxy.cache_holder
		self.service.agent_info_cache_holder = self.proxy.agent_cache_holder
		self.proxy.query_prompt = AsyncMock(return_value=None)
		# Run the unrelated prompt poller once per event loop turn.
		prompts = self.service.prompt_cache_holder = PromptCacheHolder(
			PromptSubscribeManager(), self.proxy, update_interval=0,
		)
		self.addAsyncCleanup(prompts.shutdown)
		await prompts.subscribe_prompt("unrelated", None, None)
		await self.start_exact_delivery(self.fail_on_cancel)
		tasks = [*self.holder.task.values(), *self.holder._deliveries.values(), *prompts.tasks.values()]
		with self.assertLogs(self.holder.logger, level="ERROR") as logs:
			await asyncio.wait_for(self.service.shutdown(), 2)
		self.assertEqual(1, len(logs.records))
		self.assertIsInstance(logs.records[0].exc_info[1], OSError)
		self.assertTrue(all(task.done() for task in tasks))
		self.assertFalse(self.holder.task)
		self.assertFalse(self.holder._deliveries)
		self.assertFalse(prompts.tasks)
		self.proxy.query_prompt.reset_mock()
		await asyncio.sleep(0)
		self.proxy.query_prompt.assert_not_awaited()
		await self.service.shutdown()

	async def test_unsubscribe_isolates_delivery_cleanup_failure(self):
		callback = await self.start_exact_delivery(self.fail_on_cancel)
		with self.assertLogs(self.holder.logger, level="ERROR") as logs:
			await asyncio.wait_for(self.unsubscribe("1.0", callback), 2)
		self.assertEqual(1, len(logs.records))
		self.assertEqual(1, len(self.holder.task))
		self.assertFalse(self.holder._deliveries)

	async def test_unsubscribe_preserves_caller_cancellation(self):
		cleaning = asyncio.Event()

		async def wait_for_cleanup():
			try:
				await asyncio.Event().wait()
			finally:
				cleaning.set()
				await asyncio.Event().wait()

		callback = await self.start_exact_delivery(wait_for_cleanup)
		unsubscribe = asyncio.create_task(self.unsubscribe("1.0", callback))
		await asyncio.wait_for(cleaning.wait(), 2)
		unsubscribe.cancel()
		with self.assertRaises(asyncio.CancelledError):
			await asyncio.wait_for(unsubscribe, 2)

	async def test_unsubscribing_exact_poller_preserves_latest_notification(self):
		polled, resume = asyncio.Event(), asyncio.Event()
		started, release = asyncio.Event(), asyncio.Event()
		latest = []

		async def on_latest(*args):
			if args[-1] is self.updated:
				await release.wait()
			latest.append(args[-1].description)

		async def on_exact(*args):
			started.set()
			await release.wait()

		async def wait_for_next_poll(delay):
			polled.set()
			await resume.wait()
			resume.clear()

		# Drive just the cache holder's polling interval, without sleeping in the test.
		with patch(type(self.holder).__module__ + ".asyncio", wraps=asyncio) as clock:
			clock.sleep = wait_for_next_poll
			await self.subscribe(None, on_latest)
			await asyncio.wait_for(polled.wait(), 2)
			polled.clear()
			latest_poller, = self.holder.task.values()
			self.query.return_value = self.updated
			self.assertIs(self.initial, await self.subscribe("1.0", on_exact))
			await asyncio.wait_for(started.wait(), 2)
			try:
				await asyncio.wait_for(self.unsubscribe("1.0", on_exact), 2)
				self.assertEqual([latest_poller], list(self.holder.task.values()))
				for version in (None, "1.0"):
					self.assertIs(self.updated, await self.get_cached(self.initial.name, version))
			finally:
				release.set()
			# An unchanged response cannot recover a missed notification or duplicate it.
			resume.set()
			await asyncio.wait_for(polled.wait(), 2)
			self.assertEqual(["initial", "updated"], latest)
		await self.holder.shutdown()
		self.assertTrue(latest_poller.done())
		self.assertFalse(self.holder.task)
		self.assertFalse(self.holder._deliveries)

	async def test_cached_subscription_waits_to_poll_until_initial_callback_finishes(self):
		started, release, notified = asyncio.Event(), asyncio.Event(), asyncio.Event()
		first, second = [], []

		async def listener_a(*args):
			if args[-1] is self.initial:
				started.set()
				await release.wait()
			first.append(args[-1].description)

		async def listener_b(*args):
			second.append(args[-1].description)
			notified.set()

		self.query.side_effect = [self.initial, self.updated]
		cold = asyncio.create_task(self.subscribe("1.0", listener_a))
		await asyncio.wait_for(started.wait(), 2)
		# B must return the cached detail without waiting for A or polling early.
		cached = asyncio.create_task(self.subscribe("1.0", listener_b))
		try:
			self.assertIs(self.initial, await asyncio.wait_for(cached, 2))
			queries_before_release = self.query.await_count
		finally:
			release.set()
			await asyncio.wait_for(cold, 2)
		await asyncio.wait_for(notified.wait(), 2)
		self.assertEqual(["initial", "updated"], first)
		self.assertEqual(["updated"], second)
		self.assertEqual(1, queries_before_release)
		self.assertEqual(1, len(self.holder.task))

	async def test_late_latest_response_cannot_revert_exact_version_update(self):
		started, release, returned = asyncio.Event(), asyncio.Event(), asyncio.Event()
		notified = asyncio.Event()
		latest, exact = [], []

		async def refresh(name, version, *args):
			if version == "1.0":
				return self.updated
			started.set()
			await release.wait()
			returned.set()
			return self.initial

		async def on_latest(*args):
			latest.append(args[-1].description)
			if args[-1] is self.updated:
				notified.set()

		async def on_exact(*args):
			exact.append(args[-1].description)

		await self.subscribe(None, on_latest)
		self.query.side_effect = refresh
		await asyncio.wait_for(started.wait(), 2)
		self.assertIs(self.initial, await asyncio.wait_for(self.subscribe("1.0", on_exact), 2))
		await asyncio.wait_for(notified.wait(), 2)
		release.set()
		await asyncio.wait_for(returned.wait(), 2)
		for version in (None, "1.0"):
			self.assertIs(self.updated, await self.get_cached(self.initial.name, version))
		self.assertEqual(["initial", "updated"], latest)
		self.assertEqual(["updated"], exact)

	async def test_pollers_deliver_updates_in_commit_order(self):
		started, both_polling, delivering = asyncio.Event(), asyncio.Event(), asyncio.Event()
		returned, release = asyncio.Event(), asyncio.Event()
		finished, done = asyncio.Event(), asyncio.Event()
		final = self.updated.model_copy(update={"description": "final"})
		history = []

		async def refresh(name, version, *args):
			if version == "1.0":
				both_polling.set()
				await delivering.wait()
				returned.set()
				return final
			started.set()
			await both_polling.wait()
			return self.updated

		async def on_latest(*args):
			if args[-1] is self.updated:
				delivering.set()
				await release.wait()
			history.append(args[-1].description)
			if args[-1] is self.updated:
				finished.set()
			if args[-1] is final:
				done.set()

		await self.subscribe(None, on_latest)
		self.query.side_effect = refresh
		await asyncio.wait_for(started.wait(), 2)
		await self.subscribe("1.0", AsyncMock())
		try:
			await asyncio.wait_for(returned.wait(), 2)
			# Cancelling the waiting poller must not leave an undelivered value in either cache.
			for version in (None, "1.0"):
				self.assertIs(self.updated, await self.get_cached(self.initial.name, version))
		finally:
			release.set()
		await asyncio.wait_for(finished.wait(), 2)
		await asyncio.wait_for(done.wait(), 2)
		self.assertEqual(["initial", "updated", "final"], history)

	async def test_cached_subscription_during_shutdown_cannot_start_poller(self):
		started, cancelling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

		async def listener(*args):
			if args[-1] is self.updated:
				started.set()
				try:
					await release.wait()
				finally:
					cancelling.set()
					await release.wait()

		self.query.side_effect = [self.initial, self.updated]
		await self.subscribe("1.0", listener)
		await asyncio.wait_for(started.wait(), 2)
		poller, = self.holder.task.values()
		shutdown = asyncio.create_task(self.holder.shutdown())
		await asyncio.wait_for(cancelling.wait(), 2)
		try:
			await asyncio.wait_for(self.subscribe(None, AsyncMock()), 2)
			new_pollers = set(self.holder.task.values()) - {poller}
		finally:
			release.set()
			await asyncio.wait_for(shutdown, 2)
		self.assertFalse(new_pollers)
		self.assertTrue(poller.done())
		self.assertFalse(self.holder.task)

	async def test_cached_subscription_after_shutdown_cannot_restart_poller(self):
		await self.subscribe("1.0", AsyncMock())
		poller, = self.holder.task.values()
		await self.holder.shutdown()
		self.assertTrue(poller.done())
		self.assertFalse(self.holder.task)
		await self.subscribe(None, AsyncMock())
		self.assertFalse(self.holder.task)


class TestAgentCardPolling(PollingRaceTests, AIServiceTestCase):
	def setUp(self):
		super().setUp()
		self.holder = self.proxy.agent_cache_holder
		self.get_cached = self.holder.get_agent_card
		self.initial = self.agent.model_copy(update={"latest_version": True})
		self.updated = self.initial.model_copy(update={"description": "updated"})
		self.query = self.proxy.get_agent_card = AsyncMock(return_value=self.initial)

	async def subscribe(self, version, callback):
		return await self.service.subscribe_agent_card(SubscribeAgentCardParam(
			agent_name=self.initial.name, version=version, subscribe_callback=callback,
		))

	async def unsubscribe(self, version, callback):
		await self.service.unsubscribe_agent_card(SubscribeAgentCardParam(
			agent_name=self.initial.name, version=version, subscribe_callback=callback,
		))


class TestMcpServerPolling(PollingRaceTests, AIServiceTestCase):
	def setUp(self):
		super().setUp()
		self.holder = self.proxy.cache_holder
		self.get_cached = self.holder.get_mcp_server
		self.initial = self.mcp
		self.updated = self.initial.model_copy(update={"description": "updated"})
		self.query = self.proxy.query_mcp_server = AsyncMock(return_value=self.initial)

	async def subscribe(self, version, callback):
		return await self.service.subscribe_mcp_server(SubscribeMcpServerParam(
			mcp_name=self.initial.name, version=version, subscribe_callback=callback,
		))

	async def unsubscribe(self, version, callback):
		await self.service.unsubscribe_mcp_server(SubscribeMcpServerParam(
			mcp_name=self.initial.name, version=version, subscribe_callback=callback,
		))
