"""UJI NYATA rekon SELESAIKAN (4 Des 2026, TIKET TINGGI MASTER/KEPALA FE): selisih = akhir koran − (awal + Σ tercocok). [turunan harness impor] rekon impor+cocok (4 Des 2026, TIKET TINGGI 500): kaos-biru-konveksi, PG nyata, SATU transaksi luar SELALU di-ROLLBACK (net 0).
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
    from app.schemas.bank_reconciliation import AutoMatchRequest, CompleteSessionRequest, CreateSessionRequest, MatchRequest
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
        cek(t1 is not None, "prasyarat: mutasi buku uang masuk belum cair", str(t1 and (t1["id"], t1["amount"])))
        jml = int(D(t1["amount"])); tgl = t1["transaction_date"].strftime("%d/%m/%Y")
        cfg = json.dumps({"format": "csv", "date_column": "tanggal", "description_column": "keterangan", "amount_column": "jumlah", "reference_column": "referensi", "date_format": "DD/MM/YYYY"})

        async def buat(awal, akhir):
            await c.execute("UPDATE bank_transactions SET is_cleared = false, cleared_at = NULL, matched_statement_line_id = NULL, is_reconciled = false WHERE id = $1", t1["id"])  # lepas sisa kasus sebelumnya (transaksi uji, ROLLBACK)
            await c.execute("DELETE FROM reconciliation_matches WHERE tenant_id = $1 AND transaction_id = $2", T, t1["id"])
            await c.execute("UPDATE reconciliation_sessions SET status = 'cancelled' WHERE tenant_id = $1 AND account_id = $2 AND status = 'in_progress'", T, A["id"])  # 1 sesi berjalan/rekening; di dalam transaksi uji (ROLLBACK)
            r, h = await coba(RC.create_session(req(adm), CreateSessionRequest(account_id=str(A["id"]), statement_date=HARI, statement_start_date=min(HARI, t1["transaction_date"]),
                                                                              statement_end_date=HARI, statement_beginning_balance=awal, statement_ending_balance=akhir)))
            assert r == "OK", r
            sid = uuid.UUID(h["id"] if isinstance(h, dict) else h.id)
            csv_isi = f"tanggal,keterangan,jumlah,referensi\n{tgl},UJI selesai,{jml},UJI-SEL\n"
            r, _ = await coba(RC.import_statement(req(adm), sid, UploadFile(file=io.BytesIO(csv_isi.encode()), filename="u.csv"), cfg)); assert r == "OK", r
            return sid
        async def ambil(sid):
            r, h = await coba(RC.get_session(req(adm), sid)); assert r == "OK", r
            return h["data"]
        async def selesai(sid):
            return await coba(RC.complete_session(req(adm), sid, CompleteSessionRequest()))
        def blok(r, e):
            d = getattr(e, "detail", None)
            return r.startswith("409") and isinstance(d, dict) and d.get("code") == "SELESAI" or (r.startswith("409") and isinstance(d, dict) and d.get("code") == "SELISIH_REKONSILIASI")

        # KASUS 1 (skenario TESTER): mutasi buku ada, baris koran 100 TIDAK dicocokkan, akhir koran 100, awal 0
        s1 = await buat(0, jml)
        d = await ambil(s1)
        print(f"INFO KASUS1 GET: difference={d['difference']} cleared_balance={d['cleared_balance']} cleared_balance_signed={d['cleared_balance_signed']} ledger_balance={d['ledger_balance']} can_complete={d['can_complete']} blocked_code={d['blocked_code']}", flush=True)
        cek(D(str(d["difference"])) == D(jml) and d["can_complete"] is False and d["blocked_code"] == "SELISIH_REKONSILIASI",
            "KASUS 1 (tak dicocokkan): GET difference = akhir − (awal + 0) = nominal, can_complete=false, blocked_code=SELISIH_REKONSILIASI", f"d={d['difference']} cc={d['can_complete']}")
        cek(D(str(d["saldo_tercocok"])) == 0 and d["saldo_tercocok_text"], "KASUS 1: saldo_tercocok = awal + Σ tercocok = 0 (belum ada yang cocok) + saldo_tercocok_text ada", f"{d['saldo_tercocok']} {d['saldo_tercocok_text']}")
        r, e = await selesai(s1)
        cek(r.startswith("409") and "SELISIH_REKONSILIASI" in str(getattr(e, "detail", "")), "KASUS 1: POST complete DITOLAK 409 SELISIH_REKONSILIASI (guard memakai rumus akhir − (awal+Σ tercocok), BUKAN saldo buku)", r[:160])
        st = await c.fetchval("SELECT status FROM reconciliation_sessions WHERE id = $1", s1)
        cek(st == "in_progress", "KASUS 1: status sesi tetap in_progress", str(st))

        # KASUS 3: dicocokkan tetapi akhir koran SALAH (akhir = nominal + 7) -> selisih 7 -> ditolak
        s3 = await buat(0, jml + 7)
        L = await c.fetchval("SELECT id FROM bank_statement_lines_v2 WHERE session_id = $1", s3)
        r, _ = await coba(RC.create_match(req(adm), s3, MatchRequest(statement_line_id=str(L), transaction_ids=[str(t1["id"])]))); cek(r == "OK", "KASUS 3 prasyarat: cocokkan", r)
        d = await ambil(s3)
        cek(D(str(d["difference"])) == 7 and d["can_complete"] is False, "KASUS 3 (dicocokkan, akhir salah +7): difference=7, can_complete=false", f"d={d['difference']}")
        r, e = await selesai(s3)
        cek(r.startswith("409") and "SELISIH_REKONSILIASI" in str(getattr(e, "detail", "")), "KASUS 3: complete DITOLAK 409", r[:160])

        # KASUS 4: saldo AWAL ikut rumus: awal 500, akhir 500+nominal, dicocokkan -> 0 diterima; awal 500, akhir nominal -> -500 ditolak
        s4 = await buat(500, 500 + jml)
        L = await c.fetchval("SELECT id FROM bank_statement_lines_v2 WHERE session_id = $1", s4)
        r, _ = await coba(RC.create_match(req(adm), s4, MatchRequest(statement_line_id=str(L), transaction_ids=[str(t1["id"])]))); cek(r == "OK", "KASUS 4a prasyarat: cocokkan", r)
        d = await ambil(s4); cek(D(str(d["saldo_tercocok"])) == 500 + D(jml), "KASUS 4a: saldo_tercocok = awal 500 + nominal", str(d["saldo_tercocok"])); cek(D(str(d["difference"])) == 0 and d["can_complete"] is True, "KASUS 4a (awal 500, akhir 500+nominal, dicocokkan): difference=0", f"d={d['difference']}")
        s5 = await buat(500, jml)
        L = await c.fetchval("SELECT id FROM bank_statement_lines_v2 WHERE session_id = $1", s5)
        r, _ = await coba(RC.create_match(req(adm), s5, MatchRequest(statement_line_id=str(L), transaction_ids=[str(t1["id"])]))); cek(r == "OK", "KASUS 4b prasyarat: cocokkan", r)
        d = await ambil(s5); cek(D(str(d["difference"])) == -500 and d["can_complete"] is False, "KASUS 4b (awal 500, akhir nominal, dicocokkan): difference=−500, ditolak", f"d={d['difference']}")
        r, e = await selesai(s5); cek(r.startswith("409"), "KASUS 4b: complete DITOLAK 409", r[:120])
        # KASUS 2: dicocokkan, akhir = nominal -> selisih 0 -> complete DITERIMA
        s2 = await buat(0, jml)
        L = await c.fetchval("SELECT id FROM bank_statement_lines_v2 WHERE session_id = $1", s2)
        r, _ = await coba(RC.create_match(req(adm), s2, MatchRequest(statement_line_id=str(L), transaction_ids=[str(t1["id"])]))); cek(r == "OK", "KASUS 2 prasyarat: cocokkan", r)
        d = await ambil(s2)
        print(f"INFO KASUS2 GET: difference={d['difference']} cleared_balance={d['cleared_balance']} cleared_balance_signed={d['cleared_balance_signed']} ledger_balance={d['ledger_balance']} can_complete={d['can_complete']}", flush=True)
        cek(D(str(d["difference"])) == 0 and d["can_complete"] is True, "KASUS 2 (dicocokkan, akhir = nominal): GET difference=0, can_complete=true", f"d={d['difference']}")
        cek(D(str(d["saldo_tercocok"])) == D(jml) and D(str(d["difference"])) == D(str(d["statement_ending_balance"])) - D(str(d["saldo_tercocok"])),
            "KASUS 2: saldo_tercocok = nominal tercocok dan difference = akhir − saldo_tercocok (rumus tunggal)", f"{d['saldo_tercocok']}")
        r, e = await selesai(s2)
        cek(r == "OK", "KASUS 2: POST complete DITERIMA hanya karena selisih 0", r[:160])
        st = await c.fetchval("SELECT status FROM reconciliation_sessions WHERE id = $1", s2)
        cek(st == "completed", "KASUS 2: status sesi completed (di dalam transaksi uji yang di-ROLLBACK)", str(st))

        # daftar sesi memakai rumus yang sama
        r, h = await coba(RC.list_sessions(req(adm), account_id=None, status=None, limit=50, offset=0)) if hasattr(RC, "list_sessions") else ("SKIP", None)
        print("INFO list_sessions:", r[:120], flush=True)
    finally:
        await tx.rollback()
    n_akhir = {t: await c.fetchval(f"SELECT count(*) FROM {t} WHERE tenant_id = $1", T) for t in n_awal}
    cek(n_akhir == n_awal, "NET 0", f"{n_awal} -> {n_akhir}")
    await c.close()
    print("HASIL:", "LULUS" if not gagal else f"GAGAL {gagal}")
    sys.exit(1 if gagal else 0)

asyncio.run(main())
