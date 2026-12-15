"""The installer's needle probe (install-system-checks.sh, Flow 971f6aa7 / xreview #394 r1.4).

Run inside a transient unit with a needle check's own sandbox and environment, it proves that mempalace.redact's
patterns load there and do their job, not merely that loading did not raise:

- every configured vault needle (``secret_vault_items``) is loaded: the count of ``vault <label>`` passes is above 0
  and equals the configured count;
- a positive control: a fake AWS access key id built at run time from random characters (never a real value) is
  replaced by ``redact()``.

It writes ``needles=<n> configured=<m> control=<0|1>`` to the marker path it is given, and exits 0 only when all three
hold. Counts and a boolean only: never a label, a value or an error text (the installer sends output to null).
"""
from __future__ import annotations

import secrets
import string
import sys


def fake_aws_key() -> str:
    return "AKIA" + "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(16))


def needle_count(passes) -> int:
    """How many of the passes are vault needles (``vault <label>``; the hash list's ``vault listed`` is not one)."""
    return sum(1 for _combined, kinds in passes for k in kinds if k.startswith("vault ") and k != "vault listed")


def verdict(needles: int, configured: int, control: bool) -> bool:
    return needles > 0 and needles == configured and control


def main(marker: str) -> int:
    from mempalace import redact as R
    from mempalace.config import MempalaceConfig

    configured = len(MempalaceConfig()._file_config.get("secret_vault_items", []) or [])
    needles = needle_count(R.patterns())
    fake = fake_aws_key()
    control = fake not in R.redact(f"probe {fake} end")
    with open(marker, "w", encoding="ascii") as f:
        f.write(f"needles={needles} configured={configured} control={int(control)}\n")
    return 0 if verdict(needles, configured, control) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
