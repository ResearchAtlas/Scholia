"""Reading a material in a child process, under a memory ceiling and a time ceiling (slice-1 spec
sections 1.5, 7.1 and 13; ticket 60 B1, Harold's decisions of 2026-10-09).

Each reading (an extract run) and each page image parses its file in a child process of its own,
started for it and ended with it: `read` and `render` are the parent's side, `main` the child's.
A reference file (S1-14) is read so too, by `references`: its bytes, never stored, follow the request
on the child's stdin, and the child sends its records (`record` frames, each one
backend/reference_files.py makes) and then `done`.
The child reads the stored file itself, checks it against its hash, parses it with
backend/extraction.py, whose per-parser bounds stay as defence in depth, and sends back what it
found in frames. The parent keeps everything that touches the database, so a child that is killed
or dies leaves nothing written, and it never holds the file's bytes.

The parent's thread watches its child every WATCH_SECONDS, until the child has exited and been
reaped:
- stop(), the caller's check: Cancel, a revocation, the 30-minute limit and shutdown raise there;
  the child is killed and reaped, then that is raised.
- memory: the kernel's record of the child's largest physical footprint (proc_pid_rusage), which
  keeps a peak that came and went between two looks. Past the ceiling the child is killed (SIGKILL)
  and the reading fails memory_limit; the peak is read once more after the child exits, before it
  is reaped, so the same file always gets the same outcome. macOS enforces neither RLIMIT_AS nor
  RLIMIT_DATA, hence the watch. A footprint that cannot be read ends the child (the watch fails
  closed).
- time: a child reports at every page or block it reads (and at least every BEAT_SECONDS while it
  reports at all). One that sends nothing for STEP_SECONDS is stuck in one step, as pylatexenc's
  tokenizer is on a long run of plain text (its time grows with the run's square); it is killed and
  the reading fails step_limit. A whole reading may take longer, as a long scanned book read page
  by page does: the 30-minute limit (backend/materials.py) stays the outer bound.

Frames are a 4-byte big-endian length and a body: a JSON object with one key (ASCII), or a page
image's PNG. The child sends `ready` (the extractor and version it computed after importing its
parser), then `progress` and `beat` as it works, then a reading's passages, one a frame, and `done`,
or a page's PNG, or `error`. The parent refuses a frame from its header when it is longer than
MAX_FRAME (MAX_PNG for a page image), checks every field's type, and counts a reading's passages,
text, rectangles and section paths as they arrive against what S1-13's bounds allow, so its buffer
never holds more than one frame and one read, and what it keeps never exceeds the reading's
bounds. Anything else ends the child. A result counts only after `done`, a zero exit and a peak at
or under the ceiling.

The child refuses, in an audit hook installed before it reads its request, to make any socket (so no
connection, send or name lookup can happen, by address or by name), every name lookup and every
process start; it writes its frames to a copy of its stdout and points stdout and stderr at
/dev/null, so nothing a library prints reaches the parent. It ends when the parent dies, however it
dies and whatever the child is doing, save in the two windows named below: it runs in a process
group of its own beside a stopped sentinel (_sentinel), so the parent's death leaves the group
orphaned and the kernel sends it SIGHUP, whose default action ends the child even in native code
holding the GIL; and the end of one of its pipes, which only the app's death brings while the child
lives, ends it too, its sentinel first (_gone), whether or not that SIGHUP comes. The child starts
only with its sentinel stopped, and the app's watch ends the child at its next tick if the sentinel
is lost once it has stopped (killed, or continued and so ended), before ready or after, as the app's
death would then no longer end it. What stays open: a sentinel lost and the app's death within one
tick of each other (longer while other threads of the app hold the GIL), and the app's death just as
the sentinel stops, before the kernel shows the child its new parent, when the child ends only at its
stdin's end (_orphaned), which needs the GIL. And a child that ends for another reason in the instant
its app is taken down (its normal end after its last frame, main) can leave its sentinel stopped for
good: no pipe of its had ended, so it did not end the sentinel itself. Its environment is HOME and
TMPDIR only. It never imports the database, the server or the window. Logs carry codes, counts and
MiB, never a path, a name, a hash or text.
"""

import contextlib
import ctypes
import hashlib
import json
import logging
import math
import os
import re
import selectors
import signal
import struct
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

from backend import extraction, reference_files

log = logging.getLogger(__name__)

# The ceilings, each the smallest multiple of 256 MiB at least 1.5 times the largest peak measured on
# the reference Mac among the inputs S1-13's bounds accept (and at least 512 MiB). Readings: 597 MiB
# for a 96 MB PDF of one 9,800-pixel-square image (OCR renders it), 362 MiB for 50 such pages of
# 1,400 pixels, 337 MiB for LaTeX at 480,000 marks, 101 MiB for 2,000 dense pages, 272 MiB for an A3
# page read by Vision, under 30 MiB for 1,000 pages of prose in any format. Page images: 385 MiB for
# that one-image page at scale 3, 131 MiB for a page holding a 4,000-pixel image, 45 MiB for a letter
# page. A child writing memory as fast as it can was killed up to 249 MiB past its ceiling (the most
# of 10 trials at each ceiling, with WATCH_SECONDS). The readings and the page image that may run at
# once (materials.READINGS 2, RENDERS 1, Harold's decision of 2026-10-10), each at its ceiling and
# that far past it, come to some 3.5 GiB (2 x (1,024 + 249) + 768 + 249 MiB).
READING_CEILING = 1024 * 1024 * 1024  # bytes of physical footprint, a reading's child at its peak
RENDER_CEILING = 768 * 1024 * 1024  # a page image's child
# A reference file's child (S1-14), by the same rule: the largest peak measured among the files
# backend/reference_files.py accepts is 399 MiB (one BibTeX entry of 1.2 million short fields, which
# bibtexparser holds whole); a RIS, EndNote or NoteExpress record of a million lines 93 MiB, 10,000
# records 145 MiB; the longest silence 2.6 s. It takes one of the readings' turns (materials.READINGS),
# under a reading's own ceiling, so the children's worst case above holds.
REFERENCES_CEILING = 768 * 1024 * 1024
# The time ceiling: the longest silence measured in an accepted reading is 4.9 s (pylatexenc parsing
# LaTeX of 480,000 marks, in one step); an ordinary document's is under 1.1 s (a page read by Vision).
# pylatexenc on a run of plain text with no mark takes 21 s at 1 MiB and 82 s at 2 MiB.
STEP_SECONDS = 60.0  # a child that sends nothing for this long is stuck in one step
WATCH_SECONDS = 0.01
BEAT_SECONDS = 1.0  # the child's report while it works, at most this far apart
EXIT_SECONDS = 5.0  # a child in its exit, its sentinel gone, is waited for this long (_lost)
MAX_REQUEST = 64 * 1024
MAX_FRAME = 1024 * 1024  # a JSON frame: a passage's is some hundreds of KiB at most (2,000 characters, a
# section path of ten headings of 500, a rectangle for each line)
# A page image's frame: its RGBA rows, a filter byte a row, and room for zlib's and the chunks' overhead.
MAX_PNG = extraction.MAX_PAGE_PIXELS * 4 + extraction.MAX_PAGE_SIDE + 1024 * 1024
# A reading's passages at most: a block's pieces but its last are each longer than a quarter of
# MAX_PASSAGE (extraction._split), and every passage's text counts against MAX_TEXT_CHARS.
MAX_PASSAGES = extraction.MAX_BLOCKS + extraction.MAX_TEXT_CHARS // (extraction.MAX_PASSAGE // 4)
# A section path's headings at most: a DOCX's levels, 0 to 9 (HTML and Markdown have 6, LaTeX 4, PDF 2),
# each heading cut to MAX_HEADING_CHARS (extraction._Sections).
MAX_SECTION_DEPTH = 10
_PNG = b"\x89PNG\r\n\x1a\n"
_ROOT = Path(__file__).resolve().parents[1]
LIVE = set()  # the pids of children not yet reaped
_live_lock = threading.Lock()


class ChildError(RuntimeError):
    """The child failed as no file makes it fail: it did not start, ended before it was ready, named
    another extractor version, or met an error it did not expect. The run fails internal."""


def command():
    """The child's command: the packaged app's own executable (tools/app.py), or this module."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--read-material"]
    return [sys.executable, "-m", "backend.reading"]


def read(path, sha256, kind, stop=lambda: None, progress=lambda done, total: None, *, ceiling=None, stats=None):
    """The stored file at path (its SHA-256 sha256) read as media type kind, in a child: an
    extraction.Extracted equal to extraction.extract's. Raises extraction.Unreadable (its codes,
    and memory_limit or step_limit), FileNotFoundError for a missing or changed file, ChildError,
    MemoryError when this process runs out of memory taking its result, or what stop() raised.
    stats, a dict, gets the child's start (to ready), its peak footprint, its longest silence
    between two frames and its pid."""
    received = _Reading(kind, progress)
    request = {"op": "read", "path": str(path), "sha256": sha256, "kind": kind}
    received.exit = _run(request, ceiling or READING_CEILING, MAX_FRAME, stop, received, stats)
    return received.result()


def render(path, sha256, number, scale, stop=lambda: None, *, ceiling=None, stats=None):
    """Page number of the stored PDF at path as a PNG, rendered in a child as extraction.render_page
    does. Raises IndexError for a page it does not have, and otherwise as read (MemoryError included)."""
    received = _Render()
    request = {"op": "render", "path": str(path), "sha256": sha256, "number": number, "scale": scale}
    received.exit = _run(request, ceiling or RENDER_CEILING, MAX_PNG, stop, received, stats)
    return received.result()


def references(data, stop=lambda: None, *, ceiling=None, stats=None):
    """A reference file's bytes read into CSL JSON records in a child (backend/reference_files.py, S1-14):
    (records, skipped, format) as reference_files.parse gives them. The bytes go to the child on its
    stdin after its request, written by a thread of their own, so the watch runs while they are taken;
    nothing is written to disk. Raises extraction.Unreadable (reference_files' codes, and memory_limit
    or step_limit), ChildError, MemoryError, or what stop() raised."""
    received = _References()
    request = {"op": "references", "size": len(data)}
    received.exit = _run(request, ceiling or REFERENCES_CEILING, MAX_FRAME, stop, received, stats, data)
    return received.result()


# The parent


class _Usage(ctypes.Structure):  # struct rusage_info_v4, <sys/resource.h>: a UUID, then 35 counters
    _fields_ = [("uuid", ctypes.c_uint8 * 16), ("counters", ctypes.c_uint64 * 35)]


_RUSAGE_INFO_V4 = 4
_LIFETIME_MAX_PHYS_FOOTPRINT = 28  # ri_lifetime_max_phys_footprint
class _BsdInfo(ctypes.Structure):  # struct proc_bsdinfo, <sys/proc_info.h>
    _fields_ = [("flags", ctypes.c_uint32), ("status", ctypes.c_uint32), ("xstatus", ctypes.c_uint32),
                ("pid", ctypes.c_uint32), ("ppid", ctypes.c_uint32), ("ids", ctypes.c_uint32 * 6),
                ("reserved", ctypes.c_uint32), ("comm", ctypes.c_char * 16), ("name", ctypes.c_char * 32),
                ("nfiles", ctypes.c_uint32), ("pgid", ctypes.c_uint32), ("pjobc", ctypes.c_uint32),
                ("tdev", ctypes.c_uint32), ("tpgid", ctypes.c_uint32), ("nice", ctypes.c_int32),
                ("start", ctypes.c_uint64 * 2)]


_PROC_PIDTBSDINFO, _INEXIT, _SSTOP = 3, 4, 4  # <sys/proc_info.h> (and PROC_FLAG_INEXIT), <sys/proc.h>
_libproc = None


def _lib():
    global _libproc
    if _libproc is None:
        lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        lib.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        lib.proc_listchildpids.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
        lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        _libproc = lib
    return _libproc


def _peak(pid):
    """The child's largest physical footprint so far, in bytes, as the kernel records it (readable
    until the child is reaped), or None when it cannot be read."""
    usage = _Usage()
    if _lib().proc_pid_rusage(pid, _RUSAGE_INFO_V4, ctypes.byref(usage)) != 0:
        return None
    return usage.counters[_LIFETIME_MAX_PHYS_FOOTPRINT]


def _children(pid):
    """The pids of a process's children (proc_listchildpids), all of them."""
    size = 64
    while True:
        kids = (ctypes.c_int * size)()
        count = _lib().proc_listchildpids(pid, kids, ctypes.sizeof(kids))
        if count < size:
            return list(kids[:max(count, 0)])
        size *= 4  # it may have had more: read again with room for them


def _info(pid):
    """A process's record (proc_pidinfo), or None: none once it is in its exit or a zombie."""
    info = _BsdInfo()
    size = ctypes.sizeof(info)
    return info if _lib().proc_pidinfo(pid, _PROC_PIDTBSDINFO, 0, ctypes.byref(info), size) == size else None


def _stopped_member(pid, kid):
    """Whether kid is a stopped child of the child pid, in its process group: its sentinel (_sentinel),
    which the app's death needs to bring the kernel's SIGHUP. One killed or continued (it then ends) is
    not: a zombie has no record. Its pid stays the child's while it is a zombie (the child never reaps
    it), and a pid taken by another process has another parent."""
    info = _info(kid)
    return info is not None and info.status == _SSTOP and info.ppid == pid and info.pgid == pid


def _find_sentinel(pid):
    """The pid of the child's sentinel once it has stopped, or None while it starts: a stopped member, or
    a child of the child with no record, its zombie (killed or continued before the watch saw it stopped;
    the child never reaps it once stopped, and its only child is its sentinel)."""
    kids = _children(pid)
    return next((kid for kid in kids if _stopped_member(pid, kid)), None) \
        or next((kid for kid in kids if _info(kid) is None), None)


def _lost(pid, sentinel):
    """Whether the child pid's sentinel is lost (killed, or continued and so ended) while the child goes
    on: then the app's death would no longer end a child stalled with the GIL held, so the app ends it
    while it is here to. The kernel lets the sentinel of a child that is itself ending go only once the
    child is in its exit, which the child's record shows (it has none, or one marked exiting) before its
    end can be waited for. A child with a record that is not exiting goes on. One with none is in its
    exit, as only a process in its exit has none, and its end is waited for; if that takes over
    EXIT_SECONDS, it is lost after all (the watch fails closed)."""
    if sentinel is not None and _stopped_member(pid, sentinel):
        return False
    if (info := _info(pid)) is not None:
        return not info.flags & _INEXIT
    deadline = time.monotonic() + EXIT_SECONDS
    while not _exited(pid):
        if time.monotonic() > deadline:
            return True
        time.sleep(0.001)
    return False


def _exited(pid):
    """Whether the child has exited, leaving it to be reaped (its footprint stays readable)."""
    return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


def _frame(buffer, limit):
    """The next whole frame's body, taken off buffer, or None; past limit, refused from its header."""
    if len(buffer) < 4:
        return None
    size = int.from_bytes(buffer[:4], "big")
    if size > limit:
        raise _Bad("a frame past its bound")
    if len(buffer) < 4 + size:
        return None
    with memoryview(buffer) as view:
        body = view[4:4 + size].tobytes()
    del buffer[:4 + size]
    return body


class _Bad(Exception):
    """A frame that is not one; its text is a code, never content."""


def _run(request, ceiling, limit, stop, received, stats, payload=b""):
    """Start the child, send it request (and payload, its bytes after it), and watch it to its end
    (see the module's docstring), giving each frame to received.take. Returns its exit status; the
    child is always reaped."""
    started, peak, longest, sentinel, writer = time.monotonic(), 0, 0.0, None, None
    stop()  # a run stopped while it waited for its turn starts no child
    selector = None
    try:
        selector = selectors.DefaultSelector()
        # In a process group of its own, with its sentinel (_sentinel): it ends when this process does.
        child = subprocess.Popen(command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 env={k: os.environ[k] for k in ("HOME", "TMPDIR") if k in os.environ},
                                 cwd=None if getattr(sys, "frozen", False) else _ROOT, process_group=0)
    except BaseException as error:
        if selector is not None:
            selector.close()
        if not isinstance(error, OSError):
            raise
        log.error("a reading's child did not start (%s)", type(error).__name__)
        raise ChildError("start") from None
    try:
        with _live_lock:
            LIVE.add(child.pid)
        body = json.dumps(request).encode()
        try:  # its stdin stays open: it ends when this process does
            child.stdin.write(struct.pack(">I", len(body)) + body)
            child.stdin.flush()
        except OSError:
            pass  # it ended already: its output ends before ready
        if payload:  # more than a pipe holds: written while the child is watched, and given up once it ends
            writer = threading.Thread(target=_send, args=(child.stdin, payload), daemon=True)
            writer.start()
        fd = child.stdout.fileno()
        selector.register(fd, selectors.EVENT_READ)
        buffer, last, ended = bytearray(), time.monotonic(), False
        while True:
            stop()
            peak = _peak(child.pid)
            if peak is None:
                log.error("a reading's child's memory could not be read; it was stopped")
                raise ChildError("watch")
            if peak > ceiling:
                raise _Ceiling(peak)
            if ended:  # its output has ended: it is ending, or stalled (in its finalization, say)
                if _exited(child.pid):
                    break
                time.sleep(WATCH_SECONDS)
            elif selector.select(WATCH_SECONDS):
                chunk = os.read(fd, 1 << 16)
                if not chunk:
                    ended = True
                    continue
                buffer += chunk
                try:
                    while (body := _frame(buffer, limit)) is not None:
                        if stats is not None and "ready_seconds" not in stats:
                            stats["ready_seconds"] = time.monotonic() - started
                        received.take(body)
                        longest, last = max(longest, time.monotonic() - last), time.monotonic()
                except Exception as error:  # its last frame, or a wrong one: a peak past the ceiling decides first
                    if (now := _peak(child.pid)) is None:
                        log.error("a reading's child's memory could not be read; it was stopped")
                        raise ChildError("watch") from None
                    peak = now
                    if peak > ceiling:
                        raise _Ceiling(peak) from None
                    if isinstance(error, (_Bad, extraction.Unreadable, FileNotFoundError, IndexError, ChildError,
                                          MemoryError)):
                        raise  # what a frame may say, a wrong frame found as one, or this process out of memory
                    # Any other failure on a value the child sent: a wrong frame, its type logged (never content).
                    raise _Bad(f"a frame its checks could not take ({type(error).__name__})") from None
            sentinel = sentinel or _find_sentinel(child.pid)
            if sentinel is not None or received.ready:  # every tick from its sentinel's stop (or loss) to its exit
                if _lost(child.pid, sentinel):
                    log.error("a reading's child lost its sentinel; it was stopped")
                    raise ChildError("sentinel")
            if time.monotonic() - last > STEP_SECONDS:
                log.warning("a reading's child sent nothing for %d s; it was stopped", STEP_SECONDS)
                raise extraction.Unreadable("step_limit")
        peak = _peak(child.pid)  # its last word, read before it is reaped
        if peak is None:
            raise ChildError("watch")
        if peak > ceiling:
            raise _Ceiling(peak)
        if buffer:
            raise _Bad("a frame cut short")
        return _end(child)
    except _Ceiling as passed:
        log.warning("a reading's child passed its memory ceiling (%d MiB at %d MiB); it was stopped",
                    ceiling >> 20, passed.peak >> 20)
        raise extraction.Unreadable("memory_limit") from None
    except _Bad as bad:
        raise received.bad(str(bad)) from None
    finally:
        _end(child)
        if writer is not None:  # done, or stopped by the pipe's end now the child is gone
            writer.join()
        for stream in (child.stdin, child.stdout):
            with contextlib.suppress(OSError):
                stream.close()
        selector.close()
        with _live_lock:
            LIVE.discard(child.pid)
        if stats is not None:
            stats.update(seconds=time.monotonic() - started, peak_mib=round(peak / 2**20, 1) if peak else None,
                         longest_step_seconds=longest, pid=child.pid)


def _send(stream, payload):
    """A payload written to the child's stdin; a child that ended before taking it all ends the write."""
    with contextlib.suppress(OSError, ValueError):
        stream.write(payload)
        stream.flush()


class _Ceiling(Exception):
    def __init__(self, peak):
        super().__init__()
        self.peak = peak


def _message(body):
    """A JSON frame as (key, value), or _Bad."""
    if len(body) > MAX_FRAME or body[:1] != b"{":
        raise _Bad("a frame that is not JSON")
    try:
        message = json.loads(body)
    except (ValueError, RecursionError):  # RecursionError: nested past the parser's depth
        raise _Bad("a frame that is not JSON") from None
    if type(message) is not dict or len(message) != 1:
        raise _Bad("a frame of other fields")
    return next(iter(message.items()))


def _number(value):
    """A finite number: a box's edge or a confidence (a non-finite one is not JSON the database keeps)."""
    return type(value) is float and math.isfinite(value) or type(value) is int and abs(value) < 2**53


def _count(value):
    """A page, an offset or a count: never negative, and within what the database stores."""
    return type(value) is int and 0 <= value < 2**53


def _optional_count(value):
    return value is None or _count(value)


def _text(value):
    """A string the database can store: no unpaired surrogate (UTF-8 has none)."""
    return type(value) is str and not _SURROGATE.search(value)


def _heading(value):
    """A section path's heading, as extraction._Sections keeps one: not empty, and cut to its length."""
    return _text(value) and 0 < len(value) <= extraction.MAX_HEADING_CHARS


_ERRORS = {"unreadable_file", "encrypted_file", "ocr_failed", "file_missing", "no_page", "internal"}
_KINDS = {"paragraph", "table", "caption", "reference", "abstract", "title"}  # the passages table's
_SURROGATE = re.compile("[\ud800-\udfff]")
_TYPE = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,99}")
_WHERE = re.compile(r"[A-Za-z0-9_.-]{1,100}:\d{1,7}")


class _Received:
    """What a child has sent, frame by frame. A wrong frame before `ready` is the child's own
    failure (ChildError); after it, the file's (unreadable_file)."""

    def __init__(self, kind):
        self.expected = list(extraction.extractor_of(kind))
        self.ready = False
        self.exit = None

    def bad(self, why):
        log.warning("a reading's child sent %s; it was stopped", why)
        return extraction.Unreadable() if self.ready else ChildError("frame")

    def started(self, key, value):
        """The first frame: ready, naming the extractor version the parent reads as, unless the child
        failed as it started (an internal error, as when its parser does not import)."""
        if key == "error" and type(value) is list and value[:1] == ["internal"]:
            self.failed(value)
        if key != "ready":
            raise _Bad("a frame before ready")
        if value != self.expected:
            log.error("a reading's child names another extractor version")
            raise ChildError("version")
        self.ready = True

    errors = _ERRORS - {"no_page"}  # what a reading's child may report

    def failed(self, value):
        if type(value) is not list or not value or type(value[0]) is not str or value[0] not in self.errors:
            raise _Bad("an error that is not one")
        code = value[0]
        if code == "file_missing":
            raise FileNotFoundError("the stored file is missing or changed")
        if code == "no_page":
            raise IndexError("no such page")
        if code == "internal":
            kind = value[1] if len(value) > 1 and type(value[1]) is str and _TYPE.fullmatch(value[1]) else "unknown"
            where = value[2] if len(value) > 2 and type(value[2]) is str and _WHERE.fullmatch(value[2]) else "unknown"
            log.error("a reading's child failed unexpectedly (%s at %s)", kind, where)
            raise ChildError("internal")
        raise extraction.Unreadable(code)

    def ended(self):
        """Raised where the child ended without its result: before ready, ChildError."""
        if not self.ready:
            log.error("a reading's child ended before it was ready (exit %s)", self.exit)
            raise ChildError("ended")
        log.warning("a reading's child ended before its result (exit %s)", self.exit)
        raise extraction.Unreadable()


class _Reading(_Received):
    """A reading's frames, each field checked against what the extraction promises (backend/extraction.py,
    section 7.1): a passage of 1 to MAX_PASSAGE characters; a PDF's passages on pages from 1, in page
    order, within the document's pages, and no other format's on a page; offsets both absent or both
    there, the start at most the end (a PDF's are the lowest PDFium index among its characters
    and one past the highest's last UTF-16 unit); a PDF's rectangles at most one for each character,
    each with its left at most its right and its top at most its bottom; a recognized passage's confidence from 0 to 1; no
    boxes outside a PDF; a PDF's scanned pages at most its pages, ocr_needed only with some; and no
    pages or scanned pages for another format. Anything else is a wrong frame."""

    def __init__(self, kind, progress):
        super().__init__(kind)
        self.pdf = kind == extraction.PDF
        self.progress, self.passages, self.done = progress, [], None
        self.chars = self.rects = self.built = self.page = 0  # page: the last passage's
        self.path = []  # the last passage's section path, which the next one shares when it is the same

    def take(self, body):
        key, value = _message(body)
        if not self.ready:
            return self.started(key, value)
        if self.done is not None:
            raise _Bad("a frame after done")
        if key == "beat":
            return
        if key == "progress":
            if type(value) is not list or len(value) != 2 or not all(map(_count, value)) or value[0] > value[1]:
                raise _Bad("a progress that is not one")
            return self.progress(*value)
        if key == "passage":
            return self.passages.append(self._passage(value))
        if key == "done":
            if type(value) is not list or len(value) != 3 or not _optional_count(value[0]) \
                    or not _count(value[1]) or value[2] not in ("complete", "ocr_needed"):
                raise _Bad("a done that is not one")
            pages, ocr_pages, status = value
            if (not self.pdf and (pages is not None or ocr_pages or status != "complete")) \
                    or (self.pdf and (pages is None or ocr_pages > pages or self.page > pages
                                      or (status == "ocr_needed" and not ocr_pages))):
                raise _Bad("a done its reading does not agree with")
            self.done = value
            return
        if key == "error":
            return self.failed(value)
        raise _Bad("a frame of other fields")

    def _passage(self, value):
        """A passage, its fields checked as the database will take them, and counted against the
        reading's bounds."""
        if type(value) is not list or len(value) != 7:
            raise _Bad("a passage that is not one")
        kind, text, page, path, start, end, boxes = value
        if type(kind) is not str or kind not in _KINDS or not _text(text) or not _optional_count(page) \
                or type(path) is not list or len(path) > MAX_SECTION_DEPTH or not all(map(_heading, path)) \
                or not _optional_count(start) or not _optional_count(end):
            raise _Bad("a passage that is not one")
        if not 0 < len(text) <= extraction.MAX_PASSAGE or (start is None) != (end is None) \
                or (start is not None and start > end) \
                or (page is None if self.pdf else page is not None) or (self.pdf and not self.page <= page) \
                or (page == 0) or (not self.pdf and boxes is not None):
            raise _Bad("a passage its reading does not agree with")
        rects = self._boxes(boxes)
        if rects > len(text):
            raise _Bad("a passage its reading does not agree with")
        self.page = page or 0
        self.chars += len(text)
        self.built += sum(map(len, path))
        self.rects += rects
        if len(self.passages) >= MAX_PASSAGES or self.chars > extraction.MAX_TEXT_CHARS \
                or self.built > extraction.MAX_BUILT_CHARS or self.rects > extraction.MAX_RECTS:
            raise _Bad("more than a reading's bounds allow")
        if path == self.path:
            path = self.path
        self.path = path
        return extraction.Passage(kind, text, page, path, start, end, boxes)

    @staticmethod
    def _boxes(boxes):
        """The number of rectangles in a passage's boxes, their shape checked: None, or rectangles
        (four numbers each) and a recognized passage's confidence."""
        if boxes is None:
            return 0
        if type(boxes) is not dict or not boxes or not set(boxes) <= {"rects", "ocr"}:
            raise _Bad("boxes that are not boxes")
        rects = boxes.get("rects", [])
        if type(rects) is not list or not all(type(r) is list and len(r) == 4 and all(map(_number, r))
                                              and r[0] <= r[2] and r[1] <= r[3] for r in rects):
            raise _Bad("boxes that are not boxes")
        if "ocr" in boxes and (type(boxes["ocr"]) is not dict or list(boxes["ocr"]) != ["confidence"]
                               or not _number(boxes["ocr"]["confidence"]) or not 0 <= boxes["ocr"]["confidence"] <= 1):
            raise _Bad("boxes that are not boxes")
        return len(rects)

    def result(self):
        if self.done is None or self.exit != 0:
            self.ended()
        pages, ocr_pages, status = self.done
        return extraction.Extracted(*self.expected, self.passages, pages, ocr_pages, status)


class _Render(_Received):
    errors = _ERRORS  # a page image's child may also report a page it does not have

    def __init__(self):
        super().__init__(extraction.PDF)
        self.image = None

    def take(self, body):
        if self.ready and self.image is None and body.startswith(_PNG):
            # Its header, as render_page writes it: an image within MAX_PAGE_PIXELS and MAX_PAGE_SIDE, a
            # pixel past it allowed (pypdfium2 rounds a side up from the scale that side bound gives).
            width, height = struct.unpack(">II", body[16:24]) if body[12:16] == b"IHDR" else (0, 0)
            if not (1 <= width <= extraction.MAX_PAGE_SIDE + 1 and 1 <= height <= extraction.MAX_PAGE_SIDE + 1
                    and width * height <= extraction.MAX_PAGE_PIXELS):
                raise _Bad("an image past its bounds")
            self.image = body
            return
        key, value = _message(body)
        if not self.ready:
            return self.started(key, value)
        if self.image is not None:
            raise _Bad("a frame after the image")
        if key == "beat":
            return
        if key == "error":
            return self.failed(value)
        raise _Bad("a frame of other fields")

    def result(self):
        if self.image is None or self.exit != 0:
            self.ended()
        return self.image


class _References(_Received):
    """A reference file's frames (S1-14): its records, each one reference_files.parse makes
    (reference_files.valid) and counted against its bounds (MAX_RECORDS, and MAX_CHARS together),
    then done with the format it was read as and the records it skipped, by reason. Anything else
    is a wrong frame."""

    errors = {"unreadable_file", "unsupported_reference_file", "no_records", "too_many_records",
              "reference_file_too_large", "internal"}

    def __init__(self):
        self.expected = list(reference_files.PARSER)
        self.ready = False
        self.exit = None
        self.records, self.done, self.chars = [], None, 0

    def take(self, body):
        key, value = _message(body)
        if not self.ready:
            return self.started(key, value)
        if self.done is not None:
            raise _Bad("a frame after done")
        if key == "beat":
            return
        if key == "record":
            if len(self.records) >= reference_files.MAX_RECORDS or not reference_files.valid(value):
                raise _Bad("a record that is not one")
            self.chars += reference_files.size(value)
            if self.chars > reference_files.MAX_CHARS:
                raise _Bad("more than a file's records may hold")
            return self.records.append(value)
        if key == "done":
            skipped = value.get("skipped") if type(value) is dict and set(value) == {"format", "skipped"} else None
            if value.get("format") not in reference_files.FORMATS or type(skipped) is not dict \
                    or not all(reason in reference_files.SKIPPED and _count(n) and n for reason, n in skipped.items()) \
                    or not (self.records or skipped):
                raise _Bad("a done that is not one")
            self.done = value
            return
        if key == "error":
            return self.failed(value)
        raise _Bad("a frame of other fields")

    def result(self):
        if self.done is None or self.exit != 0:
            self.ended()
        return self.records, self.done["skipped"], self.done["format"]


# The child


def _end(child):
    """End the child, whatever it is doing, with every process in its group, and reap it: its exit status.
    The group is ended again once the child has ended, before it is reaped (its pid, the group's id, is no
    other process's until then): a sentinel the child makes just as the first kill comes is not ended by
    it, and would stop itself in a group orphaned already, which no SIGHUP ends, and stay stopped for good.
    A child reaped already is left alone, as its pid may be another process's."""
    if child.returncode is not None:
        return child.returncode
    with contextlib.suppress(ProcessLookupError, PermissionError):  # EPERM: a group of zombies only
        os.killpg(child.pid, signal.SIGKILL)  # the child and its sentinel
    with contextlib.suppress(ProcessLookupError):
        os.kill(child.pid, signal.SIGKILL)  # a child that had not made its group yet
    os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)  # ended, not reaped
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(child.pid, signal.SIGKILL)  # a sentinel made as the first kill came
    return child.wait()


# socket.__new__: no socket is made at all, so none can connect, send or look a name up: a connection
# to a host name would resolve it before its own audit event (tests/network_guard.py's note), and the
# C socket class can be used directly. The rest refuse lookups and process starts.
_REFUSED = {"socket.__new__", "socket.connect", "socket.sendto", "socket.sendmsg", "socket.getaddrinfo",
            "socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo", "subprocess.Popen", "os.system",
            "os.exec", "os.posix_spawn", "os.spawn", "os.fork", "os.forkpty", "pty.spawn"}


def _refuse(event, args):
    if event in _REFUSED:
        raise PermissionError(f"a reading opens no connection and starts no process ({event})")


def _sentinel():
    """A stopped process in the child's own process group (the parent starts the child in a group
    of its own), holding none of its pipes. When the app dies, however it dies, the group is left
    orphaned with a stopped member, and the kernel sends every member SIGHUP (POSIX's orphaned
    process groups), whose default action ends the child whatever it is doing, a parser holding the
    GIL in native code included: no Python code of the child's need run. When the child ends first,
    the same rule ends the sentinel. Returns its pid once it has stopped; ends the child at once if the
    app died before then (its group was orphaned with no stopped member to bring the SIGHUP)."""
    signal.signal(signal.SIGHUP, signal.SIG_DFL)  # never inherited ignored,
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGHUP})  # nor blocked by the thread that started it
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)  # its sentinel waited for and reaped, never reaped unasked
    parent = os.getppid()
    pid = os.fork()
    if pid == 0:  # the sentinel: no Python beyond these calls
        os.closerange(0, 1024)
        os.kill(os.getpid(), signal.SIGSTOP)
        os._exit(0)
    _, status = os.waitpid(pid, os.WUNTRACED)
    if not os.WIFSTOPPED(status):  # it ended before it stopped, and this wait reaped it: no sentinel, and its
        os._exit(1)  # pid is no longer the child's to signal; no start (the parent reads it as a failed start)
    # Stopped: from now on the app's death brings the SIGHUP (and the app watches that it stays so).
    if os.getppid() != parent or parent == 1:  # the app died before: no SIGHUP will come
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        os._exit(0)
    return pid


class _Out:
    """The child's frames, on a copy of its stdout."""

    def __init__(self, fd):
        self.stream, self.sent = os.fdopen(fd, "wb", buffering=1 << 16), time.monotonic()

    def send(self, key, value, flush=True):
        self.raw(json.dumps({key: value}, separators=(",", ":")).encode(), flush)

    def raw(self, body, flush=True):
        self.stream.write(struct.pack(">I", len(body)))
        self.stream.write(body)
        if flush:
            self.stream.flush()
            self.sent = time.monotonic()

    def beat(self):
        """stop() for the extractor: nothing stops it here (the parent ends the child), but it says
        the reading moves, at most every BEAT_SECONDS."""
        if time.monotonic() - self.sent >= BEAT_SECONDS:
            self.send("beat", 1)


def _where(error):
    """Where an error was raised, as file:line, without its message (backend.runs._where)."""
    frames = traceback.extract_tb(error.__traceback__)
    return f"{frames[-1].filename.replace('\\', '/').rsplit('/', 1)[-1]}:{frames[-1].lineno}" if frames else "unknown"


def _request():
    """The parent's one request from stdin: a length and a JSON object, then, for a reference file,
    its bytes (its size, at most reference_files.MAX_BYTES): (request, those bytes)."""
    data = b""
    while len(data) < 4 or len(data) < 4 + int.from_bytes(data[:4], "big"):
        if len(data) >= 4 and int.from_bytes(data[:4], "big") > MAX_REQUEST:
            raise ValueError("the request is too long")
        chunk = os.read(0, 4096)
        if not chunk:
            raise EOFError("no request")
        data += chunk
    end = 4 + int.from_bytes(data[:4], "big")
    request, payload = json.loads(data[:end][4:]), bytearray(data[end:])
    size = request.get("size", 0) if request.get("op") == "references" else 0
    if not (type(size) is int and 0 <= size <= reference_files.MAX_BYTES):
        raise ValueError("the payload is too long")
    while len(payload) < size:
        chunk = os.read(0, min(1 << 20, size - len(payload)))
        if not chunk:
            raise EOFError("a payload cut short")
        payload += chunk
    return request, bytes(payload)


def _orphaned(sentinel):
    """Read stdin to its end, which comes when the app dies (it never closes it while the child lives), then end the
    child's sentinel and the child (_gone)."""
    while os.read(0, 4096):
        pass
    _gone(sentinel, 0)


def _gone(sentinel, status):
    """A pipe of the child's has ended, which only the app's death brings while the child lives: end its sentinel, then
    the child, with status, in two consecutive calls. A child that exited alone here could leave its sentinel stopped
    for good wherever no SIGHUP follows: as its app is taken down (its exit can come before the kernel finds its group
    orphaned, and then nothing does), and in the window the module's docstring names. The sentinel is signalled by its
    own pid, which is no other process's while the child has not waited for it (_sentinel); no group is signalled, so
    nothing else is reached, however the child was started. Between the two calls the child is without its sentinel:
    another thread of its that took the GIL there into native code would keep it alive until that code returned. The
    child ends without Python's exit, so its exit handlers do not run: nothing of its own runs once its sentinel is
    gone."""
    try:
        os.kill(sentinel, signal.SIGKILL)
    finally:
        os._exit(status)


def _file(path, sha256):
    """The stored file's bytes, checked against their hash (as ContentStore.read), or None."""
    try:
        data = Path(path).read_bytes()
    except FileNotFoundError:
        return None
    return data if hashlib.sha256(data).hexdigest() == sha256 else None


def main():
    """The child: one request, one reading or page image, its frames on stdout. Its sentinel ends with
    it: the child's own end leaves its group orphaned with the stopped sentinel, which the kernel's
    SIGHUP ends (and launchd reaps). It is not ended here first: the app takes a sentinel gone while
    the child still runs for one lost (_run). Only where a pipe of the child's ends does the child end
    its sentinel itself (_gone): at its stdin's end (_orphaned), and here where the end comes under its
    own thread (its request or a reference file's payload cut short, before the stdin watch exists; a
    frame the app no longer takes), with the status the exception gave before. Not covered: a child
    that ends for another reason in the instant its app is taken down, above all its normal end after
    its last frame, can still leave its sentinel."""
    sentinel = _sentinel()  # before the audit hook, which refuses a fork, and before any thread
    try:
        return _child(sentinel)
    except (EOFError, BrokenPipeError):  # its stdin ended early, or its stdout is closed
        _gone(sentinel, 1)


def _child(sentinel):
    sys.addaudithook(_refuse)
    out = _Out(os.dup(1))
    quiet = os.open(os.devnull, os.O_WRONLY)
    os.dup2(quiet, 1)
    os.dup2(quiet, 2)
    os.close(quiet)
    request, payload = _request()  # read whole before _orphaned reads on
    threading.Thread(target=_orphaned, args=(sentinel,), daemon=True).start()
    try:
        if request["op"] == "references":  # a reference file, its bytes sent with the request (S1-14)
            out.send("ready", list(reference_files.PARSER))
            records, skipped, kind = reference_files.parse(payload, out.beat)
            payload = None
            for csl in records:
                out.send("record", csl, flush=False)
            out.send("done", {"format": kind, "skipped": skipped})
            return 0
        kind = request["kind"] if request["op"] == "read" else extraction.PDF
        out.send("ready", list(extraction.extractor_of(kind)))
        data = _file(request["path"], request["sha256"])
        if data is None:
            out.send("error", ["file_missing"])
        elif request["op"] == "read":
            extracted = extraction.extract(data, kind, out.beat,
                                           lambda done, total: out.send("progress", [done, total]))
            data = None
            for p in extracted.passages:
                out.send("passage", [p.kind, p.text, p.page, p.section_path, p.char_start, p.char_end, p.boxes],
                         flush=False)
            out.send("done", [extracted.pages, extracted.ocr_pages, extracted.status])
        else:
            try:
                image = extraction.render_page(data, request["number"], request["scale"])
            except IndexError:  # render_page's own: no such page
                out.send("error", ["no_page"])
            else:
                data = None
                out.raw(image)
    except extraction.Unreadable as unreadable:
        out.send("error", [unreadable.code])
    except Exception as error:  # a defect, not the file: logged by the parent as its type and place
        out.send("error", ["internal", type(error).__name__, _where(error)])
    return 0


if __name__ == "__main__":
    sys.exit(main())
