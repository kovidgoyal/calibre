#!/usr/bin/env python
# License: GPL v3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

from collections import Counter
from queue import Empty, Queue, ShutDown
from threading import Condition, Thread


class SaveWorker[Request](Thread):
    """
    Save data for books in a background thread. Requests that are queued for the
    same book are combined into one.
    """

    def __init__(self, name: str) -> None:
        Thread.__init__(self, name=name)
        self.daemon = True
        self.queue: Queue[Request] = Queue()
        # Number of requests not yet written, per book
        self.unsaved: Counter[str] = Counter()
        self.unsaved_changed = Condition()

    def key_for(self, req: Request) -> str:
        "Identifies the book the request is for"
        raise NotImplementedError

    def combine(self, previous: Request, req: Request) -> Request:
        "Return the request to use when req is queued after previous for the same book"
        return req

    def write(self, req: Request) -> None:
        raise NotImplementedError

    def put(self, req: Request) -> None:
        with self.unsaved_changed:
            self.unsaved[self.key_for(req)] += 1
        self.queue.put(req)

    def shutdown(self) -> None:
        self.queue.shutdown(immediate=False)
        self.join()

    def wait_until_saved(self, key: str) -> None:
        "Block until all queued saves for the specified book have been written"
        with self.unsaved_changed:
            self.unsaved_changed.wait_for(lambda: not self.unsaved[key])

    def run(self) -> None:
        while True:
            pending: dict[str, Request] = {}
            num_requests: Counter[str] = Counter()
            try:
                req = self.queue.get()
            except ShutDown:
                break
            while True:
                key = self.key_for(req)
                num_requests[key] += 1
                # pop() so that books are written in the order of their latest save
                if (previous := pending.pop(key, None)) is not None:
                    req = self.combine(previous, req)
                pending[key] = req
                try:
                    req = self.queue.get_nowait()
                except Empty, ShutDown:
                    break
            for key, req in pending.items():
                try:
                    self.write(req)
                except Exception:
                    import traceback

                    traceback.print_exc()
                with self.unsaved_changed:
                    self.unsaved[key] -= num_requests[key]
                    self.unsaved_changed.notify_all()
