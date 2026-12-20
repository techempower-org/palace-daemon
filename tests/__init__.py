
# Many tests read a spawned mine's target from a fixed argv position. In
# production main._low_priority prefixes that argv with ionice/nice; it is
# off for the suite, and tests/test_mine_low_priority.py turns it on itself.
import os as _os

_os.environ.setdefault("PALACE_MINE_LOW_PRIORITY", "0")

# The mining disk floor reads the test host's real free space; off for the
# suite, and tests/test_mine_disk_floor.py turns it on itself.
_os.environ.setdefault("PALACE_MINE_MIN_FREE_GB", "0")

# The mining memory floor reads the test host's real MemAvailable; off for the
# suite, and tests/test_mine_memory_floor.py turns it on itself. Set, not
# setdefault: a floor exported by the caller's shell must not make the suite
# depend on how much memory the test host has free.
_os.environ["PALACE_MINE_MIN_AVAIL_GB"] = "0"

# The re-mine debounce reads wall-clock mine times; off for the suite, and
# tests/test_drain_remine_debounce.py turns it on itself.
_os.environ.setdefault("PALACE_MINE_MIN_INTERVAL_S", "0")
