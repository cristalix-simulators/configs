#!/usr/bin/env python3
"""Translate i18n JSON files from ru_RU to the configured target locales.

Source of truth is ``ru_RU.json`` in every ``i18n/*/`` directory. Target
files (en_US, hy_AM, tr_TR, uk_UA, uz_UZ) are created or updated so that
their key structure matches the source exactly. Existing translations are
kept unless they are missing, structurally invalid, or have the wrong
placeholder/protected-token layout; obsolete keys are dropped.

The translator uses the public Google Translate web endpoint by default (no
API keys required). All protected tokens (%s/%d/%a/%%, %color%, %bind:..%,
section codes, hex color codes, private-use icon chars) are masked before
translation and restored afterwards. A fragment-based fallback guarantees
that printf placeholders keep their original order even if the provider
reorders text.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

TARGET_LOCALES: Tuple[str, ...] = ("en_US", "hy_AM", "tr_TR", "uk_UA", "uz_UZ")
GOOGLE_CODES: Dict[str, str] = {
    "en_US": "en",
    "hy_AM": "hy",
    "tr_TR": "tr",
    "uk_UA": "uk",
    "uz_UZ": "uz",
}
SOURCE_LOCALE = "ru_RU"

# Protected tokens. Each becomes a numbered mask marker.
_PRINTF_RE = re.compile(r"%[sdaf]|%%")
_CUSTOM_RE = re.compile(r"%[A-Za-z_][A-Za-z0-9_:-]*%")
_SECTION_RE = re.compile(r"§[0-9a-fk-or]")
_HEX_RE = re.compile(r"¨[0-9a-fA-F]{6}")
_PRIVATE_RE = re.compile(r"[\ue000-\uf8ff]")
_NEWLINE_RE = re.compile(r"\r\n|\r|\n")

# Mask markers use private-use chars so providers tend to leave them untouched.
_MARKER_OPEN = ""
_MARKER_CLOSE = ""
_MARKER_PREFIX = "I18N_PH_"


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    try:
        return int(value)
    except ValueError:
        return default


DELAY_MS = _env_int("TRANSLATOR_DELAY_MS", 150)
TIMEOUT = _env_int("TRANSLATOR_TIMEOUT", 30)
MAX_BATCH_CHARS = _env_int("TRANSLATOR_MAX_BATCH_CHARS", 3500)
MAX_BATCH_LINES = _env_int("TRANSLATOR_MAX_BATCH_LINES", 40)
MAX_RETRIES = _env_int("TRANSLATOR_MAX_RETRIES", 4)
USER_AGENT = os.environ.get(
    "TRANSLATOR_USER_AGENT",
    "Mozilla/5.0 (compatible; i18n-translator/1.0)",
)

# ---------------------------------------------------------------------------
# Token protection
# ---------------------------------------------------------------------------


def protected_tokens(text: str) -> List[str]:
    """Return the ordered list of protected tokens found in *text*."""
    tokens: List[str] = []
    for m in _PRINTF_RE.finditer(text):
        tokens.append(m.group(0))
    for m in _CUSTOM_RE.finditer(text):
        tokens.append(m.group(0))
    for m in _SECTION_RE.finditer(text):
        tokens.append(m.group(0))
    for m in _HEX_RE.finditer(text):
        tokens.append(m.group(0))
    for m in _PRIVATE_RE.finditer(text):
        tokens.append(m.group(0))
    return tokens


_COMBINED_PROTECT_RE = re.compile(
    r"%[sdaf]|%%|%[A-Za-z_][A-Za-z0-9_:-]*%|§[0-9a-fk-or]|¨[0-9a-fA-F]{6}|[\ue000-\uf8ff]"
)


def _mask(text: str) -> Tuple[str, List[str]]:
    """Replace every protected token with a numbered marker.

    Returns the masked text and the list of original tokens indexed by N.
    A single left-to-right pass is used so inserted markers are never
    re-scanned (they live in the private-use range too).
    """
    tokens: List[str] = []

    def replace(match: "re.Match[str]") -> str:
        idx = len(tokens)
        tokens.append(match.group(0))
        return f"I18NPH{idx}X"

    masked = _COMBINED_PROTECT_RE.sub(replace, text)
    return masked, tokens


def _unmask(text: str, tokens: List[str]) -> Optional[str]:
    """Restore tokens. Returns None if a marker is missing or duplicated."""
    result = text
    for idx, token in enumerate(tokens):
        marker = f"I18NPH{idx}X"
        if marker not in result:
            return None
        count = result.count(marker)
        if count != 1:
            return None
        result = result.replace(marker, token, 1)
    # Any stray markers left over means the provider mangled indices.
    # markers are restored by exact string replacement above; nothing extra to check.
    return result


def printf_sequence(text: str) -> Tuple[str, ...]:
    return tuple(_PRINTF_RE.findall(text))


def _protected_counts(text: str) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for tok in protected_tokens(text):
        counts[tok] = counts.get(tok, 0) + 1
    return counts


def is_valid_translation(source: str, translated: str) -> bool:
    if source == "":
        return translated == ""
    if not isinstance(translated, str) or translated.strip() == "":
        return False
    if printf_sequence(source) != printf_sequence(translated):
        return False
    if _protected_counts(source) != _protected_counts(translated):
        return False
    return True


# ---------------------------------------------------------------------------
# Translation provider
# ---------------------------------------------------------------------------


class Translator:
    """Abstract translation provider."""

    def translate_lines(self, lines: List[str], target_code: str) -> List[str]:
        raise NotImplementedError


class GoogleWebTranslator(Translator):
    """Free Google Translate web endpoint."""

    def translate_lines(self, lines: List[str], target_code: str) -> List[str]:
        if not lines:
            return []
        batches = _chunk_lines(lines, MAX_BATCH_CHARS, MAX_BATCH_LINES)
        out: List[str] = []
        for batch in batches:
            translated = self._translate_batch(batch, target_code)
            if translated is None:
                for line in batch:
                    single = self._translate_batch([line], target_code)
                    if single is None or len(single) != 1:
                        raise RuntimeError(f"translation failed for line: {line!r}")
                    out.append(single[0])
                    time.sleep(DELAY_MS / 1000.0)
            else:
                out.extend(translated)
            time.sleep(DELAY_MS / 1000.0)
        return out

    def _translate_batch(self, lines: List[str], target_code: str) -> Optional[List[str]]:
        sentinel = "\n__I18N_SEP__\n"
        payload_text = sentinel.join(lines)
        params = {
            "client": "gtx",
            "sl": "ru",
            "tl": target_code,
            "dt": "t",
        }
        data = urllib.parse.urlencode(params).encode("utf-8")
        data = data + b"&" + urllib.parse.urlencode({"q": payload_text}).encode("utf-8")
        url = "https://translate.googleapis.com/translate_a/single"
        last_error: Optional[Exception] = None
        for attempt in range(MAX_RETRIES):
            try:
                req = urllib.request.Request(
                    url,
                    data=data,
                    headers={"User-Agent": USER_AGENT},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                    raw = resp.read().decode("utf-8")
                parsed = json.loads(raw)
                translated = "".join(
                    part[0] for part in parsed[0] if part and part[0] is not None
                )
                parts = translated.split(sentinel)
                if len(parts) != len(lines):
                    return None
                return [html.unescape(p) for p in parts]
            except (urllib.error.HTTPError, urllib.error.URLError, json.JSONDecodeError, TimeoutError, ValueError) as exc:
                last_error = exc
                status = getattr(exc, "code", None)
                if status is not None and 400 <= status < 500 and status != 429:
                    return None
                time.sleep(min(2 ** attempt, 8))
        if last_error is not None:
            raise RuntimeError(f"translation request failed: {last_error!r}")
        return None


def _chunk_lines(lines: List[str], max_chars: int, max_lines: int) -> List[List[str]]:
    batches: List[List[str]] = []
    current: List[str] = []
    current_chars = 0
    for line in lines:
        added = len(line) + (1 if current else 0)
        if current and (current_chars + added > max_chars or len(current) >= max_lines):
            batches.append(current)
            current = []
            current_chars = 0
        current.append(line)
        current_chars += len(line) + (1 if len(current) > 1 else 0)
    if current:
        batches.append(current)
    return batches


# ---------------------------------------------------------------------------
# Value-level translation
# ---------------------------------------------------------------------------


def _split_lines_preserve(text: str) -> Tuple[List[str], str]:
    """Split on newlines keeping track of the trailing newline."""
    if text.endswith("\n"):
        body = text[:-1]
        trailing = "\n"
    else:
        body = text
        trailing = ""
    return body.split("\n"), trailing


def _has_letters(text: str) -> bool:
    return any(ch.isalpha() for ch in text)


def _translate_unit(source: str, target_code: str, translator: Translator, cache: Dict[str, str]) -> str:
    if source == "":
        return ""

    masked, tokens = _mask(source)
    lines, trailing = _split_lines_preserve(masked)

    # Translate each unique masked line.
    cached_results: List[Optional[str]] = [None] * len(lines)
    to_translate: List[str] = []
    index_map: List[int] = []
    for i, line in enumerate(lines):
        if line in cache:
            cached_results[i] = cache[line]
        else:
            to_translate.append(line)
            index_map.append(i)

    unique_lines = list(dict.fromkeys(to_translate))
    if unique_lines:
        translated_unique = translator.translate_lines(unique_lines, target_code)
        if len(translated_unique) != len(unique_lines):
            raise RuntimeError("translator returned wrong number of lines")
        mapping = {src: dst for src, dst in zip(unique_lines, translated_unique)}
        for i in index_map:
            line = lines[i]
            value = mapping[line]
            cached_results[i] = value
            cache[line] = value

    restored_lines: List[str] = []
    for i, line in enumerate(lines):
        translated_line = cached_results[i] if cached_results[i] is not None else line
        # Restore only the tokens that belong to this line, using global indices.
        local_indices = [
            int(m.group(1))
            for m in re.finditer(
                r"I18NPH(\d+)X",
                line,
            )
        ]
        # Build a marker->token map for this line.
        marker_to_token = {f"I18NPH{idx}X": tokens[idx] for idx in local_indices}
        # Unmask this line manually.
        unmasked_line = translated_line
        ok = True
        for marker, token in marker_to_token.items():
            if marker not in unmasked_line:
                ok = False
                break
            if unmasked_line.count(marker) != 1:
                ok = False
                break
            unmasked_line = unmasked_line.replace(marker, token, 1)
        # no-op: markers are ASCII now
        # Original source line for validation.
        original_line = line
        for marker, token in marker_to_token.items():
            original_line = original_line.replace(marker, token, 1)

        if not ok or not is_valid_translation(original_line, unmasked_line):
            unmasked_line = _translate_fragments(original_line, target_code, translator, cache)

        restored_lines.append(unmasked_line)

    return "\n".join(restored_lines) + trailing




def _translate_fragments(source: str, target_code: str, translator: Translator, cache: Dict[str, str]) -> str:
    """Translate *source* while guaranteeing placeholder order."""
    spans = []
    for regex in (_PRINTF_RE, _CUSTOM_RE, _SECTION_RE, _HEX_RE, _PRIVATE_RE):
        for m in regex.finditer(source):
            spans.append((m.start(), m.end(), m.group(0)))
    spans.sort()
    filtered: List[Tuple[int, int, str]] = []
    last_end = 0
    for s, e, tok in spans:
        if s < last_end:
            continue
        filtered.append((s, e, tok))
        last_end = e

    pieces: List[Tuple[str, str]] = []
    idx = 0
    for s, e, tok in filtered:
        if s > idx:
            pieces.append(("text", source[idx:s]))
        pieces.append(("token", tok))
        idx = e
    if idx < len(source):
        pieces.append(("text", source[idx:]))

    text_fragments = [p[1] for p in pieces if p[0] == "text"]
    to_translate = [f for f in text_fragments if _has_letters(f)]
    unique = list(dict.fromkeys(to_translate))
    mapping: Dict[str, str] = {}
    if unique:
        translated = translator.translate_lines(unique, target_code)
        if len(translated) != len(unique):
            raise RuntimeError("translator returned wrong number of fragments")
        mapping = {src: dst for src, dst in zip(unique, translated)}

    out_parts: List[str] = []
    for kind, value in pieces:
        if kind == "token":
            out_parts.append(value)
        else:
            if not _has_letters(value):
                out_parts.append(value)
            else:
                out_parts.append(mapping.get(value, value))
    return "".join(out_parts)



# ---------------------------------------------------------------------------
# Document handling
# ---------------------------------------------------------------------------


def _flatten(obj: object, prefix: str = "") -> Dict[str, str]:
    result: Dict[str, str] = {}
    if isinstance(obj, dict):
        for key, value in obj.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(value, dict):
                result.update(_flatten(value, path))
            else:
                result[path] = value  # type: ignore[assignment]
    return result


def _unflatten(flat: Dict[str, str]) -> dict:
    result: dict = {}
    for path, value in flat.items():
        parts = path.split(".")
        cursor = result
        for part in parts[:-1]:
            cursor = cursor.setdefault(part, {})
        cursor[parts[-1]] = value
    return result


def _is_valid_existing(source_value: str, existing_value: object) -> bool:
    if not isinstance(existing_value, str):
        return False
    return is_valid_translation(source_value, existing_value)


def translate_document(
    source: dict,
    existing: Optional[dict],
    target_code: str,
    translator: Translator,
    cache: Dict[str, str],
) -> dict:
    source_flat = _flatten(source)
    existing_flat = _flatten(existing) if existing else {}

    # Determine which keys need translation.
    to_translate_paths: List[str] = []
    for path, src_value in source_flat.items():
        if not isinstance(src_value, str):
            # Non-string leaves are copied verbatim.
            continue
        if path not in existing_flat or not _is_valid_existing(src_value, existing_flat[path]):
            to_translate_paths.append(path)

    # Translate missing/invalid values.
    translated_values: Dict[str, str] = {}
    for path in to_translate_paths:
        translated_values[path] = _translate_unit(
            source_flat[path], target_code, translator, cache
        )

    # Build result preserving source order and dropping obsolete keys.
    result_flat: Dict[str, str] = {}
    for path, src_value in source_flat.items():
        if not isinstance(src_value, str):
            result_flat[path] = src_value
            continue
        if path in translated_values:
            result_flat[path] = translated_values[path]
        elif path in existing_flat and _is_valid_existing(src_value, existing_flat[path]):
            result_flat[path] = existing_flat[path]
        else:
            result_flat[path] = _translate_unit(src_value, target_code, translator, cache)

    return _unflatten(result_flat)


# ---------------------------------------------------------------------------
# Filesystem
# ---------------------------------------------------------------------------


def _read_json(path: Path) -> Optional[dict]:
    if not path.exists():
        return None
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(tmp, path)


def process_root(
    root: Path,
    translator: Translator,
    targets: Optional[Iterable[str]] = None,
    dry_run: bool = False,
    verbose: bool = False,
) -> int:
    targets = list(targets) if targets else list(TARGET_LOCALES)
    cache: Dict[str, str] = {}
    changed_files = 0
    for module_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        source_path = module_dir / f"{SOURCE_LOCALE}.json"
        if not source_path.exists():
            continue
        source = _read_json(source_path)
        if not isinstance(source, dict):
            print(f"skip {source_path}: not a JSON object", file=sys.stderr)
            continue
        for locale in targets:
            target_path = module_dir / f"{locale}.json"
            existing = _read_json(target_path)
            target_code = GOOGLE_CODES[locale]
            result = translate_document(source, existing, target_code, translator, cache)
            new_text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
            old_text = target_path.read_text(encoding="utf-8") if target_path.exists() else None
            if old_text == new_text:
                if verbose:
                    print(f"unchanged {target_path}")
                continue
            changed_files += 1
            if dry_run:
                print(f"would write {target_path}")
            else:
                _write_json(target_path, result)
                print(f"wrote {target_path}")
    return changed_files


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Translate i18n ru_RU.json files.")
    parser.add_argument("--root", default=None, help="i18n root directory (default: script dir)")
    parser.add_argument("--target", action="append", dest="targets", help="target locale (repeatable)")
    parser.add_argument("--dry-run", action="store_true", help="do not write files")
    parser.add_argument("--verbose", action="store_true", help="verbose output")
    args = parser.parse_args(argv)

    root = Path(args.root) if args.root else Path(__file__).resolve().parent
    if not root.is_dir():
        print(f"root not found: {root}", file=sys.stderr)
        return 2
    targets = args.targets
    if targets:
        unknown = [t for t in targets if t not in TARGET_LOCALES]
        if unknown:
            print(f"unknown target locale(s): {', '.join(unknown)}", file=sys.stderr)
            return 2

    translator = GoogleWebTranslator()
    try:
        changed = process_root(root, translator, targets=targets, dry_run=args.dry_run, verbose=args.verbose)
    except Exception as exc:  # noqa: BLE001
        print(f"translation failed: {exc!r}", file=sys.stderr)
        return 1
    print(f"done: {changed} file(s) changed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
