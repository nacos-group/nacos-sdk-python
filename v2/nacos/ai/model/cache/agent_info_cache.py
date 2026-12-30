import asyncio
import logging
from typing import Dict, Optional

from v2.nacos.ai.model.a2a.a2a import AgentCardDetailInfo
from v2.nacos.ai.model.cache._subscription_polling import _SubscriptionPolling
from v2.nacos.ai.model.cache.agent_subscribe_manager import \
	AgentSubscribeManager
from v2.nacos.ai.util.agent_util import build_agent_key
from v2.nacos.common.constants import Constants


class AgentInfoCacheHolder(_SubscriptionPolling):

	def __init__(self, subscribe_manager: AgentSubscribeManager, ai_proxy):
		super().__init__()
		self.agent_subscribe_manager = subscribe_manager
		self.agent_card_cache: Dict[str, AgentCardDetailInfo] = {}
		self.cache_lock = asyncio.Lock()
		self.logger = logging.getLogger(Constants.AI_MODULE)

		from v2.nacos.ai.remote.ai_grpc_client_proxy import AIGRPCClientProxy
		if not isinstance(ai_proxy, AIGRPCClientProxy):
			raise TypeError(
					"ai_proxy must be AIGRPCClientProxy instance")
		self.ai_proxy = ai_proxy

	async def add_agent_update_task(self, agent_name: str, version: str):
		# The initial callback may have already unsubscribed.
		if self.agent_subscribe_manager.is_subscribed(agent_name, version):
			key = build_agent_key(agent_name, version)
			self._start_polling(key, self.update_agent, agent_name, version)

	async def remove_agent_update_task(self, agent_name: str, version: str):
		await self._stop_polling(build_agent_key(agent_name, version))

	async def update_agent(self,agent_name:str,version:str):
		key = build_agent_key(agent_name, version)
		while True:
			try:
				async with self._poll_request(agent_name, key) as accept:
					detail = await self.ai_proxy.get_agent_card(agent_name, version, "")
					await self.process_agent_card_detail_info(detail, accept)
			except Exception as e:
				self.logger.error(
						f"query agent card error: {agent_name} -> {version},{e}")

			# A callback can remove or replace this task. Let it finish before exiting.
			if self.task.get(key) is not asyncio.current_task():
				return
			try:
				await asyncio.sleep(10)
			except asyncio.TimeoutError:
				continue

	async def get_agent_card(self, agent_name: str, version: str) -> Optional[
		AgentCardDetailInfo]:
		key = build_agent_key(agent_name, version)
		async with self.cache_lock:
			if key in self.agent_card_cache:
				return self.agent_card_cache[key]
			else:
				return None

	async def process_agent_card_detail_info(self,
			agent_card_detail_info: AgentCardDetailInfo, accept=None):
		agent_name = agent_card_detail_info.name
		version = agent_card_detail_info.version
		is_latest = agent_card_detail_info.latest_version
		key = build_agent_key(agent_name, version)
		latest_key = build_agent_key(agent_name, None)
		keys = (key, latest_key) if is_latest and key != latest_key else (key,)
		if accept is not None:
			# An in-flight poll may share keys with a notification already in progress.
			await self._wait_for_notifications(keys)
		async with self.cache_lock:
			if accept is not None and not accept(keys):
				return
			old_agent_card = self.agent_card_cache.get(key)
			for cache_key in keys:
				self.agent_card_cache[cache_key] = agent_card_detail_info

		if old_agent_card is None or self.is_agent_changed(old_agent_card, agent_card_detail_info):
			await self._notify(
				keys, self.agent_subscribe_manager.subscribers,
				agent_name, agent_card_detail_info,
			)

	def is_agent_changed(self, old_agent_card: AgentCardDetailInfo,
			new_agent_card: AgentCardDetailInfo):
		new_agent_card_str = new_agent_card.model_dump_json()
		if old_agent_card is None:
			self.logger.info(
					f"init new agent card: {new_agent_card.name} -> {new_agent_card_str}")
			return True
		old_agent_card_str = old_agent_card.model_dump_json()
		if old_agent_card_str != new_agent_card_str:
			self.logger.info(
					f"agent card changed: {new_agent_card.name} -> {new_agent_card_str}")
			return True
		else:
			return False
