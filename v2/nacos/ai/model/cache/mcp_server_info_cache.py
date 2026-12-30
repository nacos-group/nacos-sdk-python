import asyncio
import logging
from typing import Dict, Optional

from v2.nacos.ai.model.cache._subscription_polling import _SubscriptionPolling
from v2.nacos.ai.model.cache.mcp_server_subscribe_manager import \
	McpServerSubscribeManager
from v2.nacos.ai.model.mcp.mcp import McpServerDetailInfo
from v2.nacos.ai.util.mcp_server_util import build_mcp_server_key
from v2.nacos.common.constants import Constants


class McpServerInfoCacheHolder(_SubscriptionPolling):

	def __init__(self, subscribe_manager: McpServerSubscribeManager, ai_proxy):
		super().__init__()
		self.mcp_server_subscribe_manager = subscribe_manager
		self.mcp_server_cache: Dict[str, McpServerDetailInfo] = {}
		self.cache_lock = asyncio.Lock()
		self.logger = logging.getLogger(Constants.AI_MODULE)

		from v2.nacos.ai.remote.ai_grpc_client_proxy import AIGRPCClientProxy
		if not isinstance(ai_proxy, AIGRPCClientProxy):
			raise TypeError(
					"ai_proxy must be AIGRPCClientProxy instance")
		self.ai_proxy = ai_proxy

	async def add_mcp_server_update_task(self, mcp_name: str, version: str):
		# The initial callback may have already unsubscribed.
		if self.mcp_server_subscribe_manager.is_subscribed(mcp_name, version):
			key = build_mcp_server_key(mcp_name, version)
			self._start_polling(key, self.update_mcp_server, mcp_name, version)

	async def remove_mcp_server_update_task(self, mcp_name: str, version: str):
		await self._stop_polling(build_mcp_server_key(mcp_name, version))

	async def update_mcp_server(self,mcp_name:str,version:str):
		key = build_mcp_server_key(mcp_name, version)
		while True:
			try:
				async with self._poll_request(mcp_name, key) as accept:
					detail = await self.ai_proxy.query_mcp_server(mcp_name, version)
					await self.process_mcp_server_detail_info(detail, accept)
			except Exception as e:
				self.logger.error(
						f"query mcp server error: {mcp_name} -> {version},{e}")

			# A callback can remove or replace this task. Let it finish before exiting.
			if self.task.get(key) is not asyncio.current_task():
				return
			try:
				await asyncio.sleep(10)
			except asyncio.TimeoutError:
				continue

	async def get_mcp_server(self, mcp_name: str, version: str) -> Optional[
		McpServerDetailInfo]:
		key = build_mcp_server_key(mcp_name, version)
		async with self.cache_lock:
			if key in self.mcp_server_cache:
				return self.mcp_server_cache[key]
			else:
				return None

	async def process_mcp_server_detail_info(self,
			mcp_server_detail_info: McpServerDetailInfo, accept=None):
		mcp_name = mcp_server_detail_info.name
		version = mcp_server_detail_info.versionDetail.version
		is_latest = mcp_server_detail_info.versionDetail.is_latest
		key = build_mcp_server_key(mcp_name, version)
		latest_key = build_mcp_server_key(mcp_name, None)
		keys = (key, latest_key) if is_latest and key != latest_key else (key,)
		if accept is not None:
			# An in-flight poll may share keys with a notification already in progress.
			await self._wait_for_notifications(keys)
		async with self.cache_lock:
			if accept is not None and not accept(keys):
				return
			old_mcp_server = self.mcp_server_cache.get(key)
			for cache_key in keys:
				self.mcp_server_cache[cache_key] = mcp_server_detail_info

		if old_mcp_server is None or self.is_mcp_server_changed(old_mcp_server, mcp_server_detail_info):
			await self._notify(
				keys, self.mcp_server_subscribe_manager.subscribers,
				mcp_server_detail_info.id, mcp_server_detail_info.namespaceId,
				mcp_name, mcp_server_detail_info,
			)

	def is_mcp_server_changed(self, old_mcp_server: McpServerDetailInfo,
			new_mcp_server: McpServerDetailInfo):
		new_mcp_server_str = new_mcp_server.model_dump_json()
		if old_mcp_server is None:
			self.logger.info(
					f"init new mcp service: {new_mcp_server.name} -> {new_mcp_server_str}")
			return True
		old_mcp_server_str = old_mcp_server.model_dump_json()
		if old_mcp_server_str != new_mcp_server_str:
			self.logger.info(
					f"mcp service changed: {new_mcp_server.name} -> {new_mcp_server_str}")
			return True
		else:
			return False
