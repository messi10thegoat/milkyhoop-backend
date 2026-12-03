"""L1: Penerimaan & Pembayaran per Bank (penentu murni + izin + rute)."""
from datetime import date
from decimal import Decimal

from app.services import kasbank_laporan_arus as K


def _r(bank, nama, net, tgl=(2026, 11, 5), no="J1", src="BANK_TRANSACTION", ket="x"):
    return {"bank_id": bank, "account_name": nama, "net": Decimal(net), "journal_date": date(*tgl), "journal_number": no, "source_type": src, "description": ket}


ROWS = [_r("b1", "BCA", 100), _r("b1", "BCA", -40, no="J2"), _r("b2", "Kas", 25, (2026, 12, 1), "J3"), _r("b1", "BCA", 0, no="J4"),
        _r("b1", "BCA", 60, (2026, 12, 2), "J5")]


def test_penerimaan_hanya_net_positif_total_per_rekening():
    lap = K.susun("in", "ringkasan", ROWS)
    per = {b["nama"]: b for b in lap["rekening"]}
    assert per["BCA"]["total"] == 160 and per["BCA"]["jumlah_transaksi"] == 2 and per["Kas"]["total"] == 25
    assert lap["total"] == 185 and lap["jumlah_transaksi"] == 3 and lap["total_text"] == "185"


def test_pembayaran_net_negatif_ditampilkan_positif():
    lap = K.susun("out", "ringkasan", ROWS)
    assert [(b["nama"], b["total"]) for b in lap["rekening"]] == [("BCA", 40)] and lap["total"] == 40


def test_rincian_memuat_baris_dan_ringkasan_per_bulan():
    d = K.susun("in", "rincian", ROWS)
    assert [x["nomor"] for x in d["rekening"][0]["baris"]] == ["J1", "J5"] and "bulan" not in d["rekening"][0]
    m = K.susun("in", "ringkasan", ROWS, "bulan")
    assert [(x["bulan"], x["total"]) for x in m["rekening"][0]["bulan"]] == [("2026-11", 100), ("2026-12", 60)]


def test_net_nol_dan_arah_salah_tak_terhitung_dan_kosong_aman():
    assert K.susun("in", "ringkasan", [_r("b1", "BCA", 0)])["rekening"] == []
    assert K.susun("out", "ringkasan", [])["total"] == 0


def test_tabel_ekspor_rincian_dan_ringkasan():
    k, b, bawah = K.tabel(K.susun("in", "rincian", ROWS), 0)
    assert k[0] == "Rekening" and len(b) == 3 and ["Total", "185"] in bawah
    k2, b2, _ = K.tabel(K.susun("out", "ringkasan", ROWS), 0)
    assert k2 == ["Rekening", "Jumlah transaksi", "Total"] and b2[0][0] == "BCA"


def test_sql_jurnal_efektif_bersaring_tenant_dan_tanpa_saldo_awal():
    assert "is_effective_journal(je.id)" in K.SQL and "ba.tenant_id = $1" in K.SQL and "je.tenant_id = ba.tenant_id" in K.SQL
    assert "<> ALL($5::text[])" in K.SQL and "OPENING_BALANCE" in K.ARGS_SALDO_AWAL


def test_izin_baca_kas_bank_dan_rute_terdaftar():
    from app.middleware.permission_middleware import izin_untuk_jalur as f
    assert f("/api/bank-accounts/laporan/arus-per-bank", "GET") == ("kas_bank", "R")
    assert f("/api/bank-accounts/laporan/arus-per-bank/export", "GET") == ("kas_bank", "R")
    from app.routers import bank_accounts as B
    paths = {r.path for r in B.router.routes}
    assert {"/laporan/arus-per-bank", "/laporan/arus-per-bank/export"} <= paths
