"""Temporary image work owned and joined by one QQ input preparation.

Traversal still owns admission/order/budgets. No global executor, durable queue,
or independent lifecycle lives here; the original surface cancels actual I/O.
"""
from contextlib import contextmanager
from contextvars import copy_context
import threading
import time


class ReferenceImageBatch:
    def __init__(self):
        self.collecting = False
        self._jobs = []
        self._after = []
        self.observations = []

    @contextmanager
    def scope(self):
        if self.collecting:
            yield
            return
        self.collecting = True
        try:
            yield
            self._resolve()
        finally:
            self._jobs.clear()
            self._after.clear()
            self.collecting = False

    def map_into(self, output, work, arguments):
        slots = [None] * len(arguments)
        for index, argument in enumerate(arguments):
            self._jobs.append((copy_context(), work, argument, slots, index))
        self.after(lambda: output.extend(slots))

    def after(self, callback):
        self._after.append(callback)

    def _resolve(self):
        started = time.monotonic()
        # This bounds threads for this input, never the number of admitted
        # images. Independent inputs each own their workers and never queue
        # behind another input's model/network calls.
        worker_count = min(32, len(self._jobs))
        next_job = active = peak = 0
        errors = []
        lock = threading.Lock()

        def worker():
            nonlocal next_job, active, peak
            while True:
                with lock:
                    if next_job == len(self._jobs):
                        return
                    context, work, argument, slots, index = self._jobs[next_job]
                    next_job += 1
                    active += 1
                    peak = max(peak, active)
                try:
                    slots[index] = context.run(work, argument)
                except BaseException as exc:
                    with lock:
                        errors.append(exc)
                finally:
                    with lock:
                        active -= 1

        threads = []
        try:
            for index in range(worker_count):
                thread = threading.Thread(target=worker,
                    name=f"qq-reference-image-{index}", daemon=False)
                thread.start()
                threads.append(thread)
        finally:
            # Also drain workers if thread creation or a provider fails. This
            # input cannot finish or surrender ownership with work left alive.
            for thread in threads:
                thread.join()
            self.observations.append({"images": len(self._jobs), "workers": len(threads),
                "peak_active": peak, "elapsed_ms": round((time.monotonic() - started) * 1000, 3)})
        if errors:
            raise errors[0]
        for callback in self._after:
            callback()
