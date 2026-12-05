"""UJI NYATA Bank Feed OFX/XLSX (pratinjau+tulis) di kaos, kode CALON, penyimpanan ditiru (baca_isi_dokumen), SELALU ROLLBACK. 5 Des 2026."""
import asyncio, json, os, sys, uuid
from datetime import date
sys.path.insert(0, "/app/backend/api_gateway"); sys.path.insert(0, "/app"); os.environ.setdefault("OPENAI_API_KEY", "x")
import asyncpg
from decimal import Decimal as D
from fastapi import HTTPException
from starlette.requests import Request
from starlette.responses import Response

T = "kaos-biru-konveksi"
HARI = date.today()
gagal = []


def cek(ok, l, i=""):
    print(("PASS " if ok else "FAIL ") + l + (f" | {i}" if i else ""), flush=True)
    if not ok: gagal.append(l)


def req(uid, role="ADMIN"):
    async def receive(): return {"type": "http.request", "body": b"", "more_body": False}
    r = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "query_string": b""}, receive)
    r.state.user = {"tenant_id": T, "user_id": str(uid), "role": role}
    return r


def kode(e):
    return getattr(e, "code", None) or (e.detail.get("code") if isinstance(getattr(e, "detail", None), dict) else None)


async def main():
    c = await asyncpg.connect(os.environ["DATABASE_URL"])
    assert await c.fetchval('SELECT 1 FROM "Tenant" WHERE id = $1', T), "tenant tak ada -- harness menolak"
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
    from app.routers import approvals as AP, bank_accounts as BA, bank_recurring as BR
    from app.services import kasbank_tulis as KT
    for m in (AP, BA, BR):
        m.get_pool = gp
    from app.schemas.bank_accounts import CreateManualTransactionRequest as MReq
    from app.schemas.approvals import ApproveRequestBody as ABody, RejectRequestBody as RBody

    adm = await c.fetchval('SELECT id FROM "User" WHERE "tenantId" = $1 AND role = \'ADMIN\' ORDER BY "createdAt" LIMIT 1', T)
    biasa = await c.fetchval('SELECT id FROM "User" WHERE "tenantId" = $1 AND role <> \'ADMIN\' ORDER BY "createdAt" LIMIT 1', T)
    assert adm and biasa, "butuh dua pengguna uji"
    ba = {r["account_name"]: r for r in await c.fetch("SELECT id, account_name, coa_id FROM bank_accounts WHERE tenant_id = $1 AND is_active", T)}
    A, B2, KAS = ba["BCA Operasional"], ba["BCA Pengeluaran"], ba["Bendahara"]
    modal = await c.fetchval("SELECT id FROM chart_of_accounts WHERE tenant_id = $1 AND account_code = '3-10100'", T)

    async def hitung():
        return {t: await c.fetchval(q, T) for t, q in {
            "bt": "SELECT count(*) FROM bank_transactions WHERE tenant_id = $1", "je": "SELECT count(*) FROM journal_entries WHERE tenant_id = $1",
            "tf": "SELECT count(*) FROM tenant_features WHERE tenant_id = $1", "aw": "SELECT count(*) FROM approval_workflows WHERE tenant_id = $1",
            "ar": "SELECT count(*) FROM approval_requests WHERE tenant_id = $1", "btr": "SELECT count(*) FROM bank_transfers WHERE tenant_id = $1",
            "coa": "SELECT count(*) FROM chart_of_accounts WHERE tenant_id = $1"}.items()}
    awal = await hitung()

    async def coba(aw):
        sp = c.transaction(); await sp.start()
        try:
            r = await aw; await sp.commit(); return "OK", r
        except HTTPException as e:
            await sp.rollback(); return f"{e.status_code}:{kode(e)}", e
        except Exception as e:  # noqa: BLE001
            await sp.rollback(); return f"GALAT {type(e).__name__}: {str(e)[:160]}", e

    async def saldo(b):
        return await c.fetchval("SELECT COALESCE(SUM(jl.debit - jl.credit),0) FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_id "
                                "WHERE je.tenant_id = $1 AND jl.account_id = $2 AND je.status = 'POSTED' AND is_effective_journal(je.id)", T, b["coa_id"])

    async def isi(bank, jumlah, nomor):      # modal awal uji (jurnal Dr bank / Cr modal), ikut ROLLBACK
        jid = uuid.uuid4()
        await c.execute("INSERT INTO journal_entries (id, tenant_id, journal_number, journal_date, description, source_type, source_id, status, total_debit, total_credit) "
                        "VALUES ($1,$2,$3,$4,'UJI modal awal','MANUAL',$5,'DRAFT',$6,$6)", jid, T, nomor, HARI, str(uuid.uuid4()), jumlah)
        await c.execute("INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1,$2,1,$3,$4,0,'UJI')", uuid.uuid4(), jid, bank["coa_id"], jumlah)
        await c.execute("INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1,$2,2,$3,0,$4,'UJI')", uuid.uuid4(), jid, modal, jumlah)
        await c.execute("UPDATE journal_entries SET status = 'POSTED' WHERE id = $1", jid)

    async def isi_keluar(bank, jumlah, nomor):
        jid = uuid.uuid4()
        await c.execute("INSERT INTO journal_entries (id, tenant_id, journal_number, journal_date, description, source_type, source_id, status, total_debit, total_credit) "
                        "VALUES ($1,$2,$3,$4,'UJI kuras','MANUAL',$6,'DRAFT',$5,$5)", jid, T, nomor, HARI, jumlah, str(uuid.uuid4()))
        await c.execute("INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1,$2,1,$3,$4,0,'UJI')", uuid.uuid4(), jid, modal, jumlah)
        await c.execute("INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1,$2,2,$3,0,$4,'UJI')", uuid.uuid4(), jid, bank["coa_id"], jumlah)
        await c.execute("UPDATE journal_entries SET status = 'POSTED' WHERE id = $1", jid)

    import io, openpyxl, datetime as dtm
    from app.services import bankfeed_impor as BI
    tx = c.transaction(); await tx.start()
    try:
        ctx = {"tenant_id": T, "user_id": str(adm)}
        ofx = b"OFXHEADER:100\n<OFX><BANKMSGSRSV1><STMTTRNRS><STMTRS><BANKTRANLIST>\n<STMTTRN><TRNTYPE>CREDIT<DTPOSTED>20261103<TRNAMT>1500000.00<FITID>UJIB2A<NAME>UJI B2 OFX</STMTTRN>\n</BANKTRANLIST></STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>"
        wb = openpyxl.Workbook(); wb.active.append(["Tanggal", "Keterangan", "Jumlah"]); wb.active.append([dtm.datetime(2026, 11, 4), "UJI B2 XLSX", -2500.5]); f = io.BytesIO(); wb.save(f)
        berkas = {}
        async def baca(row): return berkas[str(row["id"])]
        BI.baca_isi_dokumen = baca
        async def dok(ext, isi):
            d = uuid.uuid4(); berkas[str(d)] = isi
            await c.execute("INSERT INTO documents (id, tenant_id, file_name, file_type, file_extension, file_size, storage_type, file_path, uploaded_by) VALUES ($1,$2,$3,'text/plain',$4,$5,'s3',$6,$7)",
                            d, T, "uji." + ext, ext, len(isi), "uji/" + str(d), adm)
            return d
        async def jalan(ext, isi, label):
            d = await dok(ext, isi)
            r, h = await coba(BI.pratinjau(Pool(), T, adm, A["id"], {"document_id": d}))
            return d, r, (h["data"] if r == "OK" else h)
        j0 = await c.fetchval("SELECT count(*) FROM journal_entries WHERE tenant_id=$1", T)
        await c.execute("DELETE FROM tenant_features WHERE tenant_id=$1 AND feature='bankfeed_xlsx_v1'", T)
        d, r, h = await jalan("ofx", ofx, "ofx")
        cek(r == "OK" and h["ok"] and h["format"] == "ofx" and h["baru"] == 1, "OFX pratinjau", f"{r} {r == 'OK' and (h['ok'], h['format'], h['baru'], h['blocks'])}")
        r2, h2 = await coba(BI.tulis(k, ctx, A["id"], h["payload"]))
        n = await c.fetchrow("SELECT nominal, arah FROM mutasi_bank WHERE tenant_id=$1 AND keterangan ILIKE '%UJI B2 OFX%'", T)
        cek(r2 == "OK" and n and D(n["nominal"]) == 1500000 and n["arah"] == "masuk", "OFX tulis = baris mutasi", f"{r2} {n and dict(n)} {getattr(h2,'detail','')}")
        d, r, h = await jalan("xlsx", f.getvalue(), "x")
        cek(r == "OK" and not h["ok"] and h["blocks"][0]["code"] == "FORMAT_TAK_DIDUKUNG", "XLSX flag mati = diblok", f"{r} {r == 'OK' and h['blocks']}")
        await c.execute("INSERT INTO tenant_features (tenant_id, feature, enabled) VALUES ($1,'bankfeed_xlsx_v1',true)", T)
        d, r, h = await jalan("xlsx", f.getvalue(), "x2")
        cek(r == "OK" and h["ok"] and h["format"] == "xlsx" and h["baru"] == 1, "XLSX flag nyala pratinjau", f"{r} {r == 'OK' and (h['ok'], h['blocks'])}")
        r3, h3 = await coba(BI.tulis(k, ctx, A["id"], h["payload"]))
        n = await c.fetchrow("SELECT nominal, arah, tanggal FROM mutasi_bank WHERE tenant_id=$1 AND keterangan ILIKE '%UJI B2 XLSX%'", T)
        cek(r3 == "OK" and n and D(n["nominal"]) == D("2500.50") and n["arah"] == "keluar", "XLSX tulis = baris mutasi (CHECK format V494 menerima)", f"{r3} {n and dict(n)} {getattr(h3,'detail','')}")
        cek(await c.fetchval("SELECT count(*) FROM journal_entries WHERE tenant_id=$1", T) == j0, "NOL jurnal")
    finally:
        await tx.rollback()
    akhir = await hitung()
    cek(akhir == awal, "NET 0", f"{awal} -> {akhir}")
    await c.close()
    print("HASIL:", "LULUS" if not gagal else f"GAGAL {gagal}")
    sys.exit(1 if gagal else 0)

asyncio.run(main())
