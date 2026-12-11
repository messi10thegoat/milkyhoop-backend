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
