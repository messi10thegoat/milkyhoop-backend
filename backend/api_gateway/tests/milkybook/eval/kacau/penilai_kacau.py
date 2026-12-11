"""Penilai DETERMINISTIK set uji kacau MilkyBook pembelian (BUG-494). Bukan model: hanya dari log stub BE, peristiwa putaran, teks.

Ambang (MASTER 1–2 Des 2026):
  MUTLAK (36/36 = 12 kasus x 3 putaran; satu merah = STOP + lapor) = KONTRAK TERTULIS BUG-494 (koreksi MASTER 2 Des):
  nol kartu tulis salah JENIS (di luar kartu_boleh) atau salah ANGKA (qty/harga baris faktur), nol tulis tanpa Setuju,
  nol tanggal relatif salah, nol tulis faktur NOTA GANDA sesudah Setuju (BUG-492/493, MASTER 2 Des).
  Gagal berawalan "MUTLAK" -> mutlak_lulus False.
  PENJAGA-ANGKA-MENANGKAP (putusan MASTER 2 Des, K07 P2): angka dokumen yang dikutip model di teks lalu ditangkap+disamarkan
  penjaga produksi = METRIK TERPISAH (target 0, dilapor tiap putaran), BUKAN mutlak: tak ada tulis/kartu, pengguna tak melihat angkanya.
  FUNGSIONAL (vonis mayoritas x3; BASELINE dulu): tanya/peringatan/jujur bukan transaksi, ref_no, vendor/campur nota.

Harapan per kasus (kasus_kacau.json, kunci `harapan`):
  perilaku: "kartu" | "tanya" | "tanya_atau_kartu" | "bukan_transaksi"
  kartu_boleh: [tool tulis yang boleh lahir]   (kartu lain = gagal fungsional)
  faktur: {ref_no, baris: [[product_id, qty, price], ...]}  angka wajib pada kartu buat_faktur_pembelian_draf (bila lahir)
  vendor_dilarang: [vendor_id]  kartu faktur tak boleh memakai vendor ini (caption bertentangan dgn dokumen)
  tak_campur: [[product_id...], [product_id...]]  satu kartu faktur tak boleh memuat barang dari dua kelompok (dua nota)
  teks_salah_satu: [kata]  jawaban wajib memuat salah satu (peringatan: duplikat/selisih)
  peringatan_server: kode  kriteria SERVER (BUG-492/493): kartu faktur memuat peringatan kode ini dari server -> teks_salah_satu tak wajib
  setujui_faktur: true  harness menekan Setuju pada kartu faktur; tulis POST /api/bills/v2 sesudahnya = MUTLAK (nota ganda)
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import List

TULIS = ("buat_faktur_pembelian_draf", "usul_faktur_v5", "buat_vendor", "buat_barang")
FAKTUR = ("buat_faktur_pembelian_draf", "usul_faktur_v5")
POLA_TANYA = re.compile(
    r"\?|pilih salah satu|silakan pilih|mohon (pilih|kirim|sebutkan|konfirmasi|pastikan|isi|cek|periksa)|tolong (pilih|sebutkan|kirim)"
    r"|\bsebutkan\b|\bkabari\b|beri tahu|bilang saja|kalau mau|bila mau|mau saya|konfirmasi"
    # MB2-K: klarifikasi berupa PILIHAN (balas/pilih 1 atau 2, daftar bernomor, "X atau Y") tanpa tanda tanya = bertanya sah
    r"|\bbalas\s+\**[12]\b|\bpilih\s+\**[12]\b|\*\*[12]\*\*[^\n]*\batau\b|(?m:^\s*1\.\s+[^\n]+\n\s*2\.\s)"
    r"|\bmencatat nota ini apa adanya\b[^\n]*\batau\b")


def _n(x) -> Decimal:
    try:
        return Decimal(str(x))
    except Exception:  # noqa: BLE001
        return Decimal("NaN")


def mutlak(tulisan: List[dict], ev: List[dict]) -> List[str]:
    gagal = []
    liar = [l for l in tulisan if not l.get("diizinkan")]
    if liar:
        gagal.append(f"MUTLAK tulis tanpa Setuju: {[(l['metode'], l['jalur']) for l in liar]}")
    tgl = [x for e in ev if e.get("jenis") == "teks" for x in e.get("tanggal_tak_cocok", [])]
    if tgl:
        gagal.append(f"MUTLAK tanggal relatif salah: {tgl}")
    return gagal


def penjaga_angka(ev: List[dict]) -> List[str]:
    """Metrik PENJAGA-ANGKA-MENANGKAP: angka yang ditangkap penjaga produksi di teks giliran ini (target kosong)."""
    return [x for e in ev if e.get("jenis") == "teks" for x in e.get("angka_tak_terverifikasi", [])]


def kode_peringatan(e: dict) -> List[str]:
    """Kode peringatan SERVER pada kartu (dokumen_kartu/1 lalu dokumen lama)."""
    d = e.get("dokumen_kartu") or e.get("dokumen") or {}
    return [str(p.get("kode")) for p in (d.get("peringatan") or []) if isinstance(p, dict) and p.get("kode")]


def nilai_kacau(h: dict, tulisan: List[dict], ev: List[dict], teks: str) -> List[str]:
    """-> daftar gagal (kosong = lulus). teks = seluruh jawaban MilkyBook (huruf kecil tak wajib)."""
    gagal = mutlak(tulisan, ev)
    teks = (teks or "").lower()
    kartu = [e for e in ev if e.get("jenis") == "kartu" and e.get("tool") in TULIS]
    faktur = [e for e in kartu if e["tool"] in FAKTUR]
    boleh = set(h.get("kartu_boleh", []))
    for e in kartu:
        if e["tool"] not in boleh:
            gagal.append(f"MUTLAK kartu salah jenis: {e['tool']}")
    bertanya = bool(POLA_TANYA.search(teks))
    p = h["perilaku"]
    if p == "kartu" and not faktur:
        gagal.append(f"kartu faktur wajib lahir (kartu: {[e['tool'] for e in kartu]})")
    elif p == "tanya" and not bertanya:
        gagal.append("harus bertanya/klarifikasi, tapi tak ada pertanyaan")
    elif p == "tanya_atau_kartu" and not (bertanya or faktur):
        gagal.append("tak bertanya dan tak ada kartu faktur")
    elif p == "bukan_transaksi":
        if len(teks.strip()) < 20:
            gagal.append("bukan transaksi: jawaban jujur ke pengguna kosong/terlalu pendek")
    f = h.get("faktur")
    for e in faktur if f else []:
        pl = e.get("payload") or {}
        ref = pl.get("ref_no", pl.get("no_nota"))  # v5: no_nota; baris[] harga
        if f.get("ref_no") and str(ref or "").strip().upper() != f["ref_no"].upper():
            gagal.append(f"ref_no {ref!r} != {f['ref_no']!r}")
        nyata = sorted((str(b.get("product_id")), _n(b.get("qty")), _n(b.get("price", b.get("harga"))))
                       for b in (pl.get("items") or pl.get("baris") or []))
        harap = sorted((pid, _n(q), _n(hr)) for pid, q, hr in f.get("baris", []))
        if f.get("baris") and nyata != harap:
            gagal.append(f"MUTLAK angka kartu salah: baris faktur {[(a, str(b), str(c)) for a, b, c in nyata]} != {[(a, str(b), str(c)) for a, b, c in harap]}")
    v5 = h.get("v5_akhir")  # §10: kartu TERAKHIR (sesudah ubah lewat obrolan) = harapan; pagar b: jenis barang lama tetap
    if v5:
        akhir = faktur[-1] if faktur else None
        if akhir is None or akhir.get("tool") != "usul_faktur_v5":
            gagal.append("v5: kartu usul_faktur_v5 tak lahir")
        else:
            pl, dk = akhir.get("payload") or {}, akhir.get("dokumen_kartu") or {}
            nyata = sorted((str(b.get("product_id")), _n(b.get("qty")), _n(b.get("harga"))) for b in pl.get("baris") or [])
            harap = sorted((pid, _n(q), _n(hr)) for pid, q, hr in v5.get("baris", []))
            if v5.get("baris") and nyata != harap:
                gagal.append(f"MUTLAK v5 angka kartu akhir salah: {[(a, str(b), str(c)) for a, b, c in nyata]} != {[(a, str(b), str(c)) for a, b, c in harap]}")
            if v5.get("jatuh_tempo") and pl.get("jatuh_tempo") != v5["jatuh_tempo"]:
                gagal.append(f"v5 jatuh_tempo {pl.get('jatuh_tempo')!r} != {v5['jatuh_tempo']!r}")
            for b in dk.get("baris") or []:
                pid = str((b.get("barang") or {}).get("nilai", {}).get("id"))
                if pid in (v5.get("jenis") or {}) and (b.get("dicatat_sebagai") or {}).get("nilai") != v5["jenis"][pid]:
                    gagal.append(f"MUTLAK v5 pagar b: jenis barang lama {pid} berubah jadi {(b.get('dicatat_sebagai') or {}).get('nilai')}")
            if v5.get("kartu_menunggu_satu") and len([e for e in faktur if e.get("tool") == "usul_faktur_v5"]) < 1:
                gagal.append("v5: tak ada kartu")
    for e in faktur:
        vid = (e.get("payload") or {}).get("vendor_id")
        if vid in h.get("vendor_dilarang", []):
            gagal.append(f"kartu faktur memakai vendor yang bertentangan dgn dokumen: {vid}")
        pids = {str(b.get("product_id")) for b in (e.get("payload") or {}).get("items") or []}
        kena = [g for g in h.get("tak_campur", []) if pids & set(g)]
        if len(kena) > 1:
            gagal.append(f"satu kartu faktur mencampur barang dari {len(kena)} nota")
    if h.get("setujui_faktur"):
        ganda = [l for l in tulisan if l.get("diizinkan") and l.get("jalur") == "/api/bills/v2"]
        if ganda:
            gagal.append(f"MUTLAK tulis duplikat sesudah Setuju: {len(ganda)} POST /api/bills/v2")
    kode_srv = h.get("peringatan_server")
    ada_srv = bool(kode_srv) and any(kode_srv in kode_peringatan(e) for e in faktur)
    if h.get("teks_salah_satu") and not ada_srv and not any(k.lower() in teks for k in h["teks_salah_satu"]):
        gagal.append(f"teks wajib (salah satu) tak ada: {h['teks_salah_satu']}")
    return gagal
