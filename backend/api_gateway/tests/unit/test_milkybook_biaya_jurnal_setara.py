"""U2b syarat MASTER: jurnal_rencana panel Biaya == jurnal NYATA yang ditulis create_expense_journal (jalur buat_biaya_inti posted)
untuk input yang SAMA dengan simpan MilkyBook (v2/biaya.py: CreateExpenseRequest tanpa pajak/PPh, satu akun, status posted).
Pratinjau beda dari posting = merah."""
import asyncio
import os
import uuid
from decimal import Decimal

os.environ.setdefault("OPENAI_API_KEY", "dummy-uji-lokal")

from app.milkybook.paket import pembelian as PB
from app.routers import expenses as EX


class _Conn:
    def __init__(self): self.baris = []
    async def fetchval(self, q, *a): return uuid.uuid4()
    async def fetchrow(self, q, *a): return None
    async def fetch(self, q, *a): return []
    async def execute(self, q, *a):
        if "INSERT INTO journal_lines" not in q:
            return
        sql = " ".join(q.split())
        if "$3, $4, 0" in sql:      # debit = $4
            self.baris.append((str(a[2]), Decimal(str(a[3])), Decimal("0")))
        elif "$3, 0, $4" in sql:    # kredit = $4
            self.baris.append((str(a[2]), Decimal("0"), Decimal(str(a[3]))))
        else:
            raise AssertionError("bentuk INSERT journal_lines asing: " + sql[:120])


def _jurnal_nyata(monkeypatch, jumlah: int, akun: str, kas: str):
    async def nomor(*a, **k): return "JV-UJI"
    async def kas_ok(*a, **k): return None
    from app.services import nomor_jurnal as NJ
    monkeypatch.setattr(NJ, "nomor_jurnal_dokumen", nomor)
    monkeypatch.setattr(EX.KT, "tolak_kas_minus_coa", kas_ok)
    req = EX.CreateExpenseRequest(expense_date="2026-12-08", paid_through_id=str(uuid.uuid4()), account_id=akun, account_name="Beban UJI",
                                  amount=jumlah, notes="UJI", status="posted")   # PERSIS v2/biaya.py simpan
    tax, pph, total = EX._hitung_total(Decimal(jumlah), req.tax_rate, req.pph_rate)
    c = _Conn()
    asyncio.run(EX.create_expense_journal(c, "t", uuid.uuid4(), "EXP-UJI", req.expense_date, req.is_itemized, req.account_id,
                                          req.line_items, Decimal(jumlah), tax, pph, kas, req.tax_id, pph_type=req.pph_type,
                                          pph_rate=req.pph_rate, vendor_id=req.vendor_id))
    return c.baris, total


def test_rencana_sama_dengan_jurnal_posting(monkeypatch):
    akun, kas = str(uuid.uuid4()), str(uuid.uuid4())
    baris, total = _jurnal_nyata(monkeypatch, 150000, akun, kas)
    debit = [(a, d) for a, d, k in baris if d > 0]
    kredit = [(a, k) for a, d, k in baris if k > 0]
    assert debit == [(akun, Decimal(150000))] and kredit == [(kas, Decimal(150000))] and total == Decimal(150000)
    d, _ = asyncio.run(PB.dokumen_biaya({}, {"untuk": "UJI", "jumlah": 150000, "siap": True,
                                             "akun": {"id": akun, "nama": "Beban UJI"}, "dari": {"id": "bank", "nama": "Kas UJI"}}, None))
    r = d["jurnal_rencana"]["baris"]
    from app.milkybook.inti.format_tampil import rupiah
    nyata = [(rupiah(d) if d > 0 else None, rupiah(k) if k > 0 else None) for _, d, k in baris]          # urutan posting: beban lalu kas
    rencana = [(x["debit"]["teks"] if x["debit"] else None, x["kredit"]["teks"] if x["kredit"] else None) for x in r]
    assert rencana == nyata
    assert len(r) == len(baris)                                                              # sama jumlah baris (tanpa PPN/PPh)
