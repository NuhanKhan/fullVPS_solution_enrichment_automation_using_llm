"""The PaddleOCR-VL worker pool. This is the only file that may import Paddle.

Each worker is its own process with its own pipeline, because a pipeline holds about 4 GB of GPU
memory and takes about a minute to start. Workers start once and stay up; a worker that dies is
started again and the request it was holding fails with an error instead of hanging.
"""

import logging
import multiprocessing
import os
import queue
import tempfile
import threading
import time

VLM_BACKEND = "vllm-server"
VLM_MAX_CONCURRENCY = 64
START_TIMEOUT = 180  # seconds for a worker to build its pipeline
READ_TIMEOUT = 3600  # seconds a request may wait for its pages
ALIVE_CHECK_SECONDS = 5  # how often a waiting request checks that its worker still lives
WATCH_SECONDS = 10  # how often the watcher starts a dead worker again


def _read_one(pipe, path: str) -> list[str]:
    """One result per page, as the measured reading loop gives them."""

    pages = []
    for result in pipe.predict(path, use_queues=True):
        markdown = result.markdown
        if isinstance(markdown, dict):
            pages.append(markdown.get("markdown_texts", "") or "")
        else:
            pages.append(str(markdown))
    return pages


def _worker(index: int, vlm_urls: list[str], tasks, results, ready) -> None:
    url = vlm_urls[index % len(vlm_urls)]
    try:
        # Imported here, not at the top: the parent process must not hold a GPU pipeline, and the
        # project's own Python has no Paddle at all.
        from paddleocr import PaddleOCRVL

        pipe = PaddleOCRVL(
            vl_rec_backend=VLM_BACKEND,
            vl_rec_server_url=url,
            vl_rec_max_concurrency=VLM_MAX_CONCURRENCY,
        )
    except Exception as exc:
        results.put((None, f"worker {index}: could not start: {exc}"))
        return

    ready.set()
    while True:
        pdf_bytes = tasks.get()
        if pdf_bytes is None:
            return
        path = None
        try:
            handle, path = tempfile.mkstemp(suffix=".pdf")
            with os.fdopen(handle, "wb") as file:
                file.write(pdf_bytes)
            results.put((_read_one(pipe, path), None))
        except Exception as exc:
            results.put((None, f"worker {index}: read failed: {exc}"))
        finally:
            if path:
                try:
                    os.remove(path)
                except OSError:
                    logging.warning(f"worker {index}: could not remove its temporary PDF")


class WorkerPool:
    """N worker processes, each reading from one of the vLLM servers in turn.

    The target is a parameter so a test can pass a fake worker (it must be importable for spawn).
    A dead worker is started again by the watcher, and a request that finds its worker dead starts
    it again and then serves the request instead of failing it.
    """

    def __init__(self, vlm_urls: list[str], workers: int, target=None):
        if not vlm_urls:
            raise ValueError("worker: no vllm urls given")
        self.vlm_urls = list(vlm_urls)
        self.workers = workers
        self.target = target or _worker
        self.error = "starting"
        self.context = multiprocessing.get_context("spawn")
        self._free = queue.Queue()
        self._lock = threading.Lock()
        self._tasks = {}
        self._results = {}
        self._events = {}
        self._processes = {}
        self._closed = threading.Event()
        for index in range(workers):
            with self._lock:
                self._spawn(index)
            self._free.put(index)
        self._watcher = threading.Thread(target=self._watch, name="ocr-worker-watch", daemon=True)
        self._watcher.start()

    def _spawn(self, index: int) -> None:
        tasks = self.context.Queue()
        results = self.context.Queue()
        ready = self.context.Event()
        process = self.context.Process(
            target=self.target, args=(index, self.vlm_urls, tasks, results, ready), daemon=True,
        )
        process.start()
        self._tasks[index] = tasks
        self._results[index] = results
        self._events[index] = ready
        self._processes[index] = process

    def _watch(self) -> None:
        while not self._closed.wait(WATCH_SECONDS):
            with self._lock:
                if self._closed.is_set():
                    return
                for index, process in self._processes.items():
                    if not process.is_alive():
                        logging.warning(f"worker {index} died while idle, starting it again")
                        self._spawn(index)

    def ready(self) -> bool:
        with self._lock:
            for index, process in self._processes.items():
                if not process.is_alive() or not self._events[index].is_set():
                    self.error = f"worker {index} is not ready"
                    return False
        self.error = ""
        return True

    def read(self, pdf_bytes: bytes) -> tuple[list[str] | None, str | None]:
        try:
            index = self._free.get(timeout=READ_TIMEOUT)
        except queue.Empty:
            return (None, "worker: no free reader")
        try:
            with self._lock:
                if self._closed.is_set():
                    return (None, "worker: pool is closed")
                if not self._processes[index].is_alive():
                    logging.warning(f"worker {index} died, starting it again for this request")
                    self._spawn(index)
                process = self._processes[index]
                event = self._events[index]
                tasks = self._tasks[index]
                results = self._results[index]
            if not event.wait(START_TIMEOUT):
                return (None, f"worker {index}: not ready after {START_TIMEOUT} s")
            tasks.put(pdf_bytes)
            deadline = time.monotonic() + READ_TIMEOUT
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return (None, f"worker {index}: no answer after {READ_TIMEOUT} s")
                try:
                    pages, error = results.get(
                        timeout=min(ALIVE_CHECK_SECONDS, remaining)
                    )
                except queue.Empty:
                    # A worker killed mid-read (OOM, for one) leaves its request waiting forever.
                    # The wait is cut short here and the dead worker is started again for the next one.
                    if process.is_alive():
                        continue
                    with self._lock:
                        if self._processes[index] is process and not process.is_alive():
                            self._spawn(index)
                    return (None, f"worker {index}: died and was restarted")
                return (pages, error)
        finally:
            self._free.put(index)

    def close(self) -> None:
        self._closed.set()
        with self._lock:
            tasks_list = list(self._tasks.values())
            processes = list(self._processes.values())
        for tasks in tasks_list:
            tasks.put(None)
        for process in processes:
            process.join(timeout=5)
            if process.is_alive():
                # A worker still building its pipeline never reads the stop message.
                process.terminate()
                process.join(timeout=5)


def build_reader(vlm_urls: list[str], workers: int) -> WorkerPool:
    return WorkerPool(vlm_urls, workers)
