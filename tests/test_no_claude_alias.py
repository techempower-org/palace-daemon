"""Guard (Flow 36345435, Sen 2026-12-12 18:20 and 12-13 22:31): no palace code calls Claude through the forge gateway.

The promotional Anthropic credit expired on 2026-12-06 and the gateway serves no claude-* alias; palace work goes to
local or Nebius models (the brief-summary / dream-judge chains). This test fails on any source file outside tests/
that names a Claude model or alias as a string ("claude-sonnet", "anthropic/claude-opus-5-5", ...), so a new caller
is refused at review instead of failing (or spending) at run time. Prose that merely mentions Claude (comments,
docstrings without quotes around a model id) is not a model string and is not matched.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SUFFIXES = {".py", ".sh", ".service", ".timer", ".yaml", ".yml", ".toml", ".json", ".env", ".txt"}
SKIP_DIRS = {".git", "tests", "scratch", "__pycache__", ".venv", "venv", "node_modules", "docs"}
# a quoted model id: optional provider prefix, then claude-<anything model-shaped>
# a model family or a numbered model, so the harness name "claude-code" (an agent id, not a model) is not matched
CLAUDE_MODEL = re.compile(
    r"""["'](?:anthropic/|bedrock/[\w.:-]*anthropic\.|vertex_ai/)?"""
    r"""claude-(?:sonnet|opus|haiku|instant|[0-9])[A-Za-z0-9.:@-]*["']"""
)


def offenders(root: Path = ROOT) -> list[str]:
    out = []
    for p in root.rglob("*"):
        if not p.is_file() or p.suffix not in SUFFIXES:
            continue
        rel = p.relative_to(root)
        if rel.parts and rel.parts[0] in SKIP_DIRS or any(part in SKIP_DIRS for part in rel.parts[:-1]):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if CLAUDE_MODEL.search(line):
                out.append(f"{rel}:{n}")
    return out


class NoClaudeAlias(unittest.TestCase):
    def test_no_source_names_a_claude_model(self):
        self.assertEqual(offenders(), [], "palace code must not call a Claude model through the gateway")

    def test_the_guard_sees_a_quoted_claude_model(self):
        """Positive control: a planted file with each form is found, and prose without a quoted id is not."""
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "clients").mkdir()
            (root / "clients" / "a.py").write_text('MODEL = "claude-sonnet"\n')
            (root / "clients" / "b.sh").write_text("model='anthropic/claude-opus-5-5'\n")
            (root / "c.yaml").write_text('model: "bedrock/us.anthropic.claude-haiku-5-5"\n')
            (root / "d.py").write_text("# Claude Code writes these transcripts; claude-sonnet is mentioned in prose\n")
            (root / "e.py").write_text('HARNESS = "claude-code"\nOLD = "claude-3-5-haiku-latest"\n')
            (root / "tests").mkdir()
            (root / "tests" / "t.py").write_text('MODEL = "claude-sonnet"\n')
            self.assertEqual(sorted(offenders(root)), ["c.yaml:1", "clients/a.py:1", "clients/b.sh:1", "e.py:2"])


if __name__ == "__main__":
    unittest.main()
