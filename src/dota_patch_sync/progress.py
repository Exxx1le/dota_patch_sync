"""Publication counters and an opt-in CLI heartbeat for blocking filesystem I/O."""

from threading import Event, Lock, Thread
from time import monotonic


def elapsed(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    return f"{minutes:02}:{seconds:02}"


class Watch:
    """Only the CLI opts in to invoking its thread-safe printer in a second thread."""

    def __init__(self, emit, *, clock=monotonic):
        self.emit = emit
        self.clock = clock
        self.lock = Lock()
        self.wakeup = Event()
        self.closed = False
        self.stage = None
        self.thread = Thread(target=self.run, name="publication-progress")

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        with self.lock:
            self.closed = True
            self.wakeup.set()
        self.thread.join()

    def __call__(self, message):
        self.update(message.rstrip("."), "", "", message)

    def update(self, stage, count, path, message=None):
        with self.lock:
            self.stage, self.count, self.path = stage, count, path
            if message:
                self.since = self.last = self.clock()
                self.wakeup.set()
                self.emit(message)

    def run(self):
        while True:
            with self.lock:
                if self.closed:
                    return
                self.wakeup.clear()
                delay = None
                if self.stage:
                    now = self.clock()
                    if now - self.last >= 15:
                        fields = [self.stage, self.count, self.path, elapsed(now - self.since)]
                        self.emit("Still working: " + " | ".join(filter(None, fields)))
                        self.last = self.clock()
                    delay = max(0, 15 - (self.clock() - self.last))
            self.wakeup.wait(delay)


def track(progress, stage, entries, *, name=str):
    """Yield one unit of work. Advance only when the caller resumes the iterator."""
    if progress is None:
        yield from entries
        return
    total = len(entries)
    if not total:
        progress(f"{stage}: skipped (no files).")
        if isinstance(progress, Watch):
            progress.update(None, "", "")
        return
    started = monotonic()

    def update(done, path):
        count = f"{done}/{total}"
        message = None
        if done % 25 == 0 or done == total:
            percent = 100 if done == total else min(99.9, round(100 * done / total, 1))
            message = f"{stage}: {count} ({percent:g}%) | {elapsed(monotonic() - started)}"
        if isinstance(progress, Watch):
            progress.update(stage, count, path, message)
        elif message:
            progress(message)

    try:
        for done, entry in enumerate(entries):
            update(done, name(entry))
            yield entry
        update(total, "")
    finally:
        if isinstance(progress, Watch):
            progress.update(None, "", "")


def recovery_progress(progress):
    # A broken output stream or library callback must not prevent restoration.
    def emit(message):
        try:
            progress(message)
        except Exception:
            pass

    if isinstance(progress, Watch):
        with progress.lock:
            progress.emit = recovery_progress(progress.emit)
        return progress
    return emit
