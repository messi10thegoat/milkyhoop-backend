"""Penyesuaian selisih rekonsiliasi (K&B #8; GO pemilik LANGSUNG 5 Des, ikut Accurate) — flag gelap `rekon_penyesuaian_v1`.
Mati = REKON-LAMA-PAGAR persis (penyesuaian ditolak, selisih wajib 0). Nyala: /complete menerima `adjustments` BERTANDA yang
Σ-nya SAMA PERSIS dengan selisih (positif = bank lebih besar -> akun pendapatan lain; negatif -> akun beban). SATU penentu
`rencana()` untuk pratinjau (Tinjau) dan penulis. Jurnal REK-… bertanggal akhir periode rekening koran; koreksi sesudahnya
lewat mutasi Kas & Bank berlawanan (pembalikan jurnal umum ditolak supaya mutasi bank tak yatim)."""
import uuid
from decimal import Decimal
from uuid import UUID

from fastapi import HTTPException

from . import rekon_selisih as RS
from . import teks_galat as tg

FLAG = "rekon_penyesuaian_v1"
AWALAN = "REK-"
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
TIPE_AKUN = ("EXPENSE", "OTHER_EXPENSE", "REVENUE", "OTHER_INCOME")
SQL_AKUN = "SELECT id, account_code, name, account_type, is_active, is_header FROM chart_of_accounts WHERE tenant_id = $1 AND id = ANY($2::uuid[])"
SQL_REKENING = """SELECT ba.id, ba.coa_id, c.account_code, c.name FROM bank_accounts ba JOIN chart_of_accounts c ON c.id = ba.coa_id AND c.tenant_id = ba.tenant_id
WHERE ba.id = $1 AND ba.tenant_id = $2"""
SQL_PERIODE = "SELECT status, period_name FROM fiscal_periods WHERE tenant_id = $1 AND $2 BETWEEN start_date AND end_date ORDER BY start_date DESC LIMIT 1"


async def aktif(conn, tid: str) -> bool:
    return (await conn.fetchval(SQL_FLAG, tid, FLAG)) is True


def _sen(x) -> Decimal:
    return Decimal(str(x)).quantize(Decimal("0.01"))


def _blok(code, message):
    return {"code": code, "message": message}


async def rencana(conn, tid: str, sesi, penyesuaian) -> dict:
    """sesi: id, account_id, saldo awal/akhir, statement_end_date. -> {selisih, blocks, baris:[(coa, debit, kredit, memo)], butir, rekening, tanggal}."""
    tercocok = await conn.fetchval(RS.SQL_TERCOCOK_BERTANDA, sesi["id"], tid)
    selisih = RS.hitung(sesi["statement_beginning_balance"], sesi["statement_ending_balance"], tercocok)
    out = {"selisih": selisih, "blocks": [], "baris": [], "butir": [], "rekening": None, "tanggal": sesi["statement_end_date"]}
    if not penyesuaian:
        st = RS.status_selesai(selisih)
        if not st["can_complete"]:
            out["blocks"].append(_blok(st["blocked_code"], st["blocked_message"]))
        return out
    if selisih is None or selisih == 0:
        out["blocks"].append(_blok("REKON_PENYESUAIAN_TAK_PERLU", "Selisih sudah nol atau belum bisa dihitung, jadi penyesuaian tidak diperlukan."))
        return out
    butir, ids = [], []
    for p in penyesuaian:
        try:
            ids.append(UUID(str(p.account_id)))
        except ValueError:
            out["blocks"].append(_blok("REKON_AKUN_TIDAK_SAH", "Akun penyesuaian tidak dikenal."))
            return out
        butir.append({"type": p.type, "amount": _sen(p.amount), "description": p.description.strip(), "account_id": ids[-1]})
    akun = {r["id"]: r for r in await conn.fetch(SQL_AKUN, tid, ids)}
    for b in butir:
        a = akun.get(b["account_id"])
        if not a or not a["is_active"] or a["is_header"] or a["account_type"] not in TIPE_AKUN:
            out["blocks"].append(_blok("REKON_AKUN_TIDAK_SAH", "Akun penyesuaian harus akun beban atau pendapatan yang aktif (bukan akun induk)."))
            return out
        if b["amount"] == 0:
            out["blocks"].append(_blok("REKON_NOMINAL_NOL", "Nominal penyesuaian tidak boleh nol."))
            return out
        b["account_code"], b["account_name"] = a["account_code"], a["name"]
    jumlah = sum((b["amount"] for b in butir), Decimal("0"))
    if jumlah != selisih:
        out["blocks"].append(_blok("REKON_PENYESUAIAN_TIDAK_PAS", f"Total penyesuaian {tg.rp(abs(jumlah))} {'(tambah)' if jumlah >= 0 else '(kurang)'} "
                                   f"harus sama persis dengan selisih {tg.rp(abs(selisih))} {'(tambah)' if selisih > 0 else '(kurang)'}."))
        return out
    try:
        from .pagar_akun_modul import pagar_akun_modul
        await pagar_akun_modul(conn, tid, ids)
    except HTTPException as e:
        out["blocks"].append(_blok("REKON_AKUN_MILIK_MODUL", str(e.detail)))
        return out
    rek = await conn.fetchrow(SQL_REKENING, sesi["account_id"], tid)
    if not rek:
        out["blocks"].append(_blok("REKON_REKENING_TIDAK_ADA", "Rekening sesi ini tidak ditemukan."))
        return out
    per = await conn.fetchrow(SQL_PERIODE, tid, sesi["statement_end_date"])
    if per and per["status"] in ("CLOSED", "LOCKED"):
        out["blocks"].append(_blok("PERIODE_DITUTUP", tg.periode_tertutup(per["period_name"], per["status"])))
        return out
    nol = Decimal("0")
    baris = [(rek["coa_id"], max(selisih, nol), max(-selisih, nol), "Penyesuaian rekonsiliasi")]
    baris += [(b["account_id"], max(-b["amount"], nol), max(b["amount"], nol), b["description"]) for b in butir]
    from . import kasbank_tulis as KT
    for k in await KT.tolak_kas_minus_baris(conn, tid, baris, KT.Blok(True)):
        out["blocks"].append({x: y for x, y in k.items() if x != "status"})
    out.update(baris=baris, butir=butir, rekening=rek)
    return out


def tampil(r: dict) -> dict:
    """Bentuk pratinjau (Tinjau): angka dan kalimat dari server."""
    from .teks_giro_anggaran import uang_text
    nama = {b["account_id"]: (b["account_code"], b["account_name"]) for b in r["butir"]}
    if r["rekening"]:
        nama[r["rekening"]["coa_id"]] = (r["rekening"]["account_code"], r["rekening"]["name"])
    return {"can_complete": not r["blocks"], "blocks": r["blocks"], "difference": None if r["selisih"] is None else float(r["selisih"]),
            "difference_text": None if r["selisih"] is None else uang_text(r["selisih"]), "journal_date": r["tanggal"].isoformat(),
            "journal_lines": [{"account_id": str(a), "account_code": nama[a][0], "account_name": nama[a][1], "debit": float(d), "credit": float(k),
                               "debit_text": uang_text(d), "credit_text": uang_text(k), "memo": m} for a, d, k, m in r["baris"]]}


async def tulis(conn, ctx: dict, sesi, r: dict) -> uuid.UUID:
    """Di dalam transaksi /complete (sesudah kunci). DRAFT -> baris -> POSTED; mirror mutasi bank sudah-rekon; catat butir."""
    tid, uid, jid = ctx["tenant_id"], ctx.get("user_id"), uuid.uuid4()
    selisih = r["selisih"]
    total = sum((b[1] for b in r["baris"]), Decimal("0"))
    nomor = f"{AWALAN}{uuid.uuid4().hex[:8].upper()}"
    await conn.execute(
        """INSERT INTO journal_entries (id, tenant_id, journal_number, journal_date, description, source_type, source_id, status, total_debit, total_credit, created_by)
           VALUES ($1, $2, $3, $4, $5, 'RECONCILIATION_ADJUSTMENT', $6, 'DRAFT', $7, $7, $8)""",
        jid, tid, nomor, r["tanggal"], f"Penyesuaian rekonsiliasi {r['rekening']['name']}", str(sesi["id"]), total, uid)
    for n, (akun, debit, kredit, memo) in enumerate(r["baris"], 1):
        await conn.execute("INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1,$2,$3,$4,$5,$6,$7)",
                           uuid.uuid4(), jid, n, akun, debit, kredit, memo)
    await conn.execute("UPDATE journal_entries SET status = 'POSTED' WHERE id = $1", jid)
    await conn.execute(
        """INSERT INTO bank_transactions (id, tenant_id, bank_account_id, transaction_date, transaction_type, amount, running_balance, reference_type,
               reference_id, reference_number, description, journal_id, status, origin_type, created_by, is_reconciled, reconciled_at, reconciled_session_id)
           VALUES ($1,$2,$3,$4,'adjustment',$5,0,'reconciliation',$6,$7,$8,$9,'POSTED','SYSTEM',$10,true,now(),$6)""",
        uuid.uuid4(), tid, sesi["account_id"], r["tanggal"], selisih, sesi["id"], nomor, "Penyesuaian rekonsiliasi", jid, uid)
    for b in r["butir"]:
        await conn.execute(
            """INSERT INTO reconciliation_adjustments (id, session_id, tenant_id, type, amount, description, account_id, journal_entry_id, created_by, created_at)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,now())""",
            uuid.uuid4(), sesi["id"], tid, b["type"], b["amount"], b["description"], b["account_id"], jid, uid)
    return jid
