"""C4 Dana Belum Disetor + Setoran Bank (4 Des 2026): setoran = Uang Masuk multi-baris C1 (Dr Bank total / Cr akun penampung per penerimaan);
akun penampung wajib aset non-bank; jumlah dari server; satu penerimaan sekali disetor (klik ganda 409); void melepas item; flag mati/tanpa tabel berkode."""
import asyncio
from datetime import date
from decimal import Decimal as D
from uuid import uuid4

import pytest

from app.schemas.bank_accounts import BarisTransaksiManual, CreateManualTransactionRequest as M
from app.services import kasbank_setor as KS
from app.services import kasbank_tulis as KT
from app.services.galat_berkode import GalatBerkode
from tests.unit.test_kasbank_b8 import LAWAN, T, _C, _akun

TGL = date(2026, 12, 4)
PEN = LAWAN      # akun penampung = id CoA yang dikenali penentu akun lawan fake


def _baris(jumlah, nomor):
    return {"line_id": uuid4(), "jumlah": D(str(jumlah)), "jurnal_id": uuid4(), "journal_date": TGL, "journal_number": nomor, "source_type": "RECEIVE_PAYMENT",
            "source_id": uuid4(), "description": "x"}


class _CS(_C):
    """_C + flag C4/C1 + tabel + penampung + baris menunggu + item/batch. voided = bank_txn id yang di-void lewat rute Uang Masuk biasa."""

    def __init__(self, *a, flag=True, tabel=True, tipe="ASSET", pending=(), **k):
        super().__init__(*a, **k)
        self.flag, self.tabel, self.tipe, self.pending = flag, tabel, tipe, list(pending)
        self.sql, self.items, self.batch, self.voided = [], [], [], set()
        self.kunci = []

    async def fetchval(self, sql, *a):
        self.sql.append(sql)
        if sql == KS.SQL_FLAG:
            return {KS.FLAG: self.flag, "kasbank_multibaris_v1": True}.get(a[1], False)
        if sql == KS.SQL_TABEL:
            return self.tabel
        if "bank_transaction_lines" in sql:
            return True
        return await super().fetchval(sql, *a)

    async def fetchrow(self, sql, *a):
        self.sql.append(sql)
        if sql == KS.SQL_PENAMPUNG:
            return {"id": a[0], "name": "Dana Belum Disetor", "account_type": self.tipe} if a[0] == PEN else None
        return await super().fetchrow(sql, *a)

    def _bebas(self):
        return [p for p in self.pending if p["line_id"] not in {i["line"] for i in self.items if i["aktif"]}]

    async def fetch(self, sql, *a):
        self.sql.append(sql)
        if sql == KS.SQL_MENUNGGU:
            return self._bebas()
        if sql == KS.SQL_ITEM_DIPILIH:
            assert a[0] == T
            return [p for p in self._bebas() if p["line_id"] in a[2]]
        if "tax_codes" in sql:
            return []
        return await super().fetch(sql, *a)

    async def execute(self, sql, *a):
        self.sql.append(sql)
        if sql == KS.SQL_KUNCI:
            self.kunci.append(a[0])
        if sql == KS.SQL_LEPAS_MALAS:
            lepas = {i["batch"] for i in self.items if i["aktif"] and any(b["id"] == i["batch"] and b["bt"] in self.voided for b in self.batch)}
            for i in self.items:
                if i["batch"] in lepas:
                    i["aktif"] = False
        elif sql == KS.SQL_BATCH_INS:
            self.batch.append({"id": a[0], "bt": a[8], "total": a[6], "status": "posted"})
        elif sql == KS.SQL_ITEM_INS:
            self.items.append({"batch": a[1], "line": a[2], "amount": a[3], "aktif": True})
        elif sql == KS.SQL_ITEM_LEPAS:
            for i in self.items:
                if i["batch"] == a[0]:
                    i["aktif"] = False
        elif sql == KS.SQL_BATCH_VOID:
            next(b for b in self.batch if b["id"] == a[0])["status"] = "void"
        return await super().execute(sql, *a)


def run(c):
    return asyncio.run(c)


CTX = {"tenant_id": T, "user_id": uuid4()}


def _rencana(c, ba, ids, pratinjau=False, pen=PEN):
    return KS.rencana(c, T, ba["id"], pen, TGL, ids, "Setoran harian", pratinjau, M, BarisTransaksiManual, KT)


def _kode(r):
    return [b["code"] for b in r["blocks"]]


def _txn(c):
    return [a for s, a in c.tulis if "INSERT INTO bank_transactions" in s]


def test_flag_mati_tabel_tak_disentuh_dan_nyala_tanpa_tabel_503():
    c = _CS(flag=False)
    with pytest.raises(GalatBerkode) as e:
        run(KS.siap(c, T))
    assert (e.value.status_code, e.value.code) == (403, "SETORAN_NONAKTIF") and KS.SQL_TABEL not in c.sql
    c = _CS(flag=True, tabel=False)
    with pytest.raises(GalatBerkode) as e:
        run(KS.siap(c, T))
    assert (e.value.status_code, e.value.code) == (503, "SETORAN_TABEL_BELUM_ADA")
    run(KS.siap(_CS(), T))


def test_penampung_wajib_aset_nonbank():
    b = _akun("bank", 10 ** 6, nama="BCA")
    p = [_baris(300000, "RCV-1")]
    for tipe in ("RECEIVABLE", "REVENUE", "LIABILITY"):
        r = run(_rencana(_CS([b], tipe=tipe, pending=p), b, [p[0]["line_id"]], True))
        assert _kode(r) == ["PENAMPUNG_BUKAN_ASET"], tipe
    r = run(_rencana(_CS([b], lawan_bank=[PEN], pending=p), b, [p[0]["line_id"]], True))     # CoA milik rekening kas/bank
    assert _kode(r) == ["PENAMPUNG_AKUN_BANK"]
    r = run(_rencana(_CS([b], pending=p), b, [p[0]["line_id"]], True, pen=uuid4()))
    assert _kode(r) == ["PENAMPUNG_TIDAK_DITEMUKAN"]
    with pytest.raises(GalatBerkode) as e:      # tulis: galat pertama dilempar
        run(_rencana(_CS([b], tipe="RECEIVABLE", pending=p), b, [p[0]["line_id"]]))
    assert e.value.code == "PENAMPUNG_BUKAN_ASET"


def test_setor_dua_penerimaan_jurnal_dan_jumlah_dari_server():
    b = _akun("bank", 10 ** 6, nama="BCA")
    p = [_baris(300000, "RCV-1"), _baris(200000, "RCV-2")]
    c = _CS([b], pending=p)
    r = run(_rencana(c, b, [x["line_id"] for x in p]))
    assert r["blocks"] == [] and r["total"] == 500000
    h = run(KS.tulis(c, CTX, b["id"], PEN, TGL, "Setoran harian", r, KT))
    assert len(_txn(c)) == 1 and h["total"] == 500000 and h["jumlah_item"] == 2
    jl = c.baris_jurnal()
    dr_bank = sum(x[1] for x in jl if x[0] == b["coa_id"])
    assert dr_bank == 500000 == sum(i["amount"] for i in c.items)             # Σ item = baris jurnal Dr Bank
    assert sorted(x[2] for x in jl if x[0] == PEN) == [200000, 300000]         # Cr akun penampung per penerimaan
    assert [bar.amount for bar in r["body"].baris] == [300000, 200000]          # jumlah baris = dari baris jurnal server


def test_penerimaan_sama_disetor_dua_kali_409():
    b = _akun("bank", 10 ** 6, nama="BCA")
    p = [_baris(300000, "RCV-1")]
    c = _CS([b], pending=p)
    ids = [p[0]["line_id"]]
    run(KS.tulis(c, CTX, b["id"], PEN, TGL, None, run(_rencana(c, b, ids)), KT))
    with pytest.raises(GalatBerkode) as e:     # klik ganda: baris sudah punya item aktif
        run(_rencana(c, b, ids))
    assert (e.value.status_code, e.value.code) == (409, "SETORAN_ITEM_TIDAK_TERSEDIA")
    assert len(_txn(c)) == 1 and len(c.items) == 1
    assert f"BANK_DEPOSIT:{PEN}" in c.kunci      # kunci penasihat per AKUN PENAMPUNG (bukan hanya kunci rekening)


def test_void_melepas_item_dan_bisa_disetor_ulang(monkeypatch):
    b = _akun("bank", 10 ** 6, nama="BCA")
    p = [_baris(300000, "RCV-1")]
    c = _CS([b], pending=p)
    ids = [p[0]["line_id"]]
    h = run(KS.tulis(c, CTX, b["id"], PEN, TGL, None, run(_rencana(c, b, ids)), KT))
    bid = c.batch[0]["id"]
    bt = c.batch[0]["bt"]
    orig = c.fetchrow

    async def baca(sql, *a):
        if sql == KS.SQL_BATCH_BACA:
            return {"id": a[0], "status": c.batch[0]["status"], "bank_transaction_id": bt, "bt_status": "VOIDED" if bt in c.voided else "POSTED"}
        return await orig(sql, *a)
    c.fetchrow = baca

    async def tak(*a, **k):
        return None

    async def void(*a, **k):
        c.voided.add(bt)
        return {"reversal_journal_id": uuid4(), "reversal_number": "RV-1"}
    monkeypatch.setattr(KT, "kunci_void_manual", tak)
    monkeypatch.setattr(KT, "rencana_void_manual", tak)
    monkeypatch.setattr(KT, "tulis_void_manual", void)
    out = run(KS.batal(c, CTX, bid, "salah hitung", KT))
    assert out["status"] == "void" and not any(i["aktif"] for i in c.items) and c.batch[0]["status"] == "void"
    r = run(_rencana(c, b, ids))                      # bisa disetor ulang
    assert r["blocks"] == [] and r["total"] == 300000
    with pytest.raises(GalatBerkode) as e:
        run(KS.batal(c, CTX, bid, "lagi", KT))
    assert (e.value.status_code, e.value.code) == (409, "SETORAN_SUDAH_DIBATALKAN")


def test_void_langsung_lewat_uang_masuk_dilepas_malas():
    b = _akun("bank", 10 ** 6, nama="BCA")
    p = [_baris(300000, "RCV-1")]
    c = _CS([b], pending=p)
    run(KS.tulis(c, CTX, b["id"], PEN, TGL, None, run(_rencana(c, b, [p[0]["line_id"]])), KT))
    assert run(KS.menunggu(c, T, PEN)) == []
    c.voided.add(c.batch[0]["bt"])                    # transaksi bank di-void lewat rute Uang Masuk biasa (bukan lewat setoran)
    assert [x["line_id"] for x in run(KS.menunggu(c, T, PEN))] == [p[0]["line_id"]]


def test_kosong_ganda_pecahan_dan_item_asing():
    b = _akun("bank", 10 ** 6, nama="BCA")
    p = [_baris(300000, "RCV-1")]
    i = p[0]["line_id"]
    assert _kode(run(_rencana(_CS([b], pending=p), b, [], True))) == ["SETORAN_KOSONG"]
    assert _kode(run(_rencana(_CS([b], pending=p), b, [i, i], True))) == ["SETORAN_ITEM_GANDA"]
    assert _kode(run(_rencana(_CS([b], pending=p), b, [uuid4()], True))) == ["SETORAN_ITEM_TIDAK_TERSEDIA"]
    q = [_baris("300000.50", "RCV-9")]
    assert _kode(run(_rencana(_CS([b], pending=q), b, [q[0]["line_id"]], True))) == ["SETORAN_JUMLAH_PECAHAN"]


def test_pagar_uang_masuk_tetap_berlaku_pratinjau_tak_menulis():
    b = _akun("bank", 10 ** 6, nama="BCA")
    p = [_baris(300000, "RCV-1")]
    c = _CS([b], pending=p)
    r = run(_rencana(c, b, [p[0]["line_id"]], True))
    assert r["blocks"] == [] and r["total"] == 300000
    assert not [s for s, _ in c.tulis if "INSERT" in s] and not c.kunci      # pratinjau: tanpa kunci/tulisan


def test_sql_dan_kabel_struktural():
    import re
    from pathlib import Path
    from app.routers import bank_deposits as R
    for s in (KS.SQL_MENUNGGU, KS.SQL_ITEM_DIPILIH):
        assert "is_effective_journal" in s and "i.aktif" in s and "tenant_id = $1" in s and "jl.debit > 0" in s
    for s in (KS.SQL_LEPAS_MALAS, KS.SQL_BATCH_BACA, KS.SQL_BATCH_VOID, KS.SQL_ITEM_LEPAS):
        assert "tenant_id = $" in s
    app = Path(__file__).resolve().parents[2] / "app"
    src = (app / "routers" / "bank_deposits.py").read_text()
    assert src.count("await KS.siap(") == 6 and "KT.rencana_tx_manual" not in src
    pm = (app / "middleware" / "permission_middleware.py").read_text()
    assert len(re.findall(r'\^/api/bank-deposits', pm)) >= 5
    assert {r.path for r in R.router.routes} >= {"", "/pending", "/{setoran_id}", "/preview", "/{setoran_id}/void"}
    assert 'bank_deposits.router, prefix="/api/bank-deposits"' in (app / "main.py").read_text()
