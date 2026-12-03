"""Ekspor xlsx/csv laporan akuntansi inti (antrean Akuntansi AMAN butir 1). BACA saja; angka/teks = loader laporan yang SAMA dengan GET JSON-nya
-> berkas == layar. Flag gelap ekspor_laporan_akuntansi_v1. Pembangun berkas dipakai bersama dengan ekspor persediaan (bangun_csv/bangun_xlsx)."""

from .ekspor_laporan_persediaan import A

FLAG = "ekspor_laporan_akuntansi_v1"


def tabel_neraca_saldo(d: dict) -> tuple:
    """d = respons GET /reports/trial-balance (services/neraca_saldo.neraca_saldo) -> (kolom, baris, bawah)."""
    kolom = ["Kode", "Akun", "Debit", "Kredit"]
    baris = [[a["account_code"], a["account_name"], A(a["debit_tampil"], a.get("debit_saldo")), A(a["kredit_tampil"], a.get("kredit_saldo"))]
             for a in d["accounts"]]
    bawah = [[], ["", "Total", d["total_debit_tampil"], d["total_kredit_tampil"]], [d["status_text"]], [d["per_text"]]]
    return kolom, baris, bawah


JENIS_PSAK = {"laba_rugi": ("income_statement", "laba-rugi"), "neraca": ("balance_sheet", "neraca"), "arus_kas": ("cash_flow", "arus-kas")}


def tabel_psak(lap: dict) -> tuple:
    """lap = SATU laporan dari GET /reports/psak/financial-statements (sudah _tampil: baris[].nilai_tampil). Uraian diindentasi per kedalaman."""
    kolom = ["Kode", "Uraian", "Nilai"]
    baris = [[b.get("account_code") or "", "    " * int(b.get("kedalaman") or 0) + (b.get("label") or ""), A(b.get("nilai_tampil") or "", b.get("nilai"))]
             for b in lap.get("baris", [])]
    bawah = [[], [lap.get("judul")], [lap.get("periode_text")], [lap.get("basis_text")], [lap.get("satuan_text")]]
    return kolom, baris, bawah


def tabel_jurnal(items: list, total_debit, total_kredit, presisi: int) -> tuple:
    """items = data[] GET /api/journals (JournalListItem atau dict; halaman digabung) -> (kolom, baris, bawah). Angka = header jurnal (sama dgn layar)."""
    from . import teks_galat as tg

    def g(x, k):
        return x.get(k) if isinstance(x, dict) else getattr(x, k, None)
    kolom = ["Tanggal", "Nomor", "Keterangan", "Sumber", "Debit", "Kredit", "Status"]
    baris = []
    for x in items:
        tgl = g(x, "entry_date")
        baris.append([tg.tanggal_pendek(tgl) if tgl else "", g(x, "journal_number"), g(x, "description"), g(x, "source_type"),
                      A(tg.angka_laporan(g(x, "total_debit") or 0, presisi), g(x, "total_debit") or 0),
                      A(tg.angka_laporan(g(x, "total_credit") or 0, presisi), g(x, "total_credit") or 0), g(x, "status")])
    bawah = [[], ["", "", "Total", "", tg.angka_laporan(total_debit or 0, presisi), tg.angka_laporan(total_kredit or 0, presisi)]]
    return kolom, baris, bawah
