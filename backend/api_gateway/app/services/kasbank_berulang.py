"""C5 transaksi berulang Kas & Bank (4 Des 2026; rancangan disetujui MASTER; GO migrasi pemilik LANGSUNG 4 Des; pola Accurate/QBO).
Accurate "Transaksi Berulang" / QBO Recurring (tipe Reminder + Unscheduled): templat Uang Masuk/Keluar + jadwal; sistem MENGINGATKAN
(/due), pengguna memproses (/generate). TANPA penjadwal, TANPA posting diam-diam, TANPA draf bank_transactions (draf tanpa jurnal merusak
saldo). Satu eksekusi = penulis Uang Masuk/Keluar yang SAMA (KT.rencana_tx_manual + KT.tulis_tx_manual: semua pagar dievaluasi SAAT ITU, atas
nama pengguna yang menekan) + kunci penasihat per templat. Klik ganda: pemanggil mengirim `tanggal_jadwal` (next_date yang dilihatnya);
tak sama dengan next_date sekarang = BERULANG_SUDAH_DIBUAT (409), jadi hanya SATU transaksi lahir.
Flag per tenant `kasbank_berulang_v1` (MATI = tak ada kueri ke tabel; NYALA tanpa tabel = BERULANG_TABEL_BELUM_ADA 503, bukan 500).
Tanggal berikut dihitung dari start_date + n*interval (tanpa melayang di akhir bulan)."""
from datetime import date

from dateutil.relativedelta import relativedelta

from .galat_berkode import GalatBerkode

FLAG = "kasbank_berulang_v1"
TABEL = "recurring_bank_templates"
FREKUENSI = ("daily", "weekly", "monthly", "quarterly", "yearly")

SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
SQL_TABEL = f"SELECT to_regclass('public.{TABEL}') IS NOT NULL"
SQL_BACA = f"SELECT * FROM {TABEL} WHERE id = $1 AND tenant_id = $2"
SQL_KUNCI_TEMPLAT = "SELECT pg_advisory_xact_lock(hashtext($1))"
SQL_BACA_KUNCI = f"SELECT * FROM {TABEL} WHERE id = $1 AND tenant_id = $2 FOR UPDATE"
SQL_MAJU = (f"UPDATE {TABEL} SET jumlah_dibuat = jumlah_dibuat + 1, last_date = $3, last_bank_transaction_id = $4, next_date = $5, "
            "status = $6, updated_at = NOW() WHERE id = $1 AND tenant_id = $2")

PESAN = {
    "BERULANG_NONAKTIF": "Transaksi berulang belum diaktifkan untuk usaha ini.",
    "BERULANG_TABEL_BELUM_ADA": "Fitur transaksi berulang sedang disiapkan di server; coba lagi nanti.",
    "BERULANG_TIDAK_DITEMUKAN": "Templat transaksi berulang tidak ditemukan.",
    "BERULANG_TIDAK_AKTIF": "Templat ini tidak aktif (dijeda atau sudah selesai).",
    "BERULANG_SUDAH_DIBUAT": "Jadwal ini sudah diproses (kemungkinan terklik dua kali). Muat ulang daftar.",
    "BERULANG_TEMPLAT_TIDAK_SAH": "Templat tidak sah: {rinci}",
    "BERULANG_FREKUENSI_TIDAK_SAH": "Frekuensi harus salah satu dari: daily, weekly, monthly, quarterly, yearly.",
    "BERULANG_JADWAL_TIDAK_SAH": "Tanggal akhir tidak boleh sebelum tanggal mulai; interval minimal 1.",
}


def galat(kode: str, status: int, **kw) -> GalatBerkode:
    return GalatBerkode(status, kode, PESAN[kode].format(**kw) if kw else PESAN[kode])


async def siap(conn, tid: str) -> None:
    """Pagar pertama SEMUA rute. Flag mati -> tabel TAK disentuh sama sekali; flag nyala tanpa tabel -> 503 berkode."""
    if (await conn.fetchval(SQL_FLAG, tid, FLAG)) is not True:
        raise galat("BERULANG_NONAKTIF", 403)
    if (await conn.fetchval(SQL_TABEL)) is not True:
        raise galat("BERULANG_TABEL_BELUM_ADA", 503)


def tanggal_ke(mulai: date, frekuensi: str, interval: int, n: int) -> date:
    """Kemunculan ke-n (0 = start_date) = start + n*interval satuan. Dari titik awal, bukan dari tanggal sebelumnya (tak melayang)."""
    k = interval * n
    if frekuensi == "daily":
        return mulai + relativedelta(days=k)
    if frekuensi == "weekly":
        return mulai + relativedelta(weeks=k)
    if frekuensi == "monthly":
        return mulai + relativedelta(months=k)
    if frekuensi == "quarterly":
        return mulai + relativedelta(months=3 * k)
    if frekuensi == "yearly":
        return mulai + relativedelta(years=k)
    raise galat("BERULANG_FREKUENSI_TIDAK_SAH", 422)


def periksa_jadwal(frekuensi: str, interval: int, mulai: date, akhir) -> None:
    if frekuensi not in FREKUENSI:
        raise galat("BERULANG_FREKUENSI_TIDAK_SAH", 422)
    if interval < 1 or (akhir is not None and akhir < mulai):
        raise galat("BERULANG_JADWAL_TIDAK_SAH", 422)


def badan(payload: dict, tanggal: date, model):
    """Bangun permintaan Uang Masuk/Keluar dari payload templat + tanggal eksekusi (validasi skema = model yang SAMA dengan rute manual)."""
    return model(**{**payload, "transaction_date": tanggal})


async def periksa_templat(conn, tid: str, ba_id, payload: dict, tanggal: date, model, KT) -> None:
    """Saat simpan: skema + rekening + akun lawan lewat penentu pratinjau yang SAMA. Blok yang bergantung KEADAAN saat eksekusi (saldo, periode,
    kunci rekon) tak menolak templat; blok struktural (rekening/akun lawan/arah/pajak) menolak berkode."""
    try:
        b = badan(payload, tanggal, model)
    except Exception as e:  # ValidationError pydantic
        raise galat("BERULANG_TEMPLAT_TIDAK_SAH", 422, rinci=str(e)[:300])
    r = await KT.rencana_tx_manual(conn, tid, ba_id, b, True)
    keadaan = {"KAS_MINUS", "SALDO_TIDAK_CUKUP", "REKON_TERKUNCI", "PERIODE_TERKUNCI", "PERIODE_TERTUTUP"}
    struktural = [x for x in r["blocks"] if x["code"] not in keadaan and not x["code"].startswith("PERIODE")]
    if struktural:
        raise galat("BERULANG_TEMPLAT_TIDAK_SAH", 422, rinci="; ".join(f'{x["code"]}: {x["message"]}' for x in struktural)[:300])


async def eksekusi(conn, ctx: dict, templat_id, tanggal_jadwal: date, model, KT) -> dict:
    """Satu pemrosesan (di dalam transaksi pemanggil). Urutan kunci: templat -> rekening (KT.kunci_tx_manual) -> kas per CoA (di penentu)."""
    tid = ctx["tenant_id"]
    await conn.execute(SQL_KUNCI_TEMPLAT, f"BANK_RECURRING:{templat_id}")
    t = await conn.fetchrow(SQL_BACA_KUNCI, templat_id, tid)
    if not t:
        raise galat("BERULANG_TIDAK_DITEMUKAN", 404)
    if t["status"] != "active":
        raise galat("BERULANG_TIDAK_AKTIF", 409)
    if t["next_date"] != tanggal_jadwal:
        raise galat("BERULANG_SUDAH_DIBUAT", 409)
    payload = t["payload"] if isinstance(t["payload"], dict) else __import__("json").loads(t["payload"])
    body = badan(payload, t["next_date"], model)
    await KT.kunci_tx_manual(conn, t["bank_account_id"])
    r = await KT.rencana_tx_manual(conn, tid, t["bank_account_id"], body, pratinjau=False)
    w = await KT.tulis_tx_manual(conn, ctx, t["bank_account_id"], body, r)
    n = t["jumlah_dibuat"] + 1
    berikut = tanggal_ke(t["start_date"], t["frequency"], t["interval_count"], n)
    status = "ended" if t["end_date"] is not None and berikut > t["end_date"] else "active"
    await conn.execute(SQL_MAJU, templat_id, tid, t["next_date"], w["bank_txn_id"], berikut, status)
    return {"bank_transaction_id": str(w["bank_txn_id"]), "journal_id": str(w["journal_id"]), "journal_number": w["journal_number"],
            "tanggal": t["next_date"].isoformat(), "next_date": berikut.isoformat(), "status": status, "jumlah_dibuat": n}
