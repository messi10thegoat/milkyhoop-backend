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


def berikut_sesudah(t, tanggal: date) -> date:
    """Kemunculan pertama SESUDAH `tanggal` pada jadwal berjangkar start_date. Dari tanggal, bukan dari jumlah_dibuat (Lewati tak menambah hitungan)."""
    n = 1
    while tanggal_ke(t["start_date"], t["frequency"], t["interval_count"], n) <= tanggal:
        n += 1
    return tanggal_ke(t["start_date"], t["frequency"], t["interval_count"], n)


def status_sesudah(t, berikut: date) -> str:
    return "ended" if t["end_date"] is not None and berikut > t["end_date"] else "active"


def lewat_akhir(b) -> bool:
    """Jadwal berikut SUDAH melewati tanggal akhir (templat tak boleh diproses lagi). Terima date (baris DB) maupun teks ISO (baris perkaya)."""
    akhir, berikut = b.get("end_date"), b.get("next_date")
    return akhir is not None and berikut is not None and str(berikut)[:10] > str(akhir)[:10]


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


def periksa_jalan(t, tanggal_jadwal: date) -> None:
    """Predikat SATU-SATUNYA untuk 'boleh diproses sekarang' (dipakai eksekusi DAN pratinjau_jalan)."""
    if t["status"] != "active" or lewat_akhir(t):  # B0e: baris lama yang next_date-nya melewati end_date tak boleh menulis transaksi
        raise galat("BERULANG_TIDAK_AKTIF", 409)
    if t["next_date"] != tanggal_jadwal:
        raise galat("BERULANG_SUDAH_DIBUAT", 409)


async def pratinjau_jalan(conn, tid: str, templat_id, tanggal_jadwal: date, model, KT) -> dict:
    """FE2 #17: POST /{id}/generate/preview, READ ONLY (pemanggil membuka transaksi readonly; tanpa kunci, nol tulisan). Penentu SAMA dengan eksekusi:
    periksa_jalan + badan + KT.rencana_tx_manual (pratinjau=True) + KT.keluaran -> jurnal + saldo kemunculan tanggal_jadwal. Tak ditemukan = 404 (sama)."""
    t = await conn.fetchrow(SQL_BACA, templat_id, tid)
    if not t:
        raise galat("BERULANG_TIDAK_DITEMUKAN", 404)
    from .teks_galat import tanggal_pendek
    out = {"ok": True, "blocks": [], "jurnal": [], "saldo": [], "peringatan": [], "tanggal": tanggal_jadwal.isoformat(),
           "tanggal_text": tanggal_pendek(tanggal_jadwal)}
    try:
        periksa_jalan(t, tanggal_jadwal)
    except GalatBerkode as e:
        out["blocks"].append(_blok(e))
        out["ok"] = False
        return out
    payload = t["payload"] if isinstance(t["payload"], dict) else __import__("json").loads(t["payload"])
    body = badan(payload, t["next_date"], model)
    r = await KT.rencana_tx_manual(conn, tid, t["bank_account_id"], body, True)
    k = await KT.keluaran(conn, tid, r, payload)
    out.update({"blocks": k["blocks"], "jurnal": k["jurnal"], "saldo": k["saldo"], "peringatan": k["peringatan"]})
    out["ok"] = not out["blocks"]
    return out


async def eksekusi(conn, ctx: dict, templat_id, tanggal_jadwal: date, model, KT) -> dict:
    """Satu pemrosesan (di dalam transaksi pemanggil). Urutan kunci: templat -> rekening (KT.kunci_tx_manual) -> kas per CoA (di penentu)."""
    tid = ctx["tenant_id"]
    await conn.execute(SQL_KUNCI_TEMPLAT, f"BANK_RECURRING:{templat_id}")
    t = await conn.fetchrow(SQL_BACA_KUNCI, templat_id, tid)
    if not t:
        raise galat("BERULANG_TIDAK_DITEMUKAN", 404)
    periksa_jalan(t, tanggal_jadwal)
    payload = t["payload"] if isinstance(t["payload"], dict) else __import__("json").loads(t["payload"])
    body = badan(payload, t["next_date"], model)
    await KT.kunci_tx_manual(conn, t["bank_account_id"])
    r = await KT.rencana_tx_manual(conn, tid, t["bank_account_id"], body, pratinjau=False)
    w = await KT.tulis_tx_manual(conn, ctx, t["bank_account_id"], body, r)
    n = t["jumlah_dibuat"] + 1
    berikut = berikut_sesudah(t, t["next_date"])
    status = status_sesudah(t, berikut)
    await conn.execute(SQL_MAJU, templat_id, tid, t["next_date"], w["bank_txn_id"], berikut, status)
    return {"bank_transaction_id": str(w["bank_txn_id"]), "journal_id": str(w["journal_id"]), "journal_number": w["journal_number"],
            "tanggal": t["next_date"].isoformat(), "next_date": berikut.isoformat(), "status": status, "jumlah_dibuat": n}


# ---------------------------------------------------------------- teks tampil SERVER (aditif; FE menampilkan apa adanya)
SATUAN = {"daily": "hari", "weekly": "minggu", "monthly": "bulan", "quarterly": "kuartal", "yearly": "tahun"}
SQL_NAMA_BANK = "SELECT id, account_name FROM bank_accounts WHERE tenant_id = $1 AND id = ANY($2::uuid[])"
SQL_NAMA_AKUN = "SELECT id, name FROM chart_of_accounts WHERE tenant_id = $1 AND id = ANY($2::uuid[])"
SQL_PAJAK = "SELECT id, rate, dpp_factor_num, dpp_factor_den FROM tax_codes WHERE tenant_id = $1 AND id = ANY($2::uuid[])"


def frekuensi_text(frekuensi: str, interval: int) -> str:
    """'Setiap bulan', 'Setiap 2 minggu', 'Setiap kuartal'."""
    u = SATUAN.get(frekuensi, frekuensi)
    return f"Setiap {u}" if int(interval) == 1 else f"Setiap {int(interval)} {u}"


def teks_jadwal(frekuensi: str, interval: int, mulai, akhir) -> dict:
    """B0d: teks jadwal DARI SERVER (satu sumber untuk daftar, respons buat, dan pratinjau). mulai/akhir = date atau teks ISO; akhir None = tanpa batas."""
    from .teks_galat import tanggal_pendek
    return {"jadwal_text": frekuensi_text(frekuensi, interval), "mulai_text": tanggal_pendek(mulai),
            "berakhir_text": tanggal_pendek(akhir) if akhir else None}


def kemunculan_berikut_text(mulai: date, frekuensi: str, interval: int, akhir):
    """Kemunculan SESUDAH yang pertama (n=1); None bila jadwal berakhir lebih dulu atau frekuensi tak sah."""
    from .teks_galat import tanggal_pendek
    try:
        d = tanggal_ke(mulai, frekuensi, interval, 1)
    except GalatBerkode:
        return None
    return None if akhir is not None and d > akhir else tanggal_pendek(d)


MEDAN_BLOK = {"BERULANG_FREKUENSI_TIDAK_SAH": "frequency", "BERULANG_JADWAL_TIDAK_SAH": "end_date", "BERULANG_TEMPLAT_TIDAK_SAH": "payload"}
KEADAAN = frozenset({"KAS_MINUS", "SALDO_TIDAK_CUKUP", "REKON_TERKUNCI", "PERIODE_TERKUNCI", "PERIODE_TERTUTUP"})


def _blok(e: GalatBerkode) -> dict:
    return {"code": e.code, "message": e.detail, "field": MEDAN_BLOK.get(e.code)}


async def pratinjau(conn, tid: str, body, payload: dict, model, KT) -> dict:
    """B0d POST /api/bank-recurring/preview (READ ONLY; pemanggil membuka transaksi readonly): penentu SAMA dengan POST buat (periksa_jadwal + badan +
    KT.rencana_tx_manual). Blok = jadwal/frekuensi/templat tak sah SEBELUM simpan (struktural, sama dengan yang menolak POST buat); blok KEADAAN
    (saldo, periode, kunci rekon) = peringatan 'pada kemunculan pertama', sebab POST buat tak menolaknya. Jurnal/saldo = kemunculan PERTAMA (start_date)."""
    from .teks_giro_anggaran import uang_text
    teks = teks_jadwal(body.frequency, body.interval_count, body.start_date, body.end_date)
    out = {"ok": True, "blocks": [], "jurnal": [], "saldo": [], "peringatan": [], "kalimat": None, **teks,
           "kemunculan_berikut_text": kemunculan_berikut_text(body.start_date, body.frequency, body.interval_count, body.end_date), "payload": payload}
    try:
        periksa_jadwal(body.frequency, body.interval_count, body.start_date, body.end_date)
    except GalatBerkode as e:
        out["blocks"].append(_blok(e))
    try:
        b = badan(payload, body.start_date, model)
    except Exception as e:  # ValidationError pydantic: kalimat sama dengan periksa_templat
        out["blocks"].append(_blok(galat("BERULANG_TEMPLAT_TIDAK_SAH", 422, rinci=str(e)[:300])))
        b = None
    if b is not None:
        r = await KT.rencana_tx_manual(conn, tid, body.bank_account_id, b, True)
        tgl = teks["mulai_text"]
        struktural = [x for x in r["blocks"] if x["code"] not in KEADAAN and not x["code"].startswith("PERIODE")]
        if struktural:
            out["blocks"].append(_blok(galat("BERULANG_TEMPLAT_TIDAK_SAH", 422, rinci="; ".join(f'{x["code"]}: {x["message"]}' for x in struktural)[:300])))
        keadaan = [{"code": x["code"], "message": f"Pada kemunculan pertama ({tgl}): {x['message']}"} for x in r["blocks"] if x not in struktural]
        r2 = {**r, "blocks": [], "peringatan": list(r.get("peringatan") or []) + keadaan}
        k = await KT.keluaran(conn, tid, r2, payload)
        out.update({"jurnal": k["jurnal"], "saldo": k["saldo"], "peringatan": k["peringatan"]})
        if not out["blocks"] and r.get("akun"):
            arah = "Uang Masuk" if b.direction == "in" else "Uang Keluar"
            akhir = f", berakhir {teks['berakhir_text']}" if teks["berakhir_text"] else ""
            out["kalimat"] = (f"{r['akun']['account_name']}: {arah} Rp {uang_text(r.get('jumlah', b.amount))}, {teks['jadwal_text'].lower()} "
                              f"mulai {teks['mulai_text']}{akhir}.")
    out["ok"] = not out["blocks"]
    return out


def id_akun(payload: dict) -> list:
    """Semua id akun lawan di payload (jalur tunggal contra_account_id atau tiap baris)."""
    ids = [b.get("account_id") for b in (payload.get("baris") or [])] or [payload.get("contra_account_id")]
    return [str(i) for i in ids if i]


def id_pajak(payload: dict) -> list:
    return [str(b["tax_code_id"]) for b in (payload.get("baris") or []) if b.get("tax_code_id")]


def jumlah_payload(payload: dict, pajak: dict) -> int:
    """Jalur tunggal = amount; multi-baris = Σ baris + pajak per baris (sama dengan total Uang Masuk/Keluar yang akan ditulis)."""
    if not payload.get("baris"):
        return int(payload.get("amount") or 0)
    from .kasbank_multibaris import hitung_pajak
    tot = 0
    for b in payload["baris"]:
        tot += int(b["amount"])
        tc = pajak.get(str(b.get("tax_code_id"))) if b.get("tax_code_id") else None
        if tc:
            tot += hitung_pajak(int(b["amount"]), tc)
    return tot


def nama_lawan_text(payload: dict, nama: dict) -> str:
    ids = id_akun(payload)
    if len(ids) <= 1:
        return nama.get(ids[0]) if ids else None
    return f"{len(ids)} akun"


STATUS_TEKS = {"active": "Aktif", "paused": "Dijeda"}


def status_text(b: dict) -> str:
    """Teks status tampil: 'ended' = Berakhir (jadwal lewat tanggal akhir) atau Dihentikan (stop manual; next_date tak melewati end_date).
    Baris aktif yang next_date-nya melewati end_date (data lama) tampil Berakhir; dijeda tetap Dijeda."""
    if b["status"] == "ended":
        return "Berakhir" if lewat_akhir(b) else "Dihentikan"
    if b["status"] == "active" and lewat_akhir(b):
        return "Berakhir"
    return STATUS_TEKS.get(b["status"], b["status"])


def _aksi(ok: bool, alasan: str) -> dict:
    return {"tersedia": bool(ok), "alasan": None if ok else alasan}


def aksi_tersedia(b: dict) -> dict:
    """Penentu aksi per baris = predikat YANG SAMA dengan rute (_status/lewati/hentikan/eksekusi: BERULANG_TIDAK_AKTIF, termasuk jadwal yang
    melewati tanggal akhir); keadaan saat eksekusi (saldo, periode, kunci rekon) tetap dievaluasi rute generate. Murni dari baris, tanpa kueri."""
    st = b["status"]
    lewat = lewat_akhir(b)
    berakhir = status_text(b) == "Berakhir" or (st == "paused" and lewat)
    aktif = st == "active" and not lewat
    ada_jadwal = b.get("next_date") is not None
    habis = "Templat sudah berakhir (melewati tanggal akhir)." if berakhir else "Templat sudah dihentikan."
    tak_aktif = habis if (st == "ended" or lewat) else "Templat sedang dijeda; lanjutkan dulu."
    tanpa_jadwal = "Tidak ada jadwal berikutnya."
    return {
        "pause": _aksi(aktif, "Templat sudah dijeda." if st == "paused" and not lewat else habis),
        "resume": _aksi(st == "paused" and not lewat, habis if (st == "ended" or lewat) else "Templat sudah aktif."),
        "stop": _aksi(st in ("active", "paused"), habis),
        "skip": _aksi(aktif and ada_jadwal, tanpa_jadwal if aktif else tak_aktif),
        "generate": _aksi(aktif and ada_jadwal, tanpa_jadwal if aktif else tak_aktif),
        "hapus": _aksi(True, None),   # FE2 #17: penentu SAMA dengan DELETE (hanya 404 bila tak ada; transaksi yang sudah dibuat tetap ada)
    }


ARAH_TEKS = {"in": "Uang Masuk", "out": "Uang Keluar"}


def arah_text(payload: dict):
    return ARAH_TEKS.get((payload or {}).get("direction"))


async def perkaya(conn, tid: str, baris: list) -> list:
    """Tambah medan tampil ke daftar dict _baris: bank_account_name, contra_account_name, amount(+_text), frekuensi_text, next_date_text. Kueri per halaman, bukan per baris."""
    from .teks_giro_anggaran import uang_text
    from .teks_galat import tanggal_pendek
    if not baris:
        return []
    bank_ids = list({b["bank_account_id"] for b in baris})
    akun_ids = list({i for b in baris for i in id_akun(b["payload"])})
    pajak_ids = list({i for b in baris for i in id_pajak(b["payload"])})
    bank = {str(r["id"]): r["account_name"] for r in await conn.fetch(SQL_NAMA_BANK, tid, bank_ids)}
    akun = {str(r["id"]): r["name"] for r in await conn.fetch(SQL_NAMA_AKUN, tid, akun_ids)} if akun_ids else {}
    pajak = {str(r["id"]): dict(r) for r in await conn.fetch(SQL_PAJAK, tid, pajak_ids)} if pajak_ids else {}
    out = []
    for b in baris:
        amt = jumlah_payload(b["payload"], pajak)
        out.append({**b, "bank_account_name": bank.get(b["bank_account_id"]), "contra_account_name": nama_lawan_text(b["payload"], akun), "amount": amt,
                    "amount_text": uang_text(amt), "frekuensi_text": frekuensi_text(b["frequency"], b["interval_count"]),
                    **(teks_jadwal(b["frequency"], b["interval_count"], b["start_date"], b.get("end_date")) if b.get("start_date") else {}),  # B0d: jadwal_text/mulai_text/berakhir_text
                    "next_date_text": tanggal_pendek(b["next_date"]) if b.get("next_date") else None,
                    "last_date_text": tanggal_pendek(b["last_date"]) if b.get("last_date") else None, "arah_text": arah_text(b["payload"]),  # FE2 #17
                    "status_text": status_text(b), "aksi_tersedia": aksi_tersedia(b)})
    return out


SQL_TX_TERAKHIR = ("SELECT bt.id, bt.transaction_date, bt.amount, bt.description, bt.status, je.journal_number FROM bank_transactions bt "
                   "LEFT JOIN journal_entries je ON je.id = bt.journal_id AND je.tenant_id = bt.tenant_id WHERE bt.tenant_id = $1 AND bt.id = $2")


async def riwayat(conn, tid: str, b: dict) -> dict:
    """FE2 #17 butir (2b), 0 migrasi: templat hanya menyimpan transaksi TERAKHIR (last_bank_transaction_id) + jumlah_dibuat.
    Riwayat lengkap per templat menunggu migrasi recurring_template_id (unit terpisah, butuh GO pemilik)."""
    from .teks_giro_anggaran import uang_text
    from .teks_galat import tanggal_pendek
    n = b.get("jumlah_dibuat") or 0
    out = {"jumlah_dibuat": n, "jumlah_dibuat_text": f"{n} transaksi dibuat" if n else "Belum ada transaksi dibuat", "transaksi_terakhir": None}
    if b.get("last_bank_transaction_id"):
        r = await conn.fetchrow(SQL_TX_TERAKHIR, tid, b["last_bank_transaction_id"])
        if r:
            out["transaksi_terakhir"] = {"bank_transaction_id": str(r["id"]), "tanggal": r["transaction_date"].isoformat(),
                                         "tanggal_text": tanggal_pendek(r["transaction_date"]), "amount": r["amount"],
                                         "amount_text": uang_text(abs(r["amount"])), "description": r["description"],
                                         "journal_number": r["journal_number"], "status": r["status"]}
    return out


def ringkas_jatuh_tempo(baris: list) -> dict:
    """count + total (volume: Σ jumlah tanpa tanda) + total_masuk/total_keluar, semua dengan *_text."""
    from .teks_giro_anggaran import uang_text
    masuk = sum(b["amount"] for b in baris if b["payload"].get("direction") == "in")
    keluar = sum(b["amount"] for b in baris if b["payload"].get("direction") == "out")
    return {"count": len(baris), "total": masuk + keluar, "total_text": uang_text(masuk + keluar), "total_masuk": masuk, "total_masuk_text": uang_text(masuk),
            "total_keluar": keluar, "total_keluar_text": uang_text(keluar)}
