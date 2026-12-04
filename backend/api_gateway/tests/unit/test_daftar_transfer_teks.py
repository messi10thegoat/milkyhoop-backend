"""4 Des 2026 (tiket MASTER, daftar Transfer SO): teks tampil dari server pada GET /api/bank-transfers (+summary); aditif baca-saja."""
import asyncio
import os
import uuid
from datetime import date, datetime
from decimal import Decimal as D

os.environ.setdefault("OPENAI_API_KEY", "dummy-uji-lokal")
from starlette.requests import Request

from app.routers import bank_transfers as BT
from app.schemas.bank_transfers import BankTransferListResponse
from app.services import teks_galat as tg


def baris(status="posted", fee=2500):
    return {"id": uuid.uuid4(), "transfer_number": "TRF-1", "from_bank_id": uuid.uuid4(), "to_bank_id": uuid.uuid4(), "from_bank_name": "BCA", "to_bank_name": "Kas",
            "amount": 1250000, "fee_amount": fee, "total_amount": 1250000 + fee, "transfer_date": date(2026, 12, 4), "status": status, "ref_no": None,
            "created_at": datetime(2026, 12, 4), "journal_id": None}


class K:
    def __init__(self, rows): self.rows = rows
    async def fetchval(self, sql, *a): return len(self.rows)
    async def fetch(self, sql, *a): return self.rows
    async def fetchrow(self, sql, *a):
        if "AS s," in sql: return {"s": D(1250000), "f": D(2500)}
        if "draft_count" in sql: return {"total": 1, "draft_count": 0, "posted_count": 1, "void_count": 0, "total_transferred": D(1250000), "total_fees": D(2500)}
        return {f"{k}_{x}": 1 if x == "count" else D(7000) for k in BT.KD.SEMUA_KUNCI_TRANSFER for x in ("count", "value")}


class P:
    def __init__(self, k): self.k = k
    def acquire(self):
        k = self.k
        class C:
            async def __aenter__(s): return k
            async def __aexit__(s, *a): return False
        return C()


def panggil(monkeypatch, rows, fn, **kw):
    async def gp(): return P(K(rows))
    async def td(*a): return date(2026, 12, 4)
    monkeypatch.setattr(BT, "get_pool", gp); monkeypatch.setattr(BT, "tanggal_dokumen", td)
    r = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b""})
    r.state.user = {"tenant_id": "t", "user_id": str(uuid.uuid4())}
    return asyncio.run(fn(r, **kw))


def test_daftar_membawa_teks_dan_lolos_response_model(monkeypatch):
    h = panggil(monkeypatch, [baris(), baris("draft", 0), baris("void")], BT.list_bank_transfers, status="all", from_bank_id=None, to_bank_id=None, search=None,
                date_from=None, date_to=None, skip=0, limit=20, sort_by="created_at", sort_order="desc", aksi=None, with_totals=True)
    m = BankTransferListResponse(**h).model_dump()
    a, b, c = m["items"]
    assert (a["status_text"], a["amount_text"], a["fee_amount_text"], a["total_amount_text"], a["rute_text"]) == ("Diposting", tg.rp(1250000), tg.rp(2500), tg.rp(1252500), "BCA → Kas")
    assert (b["status_text"], b["fee_amount_text"]) == ("Draf", None) and c["status_text"] == "Dibatalkan"
    assert m["sum_total_text"] == tg.rp(1250000) and m["sum_biaya_text"] == tg.rp(2500)
    assert a["amount"] == 1250000 and m["sum_total"] == "1250000.00"          # medan mesin lama tak berubah


def test_ringkasan_membawa_teks(monkeypatch):
    d = panggil(monkeypatch, [], BT.get_bank_transfers_summary, search=None)["data"]
    assert d["total_transferred_text"] == tg.rp(1250000) and d["total_fees_text"] == tg.rp(2500)
    for k in BT.KD.SEMUA_KUNCI_TRANSFER:
        assert d[f"{k}_value_text"] == tg.rp(7000) and d[f"{k}_value"] == "7000.00"
