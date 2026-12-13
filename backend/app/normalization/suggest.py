"""Name suggestions for the "Add a medicine" box.

RxNav publishes every drug name it knows as one list (`displaynames`, the
list NLM built for exactly this kind of autocomplete). It is fetched once
and searched here, so what someone types is matched on this computer rather
than sent to NLM a keystroke at a time. Only when nothing in the list
starts with the typed text (usually a misspelling) is the word sent to
RxNav's spelling-suggestion service, the same service every added medicine
is already matched against.

The supplement names the app knows are mixed in, since RxNorm leaves out
most of them.
"""

from __future__ import annotations

import asyncio
import logging
import time

import httpx

from app.normalization.supplement_terms import _SUPPLEMENT_SYNONYMS

logger = logging.getLogger(__name__)

MAX_SUGGESTIONS = 8
MIN_QUERY = 2
# A failed download is retried after this long rather than on every keystroke.
RETRY_AFTER_S = 300.0

_names: list[str] | None = None
_lower: list[str] = []
_failed_at = 0.0
_lock = asyncio.Lock()


def _supplements() -> list[str]:
    return sorted(set(_SUPPLEMENT_SYNONYMS.values()))


def _plain(name: str) -> str:
    """RxNorm writes look-alike drugs in "tall man" letters ("metFORMIN")
    so pharmacists don't confuse them. To someone adding their own medicine
    that reads as a typo, so names are shown in ordinary sentence case."""
    name = name.strip().lower()
    return name[:1].upper() + name[1:]


def _set_names(names: list[str]) -> None:
    global _names, _lower
    merged = {_plain(n) for n in names if n and n.strip()}
    merged.update(_supplements())
    _names = sorted(merged, key=str.lower)
    _lower = [n.lower() for n in _names]


def reset() -> None:
    """Forget the downloaded list (tests)."""
    global _names, _lower, _failed_at
    _names, _lower, _failed_at = None, [], 0.0


async def _ensure_names(base_url: str) -> list[str]:
    global _failed_at
    if _names is not None:
        return _names
    async with _lock:
        if _names is not None:
            return _names
        if _failed_at and time.monotonic() - _failed_at < RETRY_AFTER_S:
            return _supplements()
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.get(f"{base_url.rstrip('/')}/displaynames.json")
                resp.raise_for_status()
                terms = resp.json().get("displayTermsList", {}).get("term") or []
            _set_names(terms)
            logger.info("Loaded %d drug names for suggestions", len(_names or []))
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Drug-name list unavailable: %s", exc)
            _failed_at = time.monotonic()
            return _supplements()
    return _names or []


def rank(names: list[str], query: str, limit: int = MAX_SUGGESTIONS) -> list[str]:
    """Names that start with the query first, then names with a later word
    that starts with it ("d3" finds "Vitamin D3"), shortest first within each
    group so the plain drug comes before its combinations."""
    q = query.strip().lower()
    if len(q) < MIN_QUERY:
        return []
    lower = _lower if names is _names else [n.lower() for n in names]
    starts, words = [], []
    for name, low in zip(names, lower):
        if low.startswith(q):
            starts.append(name)
        elif any(w.startswith(q) for w in low.replace("(", " ").replace("/", " ").split()[1:]):
            words.append(name)
    starts.sort(key=lambda n: (len(n), n.lower()))
    words.sort(key=lambda n: (len(n), n.lower()))
    return (starts + words)[:limit]


async def _spelling(base_url: str, query: str) -> list[str]:
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(
                f"{base_url.rstrip('/')}/spellingsuggestions.json", params={"name": query}
            )
            resp.raise_for_status()
            group = resp.json().get("suggestionGroup", {}).get("suggestionList") or {}
            return list(group.get("suggestion") or [])[:MAX_SUGGESTIONS]
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Spelling suggestions unavailable: %s", exc)
        return []


async def suggest(base_url: str, query: str) -> dict:
    """{"names": [...], "spelling": bool}. `spelling` says the names are
    "did you mean" guesses rather than matches for what was typed."""
    names = await _ensure_names(base_url)
    if not query.strip():
        return {"names": [], "spelling": False}  # the page warming the list up
    found = rank(names, query)
    if found or len(query.strip()) < 4:
        return {"names": found, "spelling": False}
    return {"names": await _spelling(base_url, query.strip()), "spelling": True}
