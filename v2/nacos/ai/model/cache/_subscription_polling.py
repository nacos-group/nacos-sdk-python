import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial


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
		self._deliveries: dict[str, asyncio.Task] = {}
		self._refreshes: dict[str, _Refreshes] = {}

	async def shutdown(self):
		self._closed = True
		tasks = (*self.task.values(), *self._deliveries.values())
		self.task.clear()
		await self._cancel_tasks(tasks)

	@staticmethod
	async def _cancel_tasks(tasks):
		tasks = [task for task in tasks if task is not None and task is not asyncio.current_task()]
		for task in tasks:
			task.cancel()
		# _delivery_done logs callback failures. Only cancellation of this caller should propagate.
		await asyncio.gather(*tasks, return_exceptions=True)

	def _start_polling(self, key, update, name, version):
		if not self._closed and key not in self.task:
			self.task[key] = asyncio.create_task(update(name, version))

	async def _stop_polling(self, key):
		# A new subscription can start its own poller while cancellation is pending.
		await self._cancel_tasks((self.task.pop(key, None), self._deliveries.get(key)))

	async def _wait_for_notifications(self, keys):
		# Recheck all aliases after each wait. Another delivery may have started.
		while True:
			for key in keys:
				if delivery := self._deliveries.get(key):
					await asyncio.wait((delivery,))
					break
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

	@staticmethod
	async def _deliver(callbacks, args):
		for callback in callbacks:
			await callback(*args)

	def _delivery_done(self, key, task):
		del self._deliveries[key]
		if not task.cancelled() and task.exception() is not None:
			self.logger.error("Failed to notify %s", key, exc_info=task.exception())

	async def _notify(self, keys, subscribers, *args):
		# A poll can commit both an exact version and latest. Each delivery belongs
		# to its subscription, even if the poller that fetched the update stops.
		if len(keys) > 1 and any(self.task.get(k) is asyncio.current_task() for k in keys):
			deliveries = []
			for key in keys:
				if callbacks := subscribers.get(key):
					task = asyncio.create_task(self._deliver(tuple(callbacks), args))
					self._deliveries[key] = task
					task.add_done_callback(partial(self._delivery_done, key))
					deliveries.append(task)
			if deliveries:
				# Cancelling this wait must not propagate to another subscription.
				await asyncio.wait(deliveries)
			return

		# Snapshot both listener lists before the first callback can change either one.
		callbacks = [callback for key in keys for callback in subscribers.get(key, ())]
		ready = asyncio.Event()
		for key in keys:
			self._notifying.setdefault(key, set()).add(ready)
		try:
			await self._deliver(callbacks, args)
		finally:
			for key in keys:
				self._notifying[key].remove(ready)
				if not self._notifying[key]:
					del self._notifying[key]
			ready.set()
