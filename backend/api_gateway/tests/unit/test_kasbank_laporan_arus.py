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


def test_l2_rekap_per_jenis_dokumen_total_sama_dengan_l1():
    rows = ROWS + [_r("b1", "BCA", 40, no="J6", src="RECEIVE_PAYMENT")]
    l2 = K.susun_per_sumber("in", rows)
    assert l2["total"] == K.susun("in", "ringkasan", rows)["total"] == 225 and l2["jumlah_transaksi"] == 4
    assert [(s["sumber"], s["total"]) for s in l2["jenis"]] == [("BANK_TRANSACTION", 185), ("RECEIVE_PAYMENT", 40)]
    assert l2["jenis"][0]["label"] == "Uang Masuk/Keluar" and K.susun_per_sumber("out", rows)["total"] == 40


def test_l2_tabel_ekspor():
    k, b, bawah = K.tabel_per_sumber(K.susun_per_sumber("in", ROWS), 0)
    assert k == ["Jenis dokumen", "Jumlah transaksi", "Total"] and b[0][0] == "Uang Masuk/Keluar" and ["Total", "185"] in bawah


def _b(akun, kode, nama, jml, no="J1", tgl=(2026, 11, 5)):
    return {"akun_id": akun, "account_code": kode, "akun_nama": nama, "account_type": "EXPENSE", "journal_number": no, "journal_date": date(*tgl),
            "source_type": "EXPENSE", "jumlah": Decimal(jml)}


def test_l3_beban_per_akun_dan_rincian():
    rows = [_b("a1", "6-1", "Listrik", 100), _b("a1", "6-1", "Listrik", 50, "J2"), _b("a2", "6-2", "Internet", 30, "J3")]
    r = K.susun_beban("ringkasan", rows)
    assert r["total"] == 180 and [(a["kode"], a["total"], a["jumlah_jurnal"]) for a in r["akun"]] == [("6-1", 150, 2), ("6-2", 30, 1)] and "baris" not in r["akun"][0]
    d = K.susun_beban("rincian", rows)
    assert [x["nomor"] for x in d["akun"][0]["baris"]] == ["J1", "J2"]
    k, b, bawah = K.tabel_beban(d, 0)
    assert k[0] == "Kode" and len(b) == 3 and ["Total", "180"] in bawah


def test_l3_sql_hanya_keluar_beban_efektif_tersaring_tenant():
    s = K.SQL_BEBAN
    assert "HAVING SUM(jl.debit - jl.credit) < 0" in s and "is_effective_journal(je.id)" in s and "coa.tenant_id = $1" in s and "je.tenant_id = $1" in s
    assert K.TIPE_BEBAN == ["EXPENSE", "COGS", "OTHER_EXPENSE"]


def test_rute_l2_l3_terdaftar_dan_izin_baca():
    from app.middleware.permission_middleware import izin_untuk_jalur as f
    from app.routers import bank_accounts as B
    for p in ("/laporan/arus-per-dokumen", "/laporan/arus-per-dokumen/export", "/laporan/beban-pembayaran", "/laporan/beban-pembayaran/export"):
        assert p in {r.path for r in B.router.routes} and f("/api/bank-accounts" + p, "GET") == ("kas_bank", "R")


def test_koherensi_l2_sama_l1_per_arah_dan_l3_bagian_dari_keluar_l1():
    rows = ROWS + [_r("b1", "BCA", 40, no="J6", src="RECEIVE_PAYMENT"), _r("b2", "Kas", -75, no="J7", src="EXPENSE")]
    for arah in ("in", "out"):
        l1, l2 = K.susun(arah, "ringkasan", rows), K.susun_per_sumber(arah, rows)
        assert l1["total"] == l2["total"] and l1["jumlah_transaksi"] == l2["jumlah_transaksi"]
        assert sum(b["total"] for b in l1["rekening"]) == l1["total"] == sum(s["total"] for s in l2["jenis"])
    keluar = K.susun("out", "ringkasan", rows)["total"]                     # 115 = 40 (J2) + 75 (J7)
    beban = K.susun_beban("ringkasan", [_b("a1", "6-1", "Listrik", 75, "J7"), _b("a2", "6-2", "Internet", 30, "J2")])
    assert beban["total"] <= keluar                                          # Σ L3 (beban dari jurnal keluar) tak melebihi total keluar L1


def test_ekspor_sama_dengan_layar_angka_mesin_dan_total():
    from app.services.ekspor_laporan_persediaan import Angka
    lap = K.susun("in", "rincian", ROWS)
    _, baris, bawah = K.tabel(lap, 0)
    sel = [c for r in baris for c in r if isinstance(c, Angka)]
    assert sum(c.nilai for c in sel) == lap["total"]                          # sel angka mesin ekspor = angka layar (pola 28eb1496b)
    assert ["Total", "185"] in bawah and len(baris) == sum(len(b["baris"]) for b in lap["rekening"])


def _a(kode, masuk, keluar, n=1):
    return {"akun_id": "id" + kode, "account_code": kode, "akun_nama": "Akun " + kode, "account_type": "EXPENSE", "masuk": Decimal(masuk), "keluar": Decimal(keluar), "jumlah_jurnal": n}


def test_per_akun_total_neto_dan_buang_baris_nol():
    r = K.susun_per_akun([_a("4-1", "100.005", "0"), _a("6-1", "0", "40"), _a("9-9", "0", "0")])
    assert [a["kode"] for a in r["akun"]] == ["4-1", "6-1"]
    assert r["masuk"] == Decimal("100.01") and r["keluar"] == 40 and r["neto"] == r["masuk"] - r["keluar"]
    assert r["akun"][1]["neto"] == -40


def test_per_akun_tabel_ekspor_sama_layar():
    from app.services.ekspor_laporan_persediaan import Angka
    lap = K.susun_per_akun([_a("4-1", "100", "0"), _a("6-1", "0", "40")])
    k, b, bawah = K.tabel_per_akun(lap, 0)
    assert k[-1] == "Neto" and sum(c.nilai for r in b for c in r if isinstance(c, Angka) and c is r[-1]) == lap["neto"]
    assert ["Neto", "60"] in bawah


def test_per_akun_sql_jurnal_efektif_saldo_awal_dikecualikan_tenant_tersaring():
    s = K.SQL_PER_AKUN
    assert "is_effective_journal(je.id)" in s and "<> ALL($5::text[])" in s and "je.tenant_id = $1" in s and "coa.tenant_id = $1" in s
    assert "NOT IN (SELECT coa_id FROM kas)" in s and "w.tot > 0" in s


def test_per_akun_rute_izin_baca():
    from app.middleware.permission_middleware import izin_untuk_jalur as f
    from app.routers import bank_accounts as B
    for p in ("/laporan/arus-kas-per-akun", "/laporan/arus-kas-per-akun/export"):
        assert p in {r.path for r in B.router.routes} and f("/api/bank-accounts" + p, "GET") == ("kas_bank", "R")


def test_l1_rincian_membawa_sumber_label_indonesia_dan_ekspor_memakainya():
    """Tiket FE3 (4 Des): sumber mentah tetap ada (aditif) + sumber_label dari LABEL_SUMBER yang SAMA dengan L2; ekspor = label."""
    rows = [_r("b1", "BCA", 100, src="BANK_TRANSACTION"), _r("b1", "BCA", 50, no="J9", src="RECEIVE_PAYMENT"), _r("b1", "BCA", 7, no="J8", src="TIPE_BARU_X")]
    lap = K.susun("in", "rincian", rows)
    b = {x["nomor"]: x for r in lap["rekening"] for x in r["baris"]}
    assert b["J1"]["sumber"] == "BANK_TRANSACTION" and b["J1"]["sumber_label"] == K.LABEL_SUMBER["BANK_TRANSACTION"] == "Uang Masuk/Keluar"
    assert b["J9"]["sumber_label"] == "Penerimaan Pembayaran"
    assert b["J8"]["sumber_label"] == "TIPE_BARU_X"  # tipe tak dikenal: jatuh ke nilai mentah, sama dgn L2
    _, tabel, _ = K.tabel(lap, 0)
    sel = [c for baris in tabel for c in baris]
    assert "Uang Masuk/Keluar" in sel and "Penerimaan Pembayaran" in sel
    assert "BANK_TRANSACTION" not in sel and "RECEIVE_PAYMENT" not in sel  # ekspor tak lagi memuat source_type mentah
