"""B0f (BE5, 10 Des): pengurai CSV rekonsiliasi — tabel emas T20 (tanpa DB): kurung negatif, titik-koma otomatis, baris pendek tampil, baris panjang ditolak."""
import inspect
import io

import pandas as pd
import pytest

from app.routers import bank_reconciliation as BR
from app.services import angka_koran as AK
from app.services import csv_rekon as CR

H = "Tanggal,Keterangan,Jumlah\n"


@pytest.mark.parametrize("sel,pem,hasil", [
    ("(500.000)", ",", "-500000"), ("(1.500.000,50)", ",", "-1500000.50"), ("( 500.000 )", ",", "-500000"), ("(500.000)", ".", "-500.000"),
    ("1.500.000,50", ",", "1500000.50"), ("-500.000", ",", "-500000"), ("500.000", ",", "500000"), ("1500000.50", ",", "1500000.50"),
])
def test_kurung_negatif_dan_angka_lama_tak_berubah(sel, pem, hasil):
    assert AK.normalisasi(sel, pem) == hasil


def test_kurung_bukan_angka_dan_non_teks_tak_disentuh():
    assert AK.normalisasi("(abc)", ",") == "-abc"             # tetap teks rusak -> Decimal galat -> baris ditolak di pemanggil (bukan angka salah)
    assert AK.normalisasi(5, ",") == 5 and AK.normalisasi(None, ",") is None
    assert AK.normalisasi("((1))", ",") == "((1))"


@pytest.mark.parametrize("teks,hasil", [
    ("Tanggal;Keterangan;Jumlah\n01/12/2026;x;1", ";"), (H, ","), ("Tanggal\tKet\tJumlah\n", "\t"),
    ('"Tgl, Baru";Ket;Jumlah\n', ";"), ("", ","), ("Satu kolom\n1\n", ","),
])
def test_deteksi_pemisah_kolom(teks, hasil):
    assert CR.deteksi_pemisah(teks) == hasil


def test_deteksi_pemisah_menghormati_skip_rows():
    assert CR.deteksi_pemisah("Laporan; bank; X\nTanggal,Keterangan,Jumlah\n", 1) == ","


def test_baris_pendek_pada_kolom_wajib_dilaporkan_dan_indeks_sejajar_dengan_pandas():
    teks = H + "01/12/2026,Bayar,5000\n02/12/2026,Pendek\n03/12/2026,Lain,700\n"
    b = CR.periksa_bentuk(teks, ",", 0, ["Tanggal", "Jumlah"])
    assert b["pendek"] == {1: ["Jumlah"]} and b["panjang"] == []
    df = pd.read_csv(io.BytesIO(teks.encode()), sep=",", dtype={"Jumlah": str})
    assert df.loc[1, "Keterangan"] == "Pendek"             # indeks 1 di pandas = baris yang sama
    assert [i for i in b["pendek"]] == [1]


def test_baris_pendek_pada_kolom_tak_wajib_dibiarkan():
    teks = "Tanggal,Keterangan,Jumlah,Saldo\n01/12/2026,x,5000\n"
    assert CR.periksa_bentuk(teks, ",", 0, ["Tanggal", "Jumlah"])["pendek"] == {}


def test_baris_panjang_terdeteksi_tapi_sel_ekor_kosong_diabaikan():
    b = CR.periksa_bentuk(H + "01/12/2026,x,5000,lebih\n02/12/2026,y,6000,\n", ",", 0, ["Jumlah"])
    assert b["panjang"] == [(0, 4)]


def test_titik_koma_dan_kutip_terbaca_benar_end_to_end():
    teks = 'Tanggal;Keterangan;Jumlah\n01/12/2026;"Setoran; A";"1.500.000,50"\n02/12/2026;Bayar;"(500.000)"\n'
    sep = CR.deteksi_pemisah(teks)
    b = CR.periksa_bentuk(teks, sep, 0, ["Jumlah"])
    assert sep == ";" and b["pendek"] == {} and b["panjang"] == []
    df = pd.read_csv(io.BytesIO(teks.encode()), sep=sep, dtype={"Jumlah": str})
    assert list(df["Jumlah"]) == ["1.500.000,50", "(500.000)"]
    assert [AK.normalisasi(v, ",") for v in df["Jumlah"]] == ["1500000.50", "-500000"]


def test_bom_dan_skip_rows_dan_skip_bukan_bilangan():
    assert CR.baca_teks("﻿Tanggal".encode("utf-8")) == "Tanggal"
    teks = "Laporan bank\n" + H + "01/12/2026,x,5\n"
    assert CR.periksa_bentuk(teks, ",", 1, ["Jumlah"])["pendek"] == {}
    assert CR.periksa_bentuk(H, ",", [0, 1], ["Jumlah"]) is None


def test_rute_memakai_pemisah_otomatis_dan_melaporkan_baris_pendek():
    src = inspect.getsource(BR)
    csv_blok = src.split('elif file_format == "csv":')[1].split('elif file_format == "xlsx":')[0]
    assert "_cr.deteksi_pemisah(" in csv_blok and "sep=_sep" in csv_blok and "_cr.periksa_bentuk(" in csv_blok
    assert 'reason="short_row"' in csv_blok and "idx in _pendek" in csv_blok and 'if _bentuk and _bentuk["panjang"]:' in csv_blok and "status_code=422" in csv_blok.split('if _bentuk and _bentuk["panjang"]:')[1][:600]


def test_syarat_master_100000_negatif_baris_biasa_tak_berubah_dan_nol_jurnal():
    assert AK.normalisasi("(100.000)", ",") == "-100000"
    for biasa, hasil in {"100.000": "100000", "-100.000": "-100000", "1.500.000,50": "1500000.50", "250000": "250000", "1,5": "1.5"}.items():   # regresi: tanpa kurung = hasil lama
        assert AK.normalisasi(biasa, ",") == hasil
    blok = inspect.getsource(BR).split('elif file_format == "csv":')[1].split('elif file_format == "xlsx":')[0]
    assert "journal_entries" not in blok and "journal_lines" not in blok and "INSERT INTO bank_statement_lines_v2" in blok     # impor hanya menulis baris mutasi


def test_berkas_biner_tak_melempar_dan_diserahkan_ke_pandas():
    """Regresi gerbang: xlsx berlabel csv membuat csv.reader melempar -> 500; harus None (pandas lalu memberi 400 'Failed to parse CSV' seperti dulu)."""
    biner = CR.baca_teks(b"PK\x03\x04\x00\r\x00\x00\x08\x00\x00bi\rner\x00data\r\n")
    assert CR.deteksi_pemisah(biner) in CR.PEMISAH
    assert CR.periksa_bentuk(biner, ",", 0, ["Jumlah"]) is None
    assert CR.periksa_bentuk("a,b\rc,d\n", ",", 0, ["b"]) is None
