"""Opt-in bounded write timings for local contention tests. No SQL, IDs or paths."""
import os
import tempfile
from threading import Lock


class WriteSamples:
    def __init__(self):
        self.lock = Lock()
        self.stream = None
        self.remaining = 20000 if os.getenv("PVI_BROWSE_TIMINGS") == "1" else 0

    def record(self, wall, start, connected, acquired, ready, done):
        # Called after COMMIT. The diagnostic sink must not affect its outcome.
        if not self.remaining:
            return
        with self.lock:
            if not self.remaining:
                return
            try:
                if self.stream is None:
                    self.stream = tempfile.NamedTemporaryFile(
                        mode="w", prefix="pvi-write-ms-", suffix=".csv", delete=False, encoding="ascii"
                    )
                self.stream.write(f"{wall:.6f},{1000*(connected-start):.2f},{1000*(acquired-connected):.2f},"
                                  f"{1000*(ready-acquired):.2f},{1000*(done-ready):.2f}\n")
                self.remaining -= 1
                if not self.remaining:
                    self.stream.close()
            except (OSError, ValueError):
                self.remaining = 0


samples = WriteSamples()
