"""UJI NYATA E1-E3 (4 Des 2026) ekspor laporan rekon C3 / daftar setoran C4 / daftar berulang C5. kaos-biru-konveksi, PG nyata, SATU transaksi luar SELALU di-ROLLBACK.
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

    tx = c.transaction(); await tx.start()
    try:
        for f in ("kasbank_berulang_v1", "kasbank_setor_v1", "kasbank_multibaris_v1"):
            await c.execute("INSERT INTO tenant_features (tenant_id, feature, enabled) VALUES ($1, $2, true) ON CONFLICT (tenant_id, feature) DO UPDATE SET enabled = true", T, f)
        await jurnal(A["coa_id"], modal, 50_000_000, "UJI-E-MODAL", "MANUAL")

        # ---------------- E1 laporan rekon
        sid = await c.fetchval("INSERT INTO reconciliation_sessions (tenant_id, account_id, statement_date, statement_start_date, statement_end_date, statement_beginning_balance, statement_ending_balance, created_by) "
                               "VALUES ($1,$2,$3,$3,$3,0,49000000,$4) RETURNING id", T, A["id"], HARI, adm)
        await c.execute("INSERT INTO bank_statement_lines_v2 (session_id, tenant_id, date, description, amount, type, match_status) VALUES ($1,$2,$3,'UJI baris koran',1000000,'credit','unmatched')", sid, T, HARI)
        r, h = await coba(RC.get_session_report(req(adm), sid, format="json"))
        lap = h["data"] if r == "OK" else {}
        rx, hx = await coba(RC.get_session_report(req(adm), sid, format="xlsx"))
        cek(rx == "OK" and hx.headers["content-type"].startswith("application/vnd.openxmlformats") and "rekonsiliasi-" in hx.headers["content-disposition"], "E1: format=xlsx -> berkas xlsx", rx)
        if rx == "OK":
            from openpyxl import load_workbook
            ws = load_workbook(io.BytesIO(hx.body)).active
            semua = [[c_.value for c_ in row] for row in ws.iter_rows()]
            n_data = sum(1 for row in semua[1:] if row and row[0] in ("Belum cair (buku)", "Tercocok", "Belum dicocokkan (rekening koran)"))
            n_lap = len(lap["belum_cair"]) + len(lap["tercocok"]) + len(lap["tak_cocok"])
            teks = {str(row[0]): row[1] for row in semua if row and len(row) > 1 and row[0] in ("Saldo rekening koran", "Saldo buku", "Selisih", "Saldo bank disesuaikan")}
            cek(n_data == n_lap and n_lap >= 1, "E1: jumlah baris berkas = jumlah baris laporan layar (belum cair + tercocok + tak cocok)", f"{n_data} vs {n_lap}")
            cek(teks.get("Saldo rekening koran") == lap["ringkasan"]["saldo_rekening_koran_text"] and teks.get("Saldo buku") == lap["ringkasan"]["saldo_buku_text"] and teks.get("Selisih") == lap["ringkasan"]["selisih_text"],
                "E1: ringkasan berkas = ringkasan layar (saldo koran, saldo buku, selisih)", str(teks))
        rc, hc = await coba(RC.get_session_report(req(adm), sid, format="csv"))
        cek(rc == "OK" and b"Laporan Rekonsiliasi Bank" in hc.body, "E1: format=csv lama TIDAK berubah", rc)

        # ---------------- E2 setoran
        pen = await c.fetchval("INSERT INTO chart_of_accounts (tenant_id, account_code, name, account_type, normal_balance) VALUES ($1,'UJI-E-DBD','UJI Dana Belum Disetor E','ASSET','DEBIT') RETURNING id", T)
        await jurnal(pen, modal, 300000, "UJI-E-RCV1", "RECEIVE_PAYMENT"); await jurnal(pen, modal, 200000, "UJI-E-RCV2", "RECEIVE_PAYMENT")
        rp, hp = await coba(BD.menunggu(req(adm), pen))
        items = [uuid.UUID(x["id"]) for x in hp["data"]] if rp == "OK" else []
        rb, hb = await coba(BD.buat(req(adm), BD.SetorBaru(bank_account_id=A["id"], clearing_account_id=pen, deposit_date=HARI, item_ids=items, memo="UJI setoran ekspor")))
        cek(rb == "OK" and len(items) == 2, "E2: prasyarat: setoran uji dibuat (2 item, Rp 500.000)", rb)
        rl, hl = await coba(BD.daftar(req(adm), limit=200, offset=0))
        re_, he = await coba(BD.ekspor(req(adm), format="csv"))
        if re_ == "OK" and rl == "OK":
            tab = baca_csv(he)
            nomor_layar = {d["nomor"]: d for d in hl["data"]}
            cocok = all(row[0] in nomor_layar and int(float(row[5])) == nomor_layar[row[0]]["total"] and int(row[4]) == nomor_layar[row[0]]["jumlah_item"] for row in tab[1:])
            cek(len(tab) - 1 == len(hl["data"]) and cocok, "E2: csv setoran: baris/nomor/total/jumlah item = daftar layar (GET \"\")", f"{len(tab) - 1} vs {len(hl['data'])}")
            baru = next((row for row in tab[1:] if row[7] == "UJI setoran ekspor"), None)
            cek(baru is not None and baru[2] == "BCA Operasional" and baru[3] == "UJI Dana Belum Disetor E" and baru[4] == "2" and int(float(baru[5])) == 500000 and baru[6] == "Disetor",
                "E2: baris setoran uji: bank, penampung, 2 item, 500000, Disetor", str(baru))
        else:
            cek(False, "E2: ekspor/daftar setoran", f"{re_} {rl}")
        if rb == "OK":
            await coba(BD.batal(req(adm), uuid.UUID(hb["data"]["id"]), BD.BatalSetor(reason="UJI")))
        re2, he2 = await coba(BD.ekspor(req(adm), format="csv"))
        dibatal = next((row for row in baca_csv(he2)[1:] if row[7] == "UJI setoran ekspor"), None) if re2 == "OK" else None
        cek(dibatal is not None and dibatal[6] == "Dibatalkan", "E2: setoran di-void tampil 'Dibatalkan' (tetap di daftar)", str(dibatal))
        rbad, hbad = await coba(BD.ekspor(req(adm), format="pdf"))
        cek(rbad == "422:DATA_TIDAK_SAH", "E2: format tak sah = 422", rbad)
        await c.execute("UPDATE tenant_features SET enabled = false WHERE tenant_id = $1 AND feature = 'kasbank_setor_v1'", T)
        roff, hoff = await coba(BD.ekspor(req(adm), format="csv"))
        cek(roff.startswith("4") or roff.startswith("5"), "E2: flag setor MATI -> ekspor ditolak seperti daftar (pagar flag sama)", roff)
        await c.execute("UPDATE tenant_features SET enabled = true WHERE tenant_id = $1 AND feature = 'kasbank_setor_v1'", T)

        # ---------------- E3 berulang
        pl = {"direction": "out", "amount": 7000, "description": "UJI sewa ekspor", "contra_account_id": str(modal)}
        rt, ht = await coba(BR.buat(req(adm), BR.TemplatBaru(nama="UJI Sewa E3", bank_account_id=A["id"], payload=pl, frequency="monthly", interval_count=1, start_date=HARI)))
        cek(rt == "OK", "E3: prasyarat: templat uji jatuh tempo hari ini", rt)
        rl3, hl3 = await coba(BR.daftar(req(adm)))
        rx3, hx3 = await coba(BR.ekspor(req(adm), format="csv", jatuh_tempo=False))
        if rx3 == "OK" and rl3 == "OK":
            tab = baca_csv(hx3)
            cek(len(tab) - 1 == len(hl3["data"]), "E3: jumlah baris csv = jumlah templat daftar layar", f"{len(tab) - 1} vs {len(hl3['data'])}")
            uji = next((row for row in tab[1:] if row[0] == "UJI Sewa E3"), None)
            layar = next((d for d in hl3["data"] if d["nama"] == "UJI Sewa E3"), {})
            cek(uji is not None and uji[1] == layar.get("bank_account_name") == "BCA Operasional" and uji[2] == "Keluar" and uji[3] == layar.get("contra_account_name") and int(float(uji[4])) == layar.get("amount") == 7000
                and uji[5] == layar.get("frekuensi_text") and uji[8] == "Aktif", "E3: baris uji = baris layar (rekening, arah, akun lawan, 7000, frekuensi, Aktif)", str(uji))
        else:
            cek(False, "E3: ekspor/daftar berulang", f"{rx3} {rl3}")
        rd3, hd3 = await coba(BR.jatuh_tempo(req(adm)))
        rj3, hj3 = await coba(BR.ekspor(req(adm), format="csv", jatuh_tempo=True))
        if rj3 == "OK" and rd3 == "OK":
            cek(len(baca_csv(hj3)) - 1 == len(hd3["data"]) >= 1 and "jatuh-tempo" in hj3.headers["content-disposition"], "E3: jatuh_tempo=true -> baris = /due layar", f"{len(baca_csv(hj3)) - 1} vs {len(hd3['data'])}")
        else:
            cek(False, "E3: ekspor jatuh tempo", f"{rj3} {rd3}")
        rjx, hjx = await coba(BR.ekspor(req(adm), format="xlsx", jatuh_tempo=False))
        cek(rjx == "OK" and hjx.headers["content-type"].startswith("application/vnd.openxmlformats"), "E3: xlsx terbentuk", rjx)
        rbad3, _ = await coba(BR.ekspor(req(adm), format="doc", jatuh_tempo=False))
        cek(rbad3 == "422:DATA_TIDAK_SAH", "E3: format tak sah = 422", rbad3)
    finally:
        await tx.rollback()
    n_akhir = {t: await c.fetchval(f"SELECT count(*) FROM {t} WHERE tenant_id = $1", T) for t in n_awal}
    cek(n_akhir == n_awal, "NET 0 (bank_transactions, journal_entries, reconciliation_sessions, tenant_features, chart_of_accounts)", f"{n_awal} -> {n_akhir}")
    await c.close()
    print("HASIL:", "LULUS" if not gagal else f"GAGAL {gagal}")
    sys.exit(1 if gagal else 0)

asyncio.run(main())
