"""B4 Biaya Berulang (flag gelap biaya_berulang_v1; migrasi V539; pola C5 Transaksi Berulang K&B / Accurate Recurring). Templat = jadwal + rujukan ke SATU Biaya sumber.
Sistem MENGINGATKAN (/due); pengguna memproses (/generate) -> DRAF Biaya baru lewat penulis Salin (BS.permintaan) + create_expense yang SAMA (tanpa jurnal, tanpa
efek saldo sampai pengguna menerbitkan). Tanpa penjadwal, tanpa posting diam-diam. Klik ganda: `tanggal_jadwal` harus == next_date; dan kunci idempotensi
RECUR-EXP:{templat}:{tanggal} membuat create_expense memutar ulang draf yang sama, jadi paling banyak SATU draf per jadwal. Jadwal: logika SAMA dgn kasbank_berulang."""
from .galat_berkode import GalatBerkode
from .kasbank_berulang import berikut_sesudah, frekuensi_text, periksa_jadwal, status_sesudah, tanggal_ke  # noqa: F401  (dipakai router)

FLAG = "biaya_berulang_v1"
TABEL = "recurring_expense_templates"
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
SQL_TABEL = f"SELECT to_regclass('public.{TABEL}') IS NOT NULL"
KOLOM = ("id, nama, source_expense_id, frequency, interval_count, start_date, end_date, next_date, last_date, last_expense_id, status, jumlah_dibuat, created_at")
SQL_KUNCI = "SELECT pg_advisory_xact_lock(hashtext($1))"
SQL_BACA_KUNCI = f"SELECT * FROM {TABEL} WHERE id = $1 AND tenant_id = $2 FOR UPDATE"
SQL_MAJU = (f"UPDATE {TABEL} SET jumlah_dibuat = jumlah_dibuat + 1, last_date = $3, last_expense_id = $4, next_date = $5, status = $6, updated_at = NOW() "
            "WHERE id = $1 AND tenant_id = $2")
SQL_SUMBER = "SELECT id, expense_number, expense_date, total_amount, status, vendor_name, account_name, is_itemized, notes FROM expenses WHERE tenant_id = $1 AND id = ANY($2::uuid[])"

PESAN = {
    "BIAYA_BERULANG_NONAKTIF": "Biaya berulang belum diaktifkan untuk usaha ini.",
    "BIAYA_BERULANG_TABEL_BELUM_ADA": "Fitur biaya berulang sedang disiapkan di server; coba lagi nanti.",
    "BIAYA_BERULANG_TIDAK_DITEMUKAN": "Jadwal biaya berulang tidak ditemukan.",
    "BIAYA_BERULANG_TIDAK_AKTIF": "Jadwal ini tidak aktif (dijeda atau sudah selesai).",
    "BIAYA_BERULANG_SUDAH_DIBUAT": "Jadwal ini sudah diproses (kemungkinan terklik dua kali). Muat ulang daftar.",
    "BIAYA_BERULANG_SUMBER_TIDAK_ADA": "Biaya sumber tidak ditemukan.",
    "BIAYA_BERULANG_SUMBER_TIDAK_SAH": "Biaya sumber tidak lengkap untuk diulang. Buat jadwal dari biaya lain.",
}


def galat(kode: str, status: int) -> GalatBerkode:
    return GalatBerkode(status, kode, PESAN[kode])


async def siap(conn, tid: str) -> None:
    """Pagar pertama SEMUA rute. Flag mati -> tabel TAK disentuh; flag nyala tanpa tabel -> 503 berkode."""
    if (await conn.fetchval(SQL_FLAG, tid, FLAG)) is not True:
        raise galat("BIAYA_BERULANG_NONAKTIF", 403)
    if (await conn.fetchval(SQL_TABEL)) is not True:
        raise galat("BIAYA_BERULANG_TABEL_BELUM_ADA", 503)


def baris(r) -> dict:
    return {"id": str(r["id"]), "nama": r["nama"], "source_expense_id": str(r["source_expense_id"]), "frequency": r["frequency"],
            "interval_count": r["interval_count"], "frekuensi_text": frekuensi_text(r["frequency"], r["interval_count"]),
            "start_date": r["start_date"].isoformat(), "end_date": r["end_date"].isoformat() if r["end_date"] else None,
            "next_date": r["next_date"].isoformat() if r["next_date"] else None, "last_date": r["last_date"].isoformat() if r["last_date"] else None,
            "last_expense_id": str(r["last_expense_id"]) if r["last_expense_id"] else None, "status": r["status"], "jumlah_dibuat": r["jumlah_dibuat"]}


async def perkaya(conn, tid: str, rows: list) -> list:
    """+ ringkasan Biaya sumber (nomor, vendor, akun, jumlah) supaya FE tak menebak; sumber hilang -> medan None."""
    from .teks_galat import angka_laporan
    data = [baris(r) for r in rows]
    ids = list({d["source_expense_id"] for d in data})
    sumber = {str(s["id"]): s for s in await conn.fetch(SQL_SUMBER, tid, ids)} if ids else {}
    for d in data:
        s = sumber.get(d["source_expense_id"])
        d["source_expense_number"] = s["expense_number"] if s else None
        d["vendor_name"] = s["vendor_name"] if s else None
        d["account_name"] = (s["account_name"] or ("Beberapa akun" if s["is_itemized"] else None)) if s else None
        d["amount"] = int(s["total_amount"] or 0) if s else None
        d["amount_text"] = angka_laporan(int(s["total_amount"] or 0), 0) if s else None
    return data
