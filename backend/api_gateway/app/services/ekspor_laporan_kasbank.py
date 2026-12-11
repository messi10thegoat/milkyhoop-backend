"""Ekspor xlsx/csv Laporan Kas & Bank (KB-6; flag laporan_kasbank_v1 DAN ekspor_laporan_akuntansi_v1, keduanya gelap). BACA saja.
Angka/teks = respons loader laporan yang SAMA dengan GET JSON-nya -> berkas == layar (sel angka = Angka: csv angka mesin, xlsx sel angka).
Pembangun berkas dipakai bersama (ekspor_laporan_persediaan.bangun_csv/bangun_xlsx). PDF = tahap berikut (belum)."""
from datetime import date

from . import teks_galat as tg
from .ekspor_laporan_persediaan import A

FLAG = "ekspor_laporan_akuntansi_v1"
LAPORAN = ("daftar-kas", "histori-bank", "ringkasan-penerimaan", "ringkasan-pembayaran", "rincian-penerimaan", "rincian-pembayaran",
           "arus-kas-akun", "transaksi-terekonsiliasi", "transaksi-belum-terekonsiliasi", "rincian-beban", "rekening-koran")


def _a(u):
    return A(u["teks"], u["nilai"])


def _tgl(s):
    return tg.tanggal_pendek(date.fromisoformat(str(s)[:10])) if s else ""


def _periode(d):
    return [f"Periode: {_tgl(d['dari'])} s/d {_tgl(d['sampai'])}"] if d.get("dari") else []


def _potong(d):
    return [["Laporan terpotong: hanya %s baris pertama ditampilkan." % d.get("maks_baris", "")]] if d.get("terpotong") else []


def _kontrol(d):
    k = d.get("kontrol") or {}
    if not k:
        return []
    if not k.get("dihitung", True):
        return [["Kontrol buku besar: tidak dihitung (laporan terpotong)."]]
    return [["Kontrol buku besar"], ["Selisih", _a(k["selisih"])]]


def tabel_daftar_kas(d: dict) -> tuple:
    kolom = ["Rekening", "Jenis", "Kode akun", "Nomor rekening", "Saldo"]
    baris = [[b["nama"], b["jenis_text"], b.get("kode_akun") or "", b.get("nomor") or "", _a(b["saldo"])] for b in d["baris"]]
    bawah = [[]] + [["Subtotal " + s["jenis_text"], "", "", "", _a(s["saldo"])] for s in d["subtotal"]] + [["Total", "", "", "", _a(d["total"])], [f"Per {d['per_tanggal_text']}"]] + _kontrol(d)
    return kolom, baris, bawah


def tabel_histori(d: dict) -> tuple:
    kolom = ["Tanggal", "Nomor", "Uraian", "Sumber", "Masuk", "Keluar", "Saldo"]
    baris = [["", "", "Saldo awal", "", "", "", _a(d["saldo_awal"])]] + [[_tgl(b["tanggal"]), b["nomor"], b["uraian"] or b.get("memo") or "", b["sumber"], _a(b["masuk"]), _a(b["keluar"]), _a(b["saldo"])] for b in d["baris"]]
    bawah = [[], ["", "", "Total", "", _a(d["total_masuk"]), _a(d["total_keluar"]), _a(d["saldo_akhir"])], [d["rekening"]["nama"]], _periode(d)] + _potong(d) + _kontrol(d)
    return kolom, baris, bawah


def tabel_ringkasan(d: dict) -> tuple:
    per_bulan = d["kelompok"] == "bulan"
    kolom = ["Bulan" if per_bulan else "Kode", "" if per_bulan else "Akun"] + [k["nama"] for k in d["kolom"]] + ["Total"]
    baris = [[b["nama"] if per_bulan else (b.get("kode") or ""), "" if per_bulan else b["nama"]] + [_a(x) for x in b["per_rekening"]] + [_a(b["total"])] for b in d["baris"]]
    bawah = [[], ["", "Total"] + [_a(x) for x in d["total_per_rekening"]] + [_a(d["total"])], ["Transfer antar rekening", _a(d["total_transfer_antar_rekening"])], _periode(d)] + _potong(d)
    return kolom, baris, bawah


def tabel_rincian(d: dict) -> tuple:
    kolom = ["Rekening", "Tanggal", "Nomor", "Uraian", "Akun lawan", "Jumlah"]
    baris = []
    for k in d["kelompok"]:
        for b in k["baris"]:
            baris.append([k["rekening"]["nama"], _tgl(b["tanggal"]), b["nomor"], b["uraian"] or "", "; ".join(x["nama"] for x in b["lawan"]), _a(b["jumlah"])])
        baris.append([k["rekening"]["nama"], "", "", "Subtotal", "", _a(k["subtotal"])])
    bawah = [[], ["", "", "", "Total", "", _a(d["total"])], ["Transfer antar rekening", _a(d["total_transfer_antar_rekening"])], _periode(d)] + _potong(d)
    return kolom, baris, bawah


def tabel_rincian_beban(d: dict) -> tuple:
    kolom = ["Rekening", "Tanggal", "Nomor", "Uraian", "Akun beban", "Jumlah"]
    baris = []
    for k in d["kelompok"]:
        for b in k["baris"]:
            baris.append([k["rekening"]["nama"], _tgl(b["tanggal"]), b["nomor"], b["uraian"] or "", "; ".join(f"{x['kode'] or ''} {x['nama']}".strip() for x in b["lawan"]), _a(b["jumlah"])])
        baris.append([k["rekening"]["nama"], "", "", "Subtotal", "", _a(k["subtotal"])])
    bawah = [[], ["", "", "", "Total beban", "", _a(d["total"])]] + [["", "", "", "Per akun: %s %s" % (a["kode"] or "", a["nama"]), "", _a(a["jumlah"])] for a in d["per_akun"]]
    k = d["kontrol"]
    bawah += [_periode(d)] + _potong(d) + ([["Kontrol: total pembayaran", _a(k["total_pembayaran"])], ["Bukan beban", _a(k["bukan_beban"])], ["Selisih", _a(k["selisih"])]] if k["dihitung"]
                                         else [["Kontrol buku besar: tidak dihitung (laporan terpotong atau disaring per akun)."]])
    return kolom, baris, bawah


def tabel_rekening_koran(d: dict) -> tuple:
    kolom = ["Tanggal", "Nomor", "Uraian", "Akun lawan", "Masuk", "Keluar", "Saldo"]
    baris = [["", "", "Saldo awal", "", "", "", _a(d["saldo_awal"])]] + [[_tgl(b["tanggal"]), b["nomor"], b["uraian"] or b.get("memo") or "", b["lawan_text"], _a(b["masuk"]), _a(b["keluar"]), _a(b["saldo"])] for b in d["baris"]]
    bawah = [[], ["", "", "Total", "", _a(d["total_masuk"]), _a(d["total_keluar"]), _a(d["saldo_akhir"])], [d["rekening"]["nama"]], _periode(d)] + _potong(d) + _kontrol(d)
    return kolom, baris, bawah


def tabel_arus(d: dict) -> tuple:
    kolom = ["Kode", "Akun", "Masuk", "Keluar", "Bersih"]
    baris = [["", "Saldo awal", "", "", _a(d["saldo_awal"])]] + [[b.get("kode") or "", b["nama"], _a(b["masuk"]), _a(b["keluar"]), _a(b["bersih"])] for b in d["baris"]]
    bawah = [[], ["", "Total", _a(d["total_masuk"]), _a(d["total_keluar"]), _a(d["arus_bersih"])], ["", "Saldo akhir", "", "", _a(d["saldo_akhir"])], _periode(d)] + _potong(d) + _kontrol(d)
    return kolom, baris, bawah


def tabel_rekon(d: dict) -> tuple:
    kolom = ["Tanggal", "Nomor", "Uraian", "Sumber", "Masuk", "Keluar", "Tanggal rekonsiliasi", "Catatan"]
    baris = [[_tgl(b["tanggal"]), b["nomor"], b["uraian"] or "", b["sumber"], _a(b["masuk"]), _a(b["keluar"]), _tgl(b["tanggal_rekon"]),
              "Tanpa catatan bank" if b["tanpa_catatan_bank"] else ""] for b in d["baris"]]
    bawah = [[], ["", "", "Total", "", _a(d["total_masuk"]), _a(d["total_keluar"])], [d["rekening"]["nama"]], _periode(d)] + _potong(d) + _kontrol(d)
    return kolom, baris, bawah


TABEL = {"daftar-kas": tabel_daftar_kas, "histori-bank": tabel_histori, "ringkasan-penerimaan": tabel_ringkasan, "ringkasan-pembayaran": tabel_ringkasan,
         "rincian-penerimaan": tabel_rincian, "rincian-pembayaran": tabel_rincian, "arus-kas-akun": tabel_arus,
         "transaksi-terekonsiliasi": tabel_rekon, "transaksi-belum-terekonsiliasi": tabel_rekon, "rincian-beban": tabel_rincian_beban, "rekening-koran": tabel_rekening_koran}
