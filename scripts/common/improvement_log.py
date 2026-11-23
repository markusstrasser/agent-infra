"""One definition of "this improvement-log entry was closed by an appended line".

improvement-log.md is append-only at commit time (pre-commit-protected-paths refuses a
rewritten line), so a finished `### [date] [ ] …` entry cannot have its glyph flipped in
place. The entry is closed by appending, inside its block, a line of the form

    - **Closed YYYY-MM-DD:** [x] …        (also [~] retired, [-] rejected, [>] superseded)

Every script that counts open entries loads this instead of reading the header glyph alone.
"""
from __future__ import annotations

import re

CLOSED_LINE = re.compile(r"^- \*\*Closed \d{4}-\d{2}-\d{2}:\*\* \[(?:x|~|-|>)\]")


def closed_headers(text: str) -> set[str]:
    """The `### …` header lines (stripped) whose block carries a Closed line."""
    closed: set[str] = set()
    header = None
    for line in text.splitlines():
        if line.startswith("### "):
            header = line.strip()
        elif header and CLOSED_LINE.match(line.strip()):
            closed.add(header)
    return closed
