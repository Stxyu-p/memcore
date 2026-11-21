"""MemCore recall — query tokenization: fleet aliases, Thai bigrams, FTS5 query building."""
from __future__ import annotations

import json
import os
import pathlib
import re
import unicodedata

from . import ablation as _ablation




# —— Lane 3.2: Fleet alias map (static, query-side only).
# Add entries ONLY from failing baseline paraphrase queries.
# ASCII keys match whole words; Thai keys match substrings (glued script).
_FLEET_ALIASES = {
    'ai gateway': '9router',
    'ทีม': 'fleet roster',
    'เจ้าของ': 'thai',
    'สแกน': 'scan pacing',
    # Bilingual bridges measured against the live store. Rule: Thai values must
    # be short (<4 chars) or absent, because long Thai values feed the bigram
    # lane and common bigrams match unrelated text. Prefer Thai key -> English
    # value (safe) over English key -> long Thai value (noisy).
    'laptop': 'thinkpad',
    'notebook': 'thinkpad',
    'battery': 'แบต',
    'แบต': 'battery',
    'processor': 'โปรเซสเซอร์ cpu',
    'cpu': 'โปรเซสเซอร์ processor',
    'โปรเซสเซอร์': 'processor cpu',
    'หน่วยความจำ': 'ram',
    'ไดรเวอร์': 'driver',
    'อัปเดต': 'update',
    'ติดตั้ง': 'install',
}


def _alias_matches(key: str, lowered_query: str) -> bool:
    """ASCII aliases must match whole words ('ram' must not hit 'program')."""
    if key.isascii():
        return re.search(
            r'(?<![a-z0-9])' + re.escape(key) + r'(?![a-z0-9])',
            lowered_query,
        ) is not None
    return key in lowered_query



_ALIASES_FILE_CACHE: tuple[str, int, dict[str, str], bool] = ("", -1, {}, False)


def _load_external_aliases() -> tuple[dict[str, str], bool]:
    global _ALIASES_FILE_CACHE
    raw_path = os.environ.get("MEMCORE_ALIASES_FILE", "").strip()
    if not raw_path:
        return {}, False
    p = pathlib.Path(raw_path).expanduser()
    try:
        mtime = p.stat().st_mtime_ns
    except OSError:
        return {}, False
    if _ALIASES_FILE_CACHE[0] == str(p) and _ALIASES_FILE_CACHE[1] == mtime:
        return _ALIASES_FILE_CACHE[2], _ALIASES_FILE_CACHE[3]
    try:
        payload = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}, False
    replace = False
    mapping: dict[str, str] = {}
    if isinstance(payload, dict):
        if "aliases" in payload and isinstance(payload["aliases"], dict):
            replace = bool(payload.get("replace", False))
            raw_map = payload["aliases"]
        else:
            raw_map = payload
        for k, v in raw_map.items():
            if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip():
                mapping[k.strip().lower()] = v.strip()
    _ALIASES_FILE_CACHE = (str(p), mtime, mapping, replace)
    return mapping, replace


def _effective_aliases() -> dict[str, str]:
    ext, replace = _load_external_aliases()
    if replace:
        return ext
    if not ext:
        return _FLEET_ALIASES
    merged = dict(_FLEET_ALIASES)
    merged.update(ext)
    return merged


def _expand_aliases(query: str) -> str:
    """Expand known fleet aliases in the raw query before tokenization.

    Substring match on lowered query; matched values appended with spaces.
    Eval-only: MEMCORE_ABLATE_ALIAS_EXPANSION=1 returns query unchanged.
    """
    try:
        if _ablation.is_alias_expansion_ablated():
            return query
    except Exception:
        pass
    q = str(query).lower()
    expansions = []
    for key, val in _effective_aliases().items():
        if _alias_matches(key, q):
            expansions.append(val)
    if expansions:
        return query + ' ' + ' '.join(expansions)
    return query



def _thai_bigrams(token: str) -> list[str]:
    """Generate character bigrams from a Thai/Unicode token (ord>127, len>=4).

    Used as extra OR-terms in FTS5 query (as prefix terms) and exact-fallback
    (as substring ORs) to catch glued-word substrings. Capped by caller
    (total OR-terms <= 32).
    Eval-only: MEMCORE_ABLATE_THAI_BIGRAM=1 returns [].
    """
    try:
        if _ablation.is_thai_bigram_ablated():
            return []
    except Exception:
        pass
    if len(token) < 4:
        return []
    # Only emit for tokens containing non-ASCII
    if all(ord(ch) <= 127 for ch in token):
        return []
    return [token[i:i+2] for i in range(len(token) - 1)]



def _query_tokens(query: str) -> list[str]:
    """Split a raw query into word-ish tokens (Unicode L/N/M + underscore).

    Shared by _fts_query and the search exact-fallback so both see the
    same token stream.
    """
    tokens, buf = [], []
    for ch in str(query):
        category = unicodedata.category(ch)
        if ch == '_' or category[:1] in ('L', 'N', 'M'):
            buf.append(ch)
        elif buf:
            tokens.append(''.join(buf))
            buf = []
    if buf:
        tokens.append(''.join(buf))
    return tokens



def _fts_query(query: str) -> str:
    """Sanitize a raw Unicode user string into a safe FTS5 expression.

    Keep Unicode letters/numbers/marks plus underscore, split on punctuation,
    then quote each token. For Thai/Unicode tokens (ord>127, len>=4) also
    emit character bigrams as extra prefix OR-terms ("bg"*) to catch
    glued-word substrings — plain "bg" never matches in FTS5 unicode61,
    only prefix "bg"* matches token starts.
    Total OR-terms capped at 32 (ponytail: O(query_len) terms; upgrade path
    is a proper segmenter only if owner approves a dep).
    """
    tokens = _query_tokens(query)
    if not tokens:
        return ''

    # Build OR-terms: each token + its Thai bigrams as prefix terms (if applicable)
    terms = []
    for token in tokens:
        terms.append('"%s"' % token)
        # Lane 3.1: add Thai char bigrams as prefix terms for glued words
        for bg in _thai_bigrams(token):
            terms.append('"%s"*' % bg)
            if len(terms) >= 32:
                break
        if len(terms) >= 32:
            break

    return ' OR '.join(terms)



def _extract_non_ascii_substr_terms(user_query: str) -> list[str]:
    """Match terms for the Unicode substring fallback lane (single pass).

    unicode61 never segments glued Thai, so non-ASCII queries need a
    substring fallback. Match terms = NON-ASCII word tokens of the
    PRE-expansion query + their char bigrams. ASCII tokens are deliberately
    excluded — FTS already handles them, and instr-ORing them (e.g. 'agent'
    matching 'agents') flips negation guards. Alias expansion can never break
    the verbatim check (pre-expansion query only); glued->spaced still
    bridges via bigrams. Capped at MAX_SUBSTR_TERMS.
    """
    if not any(ord(ch) > 127 for ch in user_query):
        return []
    terms: list[str] = []
    seen_terms: set[str] = set()
    for token in _query_tokens(user_query):
        if all(ord(ch) <= 127 for ch in token) or token in seen_terms:
            continue
        seen_terms.add(token)
        terms.append(token)
        for bg in _thai_bigrams(token):
            if bg in seen_terms:
                continue
            seen_terms.add(bg)
            terms.append(bg)
            if len(terms) >= MAX_SUBSTR_TERMS:
                break
        if len(terms) >= MAX_SUBSTR_TERMS:
            break
    return terms


#: Cap on `instr(v.content, ?)` OR-terms in the Thai substring lane. Each term
#: is a full table scan of the joined version rows, so this is the single
#: biggest lever on Thai-query latency (measured: a 32-term glued Thai query
#: costs ~5ms, ASCII ~1ms). Lower it if recall ever degrades for long queries.
MAX_SUBSTR_TERMS = 32
