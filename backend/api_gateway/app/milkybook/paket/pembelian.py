"""Paket Milkybook: catat Faktur Pembelian DRAF dari dokumen vendor (unit milkybook-pembelian, putusan pemilik LANGSUNG 30 Nov 2026).

- Dokumen (nota/faktur vendor) dibaca MODEL dari blok lampiran pesan pengguna; hasil baca = USULAN, bukan angka buku.
- Penentu uang = /api/bills yang SAMA dengan FE: PREVIEW POST /api/bills/calculate (tagihan_rencana.hitung) lalu
  WRITE POST /api/bills/v2 (idem_buat, Law 14). Paket ini NOL rumus: setiap angka di Tinjau dari pratinjau server.
- Hanya DRAF: skema `status` enum ["draft"] + penjaga `periksa_payload` (nol jurnal/stok; posting = unit lain).
- Faktur memakai vendor_id & product_id yang SUDAH ADA; `vendor_name` tidak ada di skema supaya auto-create vendor di
  /bills/v2 tak pernah terpicu. Vendor/barang baru = kartu Tinjau SENDIRI lebih dulu (buat_vendor di sini, buat_barang
  paket penawaran; penentu = form Vendor/Barang: pratinjau + idempotensi). Faktur tak lahir sebelum keduanya sukses
  (penjaga dokumen_pembelian membaca vendor & barang dari master; tak ada = tanpa kartu). Gold reference, pemilik 30 Nov.
- Nota asli dilampirkan ke faktur sesudah Setuju (lampiran_ke -> POST /api/bills/{id}/attachments, rute FE yang sama).
- Tinjau memuat vendor + rincian baris yang DICOCOKKAN (nama + kode dari master, bukan dari model) (koreksi MASTER 30 Nov).
- Flag tenant `milkybook_pembelian_v1`: absen = rute tulis paket ini tak diizinkan (router/pasang membungkus izin).
"""
from __future__ import annotations

import os
from typing import Optional

from ..inti.registri import Kelas, Paket, Tool
from .penawaran import ID, TGL, N, S, _obj, _objek_kata

FLAG = "milkybook_pembelian_v1"
RUTE_FLAG = {("POST", "/api/bills/calculate"), ("POST", "/api/bills/v2"),
             ("POST", "/api/vendors/preview"), ("POST", "/api/vendors")}  # ditolak bila flag tenant absen
MAKS_BARIS = 50

_BARIS = _obj({
    "product_id": ID,
    "product_name": S("Nama barang PERSIS seperti di master (hasil cari_barang)"),
    "qty": N("Jumlah, > 0"),
    "unit": S("Satuan, mis. pcs"),
    "price": N("Harga satuan rupiah sesuai dokumen vendor"),
    "discount_percent": N("Diskon baris persen 0-100, bila tertulis di dokumen"),
    "tax_code_id": S("Id kode pajak MASUKAN dari opsi_pajak direction=input; kosongkan bila tanpa pajak"),
    "tax_rate": N("Tarif pajak persen dari opsi_pajak; 0 = tanpa pajak"),
}, ["product_id", "product_name", "qty", "price"])

SKEMA_DRAF = _obj({
    "vendor_id": ID,
    "ref_no": S("Nomor faktur/nota dari vendor (tertulis di dokumen)"),
    "issue_date": TGL,
    "due_date": TGL,
    "tax_inclusive": {"type": "boolean", "description": "true bila harga di dokumen sudah termasuk pajak"},
    "notes": S("Catatan singkat, mis. nama berkas sumber"),
    "status": {"type": "string", "enum": ["draft"], "description": "Selalu draft"},
    "items": {"type": "array", "items": _BARIS},
    "lampiran_ids": {"type": "array", "items": {"type": "string"},
                     "description": "Id dokumen sumber faktur INI saja (dari [lampiran_id: ...] di pesan). Satu faktur per dokumen."},
}, ["vendor_id", "due_date", "status", "items"])


def periksa_payload(p: dict) -> Optional[str]:
    """Penjaga paket (sebelum pratinjau): None = sah; teks = alasan tolak ke model. Kunci: hanya DRAF, vendor & barang master."""
    if p.get("status") != "draft":
        return "Hanya draf yang boleh dibuat (status harus 'draft')."
    if p.get("vendor_name") or not p.get("vendor_id"):
        return "Vendor wajib dari master (vendor_id hasil cari_vendor). Vendor baru: usulkan buat_vendor dulu."
    items = p.get("items") or []
    if not items:
        return "Minimal satu baris barang."
    if len(items) > MAKS_BARIS:
        return f"Maksimal {MAKS_BARIS} baris per faktur."
    if any(not it.get("product_id") for it in items):
        return "Setiap baris wajib barang dari master (product_id hasil cari_barang). Barang baru: usulkan buat_barang dulu."
    return None


def _data(isi):
    return isi.get("data", isi) if isinstance(isi, dict) else {}


async def dokumen_pembelian(payload: dict, pratinjau: dict, pelaksana) -> tuple:
    """(dokumen, masalah). Angka dari pratinjau /calculate apa adanya; nama+kode vendor/barang dari master (GET).
    masalah != None = kartu TIDAK lahir (vendor/barang tak terbaca di tenant ini)."""
    d = _data(pratinjau)
    jv = await pelaksana.kirim("GET", f"/api/vendors/{payload['vendor_id']}")
    v = _data(jv.isi)
    if jv.status >= 400 or not isinstance(v, dict) or not v.get("name"):
        return None, "Vendor tidak ditemukan di data usaha ini."
    baris, cache = [], {}
    hitung = d.get("items") or []
    for i, it in enumerate(payload.get("items") or []):
        pid = it["product_id"]
        if pid not in cache:
            jb = await pelaksana.kirim("GET", f"/api/items/{pid}")
            cache[pid] = (jb.status, _data(jb.isi))
        st, m = cache[pid]
        nama = (m or {}).get("name") or (m or {}).get("nama_produk") if isinstance(m, dict) else None
        if st >= 400 or not nama:
            return None, f"Barang baris {i + 1} tidak ditemukan di data usaha ini."
        h = hitung[i] if i < len(hitung) else {}
        baris.append({"nama": nama, "kode": m.get("item_code") or m.get("sku") or None,
                      "qty": h.get("qty"), "satuan": it.get("unit"), "harga": h.get("price"),
                      "subtotal": h.get("total") if h.get("total") is not None else h.get("subtotal")})
    peringatan = [p for p in (d.get("peringatan") or []) if isinstance(p, dict)]
    dup = await _cek_duplikat(payload, pelaksana)
    if dup:
        peringatan.append(dup)
    return {"vendor": {"nama": v.get("name"), "kode": v.get("code")}, "ref_no": payload.get("ref_no"),
            "issue_date": payload.get("issue_date"), "due_date": payload.get("due_date"), "baris": baris,
            "subtotal": d.get("subtotal"), "diskon": d.get("discount_amount"), "pajak": d.get("tax_amount"),
            "total": d.get("total_amount", d.get("grand_total")), "peringatan": peringatan}, None


def amplop_pembelian(dok: dict, lampiran: list) -> dict:
    """R1 "dokumen-kartu/1" untuk Faktur Pembelian draf: KOLOM dari server, tiap angka {nilai, teks} (teks = format server),
    peringatan[] apa adanya. Dibentuk dari `dokumen` (nama master + angka /bills/calculate) — tak ada angka baru."""
    from ..inti import format_tampil as F
    kolom = [{"kunci": "barang", "label": "Barang", "jenis": "teks"}, {"kunci": "qty", "label": "Qty", "jenis": "qty"},
             {"kunci": "harga", "label": "Harga", "jenis": "uang"}, {"kunci": "subtotal", "label": "Subtotal", "jenis": "uang"}]
    baris = []
    for b in dok.get("baris") or []:
        q = F.nilai_teks(b.get("qty"), "qty")
        if b.get("satuan") and q["teks"] != "—":
            q["teks"] = f"{q['teks']} {b['satuan']}"
        baris.append({"barang": {"nilai": b.get("nama"), "teks": b.get("nama") or "—", "kode": b.get("kode")},
                      "qty": q, "harga": F.nilai_teks(b.get("harga"), "uang"), "subtotal": F.nilai_teks(b.get("subtotal"), "uang")})
    v = dok.get("vendor") or {}
    ref = [{"label": "No. nota", "teks": dok["ref_no"]}] if dok.get("ref_no") else []
    tanggal = [{"label": lbl, "teks": F.tanggal(dok.get(k)) or str(dok.get(k))} for lbl, k in (("Tanggal", "issue_date"), ("Jatuh tempo", "due_date"))
               if dok.get(k)]
    ringkasan = [{"label": lbl, **F.nilai_teks(dok.get(k), "uang")} for lbl, k in (("Subtotal", "subtotal"), ("Diskon", "diskon"), ("Pajak", "pajak"))]
    peringatan = [{"medan": p.get("medan"), "pesan": p.get("pesan") or p.get("message") or "", "tingkat": p.get("tingkat") or "info",
                   **({"kode": p["kode"]} if p.get("kode") else {})} for p in (dok.get("peringatan") or []) if isinstance(p, dict)]
    return {"skema": "dokumen-kartu/1", "jenis": "faktur_pembelian", "judul": "Faktur Pembelian draf",
            "pihak": {"label": "Vendor", "nama": v.get("nama"), "kode": v.get("kode")}, "ref": ref, "tanggal": tanggal,
            "kolom": kolom, "baris": baris, "ringkasan": ringkasan, "total": F.nilai_teks(dok.get("total"), "uang"),
            "lampiran": {"jumlah": len(lampiran or [])}, "peringatan": peringatan}


# BUG-492/493 (pemilik LANGSUNG 2 Des): nota ganda di jalur MilkyBook = TOLAK, NOL tulis (ikut Accurate "nomor faktur pemasok sudah dipakai").
# Kunci = tenant + vendor_id + ref_no ternormalisasi; batal = STATUS_VOID yang ada (routers/sales_order_lampiran.py); draf & posted DIHITUNG.
from ...routers.sales_order_lampiran import STATUS_VOID  # noqa: E402

_BATAL = frozenset(STATUS_VOID) | {"batal"}


def norm_ref(x) -> str:
    return " ".join(str(x or "").split()).casefold()


def kunci_tulis_faktur(payload: dict) -> Optional[str]:
    ref = norm_ref(payload.get("ref_no"))
    return f"bill-ref:{payload.get('vendor_id')}:{ref}" if ref and payload.get("vendor_id") else None


async def _tagihan_ref_sama(payload: dict, pelaksana):
    """-> (daftar tagihan TAK batal dgn vendor & ref_no sama, status baca). Status >= 400 / galat = (None, status)."""
    ref = (payload.get("ref_no") or "").strip()
    jb = await pelaksana.kirim("GET", "/api/bills", query={"vendor_id": payload["vendor_id"], "search": ref, "limit": 50})
    if jb.status >= 400:
        return None, jb.status
    isi = jb.isi if isinstance(jb.isi, dict) else {}
    daftar = isi.get("items") or _data(isi).get("items") or []
    return [b for b in daftar if isinstance(b, dict) and norm_ref(b.get("ref_no")) == norm_ref(ref)
            and str(b.get("vendor_id") or payload["vendor_id"]) == str(payload["vendor_id"])
            and str(b.get("status") or "").lower() not in _BATAL], jb.status


def daftar_nomor(sama: list, batas: int = 3) -> str:
    """Nomor dokumen yang sama, maks `batas` ditulis; sisanya 'dan N lainnya' (nit BUG-492/493: dulu terpotong diam-diam di 3)."""
    nomor = [str(b.get("invoice_number") or b.get("id")) for b in sama]
    teks = ", ".join(nomor[:batas])
    return f"{teks} dan {len(nomor) - batas} lainnya" if len(nomor) > batas else teks


async def cek_tulis_faktur(payload: dict, pelaksana) -> Optional[dict]:
    """Pagar SETUJU (di bawah kunci_tulis_faktur): nota ganda = blok; baca gagal = blok (fail-closed, uang). ref kosong = lolos."""
    if not norm_ref(payload.get("ref_no")) or not payload.get("vendor_id"):
        return None
    try:
        sama, st = await _tagihan_ref_sama(payload, pelaksana)
    except Exception:  # noqa: BLE001
        sama, st = None, None
    if sama is None:
        return {"kode": "duplikat_tak_terperiksa", "pesan": "Nota ganda tidak bisa diperiksa sekarang; faktur tidak dibuat. Coba Setuju lagi."}
    if not sama:
        return None
    nomor = daftar_nomor(sama)
    return {"kode": "DUPLIKAT_REF_VENDOR",
            "pesan": f"Nomor faktur vendor {payload.get('ref_no')} sudah dipakai di {nomor} untuk vendor ini. Faktur tidak dibuat."}


async def _cek_duplikat(payload: dict, pelaksana) -> Optional[dict]:
    """BUG-491 (ikut Accurate: PERINGATAN, tak memblok): vendor yang sama + nomor faktur vendor (ref_no) sama persis (abaikan huruf
    besar/spasi) pada tagihan yang tidak batal -> peringatan tingkat tinggi di kartu. Baca gagal/tanpa izin = tanpa peringatan."""
    ref = (payload.get("ref_no") or "").strip()
    if not ref:
        return None
    try:
        sama, _st = await _tagihan_ref_sama(payload, pelaksana)
    except Exception:  # noqa: BLE001
        return None
    if not sama:
        return None
    nomor = daftar_nomor(sama)
    return {"kode": "DUPLIKAT_REF_VENDOR", "medan": "ref_no", "tingkat": "tinggi",
            "pesan": f"Nomor faktur vendor {ref} sudah tercatat untuk vendor ini: {nomor}. Pastikan bukan faktur ganda."}


SKEMA_VENDOR = _obj({
    "name": S("Nama vendor seperti di kop/cap dokumen"),
    "vendor_type": {"type": "string", "enum": ["BADAN", "ORANG_PRIBADI"], "description": "BADAN = perusahaan (PT/CV/UD/toko)"},
    "contact_person": S(), "phone": S("Telepon seperti tertulis di dokumen"), "email": S(), "address": S(), "city": S(),
    "tax_id": S("NPWP bila tertulis"),
    "payment_terms_days": {"type": "integer", "description": "Syarat bayar (hari) bila tertulis; kosongkan untuk bawaan"},
}, ["name"])


def lampiran_ke_faktur(hasil) -> Optional[str]:
    """Jalur lampiran bill dari respons POST /api/bills/v2 (id di atas atau di dalam data)."""
    if not isinstance(hasil, dict):
        return None
    data = hasil.get("data") if isinstance(hasil.get("data"), dict) else {}
    bid = str(data.get("id") or data.get("bill_id") or hasil.get("id") or "")
    import re
    return f"/api/bills/{bid}/attachments" if re.fullmatch(r"[0-9a-fA-F-]{36}", bid) else None


def _objek_tulis(m, j):
    isi = (j or {}).get("isi") or {}
    return (isi.get("data") or {}).get("invoice_number") if isinstance(isi.get("data"), dict) else isi.get("invoice_number")


TOOLS = [
    Tool("cari_vendor", Kelas.READ, "Cari vendor (pemasok) menurut nama/kode/kontak. Wajib sebelum membuat faktur pembelian.",
         _obj({"search": S("Kata kunci (nama di kop/cap dokumen)"), "limit": {"type": "integer"}}, ["search"]),
         "GET", "/api/vendors", objek=_objek_kata("search")),
    Tool("pratinjau_faktur_pembelian", Kelas.PREVIEW, "Pratinjau angka faktur pembelian dari server (tanpa menyimpan).",
         SKEMA_DRAF, "POST", "/api/bills/calculate", tampil_ke_model=False),
    Tool("buat_faktur_pembelian_draf", Kelas.WRITE,
         "Usulkan Faktur Pembelian DRAF (nol jurnal/stok) dari dokumen vendor. Muncul kartu Tinjau; tersimpan hanya bila pengguna Setuju.",
         SKEMA_DRAF, "POST", "/api/bills/v2", pratinjau="pratinjau_faktur_pembelian",
         halaman="/pembelian/faktur", judul_kartu="Faktur Pembelian draf",
         periksa=periksa_payload, dokumen_pratinjau=dokumen_pembelian, lampiran_ke=lampiran_ke_faktur, objek=_objek_tulis,
         amplop=amplop_pembelian, kunci_tulis=kunci_tulis_faktur, cek_tulis=cek_tulis_faktur),
    Tool("pratinjau_vendor_baru", Kelas.PREVIEW, "Pratinjau vendor baru dari server (tanpa menyimpan).",
         SKEMA_VENDOR, "POST", "/api/vendors/preview", tampil_ke_model=False),
    Tool("buat_vendor", Kelas.WRITE, "Usulkan vendor baru (tanpa saldo awal) dari data di dokumen. Kartu Tinjau; tersimpan sesudah Setuju.",
         SKEMA_VENDOR, "POST", "/api/vendors", pratinjau="pratinjau_vendor_baru",
         halaman="/kontak/vendor", judul_kartu="Buat vendor", objek=_objek_kata("name"),
         tak_didukung=((r"saldo\s+(hutang\s+|utang\s+)?awal|opening\s+balance", "Saldo awal hutang TIDAK ikut dicatat. Isi di halaman Vendor setelah vendor tersimpan."),)),
]

_BERKAS_PENGETAHUAN = os.path.join(os.path.dirname(__file__), "..", "pengetahuan", "pembelian.md")


TERIMA_BERKAS = {"teks_bawaan": "Catat pembelian dari dokumen ini.",
                 "aksi": {"id": "fbeli", "judul": "Catat faktur pembelian"},
                 "rute_izin": ("POST", "/api/bills/v2")}


def paket() -> Paket:
    with open(_BERKAS_PENGETAHUAN, encoding="utf-8") as f:
        return Paket("pembelian", TOOLS, f.read(), flag=FLAG, rute_flag=frozenset(RUTE_FLAG), terima_berkas=TERIMA_BERKAS, jenis_berkas=frozenset({"nota_pembelian_barang"}),
                     izin_modul=("purchase_invoice", "C"))
