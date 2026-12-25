"""FlashRank cross-encoder reranking for /search* responses.

Spike for techempower-org/familiar.realm.watch#43. Hybrid (vector + BM25 +
graph) retrieval gets a neural-rerank pass before results leave the daemon
so callers don't have to wire up a cross-encoder themselves.

Model: ``ms-marco-TinyBERT-L-2-v2`` ("nano", ~4 MB ONNX) — chosen because
the daemon's production host (``familiar``) is CPU-only. Typical rerank
latency is ~15–40 ms for n<=20 passages on commodity hardware; the model
load is one-shot at first call and cached for the daemon's lifetime.

Failure mode: if FlashRank import fails, model download fails, or the
ranker raises mid-request, the original ordering is returned unchanged
with a logged warning. The endpoint contract is preserved either way.

Gated by ``PALACE_RERANK_ENABLED`` (default: ``"true"``).

Model files: FlashRank's own default cache is ``/tmp``, shared with every
user on the host, so a model there can be replaced by anyone who can write
to it. The ranker is given its own directory instead,
``PALACE_RERANK_CACHE_DIR`` (default ``~/.cache/palace-daemon/flashrank``),
created mode 0700. A directory that already exists is used only if it is a
real directory owned by the daemon's user with no group or other bits, only
if the path to it passes through no symlink and no directory that lets
another user swap it, and only if nothing in it leads outside it (see
:func:`_walk`); else the load fails like any other (rerank off, logged once,
not retried until a restart). A model already in it is loaded only if this
daemon downloaded it and it has not changed since (:func:`_check_model`).

FlashRank is never given the cache itself: each load makes a fresh directory
in it (new inodes, which no descriptor kept from before can reach) and gives
FlashRank that. A recorded model is copied in, its bytes hashed as they are
written and matched against the manifest, so a write to the cached files after
the check never reaches the load; a fresh download lands there, is recorded
from the files the daemon alone has held, and only then moves into the cache
(:func:`_get_ranker`).

FlashRank 0.2.10 (the pinned version) touches nothing outside the directory
it is given: it creates it if missing, downloads the model's zip into it only
when the model's directory is absent, extracts it there and deletes the zip,
then reads the model's files from it (``flashrank/Ranker.py`` lines 77-104,
68 and 115-148).
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import shutil
import stat
import tempfile
import threading
import time as _time
from pathlib import Path
from typing import Any

_log = logging.getLogger("palace-daemon.rerank")

# Singleton ranker — FlashRank loads ONNX weights and a tokenizer; the
# load is too expensive to repeat per-request (~1 s cold) so we cache for
# the daemon's lifetime. Locked because Bun.spawn-style concurrent first
# calls could otherwise double-load.
_ranker: Any = None
_ranker_lock = threading.Lock()
_ranker_load_error: str | None = None
_RERANK_MODEL = os.getenv("PALACE_RERANK_MODEL", "ms-marco-TinyBERT-L-2-v2")
_RERANK_MAX_LENGTH = int(os.getenv("PALACE_RERANK_MAX_LENGTH", "512"))


def cache_dir_path() -> Path:
    """Where the ranker keeps its model: ``PALACE_RERANK_CACHE_DIR``, else
    ``~/.cache/palace-daemon/flashrank``. Only resolves; see :func:`_ensure_cache_dir`."""
    raw = os.getenv("PALACE_RERANK_CACHE_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".cache" / "palace-daemon" / "flashrank"


class CacheDirError(RuntimeError):
    """The model cache directory cannot be trusted (wrong owner, mode or type, here or above it)."""


# A refused cache is a cached load failure, so fixing the directory is not enough on its own.
_AFTER_THE_FIX = "then restart the daemon: a failed load is not retried until a restart"


# How many entries the cache may hold before the check gives up (one model is a handful of files)
_TREE_MAX = 1000


def check_cache_dir(path: Path, model: str | None = None) -> None:
    """Raise :class:`CacheDirError` (or ``OSError`` if a directory cannot be read) unless ``path`` is safe to
    load ``model`` (default ``PALACE_RERANK_MODEL``) from. Reads only and takes no lock: a lock already there is
    checked as the loader checks it (:func:`_check_lock`), none is made, and a load in progress elsewhere can
    still make the answer stale. See :func:`_walk` and :func:`_check_model` for the rules."""
    _walk(path, create=False)
    lock = path / _LOCK_NAME
    try:
        fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        pass
    else:
        try:
            _check_lock(path, lock, fd)
        finally:
            os.close(fd)
    _check_model(path, model or _RERANK_MODEL)


def _refuse(path: Path, what: str) -> CacheDirError:
    return CacheDirError(f"rerank cache {path}: {what}; {_AFTER_THE_FIX}")


def _check_above(path: Path, current: Path, st: os.stat_result, euid: int) -> None:
    """One directory on the way to the cache, as it is traversed: never through a symlink."""
    if stat.S_ISLNK(st.st_mode):
        raise _refuse(path, f"the path passes through a symlink, {current}; point PALACE_RERANK_CACHE_DIR at "
                            f"the real directory (a symlink's owner could repoint it after this check)")
    if not stat.S_ISDIR(st.st_mode):
        raise _refuse(path, f"{current} is not a directory")
    if st.st_uid not in (0, euid):
        raise _refuse(path, f"the directory above it, {current}, is owned by uid {st.st_uid} "
                            f"(not root or this daemon's uid {euid}), who could swap the cache; move it")
    if st.st_mode & 0o022 and not st.st_mode & stat.S_ISVTX:
        raise _refuse(path, f"the directory above it, {current}, has mode {stat.S_IMODE(st.st_mode):04o}: others "
                            f"can write to it without the sticky bit, so they could swap the cache; chmod go-w it "
                            f"or point PALACE_RERANK_CACHE_DIR elsewhere")


def _check_cache(path: Path, st: os.stat_result, euid: int) -> None:
    """The cache directory itself: a plain directory, the daemon's, no group or other bits."""
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise _refuse(path, "it is not a plain directory (a symlink or a file); replace it with a directory")
    if st.st_uid != euid:
        raise _refuse(path, f"it is owned by uid {st.st_uid}, not this daemon's uid {euid}; chown it or point "
                            f"PALACE_RERANK_CACHE_DIR elsewhere")
    if st.st_mode & 0o077:
        raise _refuse(path, f"it has mode {stat.S_IMODE(st.st_mode):04o}: group or other bits are set; chmod 700 "
                            f"it or point PALACE_RERANK_CACHE_DIR elsewhere")


def _check_inside(path: Path, euid: int) -> None:
    """Everything already in the cache stays in it: no symlink (a link to a model in /tmp, say), nothing but
    files and directories, all the daemon's, none writable by others, and no file with a second hard link
    (which could sit outside the cache). Group bits inside are allowed: the only model loaded is one this
    daemon downloaded into its 0700 chain (:func:`_check_model`), whose files no other user ever reached, and a
    download under umask 002 has them. Modes alone could not keep out a tree moved in from elsewhere: a
    descriptor opened for writing before the move still writes after it."""
    pending, seen = [path], 0
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                seen += 1
                if seen > _TREE_MAX:
                    raise _refuse(path, f"it holds more than {_TREE_MAX} entries; empty it or point "
                                        f"PALACE_RERANK_CACHE_DIR at a directory for the model alone")
                where = Path(entry.path)
                st = os.lstat(where)
                if stat.S_ISLNK(st.st_mode):
                    raise _refuse(path, f"it holds a symlink, {where}, which can point outside the cache; "
                                        f"replace it with the real files")
                if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
                    raise _refuse(path, f"{where} is not a file or a directory")
                if st.st_uid != euid:
                    raise _refuse(path, f"{where} is owned by uid {st.st_uid}, not this daemon's uid {euid}")
                if st.st_mode & 0o002:
                    raise _refuse(path, f"{where} has mode {stat.S_IMODE(st.st_mode):04o}: anyone can write to it")
                if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                    raise _refuse(path, f"{where} has {st.st_nlink} hard links, and the others may be outside "
                                        f"the cache; copy it in instead")
                if stat.S_ISDIR(st.st_mode):
                    pending.append(where)


def _walk(path: Path, create: bool, inside: bool = True) -> None:
    """Check ``path`` along the chain the kernel actually traverses to reach it, from ``/`` down.

    Threat model: the path is the operator's (``PALACE_RERANK_CACHE_DIR`` or the default under the daemon
    user's home); the adversary is another local user who wants the daemon to load their model. So:

    - the path must be absolute with no ``..``: then the components as written are the ones traversed;
    - each component is read with ``lstat`` and must not be a symlink. A path through any symlink is
      refused, even one the operator made: its owner, or whoever can write the directory it sits in, could
      repoint it after this check. The default path has none;
    - every directory above the cache is owned by root or the daemon's user, and not writable by group or
      other unless it has the sticky bit (as ``/tmp`` does): from any other one another user could rename
      the cache, or a directory on the way, and put their own in its place;
    - the cache itself is the daemon's, a plain directory, 0700, and what it already holds stays inside it
      (:func:`_check_inside`).

    With ``create``, a missing directory is made (0700) only after the one above it has passed, so nothing
    is created under a directory that fails. Once the chain passes, no other user can reach the cache by its
    path, for as long as it keeps passing. That does not revoke a descriptor opened before a tree was moved
    into the cache, so a model is loaded only as this daemon downloaded it (:func:`_check_model`).

    Without ``inside``, only the chain is checked, not what the cache holds: the loader does that to place its
    lock (:func:`_cache_lock`), and reads the contents only under it, where no other daemon's download is
    half done (CodeRabbit on #412)."""
    if not path.is_absolute() or ".." in path.parts:
        raise _refuse(path, "PALACE_RERANK_CACHE_DIR must be an absolute path without '..'")
    euid = os.geteuid()
    current = Path(path.anchor)
    names = path.parts[1:]
    _check_above(path, current, os.lstat(current), euid)
    for i, name in enumerate(names):
        current = current / name
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            if not create:
                raise
            try:
                os.mkdir(current, 0o700)
            except FileExistsError:  # made meanwhile: it is checked like any other
                pass
            st = os.lstat(current)
        if i < len(names) - 1:
            _check_above(path, current, st, euid)
        else:
            _check_cache(path, st, euid)
    if inside:
        _check_inside(path, euid)


def _manifest_path(cache: Path, model: str) -> Path:
    return cache / f"{model}.manifest.json"


class _Changed(Exception):
    """The model tree is not what was recorded (or not a tree of regular files): refused by the caller."""


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
# O_NONBLOCK: a FIFO put in a file's place opens at once and is refused by fstat instead of blocking the open
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY


def _model_entries(model_dir: Path):
    """Walk ``model_dir`` by descriptor, never following a symlink at any level (an entry swapped for one after
    :func:`_check_inside` fails the open instead): yields ``(dir_fd, name, rel)`` for every non-directory entry,
    ``dir_fd`` valid only until the next item. Bounded by ``_TREE_MAX`` entries, counted as each is listed, so a
    directory given many entries through a kept descriptor is not listed past the bound (xreview r5 on #412)."""
    stack, seen = [(os.open(model_dir, _DIR_FLAGS), "")], 0
    try:
        while stack:
            dfd, prefix = stack.pop()
            try:
                with os.scandir(dfd) as entries:
                    for entry in entries:
                        seen += 1
                        if seen > _TREE_MAX:
                            raise _Changed(f"it holds more than {_TREE_MAX} entries")
                        name = entry.name
                        if stat.S_ISDIR(os.stat(name, dir_fd=dfd, follow_symlinks=False).st_mode):
                            stack.append((os.open(name, _DIR_FLAGS, dir_fd=dfd), f"{prefix}{name}/"))
                        else:
                            yield dfd, name, prefix + name
            finally:
                os.close(dfd)
    finally:
        for dfd, _ in stack:
            os.close(dfd)


def _fingerprint(model_dir: Path, recorded: dict | None = None) -> dict:
    """Every regular file under ``model_dir``: its path relative to the model directory, size, sha256 and inode,
    all read from the one descriptor hashed. With ``recorded`` (a manifest's files), a file it does not name is
    not read, and none more than one byte past its recorded size, so a file grown through a kept descriptor
    (sparse: no bytes on disk) cannot make the check hash without end; anything but a regular file is refused before a byte
    is read (xreview r4 on #412). Raises :class:`_Changed`."""
    files = {}
    for dfd, name, rel in _model_entries(model_dir):
        cap = None
        if recorded is not None:
            if rel not in recorded:
                raise _Changed(f"{rel} is not in the manifest")
            cap = recorded[rel]["size"]
        fd = os.open(name, _FILE_FLAGS, dir_fd=dfd)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise _Changed(f"{rel} is not a regular file")
            digest, size = hashlib.sha256(), 0
            while True:
                # with a cap, never more than one byte past it is read (xreview r5 on #412)
                chunk = os.read(fd, 1 << 20 if cap is None else min(1 << 20, cap - size + 1))
                if not chunk:
                    break
                size += len(chunk)
                if cap is not None and size > cap:
                    raise _Changed(f"{rel} is larger than recorded")
                digest.update(chunk)
        finally:
            os.close(fd)
        files[rel] = {"size": size, "sha256": digest.hexdigest(), "dev": st.st_dev, "ino": st.st_ino}
    return files


# The daemon's manifest is a few hundred bytes per file; a larger one is not the daemon's
_MANIFEST_MAX = 1 << 20


def _read_manifest(path: Path, model: str) -> dict:
    """The recorded files, from the manifest as opened: a regular file, the daemon's, 0600, one link, at most
    ``_MANIFEST_MAX`` bytes (its mode and owner read from the descriptor read, not from a path looked up
    before). Raises ``FileNotFoundError``, :class:`_Changed` or ``ValueError``/``KeyError``/``TypeError``."""
    fd = os.open(_manifest_path(path, model), _FILE_FLAGS)
    try:
        st = os.fstat(fd)
        mode = stat.S_IMODE(st.st_mode)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1:
            raise _Changed("its manifest is not a regular file of this daemon's with one link")
        if mode & 0o077:
            # the daemon writes it 0600: one others could have written records nothing (CodeRabbit on #412)
            raise _Changed(f"its manifest has mode {mode:04o}: others may have written it")
        body = b""
        while len(body) <= _MANIFEST_MAX:
            chunk = os.read(fd, 1 << 16)
            if not chunk:
                break
            body += chunk
        if len(body) > _MANIFEST_MAX:
            raise _Changed(f"its manifest is larger than {_MANIFEST_MAX} bytes")
    finally:
        os.close(fd)
    files = json.loads(body)["files"]
    if not isinstance(files, dict) or not all(
            isinstance(w, dict) and _is_size(w.get("size")) for w in files.values()):
        raise TypeError("manifest files")
    return files


def _is_size(v) -> bool:
    """A recorded size is a count of bytes: an int (not a bool) of zero or more. A negative one reached ``os.read``
    as a count out of range, an ``OverflowError`` no caller catches (CodeRabbit on bb1dacb9)."""
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _check_model(path: Path, model: str) -> bool:
    """A model directory already in the cache is loaded only if this daemon downloaded it there and nothing in
    it has changed since: the same files, bytes and inodes as the manifest written after the download
    (:func:`_write_manifest`). A copied or moved-in model is refused: anyone who held it before could have kept
    a descriptor open on it, and writes through that descriptor still land after the move. Returns whether the
    model is present; an absent one is downloaded by FlashRank into the checked cache.

    The manifest is the daemon's own record, not a proof of origin: where a model and its manifest were once
    writable by others who opened them, a descriptor kept on each can write a forged pair this check accepts.
    For such a cache the fix is deleting both (README), not this check (xreview r4 on #412)."""
    model_dir = path / model
    try:
        os.lstat(model_dir)
    except FileNotFoundError:
        return False
    manifest = _manifest_path(path, model)
    redo = f"delete {model_dir} and {manifest.name} so the daemon downloads the model itself"
    try:
        recorded = _read_manifest(path, model)
    except FileNotFoundError:
        raise _refuse(path, f"{model_dir} is not a model this daemon downloaded (a copied or moved-in model may "
                            f"be written to by whoever held it before); {redo}") from None
    except _Changed as exc:
        raise _refuse(path, f"{exc} ({manifest.name}); {redo}") from None
    except (ValueError, KeyError, TypeError):
        raise _refuse(path, f"its manifest {manifest.name} cannot be read; {redo}") from None
    try:
        files = _fingerprint(model_dir, recorded)
    except _Changed as exc:
        raise _refuse(path, f"{model_dir} changed since this daemon downloaded it ({exc}); {redo}") from None
    if files != recorded:
        raise _refuse(path, f"{model_dir} changed since this daemon downloaded it; {redo}")
    return True


def _write_manifest(path: Path, model: str, files: dict | None = None) -> None:
    """Record the model FlashRank just downloaded, 0600, replaced atomically. ``files`` is the fingerprint taken
    in the fresh directory before the move into the cache (the default reads the cache's copy)."""
    manifest = _manifest_path(path, model)
    staged = manifest.with_name(manifest.name + ".tmp")
    if files is None:
        files = _fingerprint(path / model)
    body = json.dumps({"model": model, "files": files}, sort_keys=True).encode()
    try:
        os.unlink(staged)  # a crash's leftover; the cache is the daemon's alone
    except FileNotFoundError:
        pass
    fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(body)
        while view:  # os.write may write part of it (CodeRabbit on #412)
            n = os.write(fd, view)
            if n <= 0:
                raise OSError(f"no progress writing {staged.name}")
            view = view[n:]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(staged, manifest)


def _tighten(model_dir: Path) -> None:
    """Take write-by-anyone off the entries of a model FlashRank has just downloaded into the checked cache (a
    download under umask 000 leaves them 0666 and 0777, which the next start refuses). These are the daemon's
    own new files inside its 0700 chain; a symlink is left for :func:`_check_inside` to refuse."""
    pending = [model_dir]
    while pending:
        where = pending.pop()
        st = os.lstat(where)
        if stat.S_ISLNK(st.st_mode):
            continue
        if st.st_mode & 0o002:
            os.chmod(where, stat.S_IMODE(st.st_mode) & ~0o002)
        if stat.S_ISDIR(st.st_mode):
            with os.scandir(where) as entries:
                pending.extend(Path(e.path) for e in entries)


_LOCK_NAME = ".load.lock"
# How long a load waits for another one's lock before it fails closed (rerank off until a restart). A download
# of the nano model takes seconds; a lock held longer is a stuck or hostile holder, not a load
_LOCK_WAIT_DEFAULT_S = 300.0
_LOCK_POLL_S = 0.05


def _lock_wait_s() -> float:
    try:
        wait = float(os.getenv("PALACE_RERANK_LOCK_WAIT_S", ""))
    except ValueError:
        return _LOCK_WAIT_DEFAULT_S
    return wait if 0 <= wait < float("inf") else _LOCK_WAIT_DEFAULT_S


def _check_lock(path: Path, lock: Path, fd: int) -> None:
    """The lock as opened: a regular file, the daemon's, 0600, one link. Checked before any wait: one another user
    made in a cache that was exposed would otherwise stall the load before any content check (CodeRabbit on
    #412)."""
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        raise _refuse(path, f"{lock} is not a regular file; delete it")
    if st.st_uid != os.geteuid():
        raise _refuse(path, f"{lock} is owned by uid {st.st_uid}, not this daemon's; delete it")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise _refuse(path, f"{lock} has mode {stat.S_IMODE(st.st_mode):04o}: others may hold it; delete it")
    if st.st_nlink != 1:
        raise _refuse(path, f"{lock} has {st.st_nlink} hard links; delete it")


@contextlib.contextmanager
def _cache_lock(path: Path):
    """One load at a time per cache: daemons of one account share the default cache, and the daemon lock is per
    port, so without it one could check the cache while another's download is not yet recorded and refuse it.

    The wait is bounded (``PALACE_RERANK_LOCK_WAIT_S``, default 300 s): a descriptor kept from a time the lock
    was readable can hold an exclusive flock on a lock that passes every check (Linux allows it on a read-only
    descriptor, and modes do not revoke it), so an unbounded wait could stall the load for ever. Past the
    deadline the load fails closed (xreview r3 on #412)."""
    lock = path / _LOCK_NAME
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        _check_lock(path, lock, fd)
        wait = _lock_wait_s()
        deadline = _time.monotonic() + wait
        held = _refuse(path, f"{lock} was held for more than {wait:g} s; if no other daemon is loading the model, "
                             f"delete it")
        first = True
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the first try is made even with a zero wait
            except BlockingIOError:
                pass
            else:
                if first or _time.monotonic() <= deadline:
                    break
                # a later try that passed the check below and ran past the deadline before it got the lock
                # (descheduled): let it go, so no load starts after its deadline (xreview r5 on #412)
                fcntl.flock(fd, fcntl.LOCK_UN)
                raise held
            first = False
            left = deadline - _time.monotonic()
            if left <= 0:
                raise held
            _time.sleep(min(_LOCK_POLL_S, left))  # capped at the time left (xreview r4 on #412)
            if _time.monotonic() > deadline:  # a late wakeup makes no try
                raise held
        yield
    finally:
        os.close(fd)


# A load's fresh directory in the cache; one a crash left is removed by the next load, under the lock
_FRESH_PREFIX = ".load-"


def _clear_fresh(path: Path) -> None:
    """Remove fresh load directories a crashed load left in the cache. Only entries this module names; rmtree
    never follows a symlink inside (and refuses one at the top, which leaves rerank off, as any refusal does)."""
    with os.scandir(path) as entries:
        stale = [Path(e.path) for e in entries if e.name.startswith(_FRESH_PREFIX)]
    for where in stale:
        shutil.rmtree(where)


def _copy_recorded(path: Path, model: str, fresh: Path) -> None:
    """Copy the recorded model into ``fresh`` (a new directory only this load has held), hashing the bytes as
    they are written, and refuse unless the copy is exactly the manifest: the same files, sizes and sha256.
    FlashRank then loads the copy, so a write through a descriptor kept on the cached
    files after this check never reaches the load: the bytes loaded are the bytes hashed (xreview r3 on #412)."""
    model_dir = path / model
    redo = f"delete {model_dir} and {_manifest_path(path, model).name} so the daemon downloads the model itself"
    try:
        recorded = _read_manifest(path, model)
        present = set(_fingerprint_names(model_dir))
    except _Changed as exc:
        raise _refuse(path, f"{model_dir} changed since this daemon downloaded it ({exc}); {redo}") from None
    if present != set(recorded):
        raise _refuse(path, f"{model_dir} changed since this daemon downloaded it; {redo}")
    for rel, want in recorded.items():
        # the bytes bind the load, not the inode (the manifest check before this compared inodes); O_NONBLOCK so
        # a FIFO put in a file's place reads empty and fails the size check instead of blocking
        src = os.open(model_dir / rel, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            dst = fresh / model / rel
            dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            out = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            digest, size = hashlib.sha256(), 0
            try:
                while True:
                    chunk = os.read(src, 1 << 20)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > want["size"]:
                        # grown since the check (a descriptor kept on it): refuse before writing the excess, so a
                        # sparse growth never becomes storage under the daemon's uid (CodeRabbit 5053836634)
                        raise _refuse(path, f"{model_dir} changed since this daemon downloaded it; {redo}")
                    digest.update(chunk)
                    view = memoryview(chunk)
                    while view:
                        n = os.write(out, view)
                        if n <= 0:
                            raise OSError(f"no progress writing {dst.name}")
                        view = view[n:]
            finally:
                os.close(out)
        finally:
            os.close(src)
        if size != want["size"] or digest.hexdigest() != want["sha256"]:
            raise _refuse(path, f"{model_dir} changed since this daemon downloaded it; {redo}")


def _fingerprint_names(model_dir: Path) -> list:
    """The relative paths of the entries under ``model_dir`` other than directories (:func:`_model_entries`)."""
    return [rel for _dfd, _name, rel in _model_entries(model_dir)]


def _ensure_cache_dir() -> tuple[str, bool]:
    """Check the cache's chain, creating missing directories 0700 on the way (:func:`_walk`), and the model
    already in it (:func:`_check_model`). Returns the path and whether the model is present.

    The default's parent, ``~/.cache/palace-daemon``, is created 0700 too (the daemon's lock and restart
    history live there). A directory that already exists is never chmod-ed: a wrong mode or owner may be
    someone else's doing, so it is reported for the operator to fix, and the ranker is not loaded from it."""
    path = cache_dir_path()
    _walk(path, create=True)
    return str(path), _check_model(path, _RERANK_MODEL)


def is_enabled() -> bool:
    """Return True if reranking should run for this request.

    Reads ``PALACE_RERANK_ENABLED`` live (not at import) so an operator
    can flip the toggle by editing the systemd unit's Environment= line
    and restarting without a code change.
    """
    val = os.getenv("PALACE_RERANK_ENABLED", "true").strip().lower()
    return val in ("1", "true", "yes", "on")


def _get_ranker():
    """Lazy-load and cache the FlashRank ranker.

    Returns ``None`` on permanent failure (model not downloadable, import
    error, etc.) — callers must handle that and fall through.
    """
    global _ranker, _ranker_load_error
    if _ranker is not None:
        return _ranker
    if _ranker_load_error is not None:
        # Cache the failure too — don't retry on every request and pay
        # the import/network cost over and over.
        return None
    with _ranker_lock:
        if _ranker is not None:
            return _ranker
        if _ranker_load_error is not None:
            return None
        try:
            from flashrank import Ranker  # type: ignore[import-not-found]
            cache = cache_dir_path()
            _walk(cache, create=True, inside=False)  # the lock lives in the cache: its chain is checked first,
            # and what it holds is read only under the lock, where no other daemon's download is half done
            t0 = _time.monotonic()
            with _cache_lock(cache):
                _clear_fresh(cache)
                cache_dir, present = _ensure_cache_dir()  # checked again under the lock
                # FlashRank gets a fresh directory, never the cache: new inodes no kept descriptor can reach
                # (xreview r3 on #412). A recorded model is copied in and hash-checked as it is written; a missing
                # one is downloaded there, so a staged zip already in the cache is never written or read
                fresh = Path(tempfile.mkdtemp(prefix=_FRESH_PREFIX, dir=cache_dir))
                try:
                    if present:
                        _copy_recorded(Path(cache_dir), _RERANK_MODEL, fresh)
                    ranker = Ranker(
                        model_name=_RERANK_MODEL,
                        cache_dir=str(fresh),
                        max_length=_RERANK_MAX_LENGTH,
                    )
                    if not present and (fresh / _RERANK_MODEL).is_dir():
                        # FlashRank just downloaded it: recorded from the files only this load has held, as the
                        # next start will check them, then moved into the cache (a rename keeps the inodes)
                        _tighten(fresh / _RERANK_MODEL)
                        _check_inside(fresh, os.geteuid())
                        files = _fingerprint(fresh / _RERANK_MODEL)
                        os.rename(fresh / _RERANK_MODEL, Path(cache_dir) / _RERANK_MODEL)
                        _write_manifest(Path(cache_dir), _RERANK_MODEL, files)
                finally:
                    shutil.rmtree(fresh, ignore_errors=True)
            _ranker = ranker
            _log.info(
                "FlashRank loaded model=%s max_length=%d from %s in %.0fms",
                _RERANK_MODEL, _RERANK_MAX_LENGTH, cache_dir,
                (_time.monotonic() - t0) * 1000.0,
            )
            return _ranker
        except Exception as e:
            _ranker_load_error = f"{type(e).__name__}: {e}"
            _log.warning(
                "FlashRank disabled — could not load model %r: %s",
                _RERANK_MODEL, _ranker_load_error,
            )
            return None


def _passage_text(hit: dict) -> str:
    """Pull the rerankable string out of a result hit.

    Mempalace search hits put the body in ``text``; the daemon's
    /search/age-fused graph-only stubs put it in ``document`` (often
    ``None``). Falls back through both so the same reranker works for
    every endpoint.
    """
    for key in ("text", "document"):
        v = hit.get(key)
        if isinstance(v, str) and v:
            return v
    return ""


def rerank_hits(query: str, hits: list[dict], enabled: bool | None = None) -> tuple[list[dict], dict]:
    """Reorder ``hits`` by FlashRank score against ``query``.

    Returns ``(reranked_hits, info)`` where ``info`` is a small dict with
    timing + status that callers can attach to a response trace block.
    Original hit dicts are preserved — only the order changes and each
    hit gains a ``rerank_score`` float field.

    Hits with empty rerankable text are kept in their original positions
    *behind* the reranked block (graph-only stubs shouldn't outrank a
    proper vector hit just because the cross-encoder couldn't score them).

    On any failure the original list is returned unchanged and ``info``
    carries ``status=skipped|failed`` with the reason.

    ``enabled`` (palace-daemon#189): per-request override of the cross-
    encoder stage. ``None`` (default) falls back to the operator-global
    ``PALACE_RERANK_ENABLED`` env (unchanged behavior). ``True``/``False``
    forces the decision for this call only, so ablation benches can A/B
    rerank-on vs rerank-off within a single pass without mutating daemon-
    global state that concurrent callers share. ``info["enabled_source"]``
    records which path decided ("env" vs "per-request") so the caller can
    confirm the override took.
    """
    effective = is_enabled() if enabled is None else bool(enabled)
    info: dict = {
        "enabled": effective,
        "enabled_source": "env" if enabled is None else "per-request",
        "model": _RERANK_MODEL,
        "n_input": len(hits),
        "n_reranked": 0,
        "latency_ms": 0.0,
        "status": "skipped",
    }
    if not effective:
        info["reason"] = (
            "PALACE_RERANK_ENABLED=false" if enabled is None
            else "rerank=false (per-request)"
        )
        return hits, info
    if not hits:
        info["status"] = "noop"
        return hits, info
    if not query or not query.strip():
        info["status"] = "skipped"
        info["reason"] = "empty query"
        return hits, info

    rankable: list[tuple[int, dict]] = []
    unrankable: list[tuple[int, dict]] = []
    for i, h in enumerate(hits):
        if _passage_text(h):
            rankable.append((i, h))
        else:
            unrankable.append((i, h))
    if not rankable:
        info["status"] = "skipped"
        info["reason"] = "no passages have rerankable text"
        return hits, info

    ranker = _get_ranker()
    if ranker is None:
        info["status"] = "failed"
        info["reason"] = _ranker_load_error or "ranker unavailable"
        return hits, info

    try:
        from flashrank import RerankRequest  # type: ignore[import-not-found]
        passages = [
            {"id": idx, "text": _passage_text(h)}
            for idx, h in rankable
        ]
        t0 = _time.monotonic()
        scored = ranker.rerank(RerankRequest(query=query, passages=passages))
        info["latency_ms"] = round((_time.monotonic() - t0) * 1000.0, 2)
        info["n_reranked"] = len(scored)
        info["status"] = "ok"

        # Build reordered list. ``scored`` is sorted by score desc;
        # each entry's ``id`` is the original index into ``hits``.
        # Coerce numpy scalars to plain floats so the response is JSON-safe.
        out: list[dict] = []
        seen: set[int] = set()
        for s in scored:
            idx = s.get("id")
            if not isinstance(idx, int) or idx in seen or idx >= len(hits):
                continue
            seen.add(idx)
            hit = hits[idx]
            try:
                hit["rerank_score"] = float(s.get("score", 0.0))
            except (TypeError, ValueError):
                hit["rerank_score"] = 0.0
            out.append(hit)
        # Append rankable hits the cross-encoder somehow dropped, then
        # unrankable stubs at the tail in original order.
        for idx, h in rankable:
            if idx not in seen:
                out.append(h)
        for _, h in unrankable:
            out.append(h)
        return out, info
    except Exception as e:
        info["status"] = "failed"
        info["reason"] = f"{type(e).__name__}: {e}"
        _log.warning("FlashRank rerank failed: %s — returning original order", info["reason"])
        return hits, info


def rerank_response(query: str, response: Any, enabled: bool | None = None) -> Any:
    """Apply :func:`rerank_hits` to the ``results`` list of a search response.

    No-op when ``response`` isn't a dict or doesn't carry a ``results``
    list. Attaches a ``rerank`` block to the response with timing/status
    so callers (and tests) can observe what happened.

    ``enabled`` (palace-daemon#189): per-request override forwarded to
    :func:`rerank_hits` — ``None`` defers to ``PALACE_RERANK_ENABLED``,
    ``True``/``False`` forces the decision for this response only.
    """
    if not isinstance(response, dict):
        return response
    results = response.get("results")
    if not isinstance(results, list):
        return response
    reordered, info = rerank_hits(query, results, enabled=enabled)
    response["results"] = reordered
    response["rerank"] = info
    return response
