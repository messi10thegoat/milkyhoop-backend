"""C3-laporan: penentu murni Laporan Rekonsiliasi Bank (saldo koran + dalam perjalanan - belum cair vs buku)."""
from datetime import date
from decimal import Decimal

from app.services import kasbank_rekon_laporan as K

SESI = {"account_name": "BCA", "statement_date": date(2026, 11, 30), "statement_end_date": date(2026, 11, 30), "statement_ending_balance": 1_000_000, "status": "in_progress"}


def _buku(tgl, amt, ket="x"):
    return {"id": 1, "transaction_date": date(2026, 11, tgl), "description": ket, "reference_number": None, "amount": amt}


def _koran(tgl, amt, tipe, ket="y"):
    return {"date": date(2026, 11, tgl), "description": ket, "reference": "R", "amount": amt, "type": tipe}


def test_disesuaikan_dan_selisih_nol():
    lap = K.susun(SESI, 1_150_000, [_buku(29, 200_000), _buku(28, -50_000)], [], [])
    r = lap["ringkasan"]
    assert r["setoran_dalam_perjalanan"] == 200_000 and r["pembayaran_belum_cair"] == -50_000
    assert r["saldo_bank_disesuaikan"] == 1_150_000 and r["selisih"] == 0 and lap["seimbang"] is True


def test_selisih_tak_nol_tidak_seimbang():
    lap = K.susun(SESI, 1_000_000, [_buku(29, 200_000)], [], [])
    assert lap["ringkasan"]["selisih"] == 200_000 and lap["seimbang"] is False


def test_baris_koran_debit_negatif_text():
    lap = K.susun(SESI, 1_000_000, [], [_koran(1, 5000, "debit")], [_koran(2, 7000, "credit")])
    assert lap["tercocok"][0]["jumlah"] == -5000 and lap["tak_cocok"][0]["jumlah"] == 7000
    assert lap["ringkasan"]["saldo_buku_text"] == lap["ringkasan"]["saldo_rekening_koran_text"]


def test_csv_memuat_ringkasan_dan_bagian():
    out = K.csv_dari(K.susun(SESI, 1_150_000, [_buku(29, 200_000, "Setoran")], [_koran(1, 5000, "credit")], []))
    for t in ("Laporan Rekonsiliasi Bank", "Saldo bank disesuaikan", "Belum cair (buku)", "Tercocok", "Setoran"):
        assert t in out


def test_izin_report_sama_dengan_rute_baca_sesi():
    from app.middleware.permission_middleware import izin_untuk_jalur as f
    base = "/api/bank-reconciliation/sessions/11111111-1111-1111-1111-111111111111"
    assert f(base + "/report", "GET") == f(base + "/summary", "GET") == f(base, "GET") == ("kas_bank", "R")
    assert f(base + "/report", "POST") is None  # hanya GET
