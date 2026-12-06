"""UJI NYATA penyesuaian selisih rekon + sesi idempoten: kaos, kode CALON, PG nyata, SATU transaksi ROLLBACK (flag disisip di dalamnya)."""
import asyncio, os, sys, uuid
from datetime import date
sys.path.insert(0, "/app/backend/api_gateway"); os.environ.setdefault("OPENAI_API_KEY", "x")
import asyncpg
from fastapi import HTTPException, Response
from starlette.requests import Request

T = "kaos-biru-konveksi"; gagal = []


def cek(ok, l, i=""):
    print(("PASS " if ok else "FAIL ") + l + (f" | {i}" if i else ""), flush=True)
    if not ok: gagal.append(l)


async def main():
    c = await asyncpg.connect(os.environ["DATABASE_URL"])
    class CM:
        async def __aenter__(s): return c
        async def __aexit__(s, *a): return False
    class Pool:
        def acquire(s): return CM()
    async def gp(): return Pool()
    from app.routers import bank_reconciliation as R, journals as J
    from app.schemas import bank_reconciliation as S
    from app.schemas.journals import ReverseJournalRequest as RR
    R.get_pool = gp; J.get_pool = gp
    adm = str(await c.fetchval('SELECT id FROM "User" WHERE "tenantId" = $1 AND role = \'ADMIN\' ORDER BY "createdAt" LIMIT 1', T))
    R.get_user_context = lambda q: {"tenant_id": T, "user_id": adm}
    def req(kunci=None):
        r = Request({"type": "http", "method": "POST", "path": "/", "headers": [(b"x-idempotency-key", kunci.encode())] if kunci else [], "query_string": b""})
        r.state.user = {"tenant_id": T, "user_id": adm, "role": "ADMIN"}; return r
    Q = {k: f"SELECT count(*) FROM {k} WHERE tenant_id = $1" for k in ("reconciliation_sessions", "reconciliation_adjustments", "journal_entries", "bank_transactions", "tenant_features")}
    awal = {k: await c.fetchval(q, T) for k, q in Q.items()}

    async def coba(aw):
        sp = c.transaction(); await sp.start()
        try:
            r = await aw; await sp.commit(); return "OK", r
        except HTTPException as e:
            await sp.rollback(); return str(e.status_code), e
        except Exception as e:  # noqa: BLE001
            await sp.rollback(); return f"GALAT {type(e).__name__}: {str(e)[:200]}", e

    tx = c.transaction(); await tx.start()
    try:
        ba = await c.fetchrow("SELECT ba.id, ba.coa_id FROM bank_accounts ba WHERE ba.tenant_id = $1 AND ba.is_active AND NOT EXISTS "
                              "(SELECT 1 FROM reconciliation_sessions s WHERE s.account_id = ba.id AND s.status = 'in_progress') "
                              "ORDER BY (SELECT COALESCE(SUM(debit - credit), 0) FROM journal_lines WHERE account_id = ba.coa_id) DESC LIMIT 1", T)
        akun = await c.fetch("SELECT id, account_type FROM chart_of_accounts WHERE tenant_id = $1 AND account_type IN ('EXPENSE','OTHER_INCOME','REVENUE') AND is_active AND NOT is_header AND name ILIKE ANY(ARRAY['%lain%','%administrasi%','%bunga%']) ORDER BY account_type", T)
        beban = next(a["id"] for a in akun if a["account_type"] == "EXPENSE"); pend = next(a["id"] for a in akun if a["account_type"] != "EXPENSE")
        d0, d1 = date(2026, 11, 1), date(2026, 11, 30)
        body = S.CreateSessionRequest(account_id=str(ba["id"]), statement_date=d1, statement_start_date=d0, statement_end_date=d1,
                                      statement_beginning_balance=1000, statement_ending_balance=1003.50)
        k = "uji-" + uuid.uuid4().hex
        r1, s1 = await coba(R.create_session(req(k), body, Response())); r2, s2 = await coba(R.create_session(req(k), body, Response()))
        cek(r1 == r2 == "OK" and s1["id"] == s2["id"], "sesi: kunci sama = jawaban sama, satu sesi", f"{r1} {r2} {getattr(s1,'detail','')}")
        r3, e3 = await coba(R.create_session(req(k), body.model_copy(update={"statement_ending_balance": 5}), Response()))
        cek(r3 == "409", "sesi: kunci sama isi beda = 409", r3)
        sid = uuid.UUID(s1["id"])
        adj = S.CompleteSessionRequest(adjustments=[{"type": "interest", "amount": 10, "description": "UJI bunga", "account_id": str(pend)},
                                                    {"type": "bank_fee", "amount": -6.5, "description": "UJI admin", "account_id": str(beban)}])
        r, e = await coba(R.complete_session(req(), sid, adj))
        cek(r == "409" and e.detail["code"] == "REKON_PENYESUAIAN_DITOLAK", "flag MATI: penyesuaian ditolak (lama)", f"{r}")
        r, e = await coba(R.preview_complete_session(req(), sid, adj))
        cek(r == "404", "flag MATI: pratinjau 404", r)
        await c.execute("INSERT INTO tenant_features (tenant_id, feature, enabled) VALUES ($1,'rekon_penyesuaian_v1',true) ON CONFLICT (tenant_id, feature) DO UPDATE SET enabled = true", T)
        r, d = await coba(R.get_session(req(), sid)); S.SessionDetailResponse(**d)
        cek(d["data"]["boleh_penyesuaian"] and d["data"]["difference"] == 3.5 and not d["data"]["can_complete"], "detail: selisih 3,50 + boleh_penyesuaian", str(d["data"]["difference"]))
        n0 = await c.fetchval(Q["journal_entries"], T)
        r, p = await coba(R.preview_complete_session(req(), sid, adj))
        cek(r == "OK" and p["data"]["can_complete"] and len(p["data"]["journal_lines"]) == 3 and await c.fetchval(Q["journal_entries"], T) == n0, "pratinjau: 3 baris, tak menulis", f"{r} {p['data']['blocks'] if r=='OK' else p.detail}")
        r, e = await coba(R.complete_session(req(), sid, S.CompleteSessionRequest(adjustments=adj.adjustments[:1])))
        cek(r == "409" and e.detail["code"] == "REKON_PENYESUAIAN_TIDAK_PAS", "total tak pas = 409", r)
        r, o = await coba(R.complete_session(req(), sid, adj))
        cek(r == "OK" and o.journal_entries_created == 1 and o.final_stats.total_adjustments == 2, "selesai dengan penyesuaian", f"{r} {getattr(o,'detail','')}")
        await c.execute("SET CONSTRAINTS ALL IMMEDIATE"); await c.execute("SET CONSTRAINTS ALL DEFERRED")
        j = await c.fetchrow("SELECT je.id, je.journal_number, je.status, je.journal_date, je.total_debit, sum(jl.debit) d, sum(jl.credit) k, sum(jl.debit-jl.credit) FILTER (WHERE jl.account_id = $3) bank "
                             "FROM journal_entries je JOIN journal_lines jl ON jl.journal_id = je.id WHERE je.tenant_id = $1 AND je.source_type = 'RECONCILIATION_ADJUSTMENT' AND je.source_id = $2 GROUP BY je.id", T, str(sid), ba["coa_id"])
        cek(j and j["status"] == "POSTED" and j["d"] == j["k"] == j["total_debit"] and float(j["bank"]) == 3.5 and j["journal_date"] == d1, "jurnal POSTED seimbang, bank +3,50, tanggal akhir periode", str(dict(j) if j else None)[:150])
        m = await c.fetch("SELECT amount, is_reconciled, reconciled_session_id FROM bank_transactions WHERE journal_id = $1", j["id"])
        cek(len(m) == 1 and float(m[0]["amount"]) == 3.5 and m[0]["is_reconciled"] and m[0]["reconciled_session_id"] == sid, "mutasi bank satu, sudah rekon")
        r, d = await coba(R.get_session(req(), sid))
        cek(d["data"]["status"] == "completed" and d["data"]["difference"] == 0, "sesudah selesai: selisih detail 0", str(d["data"]["difference"]))
        r, l = await coba(R.list_sessions(req(), account_id=str(ba["id"]), status="completed", offset=0, limit=20))
        cek(next(x for x in l["data"] if x["id"] == str(sid))["difference"] == 0, "daftar == detail = 0")
        r, e = await coba(J.reverse_journal(req(), j["id"], RR(reason="UJI")))
        cek(r == "400" and "Kas & Bank" in e.detail, "pembalik jurnal umum ditolak", f"{r} {getattr(e,'detail','')}")
    finally:
        await tx.rollback()
    cek({k: await c.fetchval(q, T) for k, q in Q.items()} == awal, "NET 0")
    print("HASIL:", "LULUS" if not gagal else f"GAGAL {gagal}"); sys.exit(1 if gagal else 0)

asyncio.run(main())
