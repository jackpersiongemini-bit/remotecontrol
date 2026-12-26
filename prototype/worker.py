"""A small priority queue and one physical I/O thread per instrument."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from itertools import count


class CommandCancelled(RuntimeError):
    """The operation was superseded before it could be sent to the device."""


class InstrumentWorker:
    def __init__(self):
        self._queue = asyncio.PriorityQueue()
        self._counter = count()
        self._executor = ThreadPoolExecutor(max_workers=1)
        self._runner = None
        self._closed = False

    async def call(self, operation, *args, priority: int = 10):
        if self._closed:
            raise RuntimeError("Instrument worker is closed")
        loop = asyncio.get_running_loop()
        if self._runner is None:
            self._runner = asyncio.create_task(self._run())
        result = loop.create_future()
        self._queue.put_nowait((priority, next(self._counter), operation, args, result))
        # Cancelling this await cancels the future, not an already running VISA call.
        # The worker still waits for physical I/O before taking the next item.
        return await result

    def cancel_pending(self):
        """Cancel queued operations. An operation already in I/O cannot be interrupted."""
        while not self._queue.empty():
            _, _, _, _, result = self._queue.get_nowait()
            if not result.done():
                result.set_exception(CommandCancelled("Queued operation cancelled"))
            self._queue.task_done()

    async def _run(self):
        loop = asyncio.get_running_loop()
        while True:
            _, _, operation, args, result = await self._queue.get()
            try:
                if operation is None:
                    if not result.done():
                        result.set_result(None)
                    return
                if result.cancelled():
                    continue
                try:
                    value = await loop.run_in_executor(self._executor, operation, *args)
                except Exception as exc:
                    if not result.done():
                        result.set_exception(exc)
                else:
                    if not result.done():
                        result.set_result(value)
            finally:
                self._queue.task_done()

    async def close(self, physical_close):
        if self._closed:
            return
        self._closed = True
        self.cancel_pending()
        loop = asyncio.get_running_loop()
        if self._runner is None:
            self._runner = asyncio.create_task(self._run())
        result = loop.create_future()
        # A close cannot jump ahead of an active request, but pending work is discarded.
        self._queue.put_nowait((0, next(self._counter), physical_close, (), result))
        try:
            await result
        finally:
            end = loop.create_future()
            self._queue.put_nowait((0, next(self._counter), None, (), end))
            await end
            await self._runner
            self._executor.shutdown(wait=True)
