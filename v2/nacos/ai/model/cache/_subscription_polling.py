import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field


@dataclass
class _Refreshes:
	"""Request order only matters while polls of the same resource overlap."""
	issued: int = 0
	active: int = 0
	applied: dict[str, int] = field(default_factory=dict)


class _SubscriptionPolling:
	def __init__(self):
		self.task: dict[str, asyncio.Task] = {}
		self._closed = False
		self._notifying: dict[str, set[asyncio.Event]] = {}
		self._refreshes: dict[str, _Refreshes] = {}

	async def shutdown(self):
		self._closed = True
		tasks = tuple(task for task in self.task.values() if task is not asyncio.current_task())
		self.task.clear()
		for task in tasks:
			task.cancel()
		for task in tasks:
			try:
				await task
			except asyncio.CancelledError:
				pass

	def _start_polling(self, key, update, name, version):
		if not self._closed and key not in self.task:
			self.task[key] = asyncio.create_task(update(name, version))

	async def _stop_polling(self, key):
		# A new subscription can start its own poller while cancellation is pending.
		task = self.task.pop(key, None)
		if task is not None and task is not asyncio.current_task():
			task.cancel()
			try:
				await task
			except asyncio.CancelledError:
				pass

	async def _wait_for_notifications(self, keys):
		# Recheck all aliases after each wait. Another delivery may have started.
		while True:
			for key in keys:
				if pending := self._notifying.get(key):
					await next(iter(pending)).wait()
					break
			else:
				return

	@asynccontextmanager
	async def _poll_request(self, name, key):
		# Wait in the poller, not in subscribe(): a cached subscriber can return immediately.
		await self._wait_for_notifications((key,))

		group = self._refreshes.setdefault(name, _Refreshes())
		group.active += 1
		group.issued += 1
		request_id = group.issued

		def accept(keys):
			# Called under the cache lock. An exact version and latest can update the same keys.
			if self.task.get(key) is not asyncio.current_task():
				return False
			if any(group.applied.get(k, 0) > request_id for k in keys):
				return False
			for k in keys:
				group.applied[k] = request_id
			return True

		try:
			yield accept
		finally:
			group.active -= 1
			if not group.active:
				del self._refreshes[name]

	async def _notify(self, keys, subscribers, *args):
		# Snapshot both listener lists before the first callback can change either one.
		callbacks = [callback for key in keys for callback in subscribers.get(key, ())]
		ready = asyncio.Event()
		for key in keys:
			self._notifying.setdefault(key, set()).add(ready)
		try:
			for callback in callbacks:
				await callback(*args)
		finally:
			for key in keys:
				self._notifying[key].remove(ready)
				if not self._notifying[key]:
					del self._notifying[key]
			ready.set()
