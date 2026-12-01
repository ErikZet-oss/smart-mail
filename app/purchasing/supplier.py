"""The supplier of a document in the read cache `money_companies` (DL-B2).

Pilot 2026-11-25 (Valenta ZT, IČ 26512149): a Czech supplier was in Money, but its card was not found. The match is
now tolerant of how the number is written on either side — spaces, dots, a country prefix (`CZ26512149`) — and also
looks at DIČ / IČ DPH, where a foreign supplier's card often carries the number (Money has no IČO for some of them).
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.money.models import MoneyCompany

_PREFIX = re.compile(r"^[A-Z]{2}(?=\d)")


def ico_key(value: str | None) -> str:
    """`CZ 265 12 149` / `26512149` / `cz26512149` → `26512149` (letters and digits only, without a country prefix)."""
    plain = re.sub(r"[^0-9A-Z]", "", (value or "").upper())
    return _PREFIX.sub("", plain)


def _norm(col: Any) -> Any:
    return func.regexp_replace(func.upper(func.coalesce(col, "")), "[^0-9A-Z]", "", "g")


def number_columns() -> list[Any]:
    """IČO, DIČ and IČ DPH of a card — upper-case letters and digits only, for a match in any spelling."""
    return [_norm(MoneyCompany.ico), _norm(MoneyCompany.dic), _norm(MoneyCompany.icdph)]


async def find_supplier(db: AsyncSession, ico: str | None) -> MoneyCompany | None:
    """Active company whose IČO (preferred), DIČ or IČ DPH is the document's number — with or without a country
    prefix. Several cards → the IČO match first, then the oldest card (stable)."""
    key = ico_key(ico)
    if len(key) < 6:  # a real IČO has 8 digits (SK, CZ); shorter text would match too much
        return None
    variants = [key, *(f"{cc}{key}" for cc in ("SK", "CZ", "AT", "DE", "HU", "PL"))]
    ico_n, dic_n, icdph_n = _norm(MoneyCompany.ico), _norm(MoneyCompany.dic), _norm(MoneyCompany.icdph)
    rows = (
        await db.scalars(
            select(MoneyCompany)
            .where(
                MoneyCompany.active.is_(True),
                or_(ico_n.in_(variants), dic_n.in_(variants), icdph_n.in_(variants)),
            )
            .order_by(MoneyCompany.created_at, MoneyCompany.id)
        )
    ).all()
    by_ico = [c for c in rows if ico_key(c.ico) == key]
    best = by_ico or list(rows)
    return best[0] if best else None


# ----- pilot 2026-12-01 (NÁSTROJE CZ 32608172): the extraction missed a clearly printed „Dodavatel: IČO 27674207“ -----

_LABELLED = re.compile(
    r"\b(?:I[ČC]O|I[ČC]|D[IÍ][ČC]|I[ČC]\s*DPH|USt-?Id(?:Nr)?\.?|VAT(?:\s*(?:No|ID|Reg))?\.?)\s*[:.#]?\s*"
    r"((?:[A-Z]{2}\s?)?\d(?:[\d ]{5,12})\d)",
    re.IGNORECASE,
)
_WORD = re.compile(r"[a-z0-9]{3,}")
_LEGAL = frozenset(
    {"sro", "spol", "s.r.o", "a.s", "gmbh", "kft", "group", "slovakia", "slovensko", "czech", "republic"}
)


_CUSTOMER = re.compile(
    r"(?:Odb[eě]rate[lľ]|P[řr][ií]jemce|Kupuj[ií]c[ií]|Customer|Kunde|Rechnungsempf[aä]nger|Bill\s*to)[^\n]*",
    re.IGNORECASE,
)


def labelled_numbers(text: str | None, *, skip_customer: bool = False) -> list[str]:
    """Company numbers printed after a label (IČO / IČ / DIČ / IČ DPH / USt-IdNr / VAT), in the order of the text.
    `skip_customer`: leave out numbers on a line labelled as the customer (Odběratel, Příjemce …) — that is Smart."""
    out: list[str] = []
    text = text or ""
    customer = [m.span() for m in _CUSTOMER.finditer(text)] if skip_customer else []
    for m in _LABELLED.finditer(text):
        if any(a <= m.start() < b for a, b in customer):
            continue
        key = ico_key(m.group(1))
        if 6 <= len(key) <= 12 and key.isdigit() and key not in out:
            out.append(key)
    return out


def _words(name: str | None) -> set[str]:
    from app.purchasing.catalog import norm

    return {w for w in _WORD.findall(norm(name).replace(".", "")) if w not in _LEGAL}


async def supplier_from_text(db: AsyncSession, text: str | None, supplier_name: str | None) -> MoneyCompany | None:
    """The supplier's Money card from the labelled numbers in the document text — a fallback when the extraction gave
    no (or an unknown) IČO. Only an unambiguous answer: the one card whose name shares a word with the extracted
    supplier name, or — without a name — the only card the numbers lead to. Smart's own card (the customer block of
    the same document) makes it ambiguous, so it is never picked by accident."""
    cards: dict[object, MoneyCompany] = {}
    for number in labelled_numbers(text, skip_customer=True):
        card = await find_supplier(db, number)
        if card is not None:
            cards.setdefault(card.money_id, card)
    if not cards:
        return None
    wanted = _words(supplier_name)
    if wanted:
        named = [c for c in cards.values() if wanted & _words(c.name)]
        return named[0] if len(named) == 1 else None
    return next(iter(cards.values())) if len(cards) == 1 else None
