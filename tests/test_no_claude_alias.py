"""Lint (Flow 36345435, Sen 2026-12-12 18:20 and 12-13 22:31): palace code names no Claude model.

The promotional Anthropic credit expired on 2026-12-06; palace LLM work goes to local or Nebius models (the forge
brief-summary / dream-judge chains). This is a REVIEW-TIME LINT, not runtime enforcement: it fails when a file in the
repository spells a Claude model id or a Claude provider route, so a new caller is refused at review instead of failing
(or spending) at run time. The runtime refusal is the forge gateway's: its LiteLLM serves no claude-* alias, and the
two former credit keys were blocked on 2026-12-13 (Flow 6f670ffb).

What it scans: every regular file in the repository, whatever its name or suffix (so `.env`, `.env.production` and
extensionless scripts are in), except these, each named with its reason:
  - root `tests/` (fixtures name models on purpose);
  - root `docs/`: prose and captured eval data. `test_excluded_dirs_hold_no_code` holds that every file there is
    `.md` or `.json`, not executable and without a shebang. It does not trace whether something reads a docs file
    at run time;
  - root `scratch/`: never committed, so no review sees it. The same test holds that git tracks nothing there;
  - at any depth: VCS, cache and dependency trees (`.git`, `__pycache__`, venvs, `node_modules`, tool caches);
  - symlinks, to files or to directories: not followed. A link to a file inside the repo is scanned at its target's
    own path; a link that leaves the repo is not palace code;
  - binary files (a NUL byte in the first 8 KiB) and files over 4 MiB.
A file or directory it cannot read is not skipped silently: it is reported as an offender (`<path>:0:unreadable`).
What it matches, case-insensitively, anywhere on a line (quoted or not, code or comment):
  - a model id: `claude-` followed by a family (sonnet, opus, haiku, instant), `v<digit>` or a digit;
  - a provider route: `anthropic/`, `anthropic.claude`, `bedrock/`, `vertex_ai/`;
  - a built id: `claude-` directly followed by a quote, `{`, `+` or `$` (f-strings, concatenation, shell expansion);
  - the escaped hyphen `claude\\u002d`.
A line carrying the marker `claude-alias-ok` is exempt, for a deliberate mention in source.
Known limits (by construction of a lexical lint): an id split elsewhere (`"claude" + "-sonnet"`), or one read at run
time from the environment, a remote config or a request body. Those reach the gateway, which refuses them.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXCLUDE_TOP = {"tests", "docs", "scratch"}
EXCLUDE_ANY = {".git", "__pycache__", ".venv", "venv", "node_modules", ".mypy_cache", ".ruff_cache", ".pytest_cache"}
MAX_BYTES = 4 * 1024 * 1024
NUL_WINDOW = 8192
OK_MARK = "claude-alias-ok"
PATTERNS = (
    ("model-id", re.compile(r"claude-(?:sonnet|opus|haiku|instant|v[0-9]|[0-9])", re.I)),
    ("provider-route", re.compile(r"anthropic/|anthropic\.claude|bedrock/|vertex_ai/", re.I)),
    ("built-id", re.compile(r"claude-[\"'{+$]", re.I)),
    ("escaped-id", re.compile(r"claude\\u002d", re.I)),
)
DOCS_SUFFIXES = {".md", ".json"}


def line_hits(line: str) -> list[str]:
    if OK_MARK in line:
        return []
    return [kind for kind, rx in PATTERNS if rx.search(line)]


def scanned_files(root: Path, max_bytes: int, errors: list[str]):
    """Yield the regular files the lint reads; a path it cannot stat or list goes to `errors`."""

    def onerror(exc: OSError) -> None:
        errors.append(str(Path(exc.filename).relative_to(root)) if exc.filename else repr(exc))

    for dirpath, dirnames, filenames in os.walk(root, onerror=onerror):  # followlinks=False: dir links not walked
        here = Path(dirpath)
        top = here == root
        dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDE_ANY and not (top and d in EXCLUDE_TOP))
        for name in sorted(filenames):
            p = here / name
            try:
                st = p.lstat()
            except OSError:
                errors.append(str(p.relative_to(root)))
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
                continue
            yield p


def offenders(root: Path = ROOT, max_bytes: int = MAX_BYTES) -> list[str]:
    out: list[str] = []
    errors: list[str] = []
    for p in scanned_files(root, max_bytes, errors):
        try:
            data = p.read_bytes()
        except OSError:
            errors.append(str(p.relative_to(root)))
            continue
        if b"\0" in data[:NUL_WINDOW]:
            continue
        for n, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
            for kind in line_hits(line):
                out.append(f"{p.relative_to(root)}:{n}:{kind}")
    return out + [f"{e}:0:unreadable" for e in errors]


def plant(root: Path, rel: str, text: str | bytes) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        p.write_bytes(text)
    else:
        p.write_text(text)
    return p


class NoClaudeAlias(unittest.TestCase):
    def test_no_file_names_a_claude_model(self):
        self.assertEqual(offenders(), [], "palace code must not name a Claude model or provider route")

    def test_matcher_table(self):
        hit = {
            '"claude-sonnet"': "model-id",
            "model: claude-sonnet": "model-id",  # unquoted YAML
            "model='anthropic/claude-opus-5-5'": "model-id",
            '"bedrock/us.anthropic.claude-haiku-5-5"': "model-id",
            '"vertex_ai/claude-sonnet-4@20250514"': "model-id",
            '"anthropic.claude-v2"': "model-id",  # direct Bedrock SDK ids
            '"us.anthropic.claude-3-5-sonnet-20241022-v2:0"': "model-id",
            'f"claude-sonnet-{version}"': "model-id",
            '"${MODEL:-claude-sonnet}"': "model-id",
            '"claude-sonnet\'': "model-id",  # mismatched quotes
            "# claude-sonnet in a comment": "model-id",
            '"https://example.org/claude-sonnet"': "model-id",
            "CLAUDE-SONNET": "model-id",
            # each provider route on its own, with no model id on the line
            'f"anthropic/{model_name}"': "provider-route",
            "m = PREFIX + 'anthropic.claude' + rest": "provider-route",
            '"bedrock/" + name': "provider-route",
            'f"vertex_ai/{name}"': "provider-route",
            '"claude-" + "sonnet"': "built-id",
            'f"claude-{family}"': "built-id",
            'm="claude-$FAMILY"': "built-id",
            "m = 'claude-' + family": "built-id",
            '"claude\\u002dsonnet"': "escaped-id",
        }
        for line, kind in hit.items():
            with self.subTest(line=line):
                self.assertIn(kind, line_hits(line))
        miss = [
            'HARNESS = "claude-code"',
            "# Claude Code writes these transcripts",
            "see https://docs.anthropic.com/en/api",
            "claude-code-switcher",
            '"claude"',
            'MODEL = "claude-sonnet"  # claude-alias-ok: a fixture for the guard',
        ]
        for line in miss:
            with self.subTest(line=line):
                self.assertEqual(line_hits(line), [])

    def test_traversal(self):
        """Positive control on a planted tree: what is scanned is found, what is excluded is not."""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            plant(root, ".env", "MODEL=claude-sonnet\n")
            plant(root, ".env.production", "MODEL=claude-opus-5-5\n")
            plant(root, "bin/run", "#!/bin/sh\nexec llm -m claude-haiku-5-5\n")
            plant(root, "c.yaml", "model: claude-sonnet\n")
            plant(root, "clients/docs/x.py", 'M = "claude-sonnet"\n')  # docs/ excluded only at the root
            plant(root, "clients/tests/x.py", 'M = "claude-sonnet"\n')
            plant(root, "tests/t.py", 'M = "claude-sonnet"\n')
            plant(root, "docs/d.md", "claude-sonnet\n")
            plant(root, "scratch/s.md", "claude-sonnet\n")
            plant(root, "clients/.venv/lib/m.py", 'M = "claude-sonnet"\n')
            plant(root, "ok.py", 'M = "claude-sonnet"  # claude-alias-ok\nN = "claude-code"\n')
            self.assertEqual(
                sorted(offenders(root)),
                [
                    ".env.production:1:model-id",
                    ".env:1:model-id",
                    "bin/run:2:model-id",
                    "c.yaml:1:model-id",
                    "clients/docs/x.py:1:model-id",
                    "clients/tests/x.py:1:model-id",
                ],
            )

    def test_boundaries(self):
        """The size cutoff, the NUL window, symlinks and unreadable paths behave as the docstring says."""
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as outside:
            root = Path(d)
            line = b'M = "claude-sonnet"\n'
            plant(root, "at_cap.py", line + b"#" * (64 - len(line)))  # exactly 64 bytes: scanned
            plant(root, "over_cap.py", line + b"#" * (65 - len(line)))  # 65 bytes: skipped
            plant(root, "nul_last_in_window.txt", b"#" * (NUL_WINDOW - 1) + b"\0" + line)  # binary: skipped
            plant(root, "nul_after_window.txt", b"#" * NUL_WINDOW + b"\0\n" + line)  # text: scanned
            ext = plant(Path(outside), "ext.py", line.decode())
            os.symlink(ext, root / "link_out.py")  # a file link that leaves the repo: not followed
            os.symlink(Path(outside), root / "dirlink")  # a directory link: not walked
            target = plant(root, "real/inner.py", line.decode())
            os.symlink(target, root / "link_in.py")  # a file link inside the repo: scanned once, at real/inner.py
            got = sorted(offenders(root))
            self.assertIn("real/inner.py:1:model-id", got)
            self.assertFalse(any(g.startswith(("link_in", "link_out")) for g in got), got)
            self.assertFalse(any(g.startswith("dirlink") for g in got), got)
            self.assertFalse(any(g.startswith("nul_last_in_window") for g in got), got)
            self.assertIn("nul_after_window.txt:2:model-id", got)
            capped = sorted(offenders(root, max_bytes=64))
            self.assertIn("at_cap.py:1:model-id", capped)
            self.assertFalse(any(g.startswith("over_cap") for g in capped), capped)
            if os.geteuid() != 0:  # root reads through a 000 mode, so the control would be blind
                locked = plant(root, "locked.py", "x = 1\n")
                locked_dir = root / "locked_dir"
                locked_dir.mkdir()
                plant(root, "locked_dir/m.py", line.decode())
                locked.chmod(0)
                locked_dir.chmod(0)
                try:
                    got = offenders(root)
                finally:
                    locked.chmod(0o600)
                    locked_dir.chmod(0o700)
                self.assertIn("locked.py:0:unreadable", got)
                self.assertIn("locked_dir:0:unreadable", got)

    def test_excluded_dirs_hold_no_code(self):
        """docs/ holds only non-executable .md/.json without a shebang; git tracks nothing under scratch/."""
        docs = ROOT / "docs"
        for p in sorted(docs.rglob("*")) if docs.is_dir() else ():
            if not p.is_file():
                continue
            rel = str(p.relative_to(ROOT))
            with self.subTest(path=rel):
                self.assertIn(p.suffix, DOCS_SUFFIXES, "a non-docs file under docs/, which the lint skips")
                self.assertFalse(p.lstat().st_mode & 0o111, "an executable under docs/")
                with p.open("rb") as fh:
                    self.assertNotEqual(fh.read(2), b"#!", "a script under docs/")
        try:
            tracked = subprocess.run(
                ["git", "-C", str(ROOT), "ls-files", "--", "scratch"], capture_output=True, text=True, check=True
            ).stdout.split()
        except (OSError, subprocess.CalledProcessError) as exc:
            self.skipTest(f"git unavailable here: {exc}")
        self.assertEqual(tracked, [], "a committed file under scratch/, which the lint skips")


if __name__ == "__main__":
    unittest.main()
