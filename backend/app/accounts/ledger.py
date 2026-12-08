"""Writes billed model calls to the usage ledger, off the request path.

The usage sink (billing.py) queues a row the moment a call finishes; this
writer inserts them in batches every couple of seconds. If the database is
unreachable the rows wait and are retried, up to a cap, so a Neon hiccup
neither slows answers nor loses charges.
"""
import asyncio

MAX_BUFFER = 10_000
BATCH = 200


class LedgerWriter:
    def __init__(self, store, interval_secs: float = 2.0):
        self.store = store
        self.interval = interval_secs
        self.buffer: list[dict] = []
        self._task: asyncio.Task | None = None
        self._stopping = False

    def enqueue(self, row: dict):
        if len(self.buffer) >= MAX_BUFFER:
            print("[ledger] buffer full, dropping the oldest row", flush=True)
            self.buffer.pop(0)
        self.buffer.append(row)

    async def flush(self) -> int:
        written = 0
        while self.buffer:
            batch = self.buffer[:BATCH]
            try:
                await self.store.insert_ledger(batch)
            except Exception as e:
                print(f"[ledger] write failed, will retry: {e}", flush=True)
                break
            del self.buffer[:len(batch)]
            written += len(batch)
        return written

    async def _run(self):
        while not self._stopping:
            await asyncio.sleep(self.interval)
            await self.flush()

    def start(self):
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def stop(self):
        self._stopping = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        await self.flush()
