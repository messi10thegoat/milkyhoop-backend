"""Kas&Bank G30 (27 Nov 2026): GET /api/bank-transactions/{id}/pdf = Bukti Kas Keluar Uang Keluar manual (templat kwitansi keluar)."""
import asyncio
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from fastapi import HTTPException

from app.middleware import permission_middleware as PM
from app.routers import bank_transactions as BT
from app.services import cetak_kas_keluar as CK
from app.services.pdf_service import get_pdf_service


def _baris(**ubah):
    d = {"id": uuid.uuid4(), "nomor": "UK-2611-0003", "tgl": date(2026, 11, 20), "description": "Bayar listrik",
         "pihak": "PLN", "voided_at": None, "void_reason": None, "account_name": "BCA Operasional",
         "net": Decimal("-250000.00"), "lawan_kode": "6-201", "lawan_nama": "Beban Listrik", "batal": False}
    d.update(ubah)
    return d


class _Conn:
    def __init__(self, row, tid="t1", flag=False):
        self.row, self.tid, self.sql, self.flag = row, tid, [], flag

    async def fetchval(self, sql, *a):
        self.sql.append((sql, a))
        return self.flag if "tenant_features" in sql and a[1] == CK.FLAG else None

    async def fetchrow(self, sql, *a):
        self.sql.append((sql, a))
        if 'FROM "Tenant"' in sql:
            return {"display_name": "Usaha", "address": None, "phone": None, "logo_url": None}
        return self.row if a and a[0] == self.tid else None


def _muat(row, tid="t1", ctx_tid="t1", flag=False):
    return asyncio.run(CK.muat_pdf_kas_keluar(_Conn(row, tid, flag), {"tenant_id": ctx_tid}, uuid.uuid4()))


def test_label_keluar_dan_jumlah_positif_dari_net():
    d = _muat(_baris())["receipt_data"]
    assert d["amount"] == Decimal("250000.00") and d["title"] == "Bukti Kas Keluar"
    assert d["bank_name"] == "BCA Operasional" and d["purpose_ref"] == "6-201 · Beban Listrik" and d["payer_name"] == "PLN"


def test_uang_masuk_409():
    with pytest.raises(HTTPException) as e:
        _muat(_baris(net=Decimal("100")))
    assert e.value.status_code == 409


def test_tenant_lain_atau_id_rusak_404():
    with pytest.raises(HTTPException) as e:
        _muat(_baris(), tid="t1", ctx_tid="t2")
    assert e.value.status_code == 404
    with pytest.raises(HTTPException) as e:
        asyncio.run(CK.muat_pdf_kas_keluar(_Conn(_baris()), {"tenant_id": "t1"}, "bukan-uuid"))
    assert e.value.status_code == 404


def test_batal_bertanda_dan_pdf_terbentuk():
    m = _muat(_baris(batal=True, voided_at=datetime(2026, 11, 21, tzinfo=timezone.utc), void_reason="salah input"))
    ps = get_pdf_service()
    r = ps.render_payment_out(m["receipt_data"], m["tenant_info"])
    assert "DIBATALKAN" in r.html and "Bukti Kas Keluar" in r.html
    assert ps.tulis_pdf(r)[:4] == b"%PDF"


def test_izin_baca_rute_pdf_dan_rute_terdaftar():
    f = PM.PermissionMiddleware(lambda *a: None, False)._find_permission
    assert f("/api/bank-transactions/X/pdf", "GET") == ("kas_bank", "R")
    assert any(getattr(r, "path", "") == "/{transaction_id}/pdf" for r in BT.router.routes)


# ---- BE4 11 Des: flag gelap kasbank_cetak_mutasi_v1 -> Bukti Kas Masuk + pill cetak
def test_flag_nyala_uang_masuk_jadi_bukti_kas_masuk():
    d = _muat(_baris(net=Decimal("100000.00"), pihak="Toko A"), flag=True)["receipt_data"]
    assert d["title"] == "Bukti Kas Masuk" and d["amount"] == Decimal("100000.00") and d["party_label"] == "Diterima dari"
    assert d["amount_label"] == "Jumlah Diterima" and d["signature_label"] == "Diterima oleh,"
    ps = get_pdf_service()
    assert ps.tulis_pdf(ps.render_payment_out(d, {"display_name": "Usaha"}))[:4] == b"%PDF"


def test_flag_nyala_uang_keluar_tetap_kas_keluar_dan_nol_409():
    assert _muat(_baris(), flag=True)["receipt_data"]["title"] == "Bukti Kas Keluar"
    with pytest.raises(HTTPException) as e:
        _muat(_baris(net=Decimal("0")), flag=True)
    assert e.value.status_code == 409 and e.value.detail == CK.PESAN_NOL


def test_flag_mati_masuk_dan_nol_tetap_409_lama():
    for n in ("100", "0"):
        with pytest.raises(HTTPException) as e:
            _muat(_baris(net=Decimal(n)))
        assert e.value.status_code == 409 and e.value.detail == CK.PESAN_BUKAN_KELUAR


def test_aksi_cetak_label_per_arah():
    assert CK.aksi_cetak(Decimal("-5")) == {"tersedia": True, "alasan": None, "label": "Bukti Kas Keluar"}
    assert CK.aksi_cetak(Decimal("5"))["label"] == "Bukti Kas Masuk"
    assert CK.aksi_cetak(0) == {"tersedia": False, "alasan": CK.PESAN_NOL, "label": None}


def _detail(monkeypatch, flag, net):
    from app.services import kasbank_daftar as KD

    class C:
        async def fetchrow(self, sql, *a):
            return {"net": Decimal(net)}

        async def fetchval(self, sql, *a):
            return flag if "tenant_features" in sql else None

    class P:
        def acquire(self):
            c = C()

            class X:
                async def __aenter__(s):
                    return c

                async def __aexit__(s, *e):
                    return False
            return X()

    async def pool():
        return P()

    async def aksi(conn, tid, tx):
        return {"batalkan": {"tersedia": True, "alasan": None}}
    monkeypatch.setattr(BT, "get_pool", pool)
    monkeypatch.setattr(BT, "get_user_context", lambda req: {"tenant_id": "t1"})
    monkeypatch.setattr(KD, "aksi_tersedia_manual", aksi)
    monkeypatch.setattr(KD, "baris_manual", lambda r: {"id": "x"})
    return asyncio.run(BT.get_bank_transaction(None, uuid.uuid4()))["data"]["aksi_tersedia"]


def test_detail_pill_cetak_hanya_saat_flag_nyala(monkeypatch):
    assert "cetak" not in _detail(monkeypatch, False, "-100")
    assert _detail(monkeypatch, True, "100")["cetak"]["label"] == "Bukti Kas Masuk"
