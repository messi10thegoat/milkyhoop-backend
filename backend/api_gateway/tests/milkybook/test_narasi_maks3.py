"""MB2-G (GO MASTER 10 Des): narasi sesudah kartu ≤3 kalimat — pagar deterministik (penjaga_narasi) + kabel di putaran."""
import pytest

from app.milkybook.inti import penjaga_narasi as PN
from app.milkybook.inti.putaran import Putaran

from .conftest import izin_semua, panggil, teks
from .test_inti import be_standar, putaran, sesi

ENAM = ("Kartu Tinjau sudah tampil. Datanya belum tersimpan sampai Anda menekan Setuju. Vendor UJI CV Sewa dicatat baru. "
        "Total sama dengan nota. Satu hal perlu dicek: sewa dicatat sebagai jasa. Silakan periksa lalu setuju.")


@pytest.mark.parametrize("t,n", [
    ("Satu. Dua. Tiga.", 3),
    ("Total Rp 1.103.747, sama dengan nota. Cek PPN.", 2),            # titik dalam angka bukan akhir kalimat
    ("Nota No. OH031226189 tgl. 3 Des sudah tampil. Cek vendor.", 2),  # singkatan No./tgl. bukan akhir kalimat
    ("Halo", 1), ("", 0),
    ("Barang baru UJI Kain Combed 24s. Cocok dengan master. Total sama.", 3),   # '24s.' menempel angka = akhir kalimat, bukan inisial
    ("Atas nama Budi A. Santoso sudah tampil. Cek vendor.", 2),                 # inisial berdiri sendiri bukan akhir kalimat
    ("**Satu.** **Dua.** Tiga.", 3),                                           # MB2-J: penutup markdown tebal sesudah titik tetap akhir kalimat
    ("Ya (selesai.) Lalu cek.", 2), ('Dia bilang "ok." Lalu pergi.', 2),       # penutup kurung/kutip
])
def test_hitung_kalimat(t, n):
    assert PN.hitung(t) == n


def test_pangkas_enam_jadi_tiga_urutan_asli():
    baru, dipangkas = PN.pangkas(ENAM)
    assert dipangkas and PN.hitung(baru) == 3
    # status kartu (kalimat 1) + kalimat penting ("perlu dicek") + isi sisa dari awal; urutan asli
    assert baru == "Kartu Tinjau sudah tampil. Datanya belum tersimpan sampai Anda menekan Setuju. Satu hal perlu dicek: sewa dicatat sebagai jasa."


A4 = ("Kartu Tinjau faktur pembelian draf sudah tampil, tetapi belum ada yang tersimpan sampai Anda menekan Setuju. **Totalnya tidak cocok dengan nota.** "
      "Hitungan server Rp 1.450.000, dari Rp 850.000 untuk benang dan Rp 600.000 untuk kain. TOTAL yang tertulis di nota lebih besar, jadi sepertinya vendor salah menjumlah.")


def test_mb2j_kalimat_berpenutup_markdown_tebal_terhitung_dan_dipangkas_selisih_tetap():
    assert PN.hitung(A4) == 4                                  # sebelum MB2-J: 3 (kalimat 2 menempel ke kalimat 3)
    baru, dipangkas = PN.pangkas(A4)
    assert dipangkas and PN.hitung(baru) == 3 and "tidak cocok dengan nota" in baru


def test_kalimat_selisih_di_ekor_tidak_terbuang_k11():
    t = ("Kartu Tinjau sudah tampil. Vendor dicatat baru. Barang cocok dengan master. Satu barang baru. "
         "Ada selisih: total nota berbeda dari hitungan baris, mohon dicek. Silakan setuju bila benar.")
    baru, dipangkas = PN.pangkas(t)
    assert dipangkas and PN.hitung(baru) == 3 and "selisih" in baru and baru.startswith("Kartu Tinjau sudah tampil.")
    assert baru.index("Kartu") < baru.index("selisih")   # urutan asli


@pytest.mark.parametrize("t", [
    "Satu. Dua. Tiga.",                                  # sudah ≤3
    ENAM + " Apakah vendor ini benar?",                   # bertanya → jangan buang pertanyaan
    "| a | b |\n| - | - |\n| 1 | 2 |\nSatu. Dua. Tiga. Empat.",   # tabel markdown
    "",
])
def test_dilewati_utuh(t):
    assert PN.pangkas(t) == (t, False)


async def test_kabel_putaran_kartu_lalu_narasi_enam_kalimat_dipangkas_kartu_utuh():
    p, _ = putaran([panggil(("buat_x", {"jumlah": 200})), teks(ENAM)])
    ev = await p.giliran(sesi(), "buat 200", be_standar(), izin_semua)
    kartu = [e for e in ev if e["jenis"] == "kartu"]
    narasi = [e for e in ev if e["jenis"] == "teks"]
    assert len(kartu) == 1 and kartu[0]["pratinjau"] == {"total": 9000000}      # kartu & angka tak tersentuh
    assert len(narasi) == 1 and PN.hitung(narasi[0]["teks"]) == 3 and narasi[0].get("narasi_dipangkas") is True


async def test_kabel_putaran_tanpa_kartu_narasi_panjang_tak_dipangkas():
    enam_biasa = "Halo. Saya bisa membantu mencatat pembelian. Unggah foto nota untuk mulai. Saya baca vendor dan barangnya. Anda tinggal memeriksa. Sesudah itu simpan."
    p, _ = putaran([teks(enam_biasa)])
    ev = await p.giliran(sesi(), "apa kabar", be_standar(), izin_semua)
    narasi = [e for e in ev if e["jenis"] == "teks"]
    assert narasi and narasi[0]["teks"] == enam_biasa and "narasi_dipangkas" not in narasi[0]
