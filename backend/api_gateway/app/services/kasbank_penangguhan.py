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
    """Dipakai penjaga void mutasi asal: ada jurnal pengakuan POSTED (tenant-bersaring) untuk mutasi ini?"""
    return (await conn.fetchval("SELECT EXISTS (SELECT 1 FROM journal_entries WHERE tenant_id = $1 AND source_type = $2 AND source_id = $3 AND status = 'POSTED')",
                                tid, SUMBER, tx_id)) is True


async def rencana_akui(conn, tid: str, tx_id, body: AkuiPenangguhanRequest, bl: Blok, kunci: bool = False) -> dict:
    """POST /api/bank-transactions/{id}/akui-penangguhan (+/preview). Urutan blok = urutan pemeriksaan. kunci=True (tulis) -> FOR UPDATE mutasi."""
    hasil = {"blocks": bl.daftar, "peringatan": bl.peringatan, "baris": [], "saldo": [], "tx": None, "je": None, "jumlah": Decimal(0), "sisa": Decimal(0), "keluar": None}
    if not await flag_aktif(conn, tid):
        bl.galat("FITUR_PENANGGUHAN_MATI", 400, "Penangguhan belum aktif untuk usaha ini.")
        return hasil
    tx = await conn.fetchrow(KT.SQL_MUTASI_VOID + (" FOR UPDATE OF bt" if kunci else ""), tx_id, tid)
    if not tx:
        bl.galat("MUTASI_TIDAK_DITEMUKAN", 404, "Mutasi tidak ditemukan di usaha ini.")
        return hasil
    hasil["tx"] = tx
    if not tx["asal_sah"] or not tx["journal_id"]:
        bl.galat("BUKAN_MUTASI_MANUAL", 400, "Penangguhan hanya untuk Uang Masuk/Keluar manual.")
        return hasil
    if tx["status"] == "VOIDED":
        bl.galat("MUTASI_SUDAH_DIBATALKAN", 400, "Mutasi ini sudah dibatalkan.")
        return hasil
    je = await conn.fetchrow("SELECT id, journal_number, reversed_by_id FROM journal_entries WHERE id = $1 AND tenant_id = $2", tx["journal_id"], tid)
    hasil["je"] = je
    if je is None or je["reversed_by_id"]:
        bl.galat("JURNAL_SUDAH_DIBALIK", 409, "Jurnal mutasi ini sudah dibalik.")
        return hasil
    keluar = tx["transaction_type"] != "deposit"
    hasil["keluar"] = keluar
    lines = await conn.fetch("SELECT account_id, debit, credit FROM journal_lines WHERE journal_id = $1", je["id"])
    # akun dimuka = SATU-SATUNYA baris non-rekening di sisi lawan (keluar: debit; masuk: kredit); banyak baris (multibaris) belum didukung
    sisi = [x for x in lines if x["account_id"] != tx["bank_coa_id"] and _d(x["debit" if keluar else "credit"]) > 0]
    if len(sisi) != 1:
        bl.galat("AKUN_DIMUKA_TIDAK_TUNGGAL", 400, "Mutasi ini tidak punya satu akun dimuka yang jelas (mutasi multi-baris belum bisa ditangguhkan).")
        return hasil
    dimuka = sisi[0]["account_id"]
    nilai = _d(sisi[0]["debit" if keluar else "credit"])
    ad = await conn.fetchrow("SELECT id, account_type FROM chart_of_accounts WHERE id = $1 AND tenant_id = $2", dimuka, tid)
    if not ad or ad["account_type"] != ("ASSET" if keluar else "LIABILITY"):
        bl.galat("AKUN_BUKAN_PENANGGUHAN", 400, "Akun lawan mutasi ini bukan akun %s." % ("beban dibayar di muka (aset)" if keluar else "pendapatan diterima di muka (kewajiban)"))
        return hasil
    akui = KT._uuid(bl, body.akun_pengakuan_id, "AKUN_PENGAKUAN_TIDAK_SAH", "Akun pengakuan tidak valid.")
    tujuan = await conn.fetchrow("SELECT id, account_type, is_header FROM chart_of_accounts WHERE id = $1 AND tenant_id = $2", akui, tid) if akui else None
    if akui and not tujuan:
        bl.galat("AKUN_PENGAKUAN_TIDAK_DITEMUKAN", 400, "Akun pengakuan tidak ditemukan.")
    elif tujuan and (tujuan["is_header"] or tujuan["account_type"] not in (TIPE_BEBAN if keluar else TIPE_PENDAPATAN)):
        bl.galat("AKUN_PENGAKUAN_SALAH_JENIS", 400, "Akun pengakuan harus akun %s (bukan akun induk)." % ("beban" if keluar else "pendapatan"))
    await periode_terbuka(conn, tid, body.tanggal, bl)
    pernah = await sudah_diakui(conn, tid, tx_id, dimuka) if keluar else -await sudah_diakui(conn, tid, tx_id, dimuka)
    sisa = nilai - pernah
    hasil["sisa"] = sisa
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
