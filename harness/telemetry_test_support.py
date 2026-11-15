"""Keep the harness out of the user's live MemCore store and telemetry."""
import os
import tempfile

_TEST_DATA = tempfile.TemporaryDirectory(prefix="memcore-harness-telemetry-")
os.environ["MEMCORE_DATA_DIR"] = _TEST_DATA.name
# Any default client or store built in this process lands here, not in ~/.memcore.
os.environ.setdefault("MEMCORE_DB_PATH", os.path.join(_TEST_DATA.name, "memory.db"))
