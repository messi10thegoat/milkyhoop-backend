"""Ekspor xlsx/csv laporan akuntansi inti (antrean Akuntansi AMAN butir 1). BACA saja; angka/teks = loader laporan yang SAMA dengan GET JSON-nya
-> berkas == layar. Flag gelap ekspor_laporan_akuntansi_v1. Pembangun berkas dipakai bersama dengan ekspor persediaan (bangun_csv/bangun_xlsx)."""

FLAG = "ekspor_laporan_akuntansi_v1"


def tabel_neraca_saldo(d: dict) -> tuple:
    """d = respons GET /reports/trial-balance (services/neraca_saldo.neraca_saldo) -> (kolom, baris, bawah)."""
    kolom = ["Kode", "Akun", "Debit", "Kredit"]
    baris = [[a["account_code"], a["account_name"], a["debit_tampil"], a["kredit_tampil"]] for a in d["accounts"]]
    bawah = [[], ["", "Total", d["total_debit_tampil"], d["total_kredit_tampil"]], [d["status_text"]], [d["per_text"]]]
    return kolom, baris, bawah
