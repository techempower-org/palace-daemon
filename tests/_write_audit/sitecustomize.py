"""Test-only: record every write-class event of this interpreter (and of every Python child that inherits PYTHONPATH),
as it happens, so a write that is undone before the process ends (a file made and removed) is still seen.

Loaded by ``tests/test_dry_run_routes.py`` through ``PYTHONPATH`` when it runs the real miner for a preview
(palace-daemon#418 WARN, Flow 2890e52f: the before/after snapshots see the final state only). Writes one line per
event to the file named by ``MINE_WRITE_AUDIT_LOG`` (opened before the hook is installed, so the log's own writes
raise no event): ``<event>\t<detail>``. A line not written whole (a failed or short write: a full disk, a file-size
limit) puts a byte in ``<log>.failed``, also opened before the hook, and the test then refuses the run: the log is
incomplete (CodeRabbit on #453). A flag write that fails as well is the one case left unreported. It uses CPython's audit hook, so it sees Python-level calls only; native
code (sqlite, onnxruntime) and non-Python children are the strace check's job.
"""
import os
import sys

_LOG = os.environ.get("MINE_WRITE_AUDIT_LOG")
if _LOG:
    _fd = os.open(_LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o600)
    _failed_fd = os.open(_LOG + ".failed", os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o600)
    _WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
    _PATH_EVENTS = {"os.mkdir", "os.rmdir", "os.remove", "os.truncate", "os.chmod", "os.chown", "os.utime",
                    "os.symlink", "os.link", "os.setxattr", "os.removexattr"}
    _write = os.write
    _fspath = os.fspath

    def _put(event, detail):
        line = f"{event}\t{detail}\n".encode("utf-8", "replace")
        try:
            whole = _write(_fd, line) == len(line)
        except OSError:
            whole = False
        if not whole:
            try:
                _write(_failed_fd, b"x")
            except OSError:
                pass

    # the proof that the hook ran in this interpreter: a run whose log has no such line was not watched
    _put("installed", f"{os.getpid()} {sys.executable}")

    def _name(p):
        try:
            return _fspath(p)
        except TypeError:
            return repr(p)

    def _hook(event, args):
        if event == "open":
            path, mode, flags = args
            if isinstance(flags, int) and flags & _WRITE_FLAGS:
                _put("open-write", f"{_name(path)}\t{mode}\t{flags:#o}")
        elif event in _PATH_EVENTS:
            _put(event, "\t".join(_name(a) for a in args[:2] if isinstance(a, (str, bytes, os.PathLike))))
        elif event == "os.rename":
            _put(event, f"{_name(args[0])}\t{_name(args[1])}")
        elif event in ("sqlite3.connect", "shutil.copyfile", "shutil.copymode", "shutil.copystat", "shutil.move",
                       "shutil.rmtree", "shutil.copytree", "tempfile.mkdtemp", "tempfile.mkstemp"):
            _put(event, "\t".join(_name(a) for a in args[:2] if isinstance(a, (str, bytes, os.PathLike))))
        elif event in ("os.exec", "os.fork", "os.posix_spawn", "os.spawn", "os.system", "subprocess.Popen"):
            _put("spawn", event)

    sys.addaudithook(_hook)
