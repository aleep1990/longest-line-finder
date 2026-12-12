#!/usr/bin/env python3
"""Benchmark the longest-line strategies on a large synthetic log file.

Generates a log-like file (default ~512 MiB) with one planted very long
line, then times three approaches in separate child processes so peak RSS
is measured cleanly for each:

- ``stream``  chunked streaming scan (longest_line.scan_stream)
- ``mmap``    memory-mapped scan (longest_line.scan_mmap)
- ``naive``   ``max(file, key=len)`` line iteration, the obvious one-liner

Every result is verified against the planted line. The generated file is
deleted afterwards unless ``--keep`` is given.

Usage: python3 benchmark.py [--size-mib 512] [--long-line-mib 1] [--keep]
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))

# Child-process runner: executes one strategy and reports
# "line_number byte_length peak_rss_kib" on stdout.
CHILD = r"""
import resource
import sys

sys.path.insert(0, {here!r})
strategy, path = sys.argv[1], sys.argv[2]

if strategy == "naive":
    best_len = -1
    best_no = 0
    with open(path, "rb") as fh:
        for i, raw in enumerate(fh, start=1):
            content = raw.rstrip(b"\n").rstrip(b"\r")
            if len(content) > best_len:
                best_len = len(content)
                best_no = i
    line_number, byte_length = best_no, best_len
else:
    import longest_line as ll

    result = ll.find_longest(path, strategy=strategy)
    line = result.lines[0]
    line_number, byte_length = line.line_number, line.byte_length

peak_kib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
print(line_number, byte_length, peak_kib)
"""


def generate(path: str, size_bytes: int, long_line_bytes: int):
    """Write a log-like file with one planted long line.

    Returns (planted_line_number, planted_length, actual_size).
    """
    # A block of varied log-like lines, repeated. Line lengths vary so the
    # scanner cannot shortcut on uniform input.
    block_lines = []
    for i in range(1024):
        block_lines.append(
            b"2026-12-09T04:%02d:%02dZ INFO  worker-%d request handled "
            b"path=/api/v1/items/%d status=200 bytes=%d ms=%d\n"
            % (i % 60, (i * 7) % 60, i % 16, i * 37 % 100000, 200 + i, i % 90)
        )
    block = b"".join(block_lines)
    lines_per_block = len(block_lines)

    planted = b"X" * long_line_bytes + b"\n"
    half = size_bytes // 2

    written = 0
    line_number = 0
    planted_line_number = None
    with open(path, "wb") as fh:
        while written < half:
            fh.write(block)
            written += len(block)
            line_number += lines_per_block
        fh.write(planted)
        written += len(planted)
        line_number += 1
        planted_line_number = line_number
        while written < size_bytes:
            fh.write(block)
            written += len(block)
            line_number += lines_per_block
    return planted_line_number, long_line_bytes, written


def run_strategy(strategy: str, path: str, size_bytes: int):
    code = CHILD.format(here=HERE)
    start = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-c", code, strategy, path],
        capture_output=True,
        text=True,
    )
    elapsed = time.perf_counter() - start
    if proc.returncode != 0:
        raise RuntimeError(f"{strategy} failed:\n{proc.stderr}")
    line_number, byte_length, peak_kib = (
        int(part) for part in proc.stdout.split()
    )
    mib_per_s = (size_bytes / (1024 * 1024)) / elapsed
    return {
        "strategy": strategy,
        "seconds": elapsed,
        "mib_per_s": mib_per_s,
        "peak_rss_mib": peak_kib / 1024,
        "line_number": line_number,
        "byte_length": byte_length,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size-mib", type=int, default=512)
    parser.add_argument("--long-line-mib", type=int, default=1)
    parser.add_argument("--keep", action="store_true",
                        help="keep the generated file")
    parser.add_argument("--file", default=os.path.join(HERE, "bench-data.log"),
                        help="where to generate the test file")
    args = parser.parse_args()

    size_bytes = args.size_mib * 1024 * 1024
    long_line_bytes = args.long_line_mib * 1024 * 1024

    print(f"generating ~{args.size_mib} MiB log file at {args.file} ...")
    planted_no, planted_len, actual_size = generate(
        args.file, size_bytes, long_line_bytes
    )
    print(
        f"actual size {actual_size / (1024 * 1024):.1f} MiB, "
        f"planted longest line #{planted_no} ({planted_len} bytes)"
    )

    try:
        rows = []
        for strategy in ("stream", "mmap", "naive"):
            row = run_strategy(strategy, args.file, actual_size)
            ok = (
                row["line_number"] == planted_no
                and row["byte_length"] == planted_len
            )
            row["ok"] = ok
            rows.append(row)
            print(
                f"{strategy:7s} {row['seconds']:6.2f}s  "
                f"{row['mib_per_s']:7.1f} MiB/s  "
                f"peak RSS {row['peak_rss_mib']:7.1f} MiB  "
                f"result {'OK' if ok else 'WRONG'}"
            )
        if not all(row["ok"] for row in rows):
            print("ERROR: a strategy returned the wrong line", file=sys.stderr)
            return 1
    finally:
        if not args.keep and os.path.exists(args.file):
            os.remove(args.file)
            print("generated file deleted")
    return 0


if __name__ == "__main__":
    sys.exit(main())
