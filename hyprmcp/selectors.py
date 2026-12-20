"""Window selector parsing and matching.

Two layers:

1. **Native Hyprland selectors** — the syntax Hyprland itself understands
   (``class:^regex$``, ``title:^regex$``, ``address:0x...``, ``pid:123``,
   ``floating:1``, ``tagged:web``). These are passed through to dispatchers
   verbatim via :func:`to_native`.

2. **Friendly bare tokens** — a plain word like ``firefox`` is expanded to
   ``class:(?i)firefox`` (case-insensitive substring on class, falling back
   to title) for *local matching* in :func:`match`. Agents can use either
   form; native selectors are exact, bare tokens are convenient.

Examples::

    parse("address:0x5e6477268510")   -> exact address match
    parse("class:^(firefox)$")        -> regex on class
    parse("firefox")                  -> case-insensitive substring, class then title
    parse("pid:1234")                 -> exact pid
    to_native("firefox")              -> "class:(?i)firefox"
"""

from __future__ import annotations

import re
from typing import Any, Callable

Predicate = Callable[[dict[str, Any]], bool]

# Fields that accept a native regex selector prefix.
_NATIVE_PREFIXES = ("class:", "title:", "initialClass:", "initialTitle:")


class SelectorError(ValueError):
    code = "E_BAD_SELECTOR"


def parse(selector: str) -> Predicate:
    """Compile a selector string into a client-matching predicate."""
    if not selector or not selector.strip():
        raise SelectorError("Empty selector.")
    sel = selector.strip()

    # address: or bare hex
    if sel.startswith("address:"):
        addr = sel[len("address:") :].strip().lower()
        return lambda c: str(c.get("address", "")).lower() == addr
    if re.fullmatch(r"0x[0-9a-fA-F]+", sel):
        addr = sel.lower()
        return lambda c: str(c.get("address", "")).lower() == addr

    for prefix in _NATIVE_PREFIXES:
        if sel.startswith(prefix):
            field = prefix[:-1]
            pattern = sel[len(prefix) :]
            try:
                rx = re.compile(pattern, re.IGNORECASE)
            except re.error as e:
                raise SelectorError(f"Invalid regex in selector {selector!r}: {e}")
            return lambda c, f=field, rx=rx: bool(rx.search(str(c.get(f, ""))))

    if sel.startswith("pid:"):
        try:
            pid = int(sel[4:])
        except ValueError:
            raise SelectorError(f"Invalid pid in selector {selector!r}.")
        return lambda c: c.get("pid") == pid

    if sel.startswith("floating:"):
        want = sel[9:].strip() in ("1", "true", "yes")
        return lambda c: bool(c.get("floating", False)) == want

    if sel.startswith("tagged:"):
        tag = sel[7:].strip()
        return lambda c: tag in (c.get("tags") or [])

    # Bare token: case-insensitive substring on class, then title as fallback.
    rx = re.compile(re.escape(sel), re.IGNORECASE)
    return lambda c: bool(rx.search(str(c.get("class", "")))) or bool(
        rx.search(str(c.get("title", "")))
    )


def to_native(selector: str) -> str:
    """Translate a friendly selector into Hyprland's native selector syntax.

    Bare tokens become ``class:(?i)<token>`` so they work when handed to a
    dispatcher. Native selectors pass through unchanged.
    """
    sel = selector.strip()
    if not sel:
        raise SelectorError("Empty selector.")
    if sel.startswith("address:") or re.fullmatch(r"0x[0-9a-fA-F]+", sel):
        return sel
    if any(sel.startswith(p) for p in _NATIVE_PREFIXES) or sel.startswith(
        ("pid:", "floating:", "tagged:")
    ):
        return sel
    # Bare token -> case-insensitive class substring.
    return f"class:(?i){re.escape(sel)}"


def match(clients: list[dict[str, Any]], selector: str) -> list[dict[str, Any]]:
    pred = parse(selector)
    return [c for c in clients if pred(c)]


def match_one(clients: list[dict[str, Any]], selector: str) -> dict[str, Any]:
    found = match(clients, selector)
    if not found:
        raise SelectorError(
            f"No window matches {selector!r}. "
            "Bare tokens match class/title substrings; for exact matching use "
            "address:0x..., class:^...$, title:^...$, or pid:..."
        )
    if len(found) > 1:
        addrs = ", ".join(str(c.get("address")) for c in found[:5])
        raise SelectorError(
            f"Selector {selector!r} matches {len(found)} windows ({addrs}...). "
            "Narrow it with address: or a more specific regex."
        )
    return found[0]


def describe(c: dict[str, Any]) -> str:
    """One-line human description of a client for error messages."""
    return f"{c.get('address')} class={c.get('class')!r} title={c.get('title')!r}"