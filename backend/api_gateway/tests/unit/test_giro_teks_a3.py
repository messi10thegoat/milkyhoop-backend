"""Audit kontrak K&B 12 Des #3 (giro) + #2 (/bank-deposits/pending): teks siap tampil dari server, ADITIF (medan lama utuh)."""
import inspect
from datetime import date
from uuid import uuid4

import pytest

from app.routers import bank_deposits as BD, cheques as CH
from app.schemas.cheques import ChequeDetail, ChequeItem
from app.services import giro_teks as GT, kasbank_setor as KS


def _row(**k):
    r = {"cheque_date": date(2026, 12, 20), "status": "pending", "cheque_type": "received", "days_until_due": 17}
    r.update(k)
    return r


class _R(dict):
    pass


def test_teks_giro_baris_daftar():
    t = GT.teks_giro(_R(_row()))
    assert t == {"status_text": "Belum dicairkan", "tipe_text": "Masuk", "cheque_date_text": "20 Des 2026", "tempo_text": "17 hari lagi"}


@pytest.mark.parametrize("hari,status,harap", [(0, "pending", "Jatuh tempo hari ini"), (-3, "deposited", "Lewat 3 hari"), (5, "pending", "5 hari lagi"),
                                               (-9, "cleared", ""), (4, "cancelled", ""), (4, "replaced", ""), (None, "pending", "")])
def test_tempo_text_sama_dengan_kalimat_fe_lama(hari, status, harap):
    assert GT.tempo_text(hari, status) == harap


def test_status_tipe_semua_kode_dan_kode_asing_dibawa_apa_adanya():
    assert [GT.status_text(s) for s in ("pending", "deposited", "cleared", "bounced", "cancelled", "replaced")] == \
        ["Belum dicairkan", "Disetor", "Cair", "Ditolak bank", "Dibatalkan", "Diganti"]
    assert (GT.tipe_text("issued"), GT.tipe_text("received"), GT.status_text("xyz"), GT.status_text(None)) == ("Keluar", "Masuk", "xyz", "")


def test_detail_tanpa_days_until_due_tempo_kosong_dan_hari_tempo_dari_tanggal_bisnis():
    r = {"cheque_date": date(2026, 12, 20), "status": "pending", "cheque_type": "issued"}
    assert GT.teks_giro(r)["tempo_text"] == "" and GT.teks_giro(r)["tipe_text"] == "Keluar"
    assert GT.hari_tempo(date(2026, 12, 20), date(2026, 12, 12)) == 8 and GT.hari_tempo(date(2026, 12, 1), date(2026, 12, 12)) == -11
    assert GT.hari_tempo(None, date(2026, 12, 12)) is None
    assert GT.teks_giro({**r, "days_until_due": GT.hari_tempo(r["cheque_date"], date(2026, 12, 12))})["tempo_text"] == "8 hari lagi"


def test_skema_dan_rute_memuat_medan_teks():
    for model in (ChequeItem, ChequeDetail):
        assert {"status_text", "tipe_text", "cheque_date_text", "tempo_text"} <= set(model.model_fields), model.__name__
    for fn in (CH.list_cheques, CH.list_pending_cheques):
        assert "_GT.teks_giro(row)" in inspect.getsource(fn), fn.__name__
    det = inspect.getsource(CH.get_cheque)
    assert "_GT.hari_tempo(row[\"cheque_date\"], await tanggal_dokumen(conn, ctx[\"tenant_id\"]))" in det and "_GT.teks_giro(" in det


def test_pending_setoran_jumlah_text_tanggal_text_total_text():
    r = {"line_id": uuid4(), "journal_date": date(2026, 12, 10), "journal_number": "RCV-2612-0001", "source_type": "RECEIVE_PAYMENT", "description": "x", "jumlah": 1250000}
    b = KS.baris_menunggu(r)
    assert (b["jumlah"], b["jumlah_text"], b["tanggal"], b["tanggal_text"], b["nomor"]) == (1250000, "1.250.000", "2026-12-10", "10 Des 2026", "RCV-2612-0001")
    assert "KS.baris_menunggu(r)" in inspect.getsource(BD.menunggu) and '"total_text"' in inspect.getsource(BD.menunggu)


@pytest.mark.parametrize("tipe,ref", [("received", "payment_receipt"), ("issued", "bill_payment")])
@pytest.mark.parametrize("status", ["pending", "deposited", "cleared", "bounced", "cancelled", "replaced"])
def test_aksi_tersedia_giro_hanya_cairkan_tolak_jalur_b1(tipe, ref, status):
    """12 Des (MASTER): setor/batal/ubah/hapus = rute tulis giro LAMA (deposit/cancel/PATCH/DELETE, menunggu putusan pensiun 410) -> BUKAN aksi tersedia.
    Giro jalur B1 hanya cairkan/tolak; batal = batalkan dokumen asal. Pagar: kunci tak boleh bertambah diam-diam."""
    from app.services import giro_aksi as GA
    c = {"cheque_type": tipe, "reference_type": ref, "status": status}
    a = GA.aksi_tersedia(c, "giro", True)
    assert set(a) == {"cairkan", "tolak"}
    assert GA.aksi_tersedia(c, "giro", False) == {} and GA.aksi_tersedia({**c, "reference_type": None}, "giro", True) == {}


# ---- 12 Des (MASTER): daftar giro = tanggal bisnis tenant (bukan CURRENT_DATE UTC); 00:00-07:00 WIB tanggal UTC masih kemarin ----
import asyncio  # noqa: E402


class _CP:
    """conn tiruan: catat SQL+argumen; hitung days_until_due dari argumen tanggal yang dikirim (meniru '(cheque_date - $N::date)')."""

    def __init__(self):
        self.q = []

    async def fetchval(self, sql, *a):
        self.q.append((sql, a))
        return 1

    async def fetch(self, sql, *a):
        self.q.append((sql, a))
        hari = [x for x in a if isinstance(x, date)][-1]
        return [{"id": uuid4(), "cheque_number": "BG-1", "cheque_date": date(2026, 12, 20), "bank_name": "BCA", "cheque_type": "received", "received_date": None,
                 "issued_date": None, "amount": 1000, "party_name": "PT A", "status": "pending", "reference_number": None, "days_until_due": (date(2026, 12, 20) - hari).days}]


class _Pl:
    def __init__(self, c):
        self.c = c

    def acquire(self):
        c = self.c

        class _A:
            async def __aenter__(self):
                return c

            async def __aexit__(self, *e):
                return False
        return _A()


def _jalan_daftar(monkeypatch, fn, hari_bisnis, **kw):
    conn = _CP()

    async def gp():
        return _Pl(conn)

    async def td(c, tid):
        return hari_bisnis
    monkeypatch.setattr(CH, "get_pool", gp)
    monkeypatch.setattr(CH, "tanggal_dokumen", td)
    monkeypatch.setattr(CH, "get_user_context", lambda r: {"tenant_id": "t1", "user_id": None})
    return conn, asyncio.run(fn(object(), **kw))


def test_daftar_giro_hari_dari_tanggal_bisnis_bukan_utc(monkeypatch):
    # 03:00 WIB 12 Des = 20:00 UTC 11 Des: tanggal bisnis 12 Des -> jatuh tempo 20 Des = 8 hari lagi (CURRENT_DATE UTC akan memberi 9)
    conn, out = _jalan_daftar(monkeypatch, CH.list_cheques, date(2026, 12, 12), cheque_type=None, status=None, from_date=None, to_date=None, search=None, skip=0, limit=20)
    sql, args = conn.q[-1]
    assert "CURRENT_DATE" not in sql and "::date) as days_until_due" in sql and date(2026, 12, 12) in args
    assert out["items"][0]["tempo_text"] == "8 hari lagi" and out["items"][0]["days_until_due"] == 8
    assert conn.q[0][1] == ("t1",)                      # COUNT tak ikut membawa argumen tanggal


def test_daftar_pending_hari_dari_tanggal_bisnis(monkeypatch):
    conn, out = _jalan_daftar(monkeypatch, CH.list_pending_cheques, date(2026, 12, 12), cheque_type="received")
    sql, args = conn.q[-1]
    assert "CURRENT_DATE" not in sql and args[-1] == date(2026, 12, 12) and "$3::date" in sql
    assert out["items"][0]["tempo_text"] == "8 hari lagi"


def test_detail_dan_daftar_tempo_text_sama():
    assert GT.teks_giro({"cheque_date": date(2026, 12, 20), "status": "pending", "cheque_type": "received",
                         "days_until_due": GT.hari_tempo(date(2026, 12, 20), date(2026, 12, 12))})["tempo_text"] == "8 hari lagi"


def test_summary_due_today_pakai_tanggal_bisnis_tenant(monkeypatch):
    """/cheques/summary due_today (kartu ringkasan) konsisten dgn daftar: pakai tanggal bisnis, bukan CURRENT_DATE UTC."""
    class _S:
        def __init__(self):
            self.q = []

        async def fetch(self, sql, *a):
            self.q.append((sql, a))
            return [{"count": 3, "total": 4500}] if "due_today" in sql or "cheque_date <=" in sql else []

    conn = _S()

    async def gp():
        return _Pl(conn)

    async def td(c, tid):
        return date(2026, 12, 12)
    monkeypatch.setattr(CH, "get_pool", gp)
    monkeypatch.setattr(CH, "tanggal_dokumen", td)
    monkeypatch.setattr(CH, "get_user_context", lambda r: {"tenant_id": "t1", "user_id": None})
    out = asyncio.run(CH.get_cheque_summary(object()))["data"]
    sql, args = [x for x in conn.q if "cheque_date <=" in x[0]][0]
    assert "CURRENT_DATE" not in sql and "$2::date" in sql and args == ("t1", date(2026, 12, 12))
    assert (out["due_today_count"], out["due_today_amount"]) == (3, 4500)
