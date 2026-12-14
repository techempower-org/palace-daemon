"""Lint (Flow 36345435, Sen 2026-12-12 18:20 and 12-13 22:31): palace code names no Claude model.

The promotional Anthropic credit expired on 2026-12-06; palace LLM work goes to local or Nebius models (the forge
brief-summary / dream-judge chains). This is a REVIEW-TIME LINT, not runtime enforcement: it fails when a file in the
repository spells a Claude model id or a Claude provider route, so a new caller is refused at review instead of failing
(or spending) at run time. The runtime refusal is the forge gateway's: its LiteLLM serves no claude-* alias, and the
two former credit keys were blocked on 2026-12-13 (Flow 6f670ffb).

What it scans: every text file in the repository, whatever its name or suffix (so `.env`, `.env.production` and
extensionless scripts are in), except these, each named with its reason:
  - root `tests/` (fixtures name models on purpose), root `docs/` (prose and captured eval data, never run or
    deployed; `test_excluded_dirs_are_not_runtime` holds that), root `scratch/` (gitignored working notes);
  - at any depth: VCS, cache and dependency trees (`.git`, `__pycache__`, venvs, `node_modules`);
  - binary files (a NUL byte in the first 8 KiB) and files over 4 MiB.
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
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXCLUDE_TOP = {"tests", "docs", "scratch"}
EXCLUDE_ANY = {".git", "__pycache__", ".venv", "venv", "node_modules", ".mypy_cache", ".ruff_cache", ".pytest_cache"}
MAX_BYTES = 4 * 1024 * 1024
OK_MARK = "claude-alias-ok"
PATTERNS = (
    ("model-id", re.compile(r"claude-(?:sonnet|opus|haiku|instant|v[0-9]|[0-9])", re.I)),
    ("provider-route", re.compile(r"anthropic/|anthropic\.claude|bedrock/|vertex_ai/", re.I)),
    ("built-id", re.compile(r"claude-[\"'{+$]", re.I)),
    ("escaped-id", re.compile(r"claude\\u002d", re.I)),
)


def line_hits(line: str) -> list[str]:
    if OK_MARK in line:
        return []
    return [kind for kind, rx in PATTERNS if rx.search(line)]


def scanned_files(root: Path = ROOT):
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        top = here == root
        dirnames[:] = sorted(
            d for d in dirnames if d not in EXCLUDE_ANY and not (top and d in EXCLUDE_TOP)
        )
        for name in sorted(filenames):
            p = here / name
            try:
                st = p.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_BYTES:
                continue
            yield p


def offenders(root: Path = ROOT) -> list[str]:
    out = []
    for p in scanned_files(root):
        try:
            data = p.read_bytes()
        except OSError:
            continue
        if b"\0" in data[:8192]:
            continue
        for n, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
            for kind in line_hits(line):
                out.append(f"{p.relative_to(root)}:{n}:{kind}")
    return out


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
            'f"anthropic/{model_name}"': "provider-route",
            '"bedrock/" + name': "provider-route",
            '"claude-" + "sonnet"': "built-id",
            'f"claude-{family}"': "built-id",
            'm="claude-$FAMILY"': "built-id",
            '"claude\\u002dsonnet"': "escaped-id",
            "CLAUDE-SONNET": "model-id",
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

            def plant(rel: str, text: str | bytes) -> None:
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                (p.write_bytes if isinstance(text, bytes) else p.write_text)(text)

            plant(".env", "MODEL=claude-sonnet\n")
            plant(".env.production", "MODEL=claude-opus-5-5\n")
            plant("bin/run", "#!/bin/sh\nexec llm -m claude-haiku-5-5\n")
            plant("c.yaml", "model: claude-sonnet\n")
            plant("clients/docs/x.py", 'M = "claude-sonnet"\n')  # docs/ excluded only at the root
            plant("clients/tests/x.py", 'M = "claude-sonnet"\n')
            plant("tests/t.py", 'M = "claude-sonnet"\n')
            plant("docs/d.md", "claude-sonnet\n")
            plant("scratch/s.md", "claude-sonnet\n")
            plant("clients/.venv/lib/m.py", 'M = "claude-sonnet"\n')
            plant("bin/blob", b"\0claude-sonnet\n")
            plant("ok.py", 'M = "claude-sonnet"  # claude-alias-ok\nN = "claude-code"\n')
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

    def test_excluded_dirs_are_not_runtime(self):
        """docs/ and scratch/ may stay out of the lint only while nothing runs or deploys from them."""
        for top in ("docs", "scratch"):
            for p in (ROOT / top).rglob("*") if (ROOT / top).is_dir() else ():
                if p.is_file() and not p.is_symlink():
                    with self.subTest(path=str(p.relative_to(ROOT))):
                        self.assertFalse(p.stat().st_mode & 0o111, "an executable under an unlinted dir")
        deploy = [ROOT / "palace-daemon.service", ROOT / "docker-compose.yml", ROOT / "Dockerfile"]
        deploy += sorted((ROOT / "scripts").rglob("*.service")) + sorted((ROOT / "scripts").rglob("*.timer"))
        ref = re.compile(r"(?<![\w.-])(?:docs|scratch)/")
        for p in deploy:
            if not p.is_file():
                continue
            for n, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                s = line.strip()
                if s.startswith("#") or s.startswith("Documentation="):
                    continue
                with self.subTest(path=f"{p.relative_to(ROOT)}:{n}"):
                    self.assertIsNone(ref.search(line), "a deployed file runs from an unlinted dir")


if __name__ == "__main__":
    unittest.main()
