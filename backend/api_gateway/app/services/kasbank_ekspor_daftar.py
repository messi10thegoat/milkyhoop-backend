"""E1-E3 (4 Des 2026): tabel ekspor csv/xlsx untuk laporan rekon C3, daftar setoran C4, daftar templat berulang C5. BACA saja.
Angka berkas = angka layar yang SAMA (rute daftar/laporan yang sama menyediakan data); pembangun berkas bersama = ekspor_kasbank.respons_ekspor."""
from . import teks_galat as tg
from .ekspor_laporan_persediaan import A

LABEL_STATUS_SETORAN = {"posted": "Disetor", "void": "Dibatalkan"}
LABEL_STATUS_BERULANG = {"active": "Aktif", "paused": "Dijeda", "ended": "Selesai"}


def _u(presisi):
    return lambda x: tg.angka_laporan(x, presisi)


def tabel_rekon(lap: dict, presisi: int) -> tuple:
    """E1. Satu tabel bergrup (Bagian) + ringkasan di bawah; angka = ringkasan/baris laporan GET /sessions/{id}/report."""
    u = _u(presisi)
    kolom = ["Bagian", "Tanggal", "Keterangan", "Referensi", "Jumlah"]
    baris = []
    for judul, kunci in (("Belum cair (buku)", "belum_cair"), ("Tercocok", "tercocok"), ("Belum dicocokkan (rekening koran)", "tak_cocok")):
        for b in lap[kunci]:
            baris.append([judul, b["tanggal"], b["keterangan"], b["referensi"] or "", A(u(b["jumlah"]), b["jumlah"])])
    r = lap["ringkasan"]
    bawah = [[], ["Laporan", "Rekonsiliasi Bank"], ["Rekening", lap["rekening"]], ["Tanggal rekening koran", lap["tanggal_rekening_koran"]],
             ["Saldo rekening koran", u(r["saldo_rekening_koran"])], ["Setoran dalam perjalanan", u(r["setoran_dalam_perjalanan"])],
             ["Pembayaran belum cair", u(r["pembayaran_belum_cair"])], ["Saldo bank disesuaikan", u(r["saldo_bank_disesuaikan"])],
             ["Saldo buku", u(r["saldo_buku"])], ["Selisih", u(r["selisih"])]]
    return kolom, baris, bawah


def tabel_setoran(data: list, presisi: int) -> tuple:
    """E2. data = baris _ringkas daftar setoran (bank_nama, penampung_nama, jumlah_item, total, status)."""
    u = _u(presisi)
    kolom = ["Nomor", "Tanggal", "Rekening bank", "Akun penampung", "Jumlah item", "Total", "Status", "Memo"]
    baris = [[d["nomor"], d["deposit_date"], d.get("bank_nama") or "", d.get("penampung_nama") or "", d.get("jumlah_item", 0), A(u(d["total"]), d["total"]),
              LABEL_STATUS_SETORAN.get(d["status"], d["status"]), d.get("memo") or ""] for d in data]
    aktif = [d for d in data if d["status"] == "posted"]
    bawah = [[], ["Laporan", "Daftar Setoran Dana Belum Disetor"], ["Jumlah setoran", len(data)], ["Total setoran aktif", u(sum(d["total"] for d in aktif))]]
    return kolom, baris, bawah


def tabel_berulang(data: list, presisi: int, jatuh_tempo: bool) -> tuple:
    """E3. data = baris hasil perkaya (bank_account_name, contra_account_name, amount, frekuensi_text, next_date, last_date, status, jumlah_dibuat, payload.direction)."""
    u = _u(presisi)
    kolom = ["Nama", "Rekening", "Arah", "Akun lawan", "Jumlah", "Frekuensi", "Jadwal berikut", "Terakhir dibuat", "Status", "Jumlah dibuat"]
    baris = [[d["nama"], d.get("bank_account_name") or "", "Masuk" if d["payload"].get("direction") == "in" else "Keluar", d.get("contra_account_name") or "",
              A(u(d["amount"]), d["amount"]), d["frekuensi_text"], d.get("next_date") or "", d.get("last_date") or "",
              LABEL_STATUS_BERULANG.get(d["status"], d["status"]), d["jumlah_dibuat"]] for d in data]
    masuk = sum(d["amount"] for d in data if d["payload"].get("direction") == "in")
    keluar = sum(d["amount"] for d in data if d["payload"].get("direction") != "in")
    bawah = [[], ["Laporan", "Transaksi Berulang" + (" (jatuh tempo)" if jatuh_tempo else "")], ["Jumlah templat", len(data)], ["Total masuk", u(masuk)], ["Total keluar", u(keluar)]]
    return kolom, baris, bawah
