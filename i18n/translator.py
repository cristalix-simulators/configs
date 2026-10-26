#!/usr/bin/env python3
"""Translate i18n JSON files from ru_RU to the configured target locales.

Source of truth is every ``ru_RU.json`` under ``i18n/`` (any depth, e.g.
``i18n/core/<feature>/ru_RU.json``). Target
files (en_US, hy_AM, tr_TR, uk_UA, uz_UZ) are created or updated so that
their key structure matches the source exactly. Existing translations are
kept unless they are missing, structurally invalid, or have the wrong
placeholder/protected-token layout; obsolete keys are dropped.

Translation uses free hosted services that need no API keys, tried in order
with automatic fallback (``TRANSLATOR_PROVIDERS``, default
``google,microsoft,mymemory``). All
protected tokens (%s/%d/%a/%%, @color@, %bind:..%, section codes, hex color
codes, private-use icon chars) are masked before translation and restored
afterwards. A fragment-based fallback guarantees
that printf placeholders keep their original order even if the provider
reorders text.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

TARGET_LOCALES: Tuple[str, ...] = ("en_US", "hy_AM", "tr_TR", "uk_UA", "uz_UZ")
LANGUAGE_CODES: Dict[str, str] = {
    "en_US": "en",
    "hy_AM": "hy",
    "tr_TR": "tr",
    "uk_UA": "uk",
    "uz_UZ": "uz",
}
SOURCE_LOCALE = "ru_RU"
SOURCE_CODE = "ru"

# Protected tokens. Each becomes a numbered mask marker.
_PRINTF_RE = re.compile(r"%[sdaf]|%%")
_CUSTOM_RE = re.compile(r"%[A-Za-z_][A-Za-z0-9_:-]*%|@[A-Za-z_][A-Za-z0-9_]*@")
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
MAX_RETRIES = _env_int("TRANSLATOR_MAX_RETRIES", 4)
RETRY_429_BASE = _env_int("TRANSLATOR_429_BASE_DELAY", 10)
RETRY_429_CAP = _env_int("TRANSLATOR_429_MAX_DELAY", 120)
USER_AGENT = os.environ.get(
    "TRANSLATOR_USER_AGENT",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36",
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
    r"%[sdaf]|%%|%[A-Za-z_][A-Za-z0-9_:-]*%|@[A-Za-z_][A-Za-z0-9_]*@|§[0-9a-fk-or]|¨[0-9a-fA-F]{6}|[\ue000-\uf8ff]"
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


class ProviderError(RuntimeError):
    """A provider could not translate a batch (quota, ban, outage, bad reply)."""


def _http(url: str, data: Optional[bytes] = None, headers: Optional[Dict[str, str]] = None) -> bytes:
    """HTTP request with retries/backoff on 429, 5xx and network errors."""
    all_headers = {"User-Agent": USER_AGENT}
    all_headers.update(headers or {})
    last_error: Optional[Exception] = None
    for attempt in range(MAX_RETRIES):
        req = urllib.request.Request(url, data=data, headers=all_headers, method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if 400 <= exc.code < 500 and exc.code != 429:
                raise ProviderError(f"HTTP {exc.code} from {url.split('?')[0]}") from exc
            last_error = exc
        except (urllib.error.URLError, TimeoutError) as exc:
            last_error = exc
        time.sleep(_backoff_delay(last_error, attempt))
    raise ProviderError(f"request to {url.split('?')[0]} failed: {last_error!r}")


def _backoff_delay(exc: Optional[Exception], attempt: int) -> float:
    if getattr(exc, "code", None) == 429:
        headers = getattr(exc, "headers", None)
        retry_after = headers.get("Retry-After") if headers is not None else None
        if retry_after is not None:
            try:
                return max(float(retry_after), 1.0)
            except ValueError:
                pass
        return min(RETRY_429_BASE * (2 ** attempt), RETRY_429_CAP)
    return min(2 ** attempt, 8)


class Provider:
    """One hosted translation service. ``translate_batch`` raises ProviderError."""

    name = "provider"
    max_batch_chars = 3500
    max_batch_lines = 40

    def translate_batch(self, lines: List[str], target_code: str) -> List[str]:
        raise NotImplementedError


class GoogleWebProvider(Provider):
    """Free Google Translate web endpoint (``client=gtx``)."""

    name = "google"
    _SEP = "\n__I18N_SEP__\n"

    def translate_batch(self, lines: List[str], target_code: str) -> List[str]:
        query = urllib.parse.urlencode({"client": "gtx", "sl": SOURCE_CODE, "tl": target_code, "dt": "t"})
        body = urllib.parse.urlencode({"q": self._SEP.join(lines)}).encode("utf-8")
        raw = _http(
            "https://translate.googleapis.com/translate_a/single?" + query,
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded;charset=utf-8"},
        )
        try:
            parsed = json.loads(raw.decode("utf-8"))
            translated = "".join(part[0] for part in parsed[0] if part and part[0] is not None)
        except (ValueError, TypeError, IndexError) as exc:
            raise ProviderError(f"unexpected Google response: {exc!r}") from exc
        return [html.unescape(part) for part in translated.split(self._SEP)]


class MicrosoftEdgeProvider(Provider):
    """Microsoft Translator via the free token used by the Edge browser."""

    name = "microsoft"
    max_batch_chars = 10000
    max_batch_lines = 100
    _TOKEN_TTL = 8 * 60

    def __init__(self) -> None:
        self._token: Optional[str] = None
        self._token_time = 0.0

    def _auth(self) -> str:
        if self._token is None or time.monotonic() - self._token_time > self._TOKEN_TTL:
            self._token = _http("https://edge.microsoft.com/translate/auth").decode("utf-8").strip()
            self._token_time = time.monotonic()
        return self._token

    def translate_batch(self, lines: List[str], target_code: str) -> List[str]:
        query = urllib.parse.urlencode({"api-version": "3.0", "from": SOURCE_CODE, "to": target_code, "textType": "plain"})
        raw = _http(
            "https://api-edge.cognitive.microsofttranslator.com/translate?" + query,
            data=json.dumps([{"Text": line} for line in lines]).encode("utf-8"),
            headers={"Authorization": "Bearer " + self._auth(), "Content-Type": "application/json"},
        )
        try:
            parsed = json.loads(raw.decode("utf-8"))
            return [item["translations"][0]["text"] for item in parsed]
        except (ValueError, TypeError, KeyError, IndexError) as exc:
            raise ProviderError(f"unexpected Microsoft response: {exc!r}") from exc


class MyMemoryProvider(Provider):
    """MyMemory public API: one line per request, small daily quota.

    Set ``MYMEMORY_EMAIL`` to raise the anonymous quota.
    """

    name = "mymemory"
    max_batch_lines = 1

    def translate_batch(self, lines: List[str], target_code: str) -> List[str]:
        out: List[str] = []
        for line in lines:
            params = {"q": line, "langpair": f"{SOURCE_CODE}|{target_code}"}
            email = os.environ.get("MYMEMORY_EMAIL")
            if email:
                params["de"] = email
            raw = _http("https://api.mymemory.translated.net/get?" + urllib.parse.urlencode(params))
            try:
                parsed = json.loads(raw.decode("utf-8"))
                status = int(parsed.get("responseStatus", 0))
                text = parsed["responseData"]["translatedText"]
            except (ValueError, TypeError, KeyError) as exc:
                raise ProviderError(f"unexpected MyMemory response: {exc!r}") from exc
            if status != 200 or not isinstance(text, str):
                raise ProviderError(f"MyMemory status {status}: {parsed.get('responseDetails')!r}")
            out.append(html.unescape(text))
        return out


PROVIDERS: Dict[str, Callable[[], Provider]] = {
    "google": GoogleWebProvider,
    "microsoft": MicrosoftEdgeProvider,
    "mymemory": MyMemoryProvider,
}


class FallbackTranslator(Translator):
    """Tries providers in order; a provider that fails is skipped for the rest of the run."""

    def __init__(self, providers: List[Provider]) -> None:
        if not providers:
            raise ValueError("no translation providers configured")
        self._providers = providers

    def translate_lines(self, lines: List[str], target_code: str) -> List[str]:
        out: List[str] = []
        pending = list(lines)
        while pending:
            if not self._providers:
                raise RuntimeError("all translation providers failed")
            provider = self._providers[0]
            batch = _chunk_lines(pending, provider.max_batch_chars, provider.max_batch_lines)[0]
            try:
                translated = self._translate_with(provider, batch, target_code)
            except ProviderError as exc:
                print(f"provider {provider.name} failed, switching: {exc}", file=sys.stderr)
                self._providers.pop(0)
                continue
            out.extend(translated)
            pending = pending[len(batch):]
            time.sleep(DELAY_MS / 1000.0)
        return out

    @staticmethod
    def _translate_with(provider: Provider, batch: List[str], target_code: str) -> List[str]:
        translated = provider.translate_batch(batch, target_code)
        if len(translated) == len(batch):
            return translated
        if len(batch) == 1:
            raise ProviderError(f"{provider.name} returned wrong number of lines")
        # Provider merged or split lines: retry line by line.
        result: List[str] = []
        for line in batch:
            single = provider.translate_batch([line], target_code)
            if len(single) != 1:
                raise ProviderError(f"{provider.name} returned wrong number of lines")
            result.append(single[0])
            time.sleep(DELAY_MS / 1000.0)
        return result


def build_translator(names: Optional[str] = None) -> FallbackTranslator:
    names = names or os.environ.get("TRANSLATOR_PROVIDERS") or "google,microsoft,mymemory"
    providers: List[Provider] = []
    for name in (n.strip() for n in names.split(",")):
        if not name:
            continue
        if name not in PROVIDERS:
            raise ValueError(f"unknown provider {name!r} (known: {', '.join(PROVIDERS)})")
        providers.append(PROVIDERS[name]())
    return FallbackTranslator(providers)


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
    for source_path in sorted(root.rglob(f"{SOURCE_LOCALE}.json")):
        if any(part.startswith(".") for part in source_path.relative_to(root).parts):
            continue
        module_dir = source_path.parent
        source = _read_json(source_path)
        if not isinstance(source, dict):
            print(f"skip {source_path}: not a JSON object", file=sys.stderr)
            continue
        for locale in targets:
            target_path = module_dir / f"{locale}.json"
            existing = _read_json(target_path)
            target_code = LANGUAGE_CODES[locale]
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

    try:
        translator = build_translator()
        changed = process_root(root, translator, targets=targets, dry_run=args.dry_run, verbose=args.verbose)
    except Exception as exc:  # noqa: BLE001
        print(f"translation failed: {exc!r}", file=sys.stderr)
        return 1
    print(f"done: {changed} file(s) changed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
