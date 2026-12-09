"""BUG-510 (BE4, putusan pemilik 9 Des 2026 butir 3 + MASTER): PENANGGUHAN beban/pendapatan MANUAL, tanpa migrasi, tanpa tabel (flag kasbank_penangguhan_v1, gelap).
Penangguhan = Uang Keluar/Masuk biasa yang akun lawannya akun "dibayar dimuka" (ASSET) / "diterima di muka" (LIABILITY) -- sudah bisa hari ini.
Aksi BARU "Akui": jurnal pengakuan Dr beban / Cr akun dimuka (keluar) atau Dr akun diterima-di-muka / Cr pendapatan (masuk), source_type KASBANK_AKUI, source_id = id mutasi asal.
SISA tangguhan = nilai baris asal - jurnal pengakuan POSTED (Law 1/16: dihitung dari jurnal). Void mutasi asal ditolak bila sudah ada pengakuan (lihat KT.rencana_void_manual)."""
import uuid as uuid_module
from datetime import date
from decimal import Decimal
from typing import Optional

from pydantic import BaseModel, Field

from . import kasbank_tulis as KT
from . import nomor_jurnal as NJ
from .bayar_keluar_rencana import Blok, periode_terbuka

FLAG = "kasbank_penangguhan_v1"
SUMBER = "KASBANK_AKUI"
TIPE_BEBAN = ("EXPENSE", "OTHER_EXPENSE")
TIPE_PENDAPATAN = ("REVENUE", "OTHER_INCOME")


class AkuiPenangguhanRequest(BaseModel):
    akun_pengakuan_id: str = Field(..., description="Keluar: akun beban. Masuk: akun pendapatan")
    jumlah: Decimal = Field(..., gt=0, description="Nilai yang diakui sekarang (<= sisa tangguhan)")
    tanggal: date = Field(..., description="Tanggal pengakuan (mis. akhir bulan)")
    keterangan: Optional[str] = Field(None, max_length=300)


def _d(x) -> Decimal:
    return Decimal(str(x)) if x is not None else Decimal(0)


async def flag_aktif(conn, tid: str) -> bool:
    return (await conn.fetchval("SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)", tid, FLAG)) is True


async def kunci_akui(conn, tx_id) -> None:
    """Law 13: kunci advisory per mutasi asal, PERTAMA -- dua Akui serentak tak boleh sama-sama lolos cek sisa."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"BANK_TX_AKUI:{tx_id}")


async def sudah_diakui(conn, tid: str, tx_id, akun_dimuka) -> Decimal:
    """Σ pengakuan POSTED pada akun dimuka untuk mutasi ini. Keluar: kredit-debit akun dimuka; masuk: debit-kredit -- dipanggil dgn arah via tanda. Saring tenant+source_type+source_id."""
    return _d(await conn.fetchval(
        "SELECT COALESCE(SUM(jl.credit - jl.debit), 0) FROM journal_lines jl JOIN journal_entries e ON e.id = jl.journal_id "
        "WHERE e.tenant_id = $1 AND e.source_type = $2 AND e.source_id = $3 AND e.status = 'POSTED' AND jl.account_id = $4",
        tid, SUMBER, tx_id, akun_dimuka))


async def ada_pengakuan(conn, tid: str, tx_id) -> bool:
    """Dipakai penjaga void mutasi asal: ada jurnal pengakuan AKTIF (POSTED, bukan pembalik, belum dibalik; tenant-bersaring) untuk mutasi ini?"""
    return (await conn.fetchval("SELECT EXISTS (SELECT 1 FROM journal_entries WHERE tenant_id = $1 AND source_type = $2 AND source_id = $3 AND status = 'POSTED' "
                                "AND reversal_of_id IS NULL AND reversed_by_id IS NULL)",
                                tid, SUMBER, tx_id)) is True


async def _dasar(conn, tid: str, tx_id, bl: Blok, kunci: bool = False) -> Optional[dict]:
    """Bagian BERSAMA Akui + 'tersedia': flag, mutasi manual sah, jurnal asli, satu akun dimuka, jenisnya, SISA dari jurnal. Blok -> None (blok sudah dicatat di bl)."""
    if not await flag_aktif(conn, tid):
        bl.galat("FITUR_PENANGGUHAN_MATI", 400, "Penangguhan belum aktif untuk usaha ini.")
        return None
    tx = await conn.fetchrow(KT.SQL_MUTASI_VOID + (" FOR UPDATE OF bt" if kunci else ""), tx_id, tid)
    if not tx:
        bl.galat("MUTASI_TIDAK_DITEMUKAN", 404, "Mutasi tidak ditemukan di usaha ini.")
        return None
    if not tx["asal_sah"] or not tx["journal_id"]:
        bl.galat("BUKAN_MUTASI_MANUAL", 400, "Penangguhan hanya untuk Uang Masuk/Keluar manual.")
        return None
    if tx["status"] == "VOIDED":
        bl.galat("MUTASI_SUDAH_DIBATALKAN", 400, "Mutasi ini sudah dibatalkan.")
        return None
    je = await conn.fetchrow("SELECT id, journal_number, reversed_by_id FROM journal_entries WHERE id = $1 AND tenant_id = $2", tx["journal_id"], tid)
    if je is None or je["reversed_by_id"]:
        bl.galat("JURNAL_SUDAH_DIBALIK", 409, "Jurnal mutasi ini sudah dibalik.")
        return None
    keluar = tx["transaction_type"] != "deposit"
    lines = await conn.fetch("SELECT account_id, debit, credit FROM journal_lines WHERE journal_id = $1", je["id"])
    # akun dimuka = SATU-SATUNYA baris non-rekening di sisi lawan (keluar: debit; masuk: kredit); banyak baris (multibaris) belum didukung
    sisi = [x for x in lines if x["account_id"] != tx["bank_coa_id"] and _d(x["debit" if keluar else "credit"]) > 0]
    if len(sisi) != 1:
        bl.galat("AKUN_DIMUKA_TIDAK_TUNGGAL", 400, "Mutasi ini tidak punya satu akun dimuka yang jelas (mutasi multi-baris belum bisa ditangguhkan).")
        return None
    dimuka = sisi[0]["account_id"]
    nilai = _d(sisi[0]["debit" if keluar else "credit"])
    ad = await conn.fetchrow("SELECT id, account_type FROM chart_of_accounts WHERE id = $1 AND tenant_id = $2", dimuka, tid)
    if not ad or ad["account_type"] != ("ASSET" if keluar else "LIABILITY"):
        bl.galat("AKUN_BUKAN_PENANGGUHAN", 400, "Akun lawan mutasi ini bukan akun %s." % ("beban dibayar di muka (aset)" if keluar else "pendapatan diterima di muka (kewajiban)"))
        return None
    pernah = await sudah_diakui(conn, tid, tx_id, dimuka) if keluar else -await sudah_diakui(conn, tid, tx_id, dimuka)
    return {"tx": tx, "je": je, "keluar": keluar, "dimuka": dimuka, "nilai": nilai, "sisa": nilai - pernah}


async def tersedia(conn, tid: str, tx_id) -> dict:
    """Untuk detail mutasi (aksi_tersedia.akui_penangguhan): {tersedia, alasan, sisa}. Penentu SAMA dgn Akui (_dasar) -- bukan salinan aturan di tempat lain."""
    bl = Blok(True)
    d = await _dasar(conn, tid, tx_id, bl)
    if d is None:
        return {"tersedia": False, "alasan": bl.daftar[0]["message"], "sisa": None}
    if d["sisa"] <= 0:
        return {"tersedia": False, "alasan": "Seluruh penangguhan sudah diakui.", "sisa": "0"}
    return {"tersedia": True, "alasan": None, "sisa": str(d["sisa"])}


async def rencana_akui(conn, tid: str, tx_id, body: AkuiPenangguhanRequest, bl: Blok, kunci: bool = False) -> dict:
    """POST /api/bank-transactions/{id}/akui-penangguhan (+/preview). Urutan blok = urutan pemeriksaan. kunci=True (tulis) -> FOR UPDATE mutasi."""
    hasil = {"blocks": bl.daftar, "peringatan": bl.peringatan, "baris": [], "saldo": [], "tx": None, "je": None, "jumlah": Decimal(0), "sisa": Decimal(0), "keluar": None}
    d = await _dasar(conn, tid, tx_id, bl, kunci)
    if d is None:
        return hasil
    tx, je, keluar, dimuka, sisa = d["tx"], d["je"], d["keluar"], d["dimuka"], d["sisa"]
    hasil.update(tx=tx, je=je, keluar=keluar, sisa=sisa, sisa_tangguhan=sisa)
    akui = KT._uuid(bl, body.akun_pengakuan_id, "AKUN_PENGAKUAN_TIDAK_SAH", "Akun pengakuan tidak valid.")
    tujuan = await conn.fetchrow("SELECT id, account_type, is_header FROM chart_of_accounts WHERE id = $1 AND tenant_id = $2", akui, tid) if akui else None
    if akui and not tujuan:
        bl.galat("AKUN_PENGAKUAN_TIDAK_DITEMUKAN", 400, "Akun pengakuan tidak ditemukan.")
    elif tujuan and (tujuan["is_header"] or tujuan["account_type"] not in (TIPE_BEBAN if keluar else TIPE_PENDAPATAN)):
        bl.galat("AKUN_PENGAKUAN_SALAH_JENIS", 400, "Akun pengakuan harus akun %s (bukan akun induk)." % ("beban" if keluar else "pendapatan"))
    await periode_terbuka(conn, tid, body.tanggal, bl)
    jumlah = _d(body.jumlah)
    if jumlah > sisa:
        bl.galat("SISA_TANGGUHAN_KURANG", 400, "Jumlah melebihi sisa tangguhan (sisa %s)." % sisa)
    if bl.daftar or tujuan is None:
        return hasil
    memo = body.keterangan or ("Pengakuan beban ditangguhkan - %s" % je["journal_number"] if keluar else "Pengakuan pendapatan ditangguhkan - %s" % je["journal_number"])
    hasil["jumlah"] = jumlah
    hasil["baris"] = ([(tujuan["id"], jumlah, Decimal(0), memo), (dimuka, Decimal(0), jumlah, memo)] if keluar
                      else [(dimuka, jumlah, Decimal(0), memo), (tujuan["id"], Decimal(0), jumlah, memo)])
    return hasil


async def tulis_akui(conn, ctx: dict, tx_id, body: AkuiPenangguhanRequest, r: dict) -> dict:
    """Tulis jurnal pengakuan dari rencana r (rencana_akui kunci=True, tanpa blok): DRAFT -> baris dari penentu -> POSTED (Law 20). Tanpa bank_transaction (kas tak bergerak)."""
    tid = ctx["tenant_id"]
    jid = uuid_module.uuid4()
    n = await conn.fetchval("SELECT COUNT(*) FROM journal_entries WHERE tenant_id = $1 AND source_type = $2 AND source_id = $3", tid, SUMBER, tx_id)
    nomor = await NJ.nomor_jurnal_dokumen(conn, tid, f"AKUI-{r['je']['journal_number']}-{int(n) + 1}", "AKUI")
    await conn.execute(
        "INSERT INTO journal_entries (id, tenant_id, journal_number, journal_date, description, source_type, source_id, status, total_debit, total_credit, created_by) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7, 'DRAFT', $8, $8, $9)",
        jid, tid, nomor, body.tanggal, f"Pengakuan penangguhan {r['je']['journal_number']}", SUMBER, tx_id, r["jumlah"], ctx["user_id"])
    for i, (akun_id, debit, kredit, memo) in enumerate(r["baris"], 1):
        await conn.execute("INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1, $2, $3, $4, $5, $6, $7)",
                           uuid_module.uuid4(), jid, i, akun_id, debit, kredit, memo)
    await conn.execute("UPDATE journal_entries SET status = 'POSTED' WHERE id = $1", jid)
    return {"journal_id": jid, "journal_number": nomor, "sisa_sesudah": r["sisa"] - r["jumlah"]}


class BatalAkuiRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=500, description="Alasan batal pengakuan")


async def rencana_batal_akui(conn, tid: str, tx_id, journal_id, bl: Blok, kunci: bool = False) -> dict:
    """POST /api/bank-transactions/{id}/akui-penangguhan/{journal_id}/batal. Jurnal pengakuan (source KASBANK_AKUI + source_id=mutasi asal, tenant-bersaring) dibalik;
    sisa tangguhan naik lagi karena pembalik memakai source yang sama (dihitung dari jurnal). Kunci advisory = kunci Akui (kunci_akui)."""
    hasil = {"blocks": bl.daftar, "peringatan": bl.peringatan, "baris": [], "saldo": [], "je": None, "jumlah": Decimal(0)}
    if not await flag_aktif(conn, tid):
        bl.galat("FITUR_PENANGGUHAN_MATI", 400, "Penangguhan belum aktif untuk usaha ini.")
        return hasil
    jid = KT._uuid(bl, journal_id, "PENGAKUAN_TIDAK_SAH", "Pengakuan tidak valid.")
    je = await conn.fetchrow("SELECT id, journal_number, journal_date, reversal_of_id, reversed_by_id FROM journal_entries "
                             "WHERE id = $1 AND tenant_id = $2 AND source_type = $3 AND source_id = $4 AND status = 'POSTED'" + (" FOR UPDATE" if kunci else ""),
                             jid, tid, SUMBER, tx_id) if jid else None
    if jid and je is None:
        bl.galat("PENGAKUAN_TIDAK_DITEMUKAN", 404, "Pengakuan penangguhan tidak ditemukan untuk mutasi ini.")
        return hasil
    if je is None:
        return hasil
    hasil["je"] = je
    if je["reversal_of_id"] is not None:
        bl.galat("PENGAKUAN_ITU_PEMBALIK", 400, "Ini jurnal pembalik, bukan pengakuan.")
        return hasil
    if je["reversed_by_id"]:
        bl.galat("PENGAKUAN_SUDAH_DIBATALKAN", 400, "Pengakuan ini sudah dibatalkan.")
        return hasil
    await periode_terbuka(conn, tid, je["journal_date"], bl)
    await periode_terbuka(conn, tid, await KT.tanggal_dokumen(conn, tid), bl)
    lines = await conn.fetch("SELECT * FROM journal_lines WHERE journal_id = $1 ORDER BY line_number", je["id"])
    hasil["baris"], hasil["jumlah"] = KT._balik(lines), sum((_d(x["debit"]) for x in lines), Decimal(0))
    return hasil


async def tulis_batal_akui(conn, ctx: dict, tx_id, alasan: str, r: dict) -> dict:
    """Jurnal PEMBALIK RV-<nomor pengakuan> (DRAFT -> baris tertukar -> POSTED; asli TETAP POSTED + reversed_by_id, Law 2). Source sama (KASBANK_AKUI, mutasi asal)."""
    tid, je = ctx["tenant_id"], r["je"]
    hari_ini = await KT.tanggal_dokumen(conn, tid)
    rid = uuid_module.uuid4()
    nomor = await NJ.nomor_jurnal_dokumen(conn, tid, f"RV-{je['journal_number']}", "AKUI")
    await conn.execute(
        "INSERT INTO journal_entries (id, tenant_id, journal_number, journal_date, description, source_type, source_id, reversal_of_id, status, total_debit, total_credit, created_by) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, 'DRAFT', $9, $9, $10)",
        rid, tid, nomor, hari_ini, f"Batal pengakuan {je['journal_number']} - {alasan}", SUMBER, tx_id, je["id"], r["jumlah"], ctx["user_id"])
    for i, (akun_id, debit, kredit, memo) in enumerate(r["baris"], 1):
        await conn.execute("INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1, $2, $3, $4, $5, $6, $7)",
                           uuid_module.uuid4(), rid, i, akun_id, debit, kredit, memo)
    await conn.execute("UPDATE journal_entries SET status = 'POSTED' WHERE id = $1", rid)    # Law 20
    await conn.execute("UPDATE journal_entries SET reversed_by_id = $2, reversed_at = NOW() WHERE id = $1 AND tenant_id = $3", je["id"], rid, tid)
    return {"reversal_journal_id": rid, "reversal_number": nomor}


async def daftar_akui(conn, tid: str, tx_id) -> Optional[dict]:
    """GET /api/bank-transactions/{id}/akui-penangguhan: pengakuan (bukan pembalik) per mutasi asal, tenant+source_type+source_id disaring.
    status: POSTED = aktif, VOID = sudah dibalik (reversal_journal_id terisi). None = mutasi tak ada di tenant ini."""
    tx = await conn.fetchrow("SELECT id, transaction_type FROM bank_transactions WHERE id = $1 AND tenant_id = $2", tx_id, tid)
    if tx is None:
        return None
    keluar = tx["transaction_type"] != "deposit"
    kop = await conn.fetch(
        "SELECT e.id, e.journal_number, e.journal_date, e.reversed_by_id, e.created_at FROM journal_entries e "
        "WHERE e.tenant_id = $1 AND e.source_type = $2 AND e.source_id = $3 AND e.status = 'POSTED' AND e.reversal_of_id IS NULL ORDER BY e.journal_date, e.created_at", tid, SUMBER, tx_id)
    baris = await conn.fetch(
        "SELECT jl.journal_id, jl.account_id, c.account_code, c.name, jl.debit, jl.credit FROM journal_lines jl JOIN journal_entries e ON e.id = jl.journal_id AND e.tenant_id = $1 "
        "LEFT JOIN chart_of_accounts c ON c.id = jl.account_id AND c.tenant_id = $1 "
        "WHERE e.source_type = $2 AND e.source_id = $3 AND e.reversal_of_id IS NULL ORDER BY jl.journal_id, jl.line_number", tid, SUMBER, tx_id)
    per = {}
    for b in baris:
        per.setdefault(b["journal_id"], []).append(b)
    items = []
    for e in kop:
        ls = per.get(e["id"], [])
        sisi = [x for x in ls if _d(x["debit" if keluar else "credit"]) > 0]   # sisi pengakuan: keluar = akun beban (debit); masuk = akun pendapatan (kredit)
        a = sisi[0] if sisi else None
        items.append({"journal_id": str(e["id"]), "journal_number": e["journal_number"], "tanggal": e["journal_date"].isoformat() if e["journal_date"] else None,
                      "jumlah": str(sum((_d(x["debit"]) for x in ls), Decimal(0))),
                      "akun": ({"id": str(a["account_id"]), "kode": a["account_code"], "nama": a["name"]} if a else None),
                      "status": "VOID" if e["reversed_by_id"] else "POSTED",
                      "reversal_journal_id": str(e["reversed_by_id"]) if e["reversed_by_id"] else None})
    return {"items": items, "total": len(items)}
