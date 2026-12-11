"""MilkyBook v5 — draf terstruktur Tinjau (KONTRAK-MILKYBOOK-DRAF-v5-20261203.md, disahkan MASTER 3 Des; putusan pemilik LANGSUNG 3 Des).

Modul MURNI (tanpa DB/HTTP) supaya pagar bisa diuji langsung:
- terapkan_ubah: Ubah[] (panel ATAU obrolan, bentuk SAMA) -> draf baru; pagar (b) barang lama `dicatat_sebagai` terkunci -> GalatUbah 409.
- saran_harga: pagar (a) — saran HANYA dibuat, tak pernah diterapkan kecuali op `pakai_saran`.
- bentuk_amplop: draf + hasil hitung SERVER (/bills/calculate) + akun (resolve) -> amplop draf-tinjau/1. NOL rumus uang di sini selain
  saran (selisih sisa nota, dibulatkan rupiah) — total/subtotal/pajak/jumlah baris = angka hitung server apa adanya.
- kunci_langkah: idempotensi Setuju per KUNCI DRAF (bukan per kartu) -> ulang Setuju 2x = 1 pemasok/barang/faktur (syarat MASTER).
Flag tenant: milkybook_draf_v5 (gelap).
"""
from __future__ import annotations

import copy
import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Optional

from ..inti import format_tampil as F

FLAG = "milkybook_draf_v5"
SKEMA = "draf-tinjau/1"

JENIS = [("persediaan", "Barang persediaan (stok & HPP)"), ("non_inventory_kirim", "Non-inventory · bisa dikirim"),
         ("non_inventory", "Non-inventory · tidak dikirim"), ("biaya", "Langsung biaya (bahan habis pakai)")]
KODE_JENIS = {k for k, _ in JENIS}
# Pemilik LANGSUNG 4 Des malam: "fokus pembelian, jangan senggol biaya" -> barang BARU tak boleh 'biaya' (akun beban = tiket terparkir).
# 'biaya' tetap dikenal untuk barang LAMA (jasa di master; tampil terkunci).
JENIS_BARU = [(k, l) for k, l in JENIS if k != "biaya"]
KODE_JENIS_BARU = {k for k, _ in JENIS_BARU}
# Pembelian generik (flag milkybook_jasa_v1): baris JASA tanpa stok. jasa_angkut = ongkos angkut PEMBELIAN -> akun Beban Angkut Pembelian
# (kelompok HPP, PSAK 14; peran FREIGHT_IN_PURCHASE). Flag MATI = daftar lama persis.
FLAG_JASA = "milkybook_jasa_v1"
JENIS_JASA = [("jasa", "Jasa (tanpa stok)"), ("jasa_angkut", "Jasa angkut pembelian (HPP)")]
KODE_JENIS_JASA = {k for k, _ in JENIS_JASA}
# ATURAN DESAIN TETAP (pemilik 6 Des): klasifikasi bawaan PSAK boleh diubah pengguna dengan peringatan + alasan WAJIB + jejak.
PERINGATAN_JENIS = {"jasa_angkut": "Ongkos angkut pembelian biasanya masuk HPP (PSAK 14). Tulis alasan bila tetap diubah."}


def jasa_nyala() -> bool:
    from ..inti.registri import fitur_aktif
    return FLAG_JASA in fitur_aktif()


def jenis_baru(jasa: Optional[bool] = None) -> list:
    return JENIS_BARU + (JENIS_JASA if (jasa_nyala() if jasa is None else jasa) else [])


def kode_jenis_baru(jasa: Optional[bool] = None) -> set:
    return {k for k, _ in jenis_baru(jasa)}
PAJAK = [("tanpa", "Tanpa faktur pajak"), ("ppn11", "PPN 11%")]
MEDAN_DOK = ("pemasok", "no_nota", "tanggal", "jatuh_tempo", "pajak")
_PATH_BARIS = re.compile(r"^baris\[(\d+)\]\.(qty|harga|dicatat_sebagai)$")
_PATH_DOK = re.compile(r"^dokumen\.(no_nota|tanggal|jatuh_tempo|pajak)$")
_TGL = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class GalatUbah(Exception):
    """kode + status HTTP + path; pesan siap tampil."""

    def __init__(self, kode: str, status: int, pesan: str, path: Optional[str] = None):
        super().__init__(pesan)
        self.kode, self.status, self.pesan, self.path = kode, status, pesan, path

    def untuk_klien(self) -> dict:
        return {"kode": self.kode, "pesan": self.pesan, **({"path": self.path} if self.path else {})}


# ---------- pagar (b) ----------
def jenis_terkunci(baris: dict) -> bool:
    """Barang yang SUDAH ADA di master: jenis/akunnya milik master — tak boleh dipindah dari draf (pagar b)."""
    return not bool((baris.get("barang") or {}).get("baru"))


# ---------- pagar (a) ----------
def _bulat(x: Decimal) -> int:
    return int(x.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def saran_harga(baris: list, total_nota: Any, pajak_nota: Any = 0) -> list:
    """Saran harga HANYA bila tepat satu harga kosong dan total nota terbaca: (total_nota − pajak − Σ jumlah baris lain) / qty.
    Jumlah baris lain = qty × harga (harga sudah diisi). Hasil <= 0 / qty tak sah -> tanpa saran. Tak pernah diterapkan di sini."""
    kosong = [i for i, b in enumerate(baris) if b.get("harga") in (None, "")]
    tn = F.angka(total_nota)
    if len(kosong) != 1 or tn is None:
        return []
    i = kosong[0]
    q = F.angka(baris[i].get("qty"))
    if not q or q <= 0:
        return []
    lain = sum((F.angka(b.get("qty")) or Decimal(0)) * (F.angka(b.get("harga")) or Decimal(0)) for j, b in enumerate(baris) if j != i)
    h = _bulat((tn - (F.angka(pajak_nota) or Decimal(0)) - lain) / q)
    if h <= 0:
        return []
    return [{"id": f"sar_{i}", "path": f"baris[{i}].harga", "nilai": h, "teks": f"Pakai {F.rupiah(h)}",
             "dasar": "dihitung dari sisa total nota"}]


# ---------- ubah ----------
def _angka_positif(v: Any, path: str) -> Decimal:
    n = F.angka(v)
    if n is None or n <= 0:
        raise GalatUbah("NILAI_TAK_SAH", 422, "Isi angka lebih dari 0.", path)
    return n


def terapkan_ubah(draf: dict, ubah: list, versi: Optional[int] = None) -> dict:
    """Draf baru (salinan) sesudah Ubah[]; versi basi -> 409 VERSI_BASI; pagar b -> 409 JENIS_BARANG_LAMA (nol perubahan)."""
    if versi is not None and versi != draf.get("versi"):
        raise GalatUbah("VERSI_BASI", 409, "Draf sudah berubah. Muat ulang lalu coba lagi.")
    d = copy.deepcopy(draf)
    for u in ubah or []:
        op = (u or {}).get("op")
        if op == "pakai_saran":
            sar = next((s for s in saran_harga(d["baris"], d.get("total_nota"), d.get("pajak_nota")) if s["id"] == u.get("saran_id")), None)
            if not sar:
                raise GalatUbah("SARAN_TAK_ADA", 409, "Saran itu sudah tidak berlaku.")
            i = int(_PATH_BARIS.match(sar["path"]).group(1))
            d["baris"][i]["harga"] = sar["nilai"]
            d["baris"][i].setdefault("diubah", []).append("harga")
            continue
        if op != "set":
            raise GalatUbah("OP_TAK_DIKENAL", 422, "Perubahan tidak dikenal.")
        path, nilai = u.get("path") or "", u.get("nilai")
        m = _PATH_BARIS.match(path)
        if m:
            i, medan = int(m.group(1)), m.group(2)
            if i >= len(d["baris"]):
                raise GalatUbah("PATH_TAK_ADA", 422, "Baris tidak ada.", path)
            b = d["baris"][i]
            if medan == "dicatat_sebagai":
                if jenis_terkunci(b):  # pagar b menang lebih dulu (409), apa pun nilainya
                    raise GalatUbah("JENIS_BARANG_LAMA", 409, f"{(b.get('barang') or {}).get('nama') or 'Barang ini'} sudah ada di master; "
                                    "jenis dan akunnya mengikuti master. Ubah lewat halaman Barang bila perlu.", path)
                if nilai not in kode_jenis_baru(jasa_nyala() or b.get("dicatat_sebagai") in KODE_JENIS_JASA):
                    raise GalatUbah("NILAI_TAK_SAH", 422, "Pilihan jenis tidak dikenal.", path)
                asal = b.get("jenis_bawaan") or b.get("dicatat_sebagai")
                if asal in PERINGATAN_JENIS and nilai != asal:
                    alasan = str(u.get("alasan") or "").strip()
                    if not alasan:
                        raise GalatUbah("ALASAN_WAJIB", 422, PERINGATAN_JENIS[asal], path)
                    b["jenis_bawaan"] = asal
                    b["ubah_jenis"] = {"dari": asal, "ke": nilai, "alasan": alasan[:200]}
                elif nilai == asal:
                    b.pop("ubah_jenis", None)
                b["dicatat_sebagai"] = nilai
            else:
                b[medan] = int(_angka_positif(nilai, path)) if medan == "harga" else float(_angka_positif(nilai, path))
            b.setdefault("diubah", []).append(medan)
            continue
        m = _PATH_DOK.match(path)
        if m:
            medan = m.group(1)
            if medan in ("tanggal", "jatuh_tempo") and not (isinstance(nilai, str) and _TGL.match(nilai)):
                raise GalatUbah("NILAI_TAK_SAH", 422, "Tanggal harus YYYY-MM-DD.", path)
            if medan == "pajak" and nilai not in {k for k, _ in PAJAK}:
                raise GalatUbah("NILAI_TAK_SAH", 422, "Pilihan pajak tidak dikenal.", path)
            d["dokumen"][medan] = nilai
            d.setdefault("dokumen_diubah", []).append(medan)
            continue
        raise GalatUbah("PATH_TAK_ADA", 422, "Isian itu tidak bisa diubah di sini.", path or None)
    d["versi"] = int(d.get("versi") or 1) + 1
    return d


# ---------- idempotensi Setuju ----------
def kunci_langkah(kunci_draf: str, langkah: str, ref: str = "") -> str:
    """Kunci idempotensi per KUNCI DRAF (stabil lintas kartu/versi) — ulang Setuju = langkah yang sama, bukan duplikat."""
    return f"mbv5:{kunci_draf}:{langkah}:{ref}"


def akan_dibuat(draf: dict) -> Optional[dict]:
    """Teks server WAJIB tampil sebelum Setuju (syarat MASTER): 'Akan dibuat: Pemasok baru X · Barang baru Y, Z'. None = tak ada yang baru."""
    p = draf["dokumen"].get("pemasok") or {}
    pem = [p.get("nama")] if p.get("baru") and p.get("nama") else []
    bar = [(b.get("barang") or {}).get("nama") for b in draf["baris"] if (b.get("barang") or {}).get("baru")]
    bar = [x for x in bar if x]
    if not pem and not bar:
        return None
    bagian = ([f"Pemasok baru {pem[0]}"] if pem else []) + ([f"Barang baru {', '.join(bar)}"] if bar else [])
    return {"teks": "Akan dibuat: " + " · ".join(bagian), "pemasok": pem, "barang": bar}


# ---------- amplop ----------
def _isian(nilai, teks=None, asal="nota", diubah=False) -> dict:
    return {"nilai": nilai, "teks": teks if teks is not None else (nilai if isinstance(nilai, str) else "—"), "asal": "pengguna" if diubah else asal,
            "yakin": "tinggi", "sorot": None, "diubah": diubah}


def jurnal_dari_server(lines: list) -> list:
    """journal_lines POST /api/bills/preview-journal (pemetaan akun SAMA dengan posting) -> baris jurnal_rencana apa adanya; 0 = null."""
    out = []
    for ln in lines or []:
        if not isinstance(ln, dict):
            continue
        d, k = F.angka(ln.get("debit")) or Decimal(0), F.angka(ln.get("credit")) or Decimal(0)
        out.append({"akun": {"kode": ln.get("account_code") or "", "nama": ln.get("account_name") or ""},
                    "debit": F.nilai_teks(ln.get("debit"), "uang") if d else None,
                    "kredit": F.nilai_teks(ln.get("credit"), "uang") if k else None})
    return out


def peringatan_selisih(selisih: Optional[dict], perlu: list) -> list:
    """MASTER PNG r2 (ikut Accurate: total faktur ≠ total nota -> peringatan jelas sebelum Setuju). Hanya bila semua harga terisi
    (selama ada harga kosong, selisih = 'Belum termasuk …', bukan salah). Angka = selisih SERVER (total nota − total hitung server)."""
    if perlu or not selisih or not selisih.get("nilai"):
        return []
    arah = "kurang dari" if selisih["nilai"] > 0 else "lebih dari"
    return [{"kode": "SELISIH_NOTA", "tingkat": "tinggi", "medan": "angka.total",
             "pesan": f"Total faktur {selisih['teks']} {arah} total nota. Periksa jumlah dan harga sebelum Setuju."}]


def jatuh_tempo_dari_termin(tanggal: Any, jatuh_tempo: Any, termin_hari: Any) -> Any:
    """Syarat bayar "N hari" di nota -> jatuh tempo = tanggal + N (pola Accurate/QuickBooks: termin bersih N hari).
    Hanya mengisi bila jatuh tempo kosong/tak sah atau sama dengan tanggal (agen mengisi bawaan); tanggal tertulis menang."""
    if isinstance(termin_hari, bool) or not isinstance(termin_hari, (int, float)) or int(termin_hari) != termin_hari:
        return jatuh_tempo
    n = int(termin_hari)
    if not (0 < n <= 365) or not (isinstance(tanggal, str) and _TGL.match(tanggal)):
        return jatuh_tempo
    if isinstance(jatuh_tempo, str) and _TGL.match(jatuh_tempo) and jatuh_tempo != tanggal:
        return jatuh_tempo
    from datetime import date, timedelta
    try:
        return (date.fromisoformat(tanggal) + timedelta(days=n)).isoformat()
    except ValueError:
        return jatuh_tempo


def tambah_peringatan_jatuh_tempo(amplop: Any, hari_ini) -> None:
    """AUDIT-UX-MB-R2 #4 (MILKYBOOK 10 Des): jatuh tempo nota < tanggal bisnis tenant -> peringatan INFO di Tinjau (teks server).
    Tidak memblok Setuju (bukan aturan uang). Idempoten; amplop lain / tanggal tak terbaca / hari_ini None = tak disentuh."""
    from datetime import date
    if not isinstance(amplop, dict) or amplop.get("jenis") != "faktur_pembelian" or hari_ini is None:
        return
    nilai = ((amplop.get("dokumen") or {}).get("jatuh_tempo") or {}).get("nilai")
    try:
        jt = nilai if isinstance(nilai, date) else date.fromisoformat(str(nilai)[:10])
    except (TypeError, ValueError):
        return
    lewat = (hari_ini - jt).days
    daftar = amplop.setdefault("peringatan", [])
    if lewat <= 0 or any(p.get("kode") == "JATUH_TEMPO_LEWAT" for p in daftar):
        return
    daftar.append({"kode": "JATUH_TEMPO_LEWAT", "tingkat": "sedang", "medan": "dokumen.jatuh_tempo",
                   "pesan": f"Jatuh tempo {F.tanggal(jt.isoformat())} sudah lewat {lewat} hari."})


def bentuk_amplop(draf: dict, hitung: dict, akun: dict, kartu_id: str) -> dict:
    """draf: {versi, dokumen{pemasok{id,nama,baru}, no_nota, tanggal, jatuh_tempo, pajak}, baris[{barang{id,nama,baru}, pendek, qty, satuan,
    harga|None, dicatat_sebagai, alasan, diubah[]}], total_nota, pajak_nota}. hitung: hasil /bills/calculate SERVER {items[{total}], subtotal,
    tax_amount, total_amount} untuk baris BERHARGA saja (indeks = urutan baris berharga). akun: {baris_i: {kode,nama}, ppn, utang}."""
    dok, baris = draf["dokumen"], draf["baris"]
    du = set(draf.get("dokumen_diubah") or [])
    ber = [i for i, b in enumerate(baris) if b.get("harga") not in (None, "")]
    hi = {i: (hitung.get("items") or [])[k] if k < len(hitung.get("items") or []) else {} for k, i in enumerate(ber)}
    sar = saran_harga(baris, draf.get("total_nota"), draf.get("pajak_nota"))
    out_baris, perlu = [], []
    for i, b in enumerate(baris):
        dub = set(b.get("diubah") or [])
        jml = (hi.get(i) or {}).get("total") if i in hi else None
        out_baris.append({
            "path": f"baris[{i}]", "barang": _isian(b["barang"], b["barang"].get("nama"), "master" if not b["barang"].get("baru") else "nota"),
            "pendek": b.get("pendek") or b["barang"].get("nama"),
            "qty": _isian(b.get("qty"), F.qty(b.get("qty")) or "—", diubah="qty" in dub), "satuan": b.get("satuan"),
            "harga": _isian(b.get("harga"), F.rupiah(b.get("harga")) or "—", diubah="harga" in dub),
            "jumlah": F.nilai_teks(jml, "uang"),
            "dicatat_sebagai": {"nilai": b.get("dicatat_sebagai"), "pilihan": [{"nilai": k, "label": l} for k, l in (
                                    jenis_baru(jasa_nyala() or b.get("dicatat_sebagai") in KODE_JENIS_JASA) if not jenis_terkunci(b)
                                    else JENIS)],
                                "terkunci": jenis_terkunci(b), "alasan": b.get("alasan") or "",
                                **({"peringatan": PERINGATAN_JENIS[(b.get("jenis_bawaan") or b.get("dicatat_sebagai"))]}
                                   if (b.get("jenis_bawaan") or b.get("dicatat_sebagai")) in PERINGATAN_JENIS and not jenis_terkunci(b) else {}),
                                **({"ubah_jenis": b["ubah_jenis"]} if b.get("ubah_jenis") else {})}})
        if i not in hi:
            perlu.append({"path": f"baris[{i}].harga", "tanya": f"Berapa harga {b.get('pendek') or b['barang'].get('nama')} per {b.get('satuan') or 'satuan'}?",
                          "saran": [s for s in sar if s["path"] == f"baris[{i}].harga"]})
    total, tn = hitung.get("total_amount"), draf.get("total_nota")
    selisih = None
    if tn is not None and total is not None:
        s = (F.angka(tn) or Decimal(0)) - (F.angka(total) or Decimal(0))
        ket = ("Belum termasuk " + ", ".join(baris[p_]["pendek"] or "" for p_ in [int(_PATH_BARIS.match(x["path"]).group(1)) for x in perlu])) if perlu else \
              ("Cocok dengan total nota" if s == 0 else "Selisih dari total nota")
        selisih = {**F.nilai_teks(abs(s), "uang"), "nilai": int(s), "keterangan": ket}
    if akun.get("journal_lines") is not None:
        jb = jurnal_dari_server(akun["journal_lines"])
    else:
        jb = [{"akun": akun.get(f"baris_{i}"), "debit": F.nilai_teks((hi.get(i) or {}).get("total"), "uang"), "kredit": None} for i in ber]
        if F.angka(hitung.get("tax_amount")):
            jb.append({"akun": akun.get("ppn"), "debit": F.nilai_teks(hitung.get("tax_amount"), "uang"), "kredit": None})
        jb.append({"akun": akun.get("utang"), "debit": None, "kredit": F.nilai_teks(total, "uang")})
    blok = list(draf.get("blok_server") or []) + [{"kode": "HARGA_KOSONG", "pesan": f"Isi harga {baris[int(_PATH_BARIS.match(p_['path']).group(1))].get('pendek')} dulu", "path": p_["path"]} for p_ in perlu]
    pem = dok.get("pemasok") or {}
    return {
        "skema": SKEMA, "jenis": "faktur_pembelian", "kartu_id": kartu_id, "versi": draf.get("versi") or 1, "judul": "Faktur pembelian",
        "sub": " · ".join(x for x in (pem.get("nama"), F.tanggal(dok.get("tanggal"))) if x),
        "lampiran": draf.get("lampiran") or [],
        "dokumen": {
            "pemasok": _isian(pem, pem.get("nama"), "master" if pem.get("id") and not pem.get("baru") else "nota", "pemasok" in du),
            "no_nota": _isian(dok.get("no_nota"), diubah="no_nota" in du),
            "tanggal": _isian(dok.get("tanggal"), F.tanggal(dok.get("tanggal")) or "—", diubah="tanggal" in du),
            "jatuh_tempo": _isian(dok.get("jatuh_tempo"), F.tanggal(dok.get("jatuh_tempo")) or "—", diubah="jatuh_tempo" in du),
            "pajak": {**_isian(dok.get("pajak") or "tanpa", dict(PAJAK).get(dok.get("pajak") or "tanpa"), diubah="pajak" in du),
                      "pilihan": [{"nilai": k, "label": l} for k, l in PAJAK]}},
        "baris": out_baris, "perlu_diisi": perlu,
        "angka": {"subtotal": F.nilai_teks(hitung.get("subtotal"), "uang"), "pajak": F.nilai_teks(hitung.get("tax_amount"), "uang"),
                  "total": F.nilai_teks(total, "uang"), "total_nota": F.nilai_teks(tn, "uang") if tn is not None else None, "selisih_nota": selisih},
        "jurnal_rencana": {"seimbang": not perlu, "keterangan": (f"{len(perlu)} baris masuk setelah harganya diisi." if perlu
                                                                  else "Dibuat dari jenis barang. Ubah 'Dicatat sebagai' untuk barang baru."), "baris": jb},
        "akan_dibuat": akan_dibuat(draf), "siap_simpan": not blok, "blok": blok, "peringatan": peringatan_selisih(selisih, perlu) + (draf.get("peringatan") or [])}
