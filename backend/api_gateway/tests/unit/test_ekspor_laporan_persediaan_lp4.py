"""LP-4: ekspor laporan nilai & mutasi persediaan (berkas == teks server; total + rekonsiliasi ikut)."""
import csv
import io

from app.services import ekspor_laporan_persediaan as E

NILAI = {"per_tanggal": "2026-11-27", "kelompok": "gudang", "satuan_text": "(Disajikan dalam Rupiah)", "total_nilai_text": "1.500",
         "dalam_perjalanan": {"qty_text": "3", "nilai_text": "300"},
         "baris": [{"kode": "A1", "nama": "Kaos", "kategori": "K", "satuan": "pcs", "qty_text": "10", "hpp_satuan_text": "150", "nilai_text": "1.500", "qty": 10.0, "hpp_satuan": 150.0, "nilai": 1500.0, "gudang": {"id": "g", "nama": "Utama"}}],
         "rekonsiliasi": {"status_text": "Cocok dengan buku besar", "sub_ledger_text": "1.500", "gl_text": "1.500", "selisih_text": "0"}}

MUTASI = {"kelompok": "barang", "periode_text": "1 Nov - 27 Nov 2026", "satuan_text": "(Rp)", "dalam_perjalanan": None,
          "kolom_text": {"awal": "Saldo awal", "akhir": "Saldo akhir"},
          "baris": [{"kode": "A1", "nama": "Kaos", "satuan": "pcs", "awal": {"qty_text": "1", "nilai_text": "100"}, "akhir": {"qty_text": "2", "nilai_text": "200"}}],
          "total": {"awal": {"nilai_text": "100"}, "akhir": {"nilai_text": "200"}},
          "rekonsiliasi": {"status_text": "Cocok", "awal": {"ledger_text": "100", "gl_text": "100", "selisih_text": "0"}, "akhir": {"ledger_text": "200", "gl_text": "200", "selisih_text": "0"}}}


def test_tabel_nilai_kolom_gudang_total_transit_rekon():
    k, b, bawah = E.tabel_nilai(NILAI)
    assert k[0] == "Gudang" and k[-1] == "Nilai" and b == [["Utama", "A1", "Kaos", "K", "pcs", "10", "150", "1.500"]]
    teks = str(bawah)
    assert "Total nilai" in teks and "Dalam perjalanan (Transit)" in teks and "Cocok dengan buku besar" in teks


def test_tabel_nilai_tanpa_gudang_tanpa_transit():
    d = dict(NILAI, kelompok="barang", dalam_perjalanan=None)
    k, b, bawah = E.tabel_nilai(d)
    assert k[0] == "Kode" and "Transit" not in str(bawah)


def test_tabel_mutasi_kolom_berpasangan_dan_total_sejajar():
    k, b, bawah = E.tabel_mutasi(MUTASI)
    assert k == ["Kode", "Barang", "Satuan", "Saldo awal (qty)", "Saldo awal (nilai)", "Saldo akhir (qty)", "Saldo akhir (nilai)"]
    assert b == [["A1", "Kaos", "pcs", "1", "100", "2", "200"]]
    tot = [r for r in bawah if r and r[0] == "Total nilai"][0]
    assert len(tot) == len(k) and tot[4] == "100" and tot[6] == "200"


def test_csv_bom_dan_isi():
    k, b, bawah = E.tabel_nilai(NILAI)
    raw = E.bangun_csv(k, b, bawah)
    assert raw.startswith("﻿".encode("utf-8"))
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    assert rows == [k, ["Utama", "A1", "Kaos", "K", "pcs", "10", "150", "1500"]]     # tabel murni: tanpa total/rekonsiliasi, angka mesin


def test_csv_angka_mesin_desimal_minus_tanpa_kutip_dan_xlsx_sel_angka():
    from openpyxl import load_workbook
    d = dict(NILAI, kelompok="barang", baris=[dict(NILAI["baris"][0], qty_text="3,25", qty=3.25, hpp_satuan_text="1.234,50", hpp_satuan=1234.5,
                                                     nilai_text="(4.012)", nilai=-4012.13)])
    k, b, bawah = E.tabel_nilai(d)
    teks = E.bangun_csv(k, b, bawah).decode("utf-8-sig")
    assert teks.splitlines()[1] == "A1,Kaos,K,pcs,3.25,1234.5,-4012.13" and '"' not in teks
    ws = load_workbook(io.BytesIO(E.bangun_xlsx("nilai", k, b, bawah))).active
    assert [ws.cell(2, c).value for c in (5, 6, 7)] == [3.25, 1234.5, -4012.13]
    assert any(c.value == "Rekonsiliasi dengan buku besar" for r in ws.iter_rows() for c in r)   # blok rekonsiliasi tetap di xlsx


def test_status_rekonsiliasi_menyebut_selisih_pembulatan_satu_sumber():
    from decimal import Decimal
    from app.services import laporan_nilai_persediaan as L
    r = L.rekonsiliasi([(Decimal("1000"), Decimal("186240.076"))], Decimal("186240077"), 0)
    assert r["status"] == "cocok" and r["selisih"] == -1.0 and r["status_text"] == "Cocok dengan buku besar · selisih pembulatan Rp 1"
    assert L.rekonsiliasi([(Decimal("1"), Decimal("100"))], Decimal("100"), 0)["status_text"] == "Cocok dengan buku besar"
    assert L.rekonsiliasi([(Decimal("1"), Decimal("100"))], Decimal("90"), 0)["status_text"].startswith("Selisih Rp 10")


def test_xlsx_terbuka():
    from openpyxl import load_workbook
    k, b, bawah = E.tabel_mutasi(MUTASI)
    ws = load_workbook(io.BytesIO(E.bangun_xlsx("mutasi-persediaan", k, b, bawah))).active
    assert [c.value for c in ws[1]] == k and ws["A2"].value == "A1"


KARTU = {"item": {"code": "A1", "name": "Kaos"}, "periode_text": "1 Nov - 27 Nov 2026", "saldo_awal_text": "5 pcs", "dalam_perjalanan": {"qty_text": "2", "nilai_text": "200"},
         "ringkasan": {"total_masuk_text": "10 pcs", "total_keluar_text": "3 pcs", "saldo_akhir_text": "12 pcs"},
         "data": [{"tanggal_text": "20 Nov", "jenis_text": "Penjualan", "source_number": "INV-2", "warehouse_name": "Utama", "quantity_in_text": None, "quantity_out_text": "3 pcs",
                   "quantity_balance_text": "12 pcs", "unit_cost_text": "100", "total_cost_text": "300"},
                  {"tanggal_text": "10 Nov", "jenis_text": "Pembelian", "source_number": "BILL-1", "warehouse_name": "Utama", "quantity_in_text": "10 pcs", "quantity_out_text": None,
                   "quantity_balance_text": "15 pcs", "unit_cost_text": "100", "total_cost_text": "1.000"}]}


def test_tabel_kartu_kronologis_dan_ringkasan():
    k, b, bawah = E.tabel_kartu(KARTU)
    assert k[0] == "Tanggal" and [r[2] for r in b] == ["BILL-1", "INV-2"]   # terlama dulu
    teks = str(bawah)
    assert "Saldo akhir" in teks and "12 pcs" in teks and "Dalam perjalanan (Transit)" in teks and "A1 Kaos" in teks


LABA = {"periode_text": "1 - 27 Nov 2026", "satuan_text": "(Rp)",
        "items": [{"product_name": "Kaos", "qty_sold_text": "3 pcs", "revenue_gross_text": "900", "total_discount_text": "0", "cogs_text": "600", "gross_profit_text": "300",
                   "margin_text": "33,3%", "invoice_count_text": "2 faktur", "retur_value_text": "0"}],
        "summary": {"total_qty_sold_text": "3", "total_revenue_gross_text": "900", "total_discount_text": "0", "total_cogs_text": "600", "total_gross_profit_text": "300", "overall_margin_text": "33,3%"},
        "reconciliation": {"status_text": "Cocok", "drift_amount_text": "0"}}


def test_tabel_laba_barang():
    k, b, bawah = E.tabel_laba_barang(LABA)
    assert k[0] == "Barang" and b == [["Kaos", "3 pcs", "900", "0", "600", "300", "33,3%", "2 faktur", "0"]]
    assert bawah[1][0] == "Total" and "Rekonsiliasi dengan laba rugi" in str(bawah)


def test_nilai_ekspor_baris_penyesuaian_pembulatan_di_bawah_bukan_barang():
    from app.services import ekspor_laporan_persediaan as ELP
    d = dict(NILAI, penyesuaian_pembulatan={"label": "Penyesuaian pembulatan HPP", "nilai": 0.91, "nilai_text": "1"})
    _, baris, bawah = ELP.tabel_nilai(d)
    assert ["Penyesuaian pembulatan HPP", "1"] in bawah and len(baris) == len(NILAI["baris"])
