# longest-line-finder

Find the longest line in a huge text file — fast, in constant memory,
with nothing but the Python 3 standard library.

Log files, JSONL dumps, CSV exports and minified bundles have a habit of
containing one absurd line: a stack trace flattened onto a single line, a
base64 blob, a record that escaped its newline. This tool locates that
line, tells you exactly where it is, and can show you a safely truncated
preview — without loading the file, or the line, into memory.

## Usage

```console
$ python3 longest_line.py app.log --show
source: app.log
total lines: 4
total bytes: 157
longest line:
  line 3: 95 bytes, 95 characters (offset 47)
    ERROR upstream timeout after 30000ms host=db-3 shard=eu-west-1a request_id=9f2c41aa attempt=3/3
```

Read from stdin by omitting the file (or passing `-`):

```console
$ zcat app.log.gz | python3 longest_line.py --show
```

Options:

| Flag | Meaning |
| --- | --- |
| `--all` | List every line tied for longest (capped at 1000, with a note if truncated) |
| `--show` | Print the longest line's text, truncated |
| `--max-show N` | Characters of line text to print with `--show` (default 200) |
| `--strategy stream\|mmap` | Scan strategy (default `stream`) |
| `--chunk-size BYTES` | Streaming chunk size (default 1 MiB) |
| `--json` | Machine-readable output |

Exit status is `0` on success (including an empty file, which simply has
no longest line) and `2` on usage or I/O errors.

It is also importable:

```python
import longest_line as ll

result = ll.find_longest("app.log", all_ties=True)
for line in result.lines:
    print(line.line_number, line.byte_length, line.char_length, line.offset)
```

## Semantics

- Lines are split on `\n`. A single trailing `\r` is treated as part of
  the terminator (CRLF files) and is not counted in the length.
- A final line without a trailing newline still counts. A file ending in
  `\n` does **not** gain an extra empty line after it. An empty file has
  no lines.
- Length is reported in **bytes** and in **characters** (Unicode code
  points after decoding the winning line as UTF-8 with
  `errors="replace"`), so multi-byte text and arbitrary binary content are
  handled without raising.
- Ties: by default the first longest line wins; `--all` lists them all.
- `--show` replaces control characters (other than tab) with U+FFFD, so
  binary content cannot scramble your terminal.

## How it works

The default `stream` strategy reads the input in 1 MiB chunks and splits
each chunk on `\n` at C speed. It tracks only the current line's length,
its starting offset, and the best line seen so far — individual lines are
never materialised, so a line of any size costs no extra memory. A line
that spans many chunks is accumulated as a length counter, not as bytes.

One optimisation matters in practice: before walking a chunk's lines in
Python, the scanner asks (again at C speed, via `max(map(len, ...))`)
whether the longest raw line in the chunk could possibly beat the current
best. Effective length never exceeds raw length, so if it cannot, the
whole chunk is skipped in bulk. Once the scan has seen a genuinely long
line, most remaining chunks take this fast path.

Character counts and `--show` text are produced afterwards by seeking
back to the winning line's offset and reading just that region
(incrementally, so even that is not materialised whole). For stdin, which
cannot be seeked, the current line's bytes are retained instead — memory
there is proportional to the longest line, which is the one documented
exception to the constant-memory guarantee.

The alternative `mmap` strategy memory-maps a regular file and searches
for newlines in place. It avoids copying chunk data but pays one
Python-level loop iteration per line, and every page it touches counts
toward resident memory. It is included for comparison; `stream` is the
better default in the measurements below.

## Benchmark

`benchmark.py` generates a 512 MiB log-like file (~5.15 million lines of
roughly 100 bytes) with one planted 1 MiB line in the middle, then times
each strategy in a separate process and verifies the result. The naive
baseline is the obvious one-liner approach: iterate the file line by line
keeping the longest (`max(file, key=len)` style). Two runs on the same
Linux machine, Python 3.12:

| Strategy | Throughput | Peak RSS |
| --- | --- | --- |
| `stream` (this tool) | 199–241 MiB/s | ~20 MiB |
| `mmap` (this tool) | 74–107 MiB/s | ~525 MiB |
| naive line iteration | 88–111 MiB/s | ~15 MiB |

Notes, honestly:

- The naive loop is respectable when lines are short — CPython's buffered
  reader does the heavy lifting — but it materialises every line, so its
  memory grows with the longest line, and it gives you no offset, no
  character count, and no tie handling. Plant a 500 MiB single line and
  the naive version needs 500 MiB of RAM; `stream` still needs ~20 MiB.
- `mmap` peak RSS reflects the file pages it touched, not heap growth;
  on a memory-constrained machine that distinction may not comfort you.
- Numbers vary run to run on a shared machine; the ordering
  (stream ≫ naive ≈ mmap) was consistent.

Reproduce with:

```console
$ python3 benchmark.py --size-mib 512 --long-line-mib 1
```

The generated file is deleted afterwards (`--keep` to retain it).

## Tests

```console
$ python3 -m unittest discover -s tests -v
```

25 tests check both strategies (and the stdin path) against an independent
naive reference implementation, across chunk sizes down to 1 byte so lines
— including CRLF pairs — are forced to span chunk boundaries. Edge cases
cover empty files, missing trailing newlines, CRLF, ties and the tie cap,
Unicode and invalid UTF-8, embedded NULs, and lines far longer than the
chunk size, plus randomised files and the CLI surface.

## Limitations

- Only `\n` (and `\r\n`) line endings are recognised; a lone `\r` is
  content, except one at end-of-file, which is treated as a terminator.
- Character counting assumes UTF-8; other encodings are decoded with
  replacement, so counts for e.g. Latin-1 text are approximate.
- stdin mode retains the current line's bytes (see above).
- `--all` lists at most 1000 tied lines and says so when it truncates.

## License

MIT — see [LICENSE](LICENSE).
