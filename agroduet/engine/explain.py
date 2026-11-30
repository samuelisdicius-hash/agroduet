# SPDX-License-Identifier: Apache-2.0
"""Rendering of explanation texts in English, German, Lithuanian and Greek.

Every text that AgroDuet shows to a farmer is produced from an i18n *key* plus *parameters*
(:class:`agroduet.models.Explanation` keeps both, so the PWA can re-render offline in another
language and evaluators can audit which numbers produced which sentence).

Catalogues
    ``agroduet/i18n/{en,de,lt,el}.json`` - flat ``{"key": "template"}`` objects with identical key
    sets (checked by ``tests/test_engine.py``). Keys starting with ``_`` are ignored.

Template syntax
    ``{name}`` or ``{name:spec}`` where ``spec`` is a Python format specification for numbers
    (e.g. ``{net:+.0f}``). Parameter values that are themselves catalogue keys (for example
    ``"disease.yellow_rust"``) are translated, ISO dates (``YYYY-MM-DD``) are written in the local
    convention (DE ``31.05.2026``, EL ``31/05/2026``, EN/LT ISO) and decimal separators follow the
    language (``8,1`` in German, Lithuanian and Greek). Missing parameters render as an en dash.

Fallback chain for a key
    requested language -> English -> humanised key (``"rec.some_new_text"`` -> ``"Some new text"``).
    Unsupported language codes fall back to English; region suffixes are ignored (``de-AT`` -> ``de``).
"""
from __future__ import annotations

import json
import math
import numbers
import re
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

__all__ = [
    "DEFAULT_LANG",
    "I18N_DIR",
    "MISSING",
    "SUPPORTED_LANGS",
    "catalog",
    "format_value",
    "has_key",
    "humanize_key",
    "normalize_lang",
    "placeholders",
    "render",
    "translate",
]

I18N_DIR = Path(__file__).resolve().parent.parent / "i18n"
SUPPORTED_LANGS: tuple[str, ...] = ("en", "de", "lt", "el")
DEFAULT_LANG = "en"
MISSING = "–"  # en dash for a missing / non-finite value

_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)(?::([^{}]*))?\}")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DECIMAL_COMMA = frozenset({"de", "lt", "el"})
_ZERO_TEXT = re.compile(r"^[+-]?0+(?:[.,]0+)?$")


def normalize_lang(lang: str | None) -> str:
    """Return a supported language code (``"de-AT"`` -> ``"de"``; unknown -> ``"en"``)."""
    if not lang:
        return DEFAULT_LANG
    code = str(lang).strip().lower().replace("_", "-").split("-")[0]
    return code if code in SUPPORTED_LANGS else DEFAULT_LANG


@lru_cache(maxsize=None)
def _load(lang: str) -> dict[str, str]:
    """Raw catalogue of one language (empty if the file does not exist)."""
    path = I18N_DIR / f"{lang}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return {str(k): str(v) for k, v in data.items() if not str(k).startswith("_")}


def catalog(lang: str | None = DEFAULT_LANG) -> dict[str, str]:
    """Merged catalogue for ``lang``: English entries overridden by the requested language."""
    code = normalize_lang(lang)
    merged = dict(_load(DEFAULT_LANG))
    merged.update(_load(code))
    return merged


def has_key(key: str) -> bool:
    """True if ``key`` exists in the English (reference) catalogue."""
    return key in _load(DEFAULT_LANG)


def humanize_key(key: str) -> str:
    """Last segment of an i18n key as readable text: ``"driver.leaf_wetness_hours"`` -> ``"Leaf wetness hours"``."""
    last = key.rsplit(".", 1)[-1] if "." in key else key
    words = re.sub(r"[_\-]+", " ", last).strip()
    return (words[:1].upper() + words[1:]) if words else key


def translate(key: str, lang: str | None = DEFAULT_LANG) -> str:
    """Translate a label key with the fallback chain language -> English -> humanised key."""
    code = normalize_lang(lang)
    text = _load(code).get(key)
    if not text:
        text = _load(DEFAULT_LANG).get(key)
    return text if text else humanize_key(key)


def placeholders(template: str) -> set[str]:
    """Names of the ``{placeholders}`` used in a template."""
    return {m.group(1) for m in _PLACEHOLDER.finditer(template)}


def _format_date(d: date, lang: str) -> str:
    if lang == "de":
        return d.strftime("%d.%m.%Y")
    if lang == "el":
        return d.strftime("%d/%m/%Y")
    return d.isoformat()  # en, lt (ISO 8601 is the Lithuanian standard notation)


def _format_number(value: float | int, spec: str | None, lang: str) -> str:
    if isinstance(value, float) and not math.isfinite(value):
        return MISSING
    try:
        if spec:
            text = format(value, spec)
            if _ZERO_TEXT.match(text) and text.startswith("-"):
                text = format(0.0 if isinstance(value, float) else 0, spec)  # avoid "-0"
        elif isinstance(value, numbers.Integral):
            text = str(int(value))
        else:
            text = format(float(value), "g")
    except (TypeError, ValueError):
        text = str(value)
    if lang in _DECIMAL_COMMA:
        text = text.replace(".", ",")
    return text


def format_value(value: Any, spec: str | None = None, lang: str | None = DEFAULT_LANG) -> str:
    """Format one template parameter for ``lang`` (numbers, dates, i18n keys, lists)."""
    code = normalize_lang(lang)
    if value is None:
        return MISSING
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, numbers.Real):
        return _format_number(value, spec, code)
    if isinstance(value, datetime):
        return _format_date(value.date(), code)
    if isinstance(value, date):
        return _format_date(value, code)
    if isinstance(value, str):
        if _ISO_DATE.match(value):
            try:
                return _format_date(date.fromisoformat(value), code)
            except ValueError:
                return value
        if "." in value and has_key(value):
            return translate(value, code)
        return value
    if isinstance(value, (list, tuple)):
        return ", ".join(format_value(v, spec, code) for v in value)
    return str(value)


def render(summary_key: str, params: Mapping[str, Any] | None, lang: str | None = DEFAULT_LANG) -> str:
    """Render the template ``summary_key`` with ``params`` in ``lang`` (see module docstring).

    Unknown keys fall back to English and then to the humanised key; placeholders without a
    parameter render as an en dash, so rendering never raises for incomplete parameters.
    """
    code = normalize_lang(lang)
    template = _load(code).get(summary_key) or _load(DEFAULT_LANG).get(summary_key)
    if not template:
        return humanize_key(summary_key)
    values = dict(params or {})

    def _sub(match: re.Match[str]) -> str:
        name, spec = match.group(1), match.group(2)
        return format_value(values.get(name), spec, code)

    return _PLACEHOLDER.sub(_sub, template)
