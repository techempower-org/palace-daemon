"""Lint (Flow 36345435, Sen 2026-12-12 18:20 and 12-13 22:31): palace code names no Claude model.

The promotional Anthropic credit expired on 2026-12-06; palace LLM work goes to local or Nebius models (the forge
brief-summary / dream-judge chains). This is a REVIEW-TIME LINT, not runtime enforcement: it fails when a file in the
repository spells a Claude model id or a Claude provider route, so a new caller is refused at review instead of failing
(or spending) at run time. The runtime refusal is the forge gateway's: the two former credit keys were blocked on
2026-12-13 (Flow 6f670ffb).

Reopened on purpose, 2026-12-14 (Flow 7971a925; Sen 13:55 and 13:56, JP "we should use them"): a new $500 Console
credit (to 2027-01-06) pays for palace jobs reached ONLY through the gateway's claude-isolated aliases
`claude-palace-haiku`, `claude-palace-sonnet` and `claude-palace-opus` (one model each, federation only, a hard
budget). Those names pass this lint (`claude-` is followed by `palace`, not a family, version or digit), and that is
the point: palace code may name a gateway alias, never a Claude model id or a provider route, so the model, the
credential and the budget stay the gateway's. `test_gateway_aliases_pass` holds that split.

What it scans: every regular file in the repository, whatever its name or suffix (so `.env`, `.env.production` and
extensionless scripts are in), except these, each named with its reason:
  - root `tests/` (fixtures name models on purpose);
  - root `docs/`: prose and captured eval data. `test_excluded_dirs_hold_no_code` holds that every file there is
    `.md` or `.json`, a regular file (no links, FIFOs or sockets), not executable and without a shebang. It does not trace whether something reads a docs file
    at run time;
  - root `scratch/`: never committed, so no review sees it. The same test holds that git tracks nothing there, and fails when git cannot answer;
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
import socket
import stat
import subprocess
import tempfile
import unittest
from unittest import mock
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

    def test_gateway_aliases_pass(self):
        """The palace reaches Claude only by the gateway's claude-palace-* aliases (Flow 7971a925): those pass, and
        the models behind them, named directly, are still refused."""
        for line in ('MODEL = "claude-palace-haiku"', "model: claude-palace-sonnet",
                     "alias='claude-palace-opus'", 'f"claude-palace-{size}"'):
            with self.subTest(line=line):
                self.assertEqual(line_hits(line), [])
        for line in ('MODEL = "claude-haiku-5-5"', "model: anthropic/claude-sonnet-5-5", "alias='claude-opus-5-5'"):
            with self.subTest(line=line):
                self.assertIn("model-id", line_hits(line))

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

    def test_documented_constants(self):
        """The docstring's numbers, as literals, so a changed constant cannot carry its own fixtures along."""
        self.assertEqual(MAX_BYTES, 4194304)  # 4 MiB
        self.assertEqual(NUL_WINDOW, 8192)  # 8 KiB

    def test_default_size_cap(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            line = b'M = "claude-sonnet"\n'
            plant(root, "at_cap.py", line + b"#" * (4194304 - len(line)))
            plant(root, "over_cap.py", line + b"#" * (4194305 - len(line)))
            got = offenders(root)
            self.assertIn("at_cap.py:1:model-id", got)
            self.assertFalse(any(g.startswith("over_cap") for g in got), got)

    def test_boundaries(self):
        """The NUL window, an overridden cap, and symlinks behave as the docstring says."""
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as outside:
            root = Path(d)
            line = b'M = "claude-sonnet"\n'
            plant(root, "at_cap.py", line + b"#" * (64 - len(line)))
            plant(root, "over_cap.py", line + b"#" * (65 - len(line)))
            plant(root, "nul_last_in_window.txt", b"#" * 8191 + b"\0" + line)  # NUL at byte 8192: binary
            plant(root, "nul_after_window.txt", b"#" * 8192 + b"\0\n" + line)  # NUL at byte 8193: text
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

    def test_unreadable_paths_are_offenders(self):
        """Injected failures (deterministic, also as root): a file it cannot read, stat or list is reported."""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            plant(root, "unread.py", "x = 1\n")
            plant(root, "unstat.py", "x = 1\n")
            plant(root, "unlisted/m.py", 'M = "claude-sonnet"\n')
            real_walk, real_read, real_lstat = os.walk, Path.read_bytes, Path.lstat

            def walk(top, onerror=None, **kw):
                for dirpath, dirnames, filenames in real_walk(top, onerror=onerror, **kw):
                    if "unlisted" in dirnames:
                        dirnames.remove("unlisted")
                        onerror(PermissionError(13, "Permission denied", str(Path(top) / "unlisted")))
                    yield dirpath, dirnames, filenames

            def read_bytes(self):
                if self.name == "unread.py":
                    raise PermissionError(13, "Permission denied", str(self))
                return real_read(self)

            def lstat(self):
                if self.name == "unstat.py":
                    raise PermissionError(13, "Permission denied", str(self))
                return real_lstat(self)

            with (
                mock.patch("os.walk", walk),
                mock.patch.object(Path, "read_bytes", read_bytes),
                mock.patch.object(Path, "lstat", lstat),
            ):
                got = sorted(offenders(root))
            self.assertEqual(got, ["unlisted:0:unreadable", "unread.py:0:unreadable", "unstat.py:0:unreadable"])

    def test_unreadable_paths_real_permissions(self):
        """Supplementary integration control with real modes; root reads through mode 000, so it cannot run there."""
        if os.geteuid() == 0:
            self.skipTest("root bypasses mode 000; test_unreadable_paths_are_offenders covers this deterministically")
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            locked = plant(root, "locked.py", "x = 1\n")
            plant(root, "locked_dir/m.py", 'M = "claude-sonnet"\n')
            locked.chmod(0)
            (root / "locked_dir").chmod(0)
            try:
                got = offenders(root)
            finally:
                locked.chmod(0o600)
                (root / "locked_dir").chmod(0o700)
            self.assertIn("locked.py:0:unreadable", got)
            self.assertIn("locked_dir:0:unreadable", got)

    def test_excluded_dirs_hold_no_code(self):
        """docs/ holds only directories and regular non-executable .md/.json files without a shebang (no links,
        FIFOs or sockets); git tracks nothing under scratch/. Fails closed when git cannot answer."""
        for bad in docs_violations(ROOT / "docs", ROOT):
            with self.subTest(path=bad):
                self.fail(bad)
        self.assertEqual(scratch_problems(ROOT), [], "scratch/ must hold nothing git tracks")

    def test_scratch_check_fails_closed(self):
        """A git that fails, or cannot start, is a problem, not a pass; a tracked file is named."""
        fail = subprocess.CompletedProcess(["git"], 128, stdout="", stderr="fatal: not a git repository")
        with mock.patch("subprocess.run", return_value=fail):
            self.assertTrue(scratch_problems(ROOT))
        with mock.patch("subprocess.run", side_effect=FileNotFoundError(2, "No such file", "git")):
            self.assertTrue(scratch_problems(ROOT))
        tracked = subprocess.CompletedProcess(["git"], 0, stdout="scratch/notes.md\n", stderr="")
        with mock.patch("subprocess.run", return_value=tracked):
            self.assertEqual(scratch_problems(ROOT), ["tracked: scratch/notes.md"])
        clean = subprocess.CompletedProcess(["git"], 0, stdout="", stderr="")
        with mock.patch("subprocess.run", return_value=clean):
            self.assertEqual(scratch_problems(ROOT), [])

    def test_docs_check_sees_each_kind(self):
        """Positive control for docs_violations: each bad entry kind is named, a clean tree has none."""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            docs = root / "docs"
            plant(root, "docs/ok.md", "# fine\n")
            plant(root, "docs/evals/ok.json", "{}\n")
            self.assertEqual(docs_violations(docs, root), [])
            plant(root, "docs/job.py", "print(1)\n")
            plant(root, "docs/run.md", "#!/bin/sh\n")
            (plant(root, "docs/exec.md", "# x\n")).chmod(0o755)
            os.symlink(root / "docs/ok.md", docs / "link.md")
            os.symlink(root / "missing", docs / "dangling.md")
            os.symlink(root, docs / "dirlink")
            os.mkfifo(docs / "pipe.md")
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.bind(str(docs / "sock.md"))
                got = docs_violations(docs, root)
            finally:
                sock.close()
            for name in ("job.py", "run.md", "exec.md", "link.md", "dangling.md", "dirlink", "pipe.md", "sock.md"):
                with self.subTest(name=name):
                    self.assertTrue(any(g.startswith(f"docs/{name}:") for g in got), got)

    def test_docs_check_root_kinds(self):
        """The docs root itself must be a real directory: a link to one, a dangling link, a file or a FIFO is named."""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.assertEqual(docs_violations(root / "docs", root), [])  # absent: nothing excluded
            real = root / "elsewhere"
            real.mkdir()
            makers = (
                ("dir-link", lambda p: os.symlink(real, p)),
                ("dangling-link", lambda p: os.symlink(root / "missing", p)),
                ("file", lambda p: p.write_text("x\n")),
                ("fifo", os.mkfifo),
            )
            for kind, make in makers:
                p = root / "docs"
                make(p)
                try:
                    with self.subTest(kind=kind):
                        self.assertEqual(docs_violations(p, root), ["docs: not a real directory"])
                finally:
                    p.unlink()


def scratch_problems(root: Path) -> list[str]:
    """Why scratch/ cannot be left out of the lint: git failing or absent, or files git tracks there."""
    try:
        res = subprocess.run(["git", "-C", str(root), "ls-files", "--", "scratch"], capture_output=True, text=True)
    except OSError as exc:
        return [f"git could not run: {exc}"]
    if res.returncode != 0:
        return [f"git ls-files failed ({res.returncode}): {res.stderr.strip()}"]
    return [f"tracked: {p}" for p in res.stdout.split()]


def docs_violations(docs: Path, root: Path) -> list[str]:
    """Every entry under docs/ that is not a directory or a regular, non-executable .md/.json file without a shebang."""
    out: list[str] = []
    try:
        root_st = os.lstat(docs)
    except FileNotFoundError:
        return out  # no docs/ at all: nothing is excluded
    if not stat.S_ISDIR(root_st.st_mode):  # a link (dangling or not), file, FIFO or socket named docs
        return [f"{docs.relative_to(root)}: not a real directory"]

    def onerror(exc: OSError) -> None:
        out.append(f"{exc.filename}: unreadable")

    for dirpath, dirnames, filenames in os.walk(docs, onerror=onerror):
        for name in sorted(dirnames + filenames):
            p = Path(dirpath) / name
            rel = p.relative_to(root)
            st = os.lstat(p)
            if stat.S_ISDIR(st.st_mode):
                continue
            if stat.S_ISLNK(st.st_mode):
                out.append(f"{rel}: a symlink")
                continue
            if not stat.S_ISREG(st.st_mode):
                out.append(f"{rel}: not a regular file")
                continue
            if p.suffix not in DOCS_SUFFIXES:
                out.append(f"{rel}: suffix {p.suffix or '(none)'}")
            if st.st_mode & 0o111:
                out.append(f"{rel}: executable")
            with open(p, "rb") as fh:
                if fh.read(2) == b"#!":
                    out.append(f"{rel}: a shebang")
    return out


if __name__ == "__main__":
    unittest.main()
