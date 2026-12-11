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


def test_detail_tanpa_days_until_due_tempo_kosong():
    r = {"cheque_date": date(2026, 12, 20), "status": "pending", "cheque_type": "issued"}
    assert GT.teks_giro(r)["tempo_text"] == "" and GT.teks_giro(r)["tipe_text"] == "Keluar"


def test_skema_dan_rute_memuat_medan_teks():
    for model in (ChequeItem, ChequeDetail):
        assert {"status_text", "tipe_text", "cheque_date_text", "tempo_text"} <= set(model.model_fields), model.__name__
    for fn in (CH.list_cheques, CH.list_pending_cheques, CH.get_cheque):
        assert "_GT.teks_giro(row)" in inspect.getsource(fn), fn.__name__


def test_pending_setoran_jumlah_text_tanggal_text_total_text():
    r = {"line_id": uuid4(), "journal_date": date(2026, 12, 10), "journal_number": "RCV-2612-0001", "source_type": "RECEIVE_PAYMENT", "description": "x", "jumlah": 1250000}
    b = KS.baris_menunggu(r)
    assert (b["jumlah"], b["jumlah_text"], b["tanggal"], b["tanggal_text"], b["nomor"]) == (1250000, "1.250.000", "2026-12-10", "10 Des 2026", "RCV-2612-0001")
    assert "KS.baris_menunggu(r)" in inspect.getsource(BD.menunggu) and '"total_text"' in inspect.getsource(BD.menunggu)
