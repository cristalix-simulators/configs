#!/usr/bin/env python3
"""Apply text formatting rules to simulator YAML config files.

Rules:
  1. Use "-" instead of the em dash.
  2. Do not leave a trailing "." at the end of a string scalar value.
  3. Replace the letter "ё" with "е".

The transform is line-based on purpose: YAML anchors/aliases, merge keys,
comments and block-scalar styles must be preserved exactly, which a YAML
round-trip would not do.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Iterator

EM_DASH = "\u2014"
DASH = "-"
YO = "\u0451"
E = "\u0435"
YO_UPPER = "\u0401"
E_UPPER = "\u0415"

EXCLUDE_DIRS = frozenset(
    {
        ".git",
        ".idea",
        ".codebase-memory",
        "docs",
        "schemas",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
    }
)
YAML_SUFFIXES = (".yml", ".yaml")

_BLOCK_START_RE = re.compile(r"^(\s*)(?:-\s+)?\S.*:\s*[>|][0-9+-]*\s*$")
_MAPPING_VALUE_RE = re.compile(r"^(\s*(?:-\s+)?[^:#]+:\s+)(.*)$")
_SEQ_ITEM_RE = re.compile(r"^(\s*-\s+)(.*)$")
_TRAILING_DOTS_RE = re.compile(r"\.+(\s*)$")
_NUMERICISH_RE = re.compile(r"[\s0-9.,+\-]*")
_QUOTES = ("'", '"')


def _strip_trailing_dots(s: str) -> tuple[str, bool]:
    """Remove a run of trailing periods, keeping trailing whitespace."""
    match = _TRAILING_DOTS_RE.search(s)
    if not match:
        return s, False
    before = s[: match.start()]
    if _NUMERICISH_RE.fullmatch(before):
        return s, False
    return before + match.group(1), True


def _strip_value(raw: str) -> str:
    core = raw.strip()
    if len(core) >= 2 and core[0] in _QUOTES and core[-1] == core[0]:
        inner, changed = _strip_trailing_dots(core[1:-1])
        if changed:
            lead = raw[: len(raw) - len(raw.lstrip())]
            trail = raw[len(raw.rstrip()) :]
            return lead + core[0] + inner + core[-1] + trail
        return raw
    stripped, _ = _strip_trailing_dots(raw)
    return stripped


def format_text(text: str) -> str:
    lines = [
        line.replace(EM_DASH, DASH).replace(YO, E).replace(YO_UPPER, E_UPPER)
        for line in text.split("\n")
    ]

    i = 0
    n = len(lines)
    while i < n:
        block = _BLOCK_START_RE.match(lines[i])
        if block is not None:
            indent = len(block.group(1))
            j = i + 1
            last_content = None
            while j < n:
                line = lines[j]
                if line.strip() == "":
                    j += 1
                    continue
                if len(line) - len(line.lstrip()) <= indent:
                    break
                last_content = j
                j += 1
            if last_content is not None:
                lines[last_content], _ = _strip_trailing_dots(lines[last_content])
            i = j
            continue

        mapping = _MAPPING_VALUE_RE.match(lines[i])
        if mapping is not None:
            lines[i] = mapping.group(1) + _strip_value(mapping.group(2))
        else:
            item = _SEQ_ITEM_RE.match(lines[i])
            if item is not None:
                lines[i] = item.group(1) + _strip_value(item.group(2))
        i += 1

    return "\n".join(lines)


def iter_target_files(root: Path) -> Iterator[Path]:
    root = Path(root)
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in YAML_SUFFIXES:
            continue
        rel = path.relative_to(root)
        if any(part in EXCLUDE_DIRS for part in rel.parts[:-1]):
            continue
        yield path


def format_file(path: Path) -> bool:
    path = Path(path)
    with open(path, encoding="utf-8", newline="") as handle:
        original = handle.read()
    formatted = format_text(original)
    if formatted == original:
        return False
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(formatted)
    return True


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    targets = [Path(arg) for arg in args] if args else [Path(__file__).resolve().parent]

    changed: list[Path] = []
    for target in targets:
        files = [target] if target.is_file() else list(iter_target_files(target))
        for path in files:
            if path.suffix.lower() not in YAML_SUFFIXES:
                continue
            if format_file(path):
                changed.append(path)

    for path in changed:
        print(f"formatted {path}")
    if not changed:
        print("nothing to format")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
