"""C4 Dana Belum Disetor + Setoran Bank (4 Des 2026; rancangan disetujui MASTER; GO migrasi pemilik LANGSUNG 4 Des; pola QBO Undeposited Funds
+ Bank Deposit / Accurate akun penampung). Penerimaan dicatat ke akun penampung (aset non-bank, dipilih pengguna; Terima Pembayaran sudah menerima
akun aset mana pun -> kode Terima Pembayaran TAK diubah). Setoran = Uang Masuk multi-baris C1 yang SAMA (Dr Bank total / Cr akun penampung per
penerimaan) lewat KT.rencana_tx_manual + KT.tulis_tx_manual: semua pagar (periode, kunci rekon C3, akun lawan, multi-baris) berlaku; tanpa aturan uang baru.
Jumlah tiap penerimaan dibaca SERVER dari baris jurnal (bukan klien). Satu penerimaan hanya sekali disetor: kunci penasihat per akun penampung +
UNIQUE(journal_line_id) WHERE aktif; setoran yang transaksi banknya di-void lewat rute Uang Masuk biasa dilepas MALAS (item aktif dengan bank_transaction VOIDED
tak dihitung), jadi penerimaan kembali menunggu tanpa menyentuh jalur void yang ada.
Flag per tenant `kasbank_setor_v1` (+ `kasbank_multibaris_v1` karena setoran memakai penulis C1). MATI = tabel tak dikueri; NYALA tanpa tabel = 503 berkode."""
from decimal import Decimal
from uuid import UUID, uuid4

from .bayar_keluar_rencana import Blok
from .galat_berkode import GalatBerkode

FLAG = "kasbank_setor_v1"
BATCH, ITEM = "bank_deposit_batches", "bank_deposit_items"

SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
SQL_TABEL = f"SELECT to_regclass('public.{BATCH}') IS NOT NULL AND to_regclass('public.{ITEM}') IS NOT NULL"
SQL_KUNCI = "SELECT pg_advisory_xact_lock(hashtext($1))"
SQL_PENAMPUNG = "SELECT id, name, account_type, is_active, is_header FROM chart_of_accounts WHERE id = $1 AND tenant_id = $2"
SQL_PENAMPUNG_KANDIDAT = """SELECT c.id, c.account_code, c.name, c.account_type, c.is_active, c.is_header,
  EXISTS (SELECT 1 FROM bank_accounts ba WHERE ba.coa_id = c.id AND ba.tenant_id = c.tenant_id) AS is_bank
FROM chart_of_accounts c WHERE c.tenant_id = $1 ORDER BY c.account_code"""
SQL_LEPAS_MALAS = f"""UPDATE {ITEM} i SET aktif = false FROM {BATCH} b JOIN bank_transactions bt ON bt.id = b.bank_transaction_id AND bt.tenant_id = b.tenant_id
WHERE i.batch_id = b.id AND i.tenant_id = $1 AND i.aktif AND bt.status = 'VOIDED'"""
# penerimaan menunggu = baris DEBIT jurnal efektif pada akun penampung tanpa item aktif (jurnal pembalik tak efektif: reversal_of_id)
_MENUNGGU = f"""FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_id AND je.tenant_id = $1 AND je.status = 'POSTED' AND is_effective_journal(je.id)
WHERE jl.account_id = $2 AND jl.debit > 0 AND NOT EXISTS (SELECT 1 FROM {ITEM} i WHERE i.journal_line_id = jl.id AND i.tenant_id = $1 AND i.aktif)"""
_KOLOM = "SELECT jl.id AS line_id, jl.debit AS jumlah, je.id AS jurnal_id, je.journal_date, je.journal_number, je.source_type, je.source_id, je.description "
SQL_MENUNGGU = _KOLOM + _MENUNGGU + " ORDER BY je.journal_date, je.journal_number, jl.line_number"
SQL_ITEM_DIPILIH = _KOLOM + _MENUNGGU + " AND jl.id = ANY($3::uuid[]) ORDER BY je.journal_date, je.journal_number, jl.line_number"
SQL_TERTAHAN = ("SELECT jl.account_id, COALESCE(SUM(jl.debit), 0) AS total, COUNT(*) AS jumlah_item "
                + _MENUNGGU.replace("jl.account_id = $2", "jl.account_id = ANY($2::uuid[])") + " GROUP BY jl.account_id")
SQL_DAFTAR = (f"SELECT b.*, bt.status AS bt_status, ba.account_name AS bank_nama, c.name AS penampung_nama, "
              f"(SELECT COUNT(*) FROM {ITEM} i WHERE i.batch_id = b.id AND i.tenant_id = b.tenant_id) AS jumlah_item "
              f"FROM {BATCH} b JOIN bank_transactions bt ON bt.id = b.bank_transaction_id AND bt.tenant_id = b.tenant_id "
              "JOIN bank_accounts ba ON ba.id = b.bank_account_id AND ba.tenant_id = b.tenant_id "
              "LEFT JOIN chart_of_accounts c ON c.id = b.clearing_account_id AND c.tenant_id = b.tenant_id "
              "WHERE b.tenant_id = $1 ORDER BY b.deposit_date DESC, b.created_at DESC LIMIT $2 OFFSET $3")
SQL_DAFTAR_TOTAL = f"SELECT COUNT(*) FROM {BATCH} WHERE tenant_id = $1"
# Ringkasan seluruh tenant (bukan per halaman): aktif = BUKAN void di batch DAN transaksi bank-nya bukan VOIDED (aturan SAMA dengan status di _ringkas).
SQL_RINGKASAN = (f"SELECT COUNT(*) AS jumlah, COALESCE(SUM(b.total), 0) AS total FROM {BATCH} b "
                 "JOIN bank_transactions bt ON bt.id = b.bank_transaction_id AND bt.tenant_id = b.tenant_id "
                 "WHERE b.tenant_id = $1 AND b.status <> 'void' AND bt.status <> 'VOIDED'")
SQL_BATCH_INS = (f"INSERT INTO {BATCH} (id, tenant_id, nomor, bank_account_id, clearing_account_id, deposit_date, total, memo, bank_transaction_id, created_by) "
                 "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)")
SQL_ITEM_INS = (f"INSERT INTO {ITEM} (tenant_id, batch_id, journal_line_id, amount, source_type, source_id, memo) VALUES ($1,$2,$3,$4,$5,$6,$7)")
SQL_BATCH_BACA = (f"SELECT b.*, bt.status AS bt_status FROM {BATCH} b JOIN bank_transactions bt ON bt.id = b.bank_transaction_id AND bt.tenant_id = b.tenant_id "
                  "WHERE b.id = $1 AND b.tenant_id = $2 FOR UPDATE OF b")
# #13 detail: nama rekening + akun penampung; item + tanggal jurnal penerimaan (journal_line -> journal_entry), urut seperti dulu.
SQL_DETAIL = (f"SELECT b.*, bt.status AS bt_status, ba.account_name AS bank_nama, c.name AS penampung_nama FROM {BATCH} b "
              "JOIN bank_transactions bt ON bt.id = b.bank_transaction_id AND bt.tenant_id = b.tenant_id "
              "JOIN bank_accounts ba ON ba.id = b.bank_account_id AND ba.tenant_id = b.tenant_id "
              "LEFT JOIN chart_of_accounts c ON c.id = b.clearing_account_id AND c.tenant_id = b.tenant_id "
              "WHERE b.id = $1 AND b.tenant_id = $2")
SQL_DETAIL_ITEM = (f"SELECT i.journal_line_id, i.amount, i.source_type, i.source_id, i.memo, je.journal_date AS tanggal FROM {ITEM} i "
                   "LEFT JOIN journal_lines jl ON jl.id = i.journal_line_id "
                   "LEFT JOIN journal_entries je ON je.id = jl.journal_id AND je.tenant_id = i.tenant_id "
                   "WHERE i.batch_id = $1 AND i.tenant_id = $2 ORDER BY i.created_at")
SQL_BATCH_VOID = f"UPDATE {BATCH} SET status = 'void', voided_at = NOW(), void_reason = $3 WHERE id = $1 AND tenant_id = $2"
SQL_ITEM_LEPAS = f"UPDATE {ITEM} SET aktif = false WHERE batch_id = $1 AND tenant_id = $2"

def rp_text(x) -> str:
    from .teks_galat import angka_laporan
    return angka_laporan(x, 2)       # gaya bawaan = sama dgn laporan K&B / KT._rp_text (satu sumber)


def baris_menunggu(r) -> dict:
    """GET /pending: baris penerimaan menunggu disetor. Medan lama utuh + (audit kontrak 12 Des #2) jumlah_text/tanggal_text siap tampil."""
    from .teks_galat import tanggal_pendek
    return {"id": str(r["line_id"]), "tanggal": r["journal_date"].isoformat(), "nomor": r["journal_number"], "sumber": r["source_type"],
            "keterangan": r["description"], "jumlah": int(r["jumlah"]), "jumlah_text": rp_text(int(r["jumlah"])),
            "tanggal_text": tanggal_pendek(r["journal_date"])}


def teks_detail(b) -> dict:
    from .teks_galat import tanggal_pendek
    return {"deposit_date_text": tanggal_pendek(b["deposit_date"]), "bank_nama": b["bank_nama"], "penampung_nama": b["penampung_nama"]}


def item_detail(i) -> dict:
    from .teks_galat import tanggal_pendek
    from .teks_giro_anggaran import uang_text
    return {"id": str(i["journal_line_id"]), "jumlah": int(i["amount"]), "jumlah_text": uang_text(int(i["amount"])), "sumber": i["source_type"], "nomor": i["memo"],
            "tanggal": i["tanggal"].isoformat() if i["tanggal"] else None, "tanggal_text": tanggal_pendek(i["tanggal"]) if i["tanggal"] else ""}


PESAN = {
    "SETORAN_NONAKTIF": "Setoran bank belum diaktifkan untuk usaha ini.",
    "SETORAN_TABEL_BELUM_ADA": "Fitur setoran bank sedang disiapkan di server; coba lagi nanti.",
    "SETORAN_TIDAK_DITEMUKAN": "Setoran tidak ditemukan.",
    "SETORAN_SUDAH_DIBATALKAN": "Setoran ini sudah dibatalkan.",
}


def galat(kode: str, status: int, pesan: str = None) -> GalatBerkode:
    return GalatBerkode(status, kode, pesan or PESAN[kode])


async def siap(conn, tid: str) -> None:
    """Pagar pertama SEMUA rute. Flag mati -> tabel TAK disentuh; flag nyala tanpa tabel -> 503 berkode."""
    if (await conn.fetchval(SQL_FLAG, tid, FLAG)) is not True:
        raise galat("SETORAN_NONAKTIF", 403)
    if (await conn.fetchval(SQL_TABEL)) is not True:
        raise galat("SETORAN_TABEL_BELUM_ADA", 503)


def alasan_penampung(a, is_bank: bool):
    """SATU sumber aturan akun penampung (validasi tulis DAN daftar clearing-accounts). None = sah; selain itu (kode, status, pesan).
    a = baris akun (name, account_type, is_active, is_header)."""
    if a["account_type"] != "ASSET":
        return "PENAMPUNG_BUKAN_ASET", 400, f"Akun penampung harus akun aset (mis. Dana Belum Disetor); {a['name']} bukan akun aset."
    if a["is_header"]:
        return "PENAMPUNG_HEADER", 400, f"{a['name']} adalah akun induk (header); pilih akun penampung yang bisa dipakai transaksi."
    if not a["is_active"]:
        return "PENAMPUNG_NONAKTIF", 400, f"{a['name']} nonaktif; aktifkan dulu atau pilih akun penampung lain."
    if is_bank:
        return "PENAMPUNG_AKUN_BANK", 400, f"{a['name']} adalah rekening kas/bank; pakai akun penampung terpisah (bukan rekening)."
    return None


async def periksa_penampung(conn, tid: str, akun_id, bl: Blok, KT) -> None:
    """Akun penampung WAJIB aset non-bank (aturan: alasan_penampung): tolak tak ditemukan/bukan ASSET/header/nonaktif/rekening kas-bank/uang muka."""
    try:
        uid = akun_id if isinstance(akun_id, UUID) else UUID(str(akun_id))
    except (ValueError, TypeError):
        bl.galat("PENAMPUNG_TIDAK_SAH", 400, "Akun penampung tidak valid.")
        return
    a = await conn.fetchrow(SQL_PENAMPUNG, uid, tid)
    if not a:
        bl.galat("PENAMPUNG_TIDAK_DITEMUKAN", 404, "Akun penampung tidak ditemukan di usaha ini.")
        return
    is_bank = bool(await conn.fetchrow(KT.SQL_REKENING_DARI_COA, uid, tid))
    x = alasan_penampung(a, is_bank)
    if x:
        bl.galat(*x)
    elif await uang_muka_kode(conn, tid, [uid]):
        bl.galat("PENAMPUNG_UANG_MUKA", 400, f"{a['name']} adalah akun Uang Muka Pelanggan; tidak bisa dipakai sebagai akun penampung.")


SQL_ADALAH_REKENING = "SELECT EXISTS (SELECT 1 FROM bank_accounts WHERE tenant_id = $1 AND coa_id = $2)"


async def pagar_terima_ke_penampung(conn, tid: str, akun) -> bool:
    """Terima Pembayaran ke id CoA yang BUKAN baris bank_accounts (akun penampung ala Undeposited Funds; putusan MASTER 4 Des).
    Flag kasbank_setor_v1 MATI = perilaku lama persis (tak ada kueri tambahan selain flag). NYALA = wajib lolos alasan_penampung
    (SATU sumber aturan C4) + bukan akun Uang Muka Pelanggan; akun rekening kas/bank = jalur lama, tak diperiksa.
    Mengembalikan True bila akun ADALAH penampung sah (pemanggil memakainya: metode bayar bawaan 'cash', putusan MASTER 4 Des)."""
    if (await conn.fetchval(SQL_FLAG, tid, FLAG)) is not True:
        return False
    if await conn.fetchval(SQL_ADALAH_REKENING, tid, akun["id"]):
        return False
    x = alasan_penampung(akun, False)
    if x:
        raise galat(*x)
    if await uang_muka_kode(conn, tid, [akun["id"]]):
        raise galat("PENAMPUNG_UANG_MUKA", 400, f"{akun['name']} adalah akun Uang Muka Pelanggan; tidak bisa dipakai sebagai akun penampung.")
    return True


async def uang_muka_kode(conn, tid: str, ids) -> set:
    from .pagar_uang_muka import akun_uang_muka_tersentuh
    return {r["account_code"] for r in await akun_uang_muka_tersentuh(conn, tid, list(ids))}


async def penampung_sah(conn, tid: str) -> list:
    """Daftar akun yang SAH jadi penampung (aturan SAMA dengan periksa_penampung) + total tertahan per akun dari jurnal efektif."""
    from .teks_giro_anggaran import uang_text
    await conn.execute(SQL_LEPAS_MALAS, tid)
    kand = [r for r in await conn.fetch(SQL_PENAMPUNG_KANDIDAT, tid) if alasan_penampung(r, r["is_bank"]) is None]
    um = await uang_muka_kode(conn, tid, [r["id"] for r in kand])
    kand = [r for r in kand if r["account_code"] not in um]
    t = {r["account_id"]: r for r in await conn.fetch(SQL_TERTAHAN, tid, [r["id"] for r in kand])} if kand else {}
    out = []
    for r in kand:
        x = t.get(r["id"])
        tot = int(x["total"]) if x else 0
        out.append({"id": str(r["id"]), "account_code": r["account_code"], "name": r["name"], "total": tot, "total_text": uang_text(tot), "jumlah_item": int(x["jumlah_item"]) if x else 0})
    return out


async def menunggu(conn, tid: str, clearing_id) -> list:
    await conn.execute(SQL_LEPAS_MALAS, tid)
    return list(await conn.fetch(SQL_MENUNGGU, tid, clearing_id))


async def rencana(conn, tid: str, ba_id, clearing_id, tanggal, item_ids: list, memo, pratinjau: bool, model, baris_model, KT) -> dict:
    """Penentu SATU untuk pratinjau dan tulis (pola KT.rencana_*): blok sendiri dulu, lalu penentu Uang Masuk multi-baris yang SAMA.
    -> hasil KT.rencana_tx_manual + 'items' (baris menunggu terpilih), 'total', 'body' (permintaan Uang Masuk), 'penampung'."""
    bl = Blok(pratinjau)
    kosong = {"blocks": bl.daftar, "peringatan": bl.peringatan, "akun": None, "baris": [], "saldo": [], "items": [], "total": 0, "body": None}
    if not pratinjau:
        await conn.execute(SQL_KUNCI, f"BANK_DEPOSIT:{clearing_id}")
    await periksa_penampung(conn, tid, clearing_id, bl, KT)
    if not item_ids:
        bl.galat("SETORAN_KOSONG", 400, "Pilih minimal satu penerimaan untuk disetor.")
    elif len({str(i) for i in item_ids}) != len(item_ids):
        bl.galat("SETORAN_ITEM_GANDA", 400, "Penerimaan yang sama dipilih lebih dari sekali.")
    if bl.daftar:
        return kosong
    await conn.execute(SQL_LEPAS_MALAS, tid)
    ada = await conn.fetch(SQL_ITEM_DIPILIH, tid, UUID(str(clearing_id)), [UUID(str(i)) for i in item_ids])
    if len(ada) != len(item_ids):
        bl.galat("SETORAN_ITEM_TIDAK_TERSEDIA", 409, "Sebagian penerimaan tidak tersedia (sudah disetor, bukan di akun penampung ini, atau sudah dibatalkan). Muat ulang daftar.")
        return kosong
    for r in ada:
        if Decimal(r["jumlah"]) != Decimal(r["jumlah"]).to_integral_value():
            bl.galat("SETORAN_JUMLAH_PECAHAN", 422, f"Penerimaan {r['journal_number']} bernilai pecahan sen; setoran hanya untuk rupiah bulat.")
            return kosong
    total = sum((int(r["jumlah"]) for r in ada), 0)
    body = model(direction="in", transaction_date=tanggal, description=(memo or f"Setoran {len(ada)} penerimaan")[:500],
                 baris=[baris_model(account_id=str(clearing_id), amount=int(r["jumlah"]), memo=(r["journal_number"] or "")[:200]) for r in ada])
    r = await KT.rencana_tx_manual(conn, tid, ba_id, body, pratinjau)
    r["blocks"][:0] = bl.daftar
    r["items"], r["total"], r["body"] = list(ada), total, body
    if not r["blocks"] and r.get("jumlah") != total:      # penjaga: Σ item = Dr Bank
        bl.galat("SETORAN_TOTAL_TIDAK_SAMA", 409, "Total jurnal setoran tidak sama dengan jumlah penerimaan; dibatalkan demi keamanan.")
    return r


async def tulis(conn, ctx: dict, ba_id, clearing_id, tanggal, memo, r: dict, KT) -> dict:
    """Tulis setoran dari rencana `r` (pratinjau=False): urutan kunci penasihat akun penampung -> rekening (KT.kunci_tx_manual) -> kas per CoA."""
    tid = ctx["tenant_id"]
    await KT.kunci_tx_manual(conn, ba_id)
    w = await KT.tulis_tx_manual(conn, ctx, ba_id, r["body"], r)
    bid = uuid4()
    nomor = f"SB-{uuid4().hex[:8].upper()}"
    await conn.execute(SQL_BATCH_INS, bid, tid, nomor, ba_id, UUID(str(clearing_id)), tanggal, Decimal(r["total"]), memo, w["bank_txn_id"], ctx.get("user_id"))
    for x in r["items"]:
        await conn.execute(SQL_ITEM_INS, tid, bid, x["line_id"], Decimal(x["jumlah"]), x["source_type"], str(x["source_id"]) if x["source_id"] else None, x["journal_number"])
    return {"id": str(bid), "nomor": nomor, "total": r["total"], "jumlah_item": len(r["items"]), "bank_transaction_id": str(w["bank_txn_id"]),
            "journal_id": str(w["journal_id"]), "journal_number": w["journal_number"], "tanggal": tanggal.isoformat()}


SQL_BATCH_LIHAT = SQL_BATCH_BACA.replace(" FOR UPDATE OF b", "")


async def rencana_batal(conn, tid: str, batch_id, alasan, bl: Blok, KT, kunci: bool = False) -> dict:
    """PENENTU TUNGGAL batal setoran (#13): dipakai POST /void (bl tulis, kunci=True), POST /void/preview dan aksi_tersedia detail (bl pratinjau, READ ONLY).
    Setoran -> sudah batal -> lalu penentu void Uang Masuk (KT.rencana_void_manual: rekon, periode, jurnal balik, saldo)."""
    kosong = {"blocks": bl.daftar, "baris": [], "saldo": [], "tx": None, "je": None, "jumlah": Decimal(0), "batch": None}
    b = await conn.fetchrow(SQL_BATCH_BACA if kunci else SQL_BATCH_LIHAT, batch_id, tid)
    if not b:
        bl.galat("SETORAN_TIDAK_DITEMUKAN", 404, PESAN["SETORAN_TIDAK_DITEMUKAN"])
        return kosong
    if b["status"] == "void" or b["bt_status"] == "VOIDED":
        bl.galat("SETORAN_SUDAH_DIBATALKAN", 409, PESAN["SETORAN_SUDAH_DIBATALKAN"])
        return {**kosong, "batch": b}
    if kunci:
        await KT.kunci_void_manual(conn, b["bank_transaction_id"])
    r = await KT.rencana_void_manual(conn, tid, b["bank_transaction_id"], alasan, bl, kunci=kunci)
    return {**r, "batch": b}


def aksi_tersedia(r: dict) -> dict:
    """Detail: aksi batal dari blok penentu yang SAMA (rencana_batal pratinjau)."""
    blok = (r.get("blocks") or [None])[0]
    return {"batal": {"boleh": blok is None, "kode": blok["code"] if blok else None, "pesan": blok["message"] if blok else None}}


async def batal(conn, ctx: dict, batch_id, alasan: str, KT) -> dict:
    """Void setoran = void Uang Masuk yang ada (jurnal pembalik, pagar periode/rekon) lalu item dilepas -> penerimaan kembali menunggu.
    Satu-satunya PENULIS batal; pemeriksaan = rencana_batal (sama dgn /void/preview)."""
    tid = ctx["tenant_id"]
    await conn.execute(SQL_KUNCI, f"BANK_DEPOSIT_BATCH:{batch_id}")
    r = await rencana_batal(conn, tid, batch_id, alasan, Blok(False), KT, kunci=True)
    b = r["batch"]
    v = await KT.tulis_void_manual(conn, ctx, b["bank_transaction_id"], alasan, r)
    await conn.execute(SQL_ITEM_LEPAS, batch_id, tid)
    await conn.execute(SQL_BATCH_VOID, batch_id, tid, alasan)
    return {"id": str(batch_id), "status": "void", "reversal_journal_id": str(v["reversal_journal_id"])}
