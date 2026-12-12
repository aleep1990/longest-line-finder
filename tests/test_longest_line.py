"""Tests for longest_line.

Correctness is checked against an independent naive reference that loads
the whole input into memory and splits it directly.
"""

import io
import json
import os
import random
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import longest_line as ll  # noqa: E402

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "longest_line.py")


def reference(data: bytes, all_ties: bool = False):
    """Naive whole-file reference.

    Returns (total_lines, [(line_number, byte_length, char_length, offset)]).
    """
    if not data:
        return 0, []
    parts = data.split(b"\n")
    if data.endswith(b"\n"):
        parts.pop()  # no extra empty line after a trailing newline
    lines = []
    offset = 0
    for i, part in enumerate(parts, start=1):
        content = part[:-1] if part.endswith(b"\r") else part
        lines.append(
            (
                i,
                len(content),
                len(content.decode("utf-8", errors="replace")),
                offset,
            )
        )
        offset += len(part) + 1
    best = max(entry[1] for entry in lines)
    winners = [entry for entry in lines if entry[1] == best]
    if not all_ties:
        winners = winners[:1]
    return len(lines), winners


def result_tuples(result):
    return [
        (l.line_number, l.byte_length, l.char_length, l.offset)
        for l in result.lines
    ]


class ScanTestBase(unittest.TestCase):
    def check_all_strategies(self, data: bytes, all_ties: bool = False):
        exp_total, exp_winners = reference(data, all_ties=all_ties)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "input.bin")
            with open(path, "wb") as fh:
                fh.write(data)

            # Stream over a file, several chunk sizes (tiny ones force
            # lines to span chunk boundaries, incl. mid-CRLF splits).
            for chunk_size in (1, 2, 3, 7, 64, 1 << 20):
                result = ll.find_longest(
                    path, chunk_size=chunk_size, all_ties=all_ties
                )
                self.assertEqual(result.total_lines, exp_total)
                self.assertEqual(result.total_bytes, len(data))
                self.assertEqual(
                    result_tuples(result),
                    exp_winners,
                    f"stream chunk_size={chunk_size} data={data!r}",
                )

            # mmap strategy.
            result = ll.find_longest(path, strategy="mmap", all_ties=all_ties)
            self.assertEqual(result.total_lines, exp_total)
            self.assertEqual(result_tuples(result), exp_winners, "mmap")

            # Stdin path (retained bytes), tiny chunks.
            result = ll.find_longest(
                None,
                chunk_size=3,
                all_ties=all_ties,
                stdin=io.BytesIO(data),
            )
            self.assertEqual(result.total_lines, exp_total)
            self.assertEqual(result_tuples(result), exp_winners, "stdin")


class TestEdgeCases(ScanTestBase):
    def test_empty_file(self):
        self.check_all_strategies(b"")

    def test_single_newline(self):
        self.check_all_strategies(b"\n")

    def test_no_trailing_newline(self):
        self.check_all_strategies(b"short\nthe longest line here")

    def test_trailing_newline_no_extra_line(self):
        self.check_all_strategies(b"the longest line here\nshort\n")

    def test_crlf(self):
        self.check_all_strategies(b"abc\r\nlonger line\r\nxy\r\n")

    def test_crlf_longest_decided_by_content_not_cr(self):
        # "abc\r" and "abcd": raw lengths tie at 4, but content is 3 vs 4.
        self.check_all_strategies(b"abc\r\nabcd\n")

    def test_lone_cr_at_eof(self):
        self.check_all_strategies(b"ab\nlongest\r")

    def test_only_crlf(self):
        self.check_all_strategies(b"\r\n")

    def test_empty_lines_between(self):
        self.check_all_strategies(b"\n\n\nlongest\n\n")

    def test_ties_first_wins_by_default(self):
        self.check_all_strategies(b"aaaa\nbb\naaaa\naaaa\n")

    def test_ties_all(self):
        self.check_all_strategies(b"aaaa\nbb\naaaa\naaaa\n", all_ties=True)

    def test_tie_cap(self):
        data = b"xx\n" * 50
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ties.txt")
            with open(path, "wb") as fh:
                fh.write(data)
            result = ll.find_longest(path, all_ties=True, max_ties=5)
            self.assertEqual(len(result.lines), 5)
            self.assertTrue(result.ties_truncated)
            self.assertEqual(result.total_lines, 50)

    def test_unicode_char_length(self):
        # Multi-byte characters: byte length != char length.
        data = "héllo wörld — ünïcode\nshort\n".encode("utf-8")
        self.check_all_strategies(data)

    def test_binary_content(self):
        data = b"\x00\x01\x02 binary \xff\xfe stuff\nshort\n\x80\x80\x80\n"
        self.check_all_strategies(data)

    def test_invalid_utf8_char_count(self):
        data = b"\xff" * 10 + b"\n" + b"ok\n"
        self.check_all_strategies(data)

    def test_very_long_line_spanning_chunks(self):
        long_line = b"x" * 100_000
        data = b"a\n" + long_line + b"\nb\n"
        self.check_all_strategies(data)

    def test_long_line_no_newline_at_all(self):
        self.check_all_strategies(b"y" * 50_000)

    def test_line_exactly_chunk_multiple(self):
        data = b"a" * 64 + b"\n" + b"b" * 63 + b"\n"
        self.check_all_strategies(data)


class TestRandomised(ScanTestBase):
    def test_random_files(self):
        rng = random.Random(20261209)
        alphabet = b"abcd \r\t\x00\xff\xc3\xa9"
        for trial in range(60):
            n_lines = rng.randrange(0, 40)
            lines = []
            for _ in range(n_lines):
                length = rng.choice([0, 1, 2, 5, 17, 64, 200])
                lines.append(
                    bytes(rng.choice(alphabet) for _ in range(length))
                )
            sep = rng.choice([b"\n", b"\r\n"])
            data = sep.join(lines)
            if lines and rng.random() < 0.5:
                data += sep
            with self.subTest(trial=trial):
                self.check_all_strategies(data, all_ties=(trial % 3 == 0))


class TestCli(unittest.TestCase):
    def run_cli(self, args, stdin_data=None):
        return subprocess.run(
            [sys.executable, SCRIPT] + args,
            input=stdin_data,
            capture_output=True,
        )

    def test_cli_file_and_show_truncation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "in.txt")
            with open(path, "wb") as fh:
                fh.write(b"short\n" + b"z" * 500 + b"\n")
            proc = self.run_cli([path, "--show", "--max-show", "10"])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = proc.stdout.decode()
            self.assertIn("line 2: 500 bytes, 500 characters", out)
            self.assertIn("z" * 10 + " ... [truncated]", out)

    def test_cli_stdin(self):
        proc = self.run_cli([], stdin_data=b"a\nlongest line\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("line 2: 12 bytes", proc.stdout.decode())

    def test_cli_json(self):
        proc = self.run_cli(["--json", "--all"], stdin_data=b"aa\nbb\nc\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout.decode())
        self.assertEqual(payload["total_lines"], 3)
        self.assertEqual(
            [e["line_number"] for e in payload["longest"]], [1, 2]
        )

    def test_cli_empty(self):
        proc = self.run_cli([], stdin_data=b"")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("none", proc.stdout.decode())

    def test_cli_missing_file(self):
        proc = self.run_cli(["/nonexistent/definitely-not-here.txt"])
        self.assertEqual(proc.returncode, 2)

    def test_cli_mmap_stdin_rejected(self):
        proc = self.run_cli(["--strategy", "mmap"], stdin_data=b"x\n")
        self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
