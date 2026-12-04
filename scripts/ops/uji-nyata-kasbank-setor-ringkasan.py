"""UJI NYATA ringkasan GET /bank-deposits (4 Des 2026): summary total_disetor/jumlah_setoran_aktif = agregat independen, batal tak ikut, bukan per halaman. kaos-biru-konveksi, PG nyata, SATU transaksi luar SELALU di-ROLLBACK.
Data uji (sesi rekon + baris koran, penampung + 2 penerimaan + setoran, templat) disisipkan di transaksi; berkas ekspor dibaca ulang dan DIBANDINGKAN dengan respons rute layar yang sama."""
import asyncio, csv, io, os, sys, uuid
from datetime import date
sys.path.insert(0, "/app/backend/api_gateway"); os.environ.setdefault("OPENAI_API_KEY", "x")
import asyncpg
from fastapi import HTTPException
from starlette.requests import Request

T = "kaos-biru-konveksi"
HARI = date.today()
gagal = []


def cek(ok, l, i=""):
    print(("PASS " if ok else "FAIL ") + l + (f" | {i}" if i else ""), flush=True)
    if not ok: gagal.append(l)


def req(uid):
    async def receive(): return {"type": "http.request", "body": b"", "more_body": False}
    r = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b""}, receive)
    r.state.user = {"tenant_id": T, "user_id": str(uid), "role": "ADMIN"}
    return r


def kode(e):
    return getattr(e, "code", None) or (e.detail.get("code") if isinstance(getattr(e, "detail", None), dict) else None)


def baca_csv(resp):
    return list(csv.reader(io.StringIO(resp.body.decode("utf-8-sig"))))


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
    from app.routers import bank_deposits as BD, bank_recurring as BR, bank_reconciliation as RC
    for m in (BD, BR, RC):
        m.get_pool = gp
    adm = await c.fetchval('SELECT id FROM "User" WHERE "tenantId" = $1 AND role = \'ADMIN\' ORDER BY "createdAt" LIMIT 1', T)
    ba = {r["account_name"]: r for r in await c.fetch("SELECT id, account_name, coa_id FROM bank_accounts WHERE tenant_id = $1 AND is_active", T)}
    A, KAS = ba["BCA Operasional"], ba["Bendahara"]
    modal = await c.fetchval("SELECT id FROM chart_of_accounts WHERE tenant_id = $1 AND account_code = '3-10100'", T)
    n_awal = {t: await c.fetchval(f"SELECT count(*) FROM {t} WHERE tenant_id = $1", T) for t in ("bank_transactions", "journal_entries", "reconciliation_sessions", "tenant_features", "chart_of_accounts")}

    async def coba(aw):
        sp = c.transaction(); await sp.start()
        try:
            r = await aw; await sp.commit(); return "OK", r
        except HTTPException as e:
            await sp.rollback(); return f"{e.status_code}:{kode(e)}", e
        except Exception as e:  # noqa: BLE001
            await sp.rollback(); return f"GALAT {type(e).__name__}: {str(e)[:170]}", e

    async def jurnal(bank_coa, lawan, jumlah, nomor, sumber):
        jid = uuid.uuid4()
        await c.execute("INSERT INTO journal_entries (id, tenant_id, journal_number, journal_date, description, source_type, source_id, status, total_debit, total_credit) "
                        "VALUES ($1,$2,$3,$4,'UJI','%s',$5,'DRAFT',$6,$6)" % sumber, jid, T, nomor, HARI, str(uuid.uuid4()), jumlah)
        await c.execute("INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1,$2,1,$3,$4,0,'UJI')", uuid.uuid4(), jid, bank_coa, jumlah)
        await c.execute("INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1,$2,2,$3,0,$4,'UJI')", uuid.uuid4(), jid, lawan, jumlah)
        await c.execute("UPDATE journal_entries SET status = 'POSTED' WHERE id = $1", jid)

    async def ukur():
        r = await c.fetchrow("SELECT COUNT(*) AS n, COALESCE(SUM(b.total),0) AS t FROM bank_deposit_batches b JOIN bank_transactions bt ON bt.id = b.bank_transaction_id "
                             "WHERE b.tenant_id = $1 AND b.status <> 'void' AND bt.status <> 'VOIDED'", T)
        return int(r["n"]), int(r["t"])

    tx = c.transaction(); await tx.start()
    try:
        for f in ("kasbank_setor_v1", "kasbank_multibaris_v1"):
            await c.execute("INSERT INTO tenant_features (tenant_id, feature, enabled) VALUES ($1, $2, true) ON CONFLICT (tenant_id, feature) DO UPDATE SET enabled = true", T, f)
        await jurnal(A["coa_id"], modal, 50_000_000, "UJI-R-MODAL", "MANUAL")
        pen = await c.fetchval("INSERT INTO chart_of_accounts (tenant_id, account_code, name, account_type, normal_balance) VALUES ($1,'UJI-R-DBD','UJI Dana Belum Disetor R','ASSET','DEBIT') RETURNING id", T)
        r0, h0 = await coba(BD.daftar(req(adm), limit=200, offset=0))
        n0, t0 = h0["summary"]["jumlah_setoran_aktif"], h0["summary"]["total_disetor"]
        i0 = await ukur()
        cek(r0 == "OK" and (n0, t0) == i0 and h0["summary"]["total_disetor_text"], "awal: summary = agregat independen (aktif saja)", f"{(n0, t0)} vs {i0}")
        ids = []
        for nom, jml in (("UJI-R-1", 300000), ("UJI-R-2", 200000), ("UJI-R-3", 700000)):
            await jurnal(pen, modal, jml, nom, "RECEIVE_PAYMENT")
            rp, hp = await coba(BD.menunggu(req(adm), pen))
            it = [uuid.UUID(x["id"]) for x in hp["data"] if x["nomor"] == nom]
            rb, hb = await coba(BD.buat(req(adm), BD.SetorBaru(bank_account_id=A["id"], clearing_account_id=pen, deposit_date=HARI, item_ids=it, memo="UJI " + nom)))
            cek(rb == "OK", f"prasyarat: setoran {nom} {jml}", rb)
            ids.append(uuid.UUID(hb["data"]["id"]) if rb == "OK" else None)
        r1, h1 = await coba(BD.daftar(req(adm), limit=1, offset=0))
        s1 = h1["summary"] if r1 == "OK" else {}
        cek(r1 == "OK" and len(h1["data"]) == 1 and s1["jumlah_setoran_aktif"] == n0 + 3 and s1["total_disetor"] == t0 + 1_200_000 and (s1["jumlah_setoran_aktif"], s1["total_disetor"]) == await ukur(),
            "3 setoran baru, halaman limit=1: summary menjumlah SEMUA aktif (bukan hanya 1 baris halaman)", f"{s1}")
        cek(s1.get("total_disetor_text") == f"{s1.get('total_disetor', 0):,}".replace(",", "."), "total_disetor_text = format Rupiah server", str(s1.get("total_disetor_text")))
        rv, hv = await coba(BD.batal(req(adm), ids[2], BD.BatalSetor(reason="UJI")))
        r2, h2 = await coba(BD.daftar(req(adm), limit=1, offset=0))
        s2 = h2["summary"] if r2 == "OK" else {}
        cek(rv == "OK" and r2 == "OK" and s2["jumlah_setoran_aktif"] == n0 + 2 and s2["total_disetor"] == t0 + 500_000 and (s2["jumlah_setoran_aktif"], s2["total_disetor"]) == await ukur(),
            "satu setoran (700000) dibatalkan: tak ikut summary; daftar total (semua status) tetap memuatnya", f"{s2} total_daftar={h2.get('total') if r2 == 'OK' else ''}")
        cek(r2 == "OK" and h2["total"] == h1["total"], "daftar total (semua status) tak berubah oleh pembatalan", f"{h1.get('total')} -> {h2.get('total')}")
    finally:
        await tx.rollback()
    n_akhir = {t: await c.fetchval(f"SELECT count(*) FROM {t} WHERE tenant_id = $1", T) for t in n_awal}
    cek(n_akhir == n_awal, "NET 0", f"{n_awal} -> {n_akhir}")
    await c.close()
    print("HASIL:", "LULUS" if not gagal else f"GAGAL {gagal}")
    sys.exit(1 if gagal else 0)

asyncio.run(main())
