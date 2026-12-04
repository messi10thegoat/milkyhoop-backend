"""UJI NYATA rekon impor+cocok (4 Des 2026, TIKET TINGGI 500): kaos-biru-konveksi, PG nyata, SATU transaksi luar SELALU di-ROLLBACK (net 0).
Memanggil handler rute ASLI (bukan mock) untuk SEMUA jalur pemanggil update_reconciliation_session_stats:
  impor · re-import · match (cocok) · unmatch (lepas) · auto-match · catat dari baris (create_transaction_from_line) · categorize
dan memeriksa 'difference' sesi = saldo koran akhir − (awal + Σ baris tercocok bertanda)."""
import asyncio, io, json, os, sys, uuid
from datetime import date
sys.path.insert(0, "/app/backend/api_gateway"); os.environ.setdefault("OPENAI_API_KEY", "x")
import asyncpg
from decimal import Decimal as D
from fastapi import HTTPException
from starlette.datastructures import UploadFile
from starlette.requests import Request

T = "kaos-biru-konveksi"
HARI = date.today()
gagal = []


def cek(ok, l, i=""):
    print(("PASS " if ok else "FAIL ") + l + (f" | {i}" if i else ""), flush=True)
    if not ok: gagal.append(l)


def req(uid):
    async def receive(): return {"type": "http.request", "body": b"", "more_body": False}
    r = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "query_string": b""}, receive)
    r.state.user = {"tenant_id": T, "user_id": str(uid), "role": "ADMIN"}
    return r


async def main():
    c = await asyncpg.connect(os.environ["DATABASE_URL"])
    assert await c.fetchval('SELECT 1 FROM "Tenant" WHERE id = $1', T)
    await c.execute("SELECT set_config('app.tenant_id', $1, false)", T)

    class Kon:
        def __getattr__(s, a): return getattr(c, a)
        def transaction(s, **kw): return c.transaction()
    k = Kon()

    class CM:
        async def __aenter__(s): return k
        async def __aexit__(s, *a): return False
        def __await__(s): return asyncio.sleep(0, k).__await__()
    class Pool:
        def acquire(s): return CM()
    async def gp(): return Pool()
    from app.routers import bank_reconciliation as RC
    from app.schemas.bank_reconciliation import AutoMatchRequest, CreateSessionRequest, CreateTransactionFromLineRequest, MatchRequest
    RC.get_pool = gp
    adm = await c.fetchval('SELECT id FROM "User" WHERE "tenantId" = $1 AND role = \'ADMIN\' ORDER BY "createdAt" LIMIT 1', T)
    A = await c.fetchrow("SELECT id, coa_id FROM bank_accounts WHERE tenant_id = $1 AND account_name = 'BCA Operasional'", T)
    modal = await c.fetchval("SELECT id FROM chart_of_accounts WHERE tenant_id = $1 AND account_code = '3-10100'", T)
    n_awal = {t: await c.fetchval(f"SELECT count(*) FROM {t} WHERE tenant_id = $1", T)
              for t in ("bank_transactions", "journal_entries", "reconciliation_sessions", "bank_statement_lines_v2", "reconciliation_matches")}

    async def coba(aw):
        sp = c.transaction(); await sp.start()
        try:
            r = await aw; await sp.commit(); return "OK", r
        except HTTPException as e:
            await sp.rollback(); return f"{e.status_code}: {e.detail}", e
        except Exception as e:  # noqa: BLE001
            await sp.rollback(); return f"GALAT {type(e).__name__}: {str(e)[:200]}", e

    async def sesi(sid):
        return await c.fetchrow("SELECT statement_beginning_balance AS b, statement_ending_balance AS e, cleared_balance AS cb, difference AS d, status FROM reconciliation_sessions WHERE id = $1", sid)

    async def koheren(sid, label):
        s = await sesi(sid)
        tercocok = await c.fetchval("SELECT COALESCE(SUM(CASE WHEN type = 'credit' THEN amount ELSE -amount END), 0) FROM bank_statement_lines_v2 WHERE session_id = $1 AND match_status = 'matched'", sid)
        want = D(s["e"]) - (D(s["b"]) + D(tercocok))
        cek(D(s["d"]) == want and D(s["cb"]) == D(tercocok), f"{label}: difference = akhir − (awal + Σ tercocok) dan cleared_balance = Σ tercocok", f"d={s['d']} want={want} cb={s['cb']} tercocok={tercocok}")

    tx = c.transaction(); await tx.start()
    try:
        t1 = await c.fetchrow("SELECT id, amount, transaction_date FROM bank_transactions WHERE tenant_id = $1 AND bank_account_id = $2 AND NOT COALESCE(is_cleared, false) AND amount > 0 AND status = 'POSTED' ORDER BY transaction_date DESC LIMIT 1", T, A["id"])
        cek(t1 is not None, "prasyarat: ada mutasi buku BCA Operasional belum cair (uang masuk) untuk dicocokkan", str(t1 and (t1["id"], t1["amount"])))
        ttl = lambda d: d.strftime("%d/%m/%Y")
        jml = int(D(t1["amount"]))
        csv_isi = ("tanggal,keterangan,jumlah,referensi\n"
                   f"{ttl(t1['transaction_date'])},UJI cocok buku,{jml},UJI-001\n"
                   f"{ttl(HARI)},UJI kategori,5000,UJI-002\n"
                   f"{ttl(HARI)},UJI catat,7000,UJI-003\n")
        cfg = json.dumps({"format": "csv", "date_column": "tanggal", "description_column": "keterangan", "amount_column": "jumlah", "reference_column": "referensi", "date_format": "DD/MM/YYYY"})
        r, h = await coba(RC.create_session(req(adm), CreateSessionRequest(account_id=str(A["id"]), statement_date=HARI, statement_start_date=min(HARI, t1["transaction_date"]), statement_end_date=HARI,
                                                                           statement_beginning_balance=0, statement_ending_balance=100)))
        sid = uuid.UUID(h["id"] if isinstance(h, dict) else h.id) if r == "OK" else None
        cek(r == "OK" and sid, "prasyarat: sesi uji dibuat (awal 0, akhir 100)", r)
        up = lambda: UploadFile(file=io.BytesIO(csv_isi.encode()), filename="uji.csv")

        r, h = await coba(RC.import_statement(req(adm), sid, up(), cfg))
        n = await c.fetchval("SELECT count(*) FROM bank_statement_lines_v2 WHERE session_id = $1", sid)
        cek(r == "OK" and n == 3, "JALUR 1 impor: 3 baris koran masuk, tanpa 500", f"{r} baris={n}")
        await koheren(sid, "JALUR 1 impor")
        s = await sesi(sid)
        cek(D(s["e"]) == 100, "saldo akhir dialog (100) TIDAK ditimpa oleh impor tanpa baris penanda saldo", str(s["e"]))
        r, h = await coba(RC.import_statement(req(adm), sid, up(), cfg))
        n = await c.fetchval("SELECT count(*) FROM bank_statement_lines_v2 WHERE session_id = $1", sid)
        cek(r == "OK" and n == 3, "JALUR 2 re-import (hapus baris lama belum cocok, tanpa NameError tenant_id): tetap 3 baris", f"{r} baris={n}")
        await koheren(sid, "JALUR 2 re-import")

        L = {x["description"]: x["id"] for x in await c.fetch("SELECT id, description FROM bank_statement_lines_v2 WHERE session_id = $1", sid)}
        r, h = await coba(RC.create_match(req(adm), sid, MatchRequest(statement_line_id=str(L["UJI cocok buku"]), transaction_ids=[str(t1["id"])])))
        cek(r == "OK", "JALUR 3 match (cocokkan baris koran dengan mutasi buku)", r)
        if r == "OK":
            await koheren(sid, "JALUR 3 match")
            mid = await c.fetchval("SELECT id FROM reconciliation_matches WHERE session_id = $1 AND statement_line_id = $2", sid, L["UJI cocok buku"])
            s = await sesi(sid)
            cek(D(s["cb"]) == D(t1["amount"]), "cleared_balance sesi = nominal baris tercocok", f"{s['cb']} vs {t1['amount']}")
            r2, h2 = await coba(RC.remove_match(req(adm), sid, mid))
            cek(r2 == "OK", "JALUR 4 unmatch (lepas)", r2)
            if r2 == "OK":
                await koheren(sid, "JALUR 4 unmatch")
        r3, h3 = await coba(RC.auto_match(req(adm), sid, AutoMatchRequest()))
        cek(r3 == "OK", "JALUR 5 auto-match", r3)
        if r3 == "OK":
            print("INFO auto-match respons:", str(h3.model_dump() if hasattr(h3, "model_dump") else h3)[:300], flush=True)
        if r3 == "OK":
            cek(h3.matches_created >= 1 if hasattr(h3, "matches_created") else h3["matches_created"] >= 1, "JALUR 5 auto-match: benar-benar mencocokkan baris (tanggal+nominal sama dengan mutasi buku)", str(getattr(h3, "matches_created", None)))
            await koheren(sid, "JALUR 5 auto-match")
        # JALUR 6 (catat dari baris) dan 7 (categorize): DIAGNOSTIK saja. Keduanya mati sejak ditulis (kolom/lebar kolom tak cocok skema prod) dan MENULIS UANG
        # (bank_transactions tanpa jurnal / jurnal rekonsiliasi) -> menghidupkannya = aturan uang baru, BUKAN bagian perbaikan ini (tanya MASTER/pemilik). FE tak memanggilnya.
        r4, h4 = await coba(RC.create_transaction_from_line(req(adm), sid, CreateTransactionFromLineRequest(statement_line_id=str(L["UJI catat"]), type="income", account_id=str(modal), description="UJI", auto_match=True)))
        print(f"INFO JALUR 6 catat dari baris (TIDAK diperbaiki, dormant): {r4}", flush=True)
        r5, h5 = await coba(RC.categorize_statement_line(req(adm), sid, RC.CategorizeRequest(statement_line_id=str(L["UJI kategori"]), account_id=str(modal), description="UJI")))
        print(f"INFO JALUR 7 categorize (TIDAK diperbaiki, dormant): {r5}", flush=True)
    finally:
        await tx.rollback()
    n_akhir = {t: await c.fetchval(f"SELECT count(*) FROM {t} WHERE tenant_id = $1", T) for t in n_awal}
    cek(n_akhir == n_awal, "NET 0", f"{n_awal} -> {n_akhir}")
    await c.close()
    print("HASIL:", "LULUS" if not gagal else f"GAGAL {gagal}")
    sys.exit(1 if gagal else 0)

asyncio.run(main())
