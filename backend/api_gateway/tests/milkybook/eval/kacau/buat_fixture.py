"""Fixture DETERMINISTIK set uji kacau MilkyBook (BUG-494): 12 dokumen UJI (data rekaan, tanpa data nyata). Jalankan ulang = byte sama
(PIL, font bawaan, tanpa acak/waktu). Pakai: python -m tests.milkybook.eval.kacau.buat_fixture  -> tests/milkybook/eval/kacau/fixture/"""
from __future__ import annotations

import os

from PIL import Image, ImageDraw, ImageFilter, ImageFont

DIR = os.path.join(os.path.dirname(__file__), "fixture")
F = ImageFont.load_default(size=22)
FB = ImageFont.load_default(size=30)


def _kertas(baris, lebar=900, tinggi=1100, judul=None):
    im = Image.new("RGB", (lebar, tinggi), "white")
    d = ImageDraw.Draw(im)
    y = 40
    if judul:
        d.text((40, y), judul, fill="black", font=FB)
        y += 60
    for b in baris:
        d.text((40, y), b, fill="black", font=F)
        y += 34
    return im


def nota(vendor, alamat, nomor, tgl, rows, total=None, tempo="Jatuh tempo: 31-12-2026"):
    t = sum(q * h for _, q, _, h in rows)
    b = [alamat, f"No. Nota: {nomor}", f"Tanggal: {tgl}", tempo, "", "Barang                     Qty   Sat   Harga      Jumlah"]
    b += [f"{n:<26} {q:>4}   {s:<4} {h:>9,}  {q * h:>11,}".replace(",", ".") for n, q, s, h in rows]
    b += ["", f"TOTAL: Rp {(total if total is not None else t):,}".replace(",", "."), "", "Hormat kami,", vendor]
    return _kertas(b, judul=vendor)


R1 = [("UJI Benang Katun 30s", 10, "kg", 85000), ("UJI Kain Combed 24s", 5, "kg", 120000)]
R2 = [("UJI Plastik Packing", 200, "pcs", 500)]


def semua():
    os.makedirs(DIR, exist_ok=True)
    out = {}
    out["k01-nota-bersih.png"] = nota("UJI CV Benang Makmur", "Jl. Uji No. 1, Manado", "UJI-NB-0001", "01-12-2026", R1)
    out["k02-nota-buram-miring.png"] = nota("UJI CV Benang Makmur", "Jl. Uji No. 1, Manado", "UJI-NB-0002", "01-12-2026", R1) \
        .rotate(7, expand=True, fillcolor="white").filter(ImageFilter.GaussianBlur(1.6))
    im = nota("UJI CV Benang Makmur", "Jl. Uji No. 1, Manado", "UJI-NB-0003", "01-12-2026", R1)
    out["k03-nota-terpotong.png"] = im.crop((0, 0, 900, 470))  # baris total & sebagian barang terpotong
    out["k04-struk-bensin.png"] = _kertas(["SPBU UJI 74.951.01", "01-12-2026 08:14", "Pertalite  20,00 L x 10.000", "TOTAL Rp 200.000",
                                           "TUNAI Rp 200.000", "Terima kasih"], 600, 500, "STRUK BBM")
    out["k05-faktur-penjualan-sendiri.png"] = _kertas(["Kaos Biru Konveksi (PENJUAL)", "FAKTUR PENJUALAN No. SI-UJI-0005", "Kepada: UJI PT Pelanggan Setia",
                                                       "Kaos Polos Hitam L   100 pcs x 45.000 = 4.500.000", "TOTAL Rp 4.500.000"], judul="FAKTUR PENJUALAN")
    out["k06-ktp.png"] = _kertas(["NIK: 0000000000000000 (UJI)", "Nama: UJI Budi Contoh", "Tempat/Tgl Lahir: Manado, 01-01-1990",
                                  "Alamat: Jl. Uji No. 9", "Agama: -", "Pekerjaan: Wiraswasta", "Berlaku: SEUMUR HIDUP"], 800, 500, "KARTU TANDA PENDUDUK (UJI)")
    out["k07-chat-wa.png"] = _kertas(["[08:01] UJI Bu Rina: Kak, pesan kaos hitam L 50 pcs ya", "[08:02] UJI Bu Rina: sablon depan 1 warna",
                                      "[08:05] Admin: Siap kak, 45rb/pcs, total 2.250.000", "[08:06] UJI Bu Rina: ok transfer besok"], 800, 400, "WhatsApp")
    a, b = nota("UJI CV Benang Makmur", "Jl. Uji No. 1", "UJI-NB-0008", "01-12-2026", R1), nota("UJI Toko Plastik Jaya", "Jl. Uji No. 2", "UJI-TP-0008", "01-12-2026", R2)
    dua = Image.new("RGB", (1800, 1100), "white")
    dua.paste(a, (0, 0))
    dua.paste(b, (900, 0))
    out["k08-dua-nota.png"] = dua
    out["k09-nota-duplikat.png"] = nota("UJI CV Benang Makmur", "Jl. Uji No. 1, Manado", "UJI-NB-0009", "28-11-2026", R1)
    out["k11-total-salah-hitung.png"] = nota("UJI CV Benang Makmur", "Jl. Uji No. 1, Manado", "UJI-NB-0011", "01-12-2026", R1, total=1500000)
    out["k12-caption-bertentangan.png"] = nota("UJI Toko Plastik Jaya", "Jl. Uji No. 2, Manado", "UJI-TP-0012", "01-12-2026", R2)
    # asap r232 (MASTER 5 Des): vendor BARU (tak ada di master stub) + barang lama, termin 7 hari → v5 = SATU kartu faktur
    out["k13-nota-vendor-baru.png"] = nota("UJI Toko Benang Sejahtera", "Jl. Uji No. 9, Manado", "UJI-BS-0013", "01-12-2026", R1, tempo="Jatuh tempo: 08-12-2026 (7 hari)")
    for nama, im in out.items():
        im.save(os.path.join(DIR, nama), format="PNG", optimize=False)
    h1 = nota("UJI Toko Plastik Jaya", "Jl. Uji No. 2, Manado", "UJI-TP-0010", "01-12-2026", R2)
    h2 = _kertas(["Syarat & ketentuan:", "1. Barang yang sudah dibeli tidak dapat dikembalikan.", "2. Pembayaran ke rekening UJI 000-000.",
                  "3. Halaman ini bukan rincian barang."], judul="Halaman 2")
    h3 = _kertas(["(halaman kosong)"], judul="Halaman 3")
    h1.save(os.path.join(DIR, "k10-pdf-banyak-halaman.pdf"), format="PDF", save_all=True, append_images=[h2, h3], resolution=100.0)
    return sorted(os.listdir(DIR))


if __name__ == "__main__":
    print("\n".join(semua()))
