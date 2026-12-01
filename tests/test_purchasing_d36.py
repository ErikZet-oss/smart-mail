"""D36 (Erik 2026-12-01): Doklady per mailbox — a supplier invoice that arrives in nitra@ is in Doklady only for nitra@.
Admins see every mailbox (filter „Schránka“); a document without a mailbox is admin-only. All data fictional."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import Role
from app.mail.models import Mailbox
from app.purchasing.models import SupplierDocument
from tests.conftest import Client, FakeMailServer
from tests.test_mail_sync_1c import _signed_in, make_mailbox, make_personal
from tests.test_purchasing_4a import ISDOC, _upload, money_on  # noqa: F401 — fixture

pytestmark = pytest.mark.usefixtures("money_on")


async def _doc(db: AsyncSession, mailbox: Mailbox | None, number: str) -> SupplierDocument:
    doc = SupplierDocument(
        source="upload",
        storage_key=f"purchasing/{uuid.uuid4().hex}",
        filename=f"{number}.pdf",
        content_type="application/pdf",
        sha256=uuid.uuid4().hex * 2,
        status="needs_review",
        doc_number=number,
        mailbox_id=mailbox.id if mailbox else None,
    )
    db.add(doc)
    await db.commit()
    return doc


async def _three(db: AsyncSession, own: Mailbox) -> tuple[SupplierDocument, SupplierDocument, SupplierDocument]:
    other = await make_mailbox(db, await make_personal(db, email="senica-test@smartsro.sk"))
    return await _doc(db, own, "NITRA-1"), await _doc(db, other, "SENICA-1"), await _doc(db, None, "BEZ-SCHRANKY")


async def test_d36_branch_sees_only_its_mailbox(client: Client, db: AsyncSession, mail_server: FakeMailServer) -> None:
    own = await _signed_in(client, db, mail_server, role=Role.warehouse)
    mine, theirs, orphan = await _three(db, own)
    body = (await client.get("/api/purchasing/documents")).json()
    assert [d["doc_number"] for d in body["items"]] == ["NITRA-1"] and body["total"] == 1
    assert body["mailbox"] == str(own.id) and body["all_allowed"] is False
    assert body["mailboxes"] == [{"id": str(own.id), "email": own.email}]
    # another mailbox's id or „all“ does not widen the list
    for ref in (str(theirs.mailbox_id), "all", "nonsense"):
        r = (await client.get(f"/api/purchasing/documents?mailbox={ref}")).json()
        assert [d["doc_number"] for d in r["items"]] == ["NITRA-1"]
    # another mailbox's document does not exist for this login — read, file, actions
    assert (await client.get(f"/api/purchasing/documents/{mine.id}")).status_code == 200
    for doc in (theirs, orphan):
        assert (await client.get(f"/api/purchasing/documents/{doc.id}")).status_code == 404
        assert (await client.get(f"/api/purchasing/documents/{doc.id}/file")).status_code == 404
        r = await client.send_json("POST", f"/api/purchasing/documents/{doc.id}/ignore", {"reason": "duplicate"})
        assert r.status_code == 404
        r = await client.send_json("POST", f"/api/purchasing/documents/{doc.id}/create", {"version": 1})
        assert r.status_code in (403, 404)  # the write switch first (D33), then the mailbox — never written


async def test_d36_admin_sees_all_and_filters(client: Client, db: AsyncSession, mail_server: FakeMailServer) -> None:
    own = await _signed_in(client, db, mail_server, role=Role.admin)
    _, theirs, orphan = await _three(db, own)
    body = (await client.get("/api/purchasing/documents")).json()
    assert sorted(d["doc_number"] for d in body["items"]) == ["BEZ-SCHRANKY", "NITRA-1", "SENICA-1"]
    assert body["mailbox"] is None and body["all_allowed"] is True
    assert {m["email"] for m in body["mailboxes"]} == {own.email, "senica-test@smartsro.sk"}
    picked = (await client.get(f"/api/purchasing/documents?mailbox={theirs.mailbox_id}")).json()
    assert [d["doc_number"] for d in picked["items"]] == ["SENICA-1"] and picked["mailbox"] == str(theirs.mailbox_id)
    assert (await client.get(f"/api/purchasing/documents/{theirs.id}")).status_code == 200
    assert (await client.get(f"/api/purchasing/documents/{orphan.id}")).status_code == 200


async def test_d36_upload_belongs_to_the_open_mailbox(
    client: Client, db: AsyncSession, mail_server: FakeMailServer
) -> None:
    own = await _signed_in(client, db, mail_server, role=Role.accounting)
    other = await make_mailbox(db, await make_personal(db, email="trencin-test@smartsro.sk"))
    await client.csrf()
    r = await client.post(
        "/api/purchasing/documents",
        files={"file": ("FA.isdoc", ISDOC, "application/xml")},
        data={"mailbox": str(other.id)},  # not this login's mailbox → its own
        headers={"X-CSRF-Token": client.cookies["sm_csrf"]},
    )
    assert r.status_code == 200, r.text
    doc = await db.get(SupplierDocument, uuid.UUID(r.json()["id"]))
    assert doc is not None and doc.mailbox_id == own.id
    assert (await _upload(client, "b.isdoc", ISDOC.replace(b"FA-2026", b"FB-2026"), "text/xml")).status_code == 200
