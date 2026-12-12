#!/usr/bin/env python3
"""Find the longest line in a (potentially huge) text file.

The scanner works on raw bytes and streams the input in fixed-size chunks,
so memory use stays roughly constant no matter how large the file is or how
long its longest line is. Lines are split on ``\\n``; a single trailing
``\\r`` (CRLF files) is treated as part of the terminator and is not counted
in the line length. A final line without a trailing newline is still a line.
An empty file has no lines; a file ending in ``\\n`` does not gain an extra
empty line after it.

Two scan strategies are available:

``stream``
    Chunked reading. Works on regular files and on stdin. For regular
    files only offsets and lengths are tracked while scanning; the winning
    line is read back afterwards if its character count or text is needed.
    For stdin (not seekable) the current line's bytes are retained, so
    memory there is proportional to the longest line seen so far.

``mmap``
    Memory-maps a regular file and searches for newlines in place. Avoids
    copying chunk data, at the cost of one Python-level loop iteration per
    line. Not available for stdin.

Character counts are Unicode code points after decoding the winning line
as UTF-8 with ``errors="replace"``, so arbitrary binary content is handled
gracefully instead of raising.
"""

from __future__ import annotations

import argparse
import codecs
import json
import mmap
import os
import sys
from dataclasses import dataclass, field
from typing import BinaryIO, List, Optional, Sequence, Tuple

DEFAULT_CHUNK_SIZE = 1024 * 1024  # 1 MiB
DEFAULT_MAX_TIES = 1000
DEFAULT_MAX_SHOW = 200

_CR = 0x0D  # '\r'


@dataclass
class LineInfo:
    """One longest line: where it is and how long it is."""

    line_number: int  # 1-based
    byte_length: int  # excluding the newline terminator (and a trailing CR)
    offset: int  # byte offset of the first byte of the line in the input
    char_length: Optional[int] = None  # filled in by enrich()
    # Retained bytes, only when the input was not seekable (stdin).
    data: Optional[bytes] = field(default=None, repr=False)


@dataclass
class ScanResult:
    """Outcome of a scan."""

    lines: List[LineInfo]  # longest line(s); empty if the input had no lines
    total_lines: int
    total_bytes: int
    ties_truncated: bool = False  # True if --all hit the tie cap


class _Best:
    """Tracks the longest line(s) seen so far."""

    def __init__(self, all_ties: bool, max_ties: int) -> None:
        self.all_ties = all_ties
        self.max_ties = max_ties
        self.best_len = -1
        self.lines: List[LineInfo] = []
        self.ties_truncated = False

    def consider(
        self,
        line_number: int,
        byte_length: int,
        offset: int,
        data: Optional[bytes],
    ) -> None:
        if byte_length > self.best_len:
            self.best_len = byte_length
            self.lines = [LineInfo(line_number, byte_length, offset, data=data)]
            self.ties_truncated = False
        elif byte_length == self.best_len and self.all_ties:
            if len(self.lines) < self.max_ties:
                self.lines.append(
                    LineInfo(line_number, byte_length, offset, data=data)
                )
            else:
                self.ties_truncated = True


def _trim_cr(data: bytes) -> bytes:
    return data[:-1] if data.endswith(b"\r") else data


def scan_stream(
    stream: BinaryIO,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    all_ties: bool = False,
    max_ties: int = DEFAULT_MAX_TIES,
    retain_bytes: bool = False,
) -> ScanResult:
    """Scan a binary stream in chunks and return the longest line(s).

    With ``retain_bytes`` the bytes of the current line (and of the winning
    line) are kept in memory; use this for non-seekable input such as stdin.
    Without it, only lengths and offsets are tracked.
    """
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")

    best = _Best(all_ties, max_ties)
    total_bytes = 0
    completed_lines = 0

    line_number = 1
    line_start = 0  # offset of the current line's first byte
    cur_len = 0  # bytes of the current line accumulated so far
    cur_last = -1  # last byte value of the current line, -1 if none yet
    cur_data = bytearray() if retain_bytes else None
    saw_any = False
    ended_with_newline = False

    while True:
        chunk = stream.read(chunk_size)
        if not chunk:
            break
        saw_any = True
        total_bytes += len(chunk)
        ended_with_newline = chunk.endswith(b"\n")

        parts = chunk.split(b"\n")
        if len(parts) == 1:
            # No newline in this chunk: the whole chunk extends the
            # current line, which may span many chunks.
            cur_len += len(chunk)
            cur_last = chunk[-1]
            if cur_data is not None:
                cur_data += chunk
            continue

        # parts[0] completes the line that was in progress.
        head = parts[0]
        cur_len += len(head)
        if head:
            cur_last = head[-1]
        if cur_data is not None:
            cur_data += head
        effective = cur_len - (1 if cur_last == _CR else 0)
        if effective >= best.best_len:
            data = None
            if cur_data is not None:
                data = _trim_cr(bytes(cur_data))
            best.consider(line_number, effective, line_start, data)
        completed_lines += 1
        line_start += cur_len + 1  # +1 for the '\n'
        line_number += 1

        # Middle parts are complete lines contained in this chunk.
        middle = parts[1:-1]
        if middle:
            # Fast path: if even the longest raw line in this chunk cannot
            # beat (or, with all_ties, tie) the current best, skip the
            # per-line loop entirely. Effective length never exceeds raw
            # length, so this is exact, not a heuristic.
            middle_max = max(map(len, middle))
            threshold = best.best_len if all_ties else best.best_len + 1
            if middle_max >= threshold:
                for seg in middle:
                    seg_len = len(seg)
                    effective = seg_len - (1 if seg.endswith(b"\r") else 0)
                    if effective >= best.best_len:
                        data = _trim_cr(seg) if retain_bytes else None
                        best.consider(line_number, effective, line_start, data)
                    completed_lines += 1
                    line_start += seg_len + 1
                    line_number += 1
            else:
                completed_lines += len(middle)
                line_start += sum(map(len, middle)) + len(middle)
                line_number += len(middle)

        # The last part starts a new line that continues into later chunks.
        tail = parts[-1]
        cur_len = len(tail)
        cur_last = tail[-1] if tail else -1
        if cur_data is not None:
            cur_data = bytearray(tail)

    if saw_any and not ended_with_newline:
        # Final line without a trailing newline.
        effective = cur_len - (1 if cur_last == _CR else 0)
        if effective >= best.best_len:
            data = None
            if cur_data is not None:
                data = _trim_cr(bytes(cur_data))
            best.consider(line_number, effective, line_start, data)
        completed_lines += 1

    return ScanResult(
        lines=best.lines,
        total_lines=completed_lines,
        total_bytes=total_bytes,
        ties_truncated=best.ties_truncated,
    )


def scan_mmap(
    path: str,
    all_ties: bool = False,
    max_ties: int = DEFAULT_MAX_TIES,
) -> ScanResult:
    """Scan a regular file through a memory map."""
    best = _Best(all_ties, max_ties)
    size = os.path.getsize(path)
    if size == 0:
        return ScanResult(lines=[], total_lines=0, total_bytes=0)

    completed_lines = 0
    with open(path, "rb") as fh:
        with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
            pos = 0
            line_number = 1
            find = mm.find
            while True:
                idx = find(b"\n", pos)
                if idx == -1:
                    break
                effective = idx - pos
                if effective > 0 and mm[idx - 1] == _CR:
                    effective -= 1
                if effective >= best.best_len:
                    best.consider(line_number, effective, pos, None)
                completed_lines += 1
                line_number += 1
                pos = idx + 1
            if pos < size:
                effective = size - pos
                if mm[size - 1] == _CR:
                    effective -= 1
                if effective >= best.best_len:
                    best.consider(line_number, effective, pos, None)
                completed_lines += 1

    return ScanResult(
        lines=best.lines,
        total_lines=completed_lines,
        total_bytes=size,
        ties_truncated=best.ties_truncated,
    )


def _count_chars_in_region(fh: BinaryIO, offset: int, length: int) -> int:
    """Count Unicode code points in a byte region, decoding UTF-8 with
    replacement, without materialising the whole region."""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    fh.seek(offset)
    remaining = length
    count = 0
    while remaining > 0:
        block = fh.read(min(DEFAULT_CHUNK_SIZE, remaining))
        if not block:
            break
        remaining -= len(block)
        count += len(decoder.decode(block))
    count += len(decoder.decode(b"", final=True))
    return count


def enrich(result: ScanResult, path: Optional[str]) -> None:
    """Fill in ``char_length`` for each winning line.

    For a regular file the line bytes are read back from ``path``; for
    stdin scans the retained bytes are used.
    """
    if path is not None:
        with open(path, "rb") as fh:
            for line in result.lines:
                line.char_length = _count_chars_in_region(
                    fh, line.offset, line.byte_length
                )
    else:
        for line in result.lines:
            data = line.data if line.data is not None else b""
            line.char_length = len(data.decode("utf-8", errors="replace"))


def read_line_text(
    line: LineInfo, path: Optional[str], max_chars: int
) -> Tuple[str, bool]:
    """Return (display text, was_truncated) for a winning line.

    At most ``max_chars`` characters are returned. Control characters other
    than tab are replaced with U+FFFD so binary content cannot scramble the
    terminal.
    """
    # Read a bounded prefix: at most 4 bytes per UTF-8 character, plus a
    # little slack so we can tell whether truncation happened.
    byte_cap = min(line.byte_length, (max_chars + 1) * 4 + 4)
    if path is not None:
        with open(path, "rb") as fh:
            fh.seek(line.offset)
            raw = fh.read(byte_cap)
    else:
        raw = (line.data or b"")[:byte_cap]

    text = raw.decode("utf-8", errors="replace")
    truncated = line.byte_length > byte_cap or len(text) > max_chars
    if len(text) > max_chars:
        text = text[:max_chars]
    text = "".join(
        ch if (ch == "\t" or ch.isprintable()) else "\ufffd" for ch in text
    )
    return text, truncated


def find_longest(
    path: Optional[str],
    strategy: str = "stream",
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    all_ties: bool = False,
    max_ties: int = DEFAULT_MAX_TIES,
    stdin: Optional[BinaryIO] = None,
) -> ScanResult:
    """Find the longest line(s) in ``path`` (or stdin when ``path`` is None
    or ``"-"``) and fill in character counts."""
    if path is None or path == "-":
        if strategy == "mmap":
            raise ValueError("the mmap strategy needs a regular file, not stdin")
        stream = stdin if stdin is not None else sys.stdin.buffer
        result = scan_stream(
            stream,
            chunk_size=chunk_size,
            all_ties=all_ties,
            max_ties=max_ties,
            retain_bytes=True,
        )
        enrich(result, None)
        return result

    if strategy == "mmap":
        result = scan_mmap(path, all_ties=all_ties, max_ties=max_ties)
    elif strategy == "stream":
        with open(path, "rb") as fh:
            result = scan_stream(
                fh,
                chunk_size=chunk_size,
                all_ties=all_ties,
                max_ties=max_ties,
                retain_bytes=False,
            )
    else:
        raise ValueError(f"unknown strategy: {strategy!r}")
    enrich(result, path)
    return result


def _format_human(
    result: ScanResult,
    source_label: str,
    path: Optional[str],
    show: bool,
    max_show: int,
) -> str:
    out: List[str] = []
    out.append(f"source: {source_label}")
    out.append(f"total lines: {result.total_lines}")
    out.append(f"total bytes: {result.total_bytes}")
    if not result.lines:
        out.append("longest line: none (input has no lines)")
        return "\n".join(out)

    if len(result.lines) == 1:
        out.append("longest line:")
    else:
        out.append(f"longest lines ({len(result.lines)} tied):")
    for line in result.lines:
        out.append(
            f"  line {line.line_number}: {line.byte_length} bytes, "
            f"{line.char_length} characters (offset {line.offset})"
        )
        if show:
            text, truncated = read_line_text(line, path, max_show)
            suffix = " ... [truncated]" if truncated else ""
            out.append(f"    {text}{suffix}")
    if result.ties_truncated:
        out.append("note: more lines are tied for longest than were listed")
    return "\n".join(out)


def _format_json(
    result: ScanResult,
    source_label: str,
    path: Optional[str],
    show: bool,
    max_show: int,
) -> str:
    entries = []
    for line in result.lines:
        entry = {
            "line_number": line.line_number,
            "byte_length": line.byte_length,
            "char_length": line.char_length,
            "offset": line.offset,
        }
        if show:
            text, truncated = read_line_text(line, path, max_show)
            entry["text"] = text
            entry["text_truncated"] = truncated
        entries.append(entry)
    payload = {
        "source": source_label,
        "total_lines": result.total_lines,
        "total_bytes": result.total_bytes,
        "longest": entries,
        "ties_truncated": result.ties_truncated,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="longest-line",
        description="Find the longest line in a file (or stdin), streaming "
        "in chunks so huge files and huge lines are fine.",
    )
    parser.add_argument(
        "file",
        nargs="?",
        default="-",
        help="file to scan (default: read stdin; '-' also means stdin)",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help=f"list every line tied for longest (capped at {DEFAULT_MAX_TIES})",
    )
    parser.add_argument(
        "--show",
        action="store_true",
        help="print the longest line's text (truncated, see --max-show)",
    )
    parser.add_argument(
        "--max-show",
        type=int,
        default=DEFAULT_MAX_SHOW,
        metavar="N",
        help=f"max characters of line text to print (default {DEFAULT_MAX_SHOW})",
    )
    parser.add_argument(
        "--strategy",
        choices=("stream", "mmap"),
        default="stream",
        help="scan strategy (default: stream; mmap needs a regular file)",
    )
    parser.add_argument(
        "--chunk-size",
        type=int,
        default=DEFAULT_CHUNK_SIZE,
        metavar="BYTES",
        help=f"stream chunk size in bytes (default {DEFAULT_CHUNK_SIZE})",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit JSON instead of human-readable text",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.chunk_size <= 0:
        print("error: --chunk-size must be positive", file=sys.stderr)
        return 2
    if args.max_show < 0:
        print("error: --max-show must be >= 0", file=sys.stderr)
        return 2

    is_stdin = args.file == "-"
    path = None if is_stdin else args.file
    label = "<stdin>" if is_stdin else args.file

    try:
        result = find_longest(
            path,
            strategy=args.strategy,
            chunk_size=args.chunk_size,
            all_ties=args.all,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(_format_json(result, label, path, args.show, args.max_show))
    else:
        print(_format_human(result, label, path, args.show, args.max_show))
    return 0


if __name__ == "__main__":
    sys.exit(main())
