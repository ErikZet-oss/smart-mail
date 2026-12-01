"""DL-B2 supplier lookup (pilot 2026-11-25, an EU supplier in Money was not found). Fictional companies only."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.money.models import MoneyCompany
from app.purchasing.item_matching import refresh_checks
from app.purchasing.models import SupplierDocument
from app.purchasing.supplier import find_supplier, ico_key

NOW = datetime(2026, 11, 25, 9, 0, tzinfo=UTC)


def _company(name: str, **kw: object) -> MoneyCompany:
    return MoneyCompany(
        money_id=uuid.uuid4(), name=name, emails=[], connections=[], active=kw.pop("active", True), synced_at=NOW, **kw
    )


def test_DL_B2_ico_key_ignores_spaces_dots_and_country_prefix() -> None:
    assert ico_key("CZ 123 45 678") == ico_key("12345678") == ico_key("cz12345678") == ico_key("123.45.678")
    assert ico_key("SK2020000000") == "2020000000"
    assert ico_key(None) == ""


async def test_DL_B2_find_supplier_by_ico_dic_or_icdph_in_any_spelling(db: AsyncSession) -> None:
    by_ico = _company("Fiktívna CZ s.r.o.", ico="123 45 678")
    by_dic = _company("Fiktívna bez IČO s.r.o.", ico=None, dic="CZ87654321")
    gone = _company("Zrušená s.r.o.", ico="11122233", active=False)
    db.add_all([by_ico, by_dic, gone])
    await db.commit()
    for spelled in ("12345678", "CZ12345678", "CZ 123 45 678"):
        found = await find_supplier(db, spelled)
        assert found is not None and found.money_id == by_ico.money_id, spelled
    found = await find_supplier(db, "87654321")  # the card has only DIČ CZ87654321
    assert found is not None and found.money_id == by_dic.money_id
    assert await find_supplier(db, "11122233") is None  # inactive card
    assert await find_supplier(db, "123") is None  # too short to be a company number
    assert await find_supplier(db, None) is None


async def test_DL_B2_supplier_added_to_money_later_is_found_on_refresh(db: AsyncSession) -> None:
    doc = SupplierDocument(
        source="upload", kind="invoice", filename="fa.pdf", content_type="application/pdf", sha256="0" * 64,
        storage_key="k", status="missing_data", supplier_ico="CZ12345678",
        validation=[{"id": "DL-B2", "level": "blocking", "params": {"reason": "not_in_money", "ico": "CZ12345678"}}],
    )  # fmt: skip
    db.add(doc)
    await db.commit()
    await refresh_checks(db, doc, [])
    assert [c["params"]["reason"] for c in doc.validation if c["id"] == "DL-B2"] == ["not_in_money"]  # one row only
    company = _company("Fiktívna CZ s.r.o.", ico="12345678")
    db.add(company)
    await db.commit()
    await refresh_checks(db, doc, [])  # „Znova spárovať“ after the cache sync
    assert doc.supplier_money_id == company.money_id
    assert not [c for c in doc.validation if c["id"] == "DL-B2"]


async def test_DL_B7_stale_result_from_the_extraction_is_recomputed_on_refresh(db: AsyncSession) -> None:
    """Pilot 2026-11-26: a DL-B7 stored at extraction (before the per-rate fix) kept blocking the document."""
    from decimal import Decimal as D

    from app.purchasing.models import DocumentLine

    stale = {"id": "DL-B7", "level": "blocking", "params": {"rate": "0", "lines": "545.60", "document": "505.60"}}
    doc = SupplierDocument(
        source="upload", kind="invoice", filename="fa.pdf", content_type="application/pdf", sha256="1" * 64,
        storage_key="k", status="missing_data", supplier_ico="12345678", validation=[stale],
        vat_recap=[{"rate": "0", "base": "505.60", "vat": "0"}, {"rate": "0", "base": "40.00", "vat": "0"}],
    )  # fmt: skip
    db.add(doc)
    await db.flush()
    lines = [
        DocumentLine(document_id=doc.id, line_no=1, name="a", qty=D("25"), unit_price=D("7.1752"),
                     line_total=D("179.38"), vat_rate=D("0")),
        DocumentLine(document_id=doc.id, line_no=2, name="b", qty=D("100"), unit_price=D("3.2622"),
                     line_total=D("326.22"), vat_rate=D("0")),
        DocumentLine(document_id=doc.id, line_no=3, name="doprava", qty=D("1"), line_total=D("40.00"),
                     vat_rate=D("0"), is_fee=True),
    ]  # fmt: skip
    db.add_all(lines)
    await db.commit()
    await refresh_checks(db, doc, lines)
    assert not [c for c in doc.validation if c["id"] == "DL-B7"]
    lines[1].line_total = D("300.00")  # a person corrected a line → the totals no longer match
    await refresh_checks(db, doc, lines)
    b7 = [c for c in doc.validation if c["id"] == "DL-B7"]
    assert len(b7) == 1 and b7[0]["params"] == {"rate": "0", "lines": "519.38", "document": "545.60"}


# ----- pilot 2026-12-01: the extraction missed a printed „Dodavatel: IČO …“ — the PDF text is read for it -----

TEXT = """Faktura - Daňový doklad 32600001
Fiktivní nástroje s.r.o.  Dodavatel: IČO 87654321  DIČ CZ87654321
Odběratel: SMART spol. s r.o. IČO 11223344 DIČ SK2020000000
IČ DPH: SK2020000000"""


def test_DL_B2_labelled_numbers_in_text_order() -> None:
    from app.purchasing.supplier import labelled_numbers

    assert labelled_numbers(TEXT) == ["87654321", "11223344", "2020000000"]
    assert labelled_numbers(TEXT, skip_customer=True) == ["87654321", "2020000000"]  # the Odběratel line is Smart
    assert labelled_numbers("Telefon 491 615 785, Strana 1") == []  # numbers without a label are never taken
    assert labelled_numbers(None) == []


async def test_DL_B2_supplier_from_text_only_when_unambiguous(db: AsyncSession) -> None:
    from app.purchasing.supplier import supplier_from_text

    supplier = _company("FIKTIVNÍ NÁSTROJE s.r.o.", ico="87654321")
    own = _company("SMART spol. s r.o.", ico="11223344")  # the customer's own card in the address book
    db.add_all([supplier, own])
    await db.commit()
    found = await supplier_from_text(db, TEXT, "Fiktivní nástroje, s.r.o.")
    assert found is not None and found.money_id == supplier.money_id
    found = await supplier_from_text(db, TEXT, None)  # the customer's line is skipped → one card left
    assert found is not None and found.money_id == supplier.money_id
    two = TEXT.replace("Odběratel:", "")  # without the label both cards are candidates → nobody guesses
    assert await supplier_from_text(db, two, None) is None
    assert await supplier_from_text(db, TEXT, "Úplne iná firma") is None
    only = TEXT.split("Odběratel")[0]
    found = await supplier_from_text(db, only, None)
    assert found is not None and found.money_id == supplier.money_id


async def test_DL_B2_resolved_from_the_pdf_text_once_on_refresh(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.purchasing import item_matching

    reads: list[str] = []
    monkeypatch.setattr(item_matching.storage, "get_bytes", lambda _s, key: reads.append(key) or b"%PDF")
    monkeypatch.setattr(item_matching, "pdf_text", lambda _data: TEXT)
    supplier = _company("FIKTIVNÍ NÁSTROJE s.r.o.", ico="87654321")
    db.add(supplier)
    doc = SupplierDocument(
        source="mail", kind="invoice", filename="fa.pdf", content_type="application/pdf", sha256="2" * 64,
        storage_key="docs/fa.pdf", status="missing_data", supplier_name="Fiktivní nástroje s.r.o.",
        supplier_ico=None, extract_method="pdf_llm", extracted={},
        validation=[{"id": "DL-B2", "level": "blocking", "params": {"reason": "no_ico", "ico": None}}],
    )  # fmt: skip
    db.add(doc)
    await db.commit()
    await refresh_checks(db, doc, [])
    assert doc.supplier_money_id == supplier.money_id and doc.supplier_ico == "87654321"
    assert not [c for c in doc.validation if c["id"] == "DL-B2"]
    other = SupplierDocument(
        source="mail", kind="invoice", filename="fb.pdf", content_type="application/pdf", sha256="3" * 64,
        storage_key="docs/fb.pdf", status="missing_data", supplier_name="Neznáma s.r.o.", extract_method="pdf_llm",
        extracted={}, validation=[],
    )  # fmt: skip
    db.add(other)
    await db.commit()
    await refresh_checks(db, other, [])
    await refresh_checks(db, other, [])
    assert other.supplier_money_id is None and reads == ["docs/fa.pdf", "docs/fb.pdf"]  # one read per document
