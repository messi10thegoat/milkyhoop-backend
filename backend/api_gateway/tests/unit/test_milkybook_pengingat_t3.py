"""MilkyBook v5 t3 pengingat (V529; flag milkybook_pengingat_v1; KONTRAK-MILKYBOOK-DRAF-v5 §9; syarat MASTER 5 Des).
k1 tenant tanpa flag tak disentuh · k2 lunas → 'lunas' · k3 ulang POST = satu baris · k4 tawaran absen flag mati / tanpa due_date ·
2 poller paralel = 1 transisi (kunci tunggal + UPDATE berpagar status) · poller tak menahan / gagal non-fatal · migrasi + rute + izin."""
import asyncio
import os
import pathlib
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

os.environ.setdefault("OPENAI_API_KEY", "dummy-uji-lokal")

from app.services import milkybook_pengingat as MP

APP = pathlib.Path(__file__).resolve().parents[2] / "app"
MIG = APP.parents[1] / "migrations"
WIB = MP.WIB


def run(c): return asyncio.run(c)


# ── rencana waktu (server) ───────────────────────────────────────────────
def test_rencana_h1_jam_9_wib():
    r = MP.rencana(date(2026, 12, 12), date(2026, 12, 5))
    assert r["kapan"] == datetime(2026, 12, 11, 9, 0, tzinfo=WIB)
    assert r["pilihan"] == [{"id": "rem_h1", "label": "Ingatkan 11 Des 2026 09.00 bila belum lunas"}]
    assert r["teks"] == "Jatuh tempo 12 Des 2026. Mau diingatkan?"


def test_rencana_jatuh_tempo_besok_tidak_ke_masa_lalu():
    r = MP.rencana(date(2026, 12, 6), date(2026, 12, 5))
    assert r["kapan"].date() == date(2026, 12, 6)  # max(due-1=hari ini, besok) = besok


def test_rencana_hari_ini_dan_lewat_ingatkan_besok():
    assert MP.rencana(date(2026, 12, 5), date(2026, 12, 5))["pilihan"][0]["id"] == "rem_besok"
    r = MP.rencana(date(2026, 12, 1), date(2026, 12, 5))
    assert r["kapan"] == datetime(2026, 12, 6, 9, 0, tzinfo=WIB) and "Sudah lewat" in r["teks"]


def test_k4_tanpa_due_date_tanpa_tawaran():
    assert MP.rencana(None, date(2026, 12, 5)) is None


# ── DB tiruan ────────────────────────────────────────────────────────────
class _Tx:
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False


class DB:
    """Satu 'database' bersama untuk beberapa koneksi (uji poller paralel)."""
    def __init__(self):
        self.flag = {}          # tenant -> set fitur
        self.bills = {}         # id -> dict(tenant, due_date, status, status_v2, amount, outstanding, bill_total)
        self.ping = []          # baris pengingat
        self.kunci = False
        self.notify = []


class C:
    def __init__(self, db: DB): self.db, self.tid = db, None
    def transaction(self): return _Tx()

    async def execute(self, sql, *a):
        d = self.db
        if "set_config" in sql: self.tid = a[0]; return "SELECT 1"
        if "pg_advisory_unlock" in sql: d.kunci = False; return "SELECT 1"
        if "pg_notify" in sql: d.notify.append(a[0]); return "SELECT 1"
        if sql.startswith("UPDATE milkybook_pengingat SET status"):
            st, pid = a
            pagar = "status = 'menunggu'" in sql
            await asyncio.sleep(0)  # beri giliran ke poller lain; cek+tulis sesudahnya atomik (seperti satu UPDATE Postgres)
            for p in d.ping:
                if p["id"] == pid and (not pagar or p["status"] == "menunggu"):
                    p["status"] = st
                    return "UPDATE 1"
            return "UPDATE 0"
        if sql.startswith("UPDATE milkybook_pengingat SET dibaca_at"):
            for p in d.ping:
                if p["id"] == a[0] and p["tenant_id"] == a[1] and p.get("dibaca_at") is None:
                    p["dibaca_at"] = 1; return "UPDATE 1"
            return "UPDATE 0"
        raise AssertionError(sql[:70])

    async def fetchval(self, sql, *a):
        if "pg_try_advisory_lock" in sql:
            if self.db.kunci: return False
            self.db.kunci = True; return True
        raise AssertionError(sql[:70])

    async def fetch(self, sql, *a):
        d = self.db
        if "FROM tenant_features" in sql:
            saring = "WHERE feature = $1 AND enabled" in sql  # tiruan mengikuti klausa NYATA (tanpa saringan = semua tenant)
            return [{"tenant_id": t} for t, f in d.flag.items() if not saring or a[0] in f]
        if "p.status = 'menunggu'" in sql:
            assert self.tid == a[0], "RLS: set_config tenant wajib sebelum baca"
            out = []
            for p in d.ping:
                b = d.bills[p["bill_id"]]
                if p["tenant_id"] == a[0] and p["status"] == "menunggu" and p["kapan"] <= a[1]:
                    out.append({"id": p["id"], "bill_id": p["bill_id"], "status": b["status"], "status_v2": b["status_v2"], "amount": b["amount"]})
            await asyncio.sleep(0)
            return out
        raise AssertionError(sql[:70])

    async def fetchrow(self, sql, *a):
        d = self.db
        if sql.startswith("SELECT due_date FROM bills"):
            b = d.bills.get(a[0]); return {"due_date": b["due_date"]} if b and b["tenant"] == a[1] else None
        if "compute_ap_rincian" in sql:
            b = d.bills[a[1]]; return {"bill_total": b["bill_total"], "paid_amount": b["bill_total"] - b["outstanding"], "outstanding": b["outstanding"]}
        if sql.startswith("INSERT INTO milkybook_pengingat"):
            t, bid, kapan, uid = a
            if any(p["tenant_id"] == t and p["bill_id"] == bid and p["kapan"] == kapan for p in d.ping): return None
            p = {"id": uuid4(), "tenant_id": t, "bill_id": bid, "kapan": kapan, "status": "menunggu"}
            d.ping.append(p); return {"id": p["id"], "kapan": kapan}
        if sql.startswith("SELECT id, kapan FROM milkybook_pengingat"):
            p = next(p for p in d.ping if (p["tenant_id"], p["bill_id"], p["kapan"]) == a); return {"id": p["id"], "kapan": p["kapan"]}
        raise AssertionError(sql[:70])


class Pool:
    def __init__(self, db): self.db = db
    def acquire(self):
        db = self.db
        class _A:
            async def __aenter__(s): return C(db)
            async def __aexit__(s, *a): return False
        return _A()


def _bill(db, tenant, outstanding=Decimal("500000"), status="posted", v2="posted", due=date(2026, 12, 6)):
    bid = uuid4()
    db.bills[bid] = {"tenant": tenant, "due_date": due, "status": status, "status_v2": v2, "amount": 500000,
                     "outstanding": outstanding, "bill_total": Decimal("500000")}
    return bid


def _ping(db, tenant, bid, kapan=datetime(2026, 12, 5, 2, 0, tzinfo=timezone.utc)):
    db.ping.append({"id": uuid4(), "tenant_id": tenant, "bill_id": bid, "kapan": kapan, "status": "menunggu"})
    return db.ping[-1]


NOW = datetime(2026, 12, 6, 3, 0, tzinfo=timezone.utc)


def test_k1_tenant_tanpa_flag_tak_disentuh():
    db = DB(); db.flag = {"kaos": {MP.FLAG}, "grapgrap-manado": {"milkybook_draf_v5"}}
    a = _ping(db, "kaos", _bill(db, "kaos")); g = _ping(db, "grapgrap-manado", _bill(db, "grapgrap-manado"))
    hasil = run(MP.putaran(Pool(db), NOW))
    assert set(hasil) == {"kaos"}
    assert a["status"] == "tampil" and g["status"] == "menunggu"
    assert db.notify == ["kaos"]


def test_k2_lunas_bukan_tampil_dan_void_batal():
    db = DB(); db.flag = {"kaos": {MP.FLAG}}
    l = _ping(db, "kaos", _bill(db, "kaos", outstanding=Decimal("0")))
    v = _ping(db, "kaos", _bill(db, "kaos", status="void", v2="void"))
    run(MP.putaran(Pool(db), NOW))
    assert (l["status"], v["status"]) == ("lunas", "batal") and db.notify == []


def test_draf_belum_diposting_tetap_diingatkan_sisa_amount():
    db = DB(); db.flag = {"kaos": {MP.FLAG}}
    p = _ping(db, "kaos", _bill(db, "kaos", status="draft", v2="draft", outstanding=Decimal("0")))
    run(MP.putaran(Pool(db), NOW))
    assert p["status"] == "tampil"  # draf: sisa = bills.amount (tagihan_daftar.sisa_tagihan)


def test_belum_waktunya_tak_berubah():
    db = DB(); db.flag = {"kaos": {MP.FLAG}}
    p = _ping(db, "kaos", _bill(db, "kaos"), kapan=NOW + timedelta(hours=1))
    run(MP.putaran(Pool(db), NOW))
    assert p["status"] == "menunggu"


def test_dua_poller_paralel_satu_transisi():
    db = DB(); db.flag = {"kaos": {MP.FLAG}}
    _ping(db, "kaos", _bill(db, "kaos"))
    async def dua():
        return await asyncio.gather(MP.putaran(Pool(db), NOW), MP.putaran(Pool(db), NOW))
    h = run(dua())
    assert sorted([x is None for x in h]) == [False, True]  # satu dilewati (kunci tunggal)
    assert db.notify == ["kaos"] and not db.kunci  # kunci dilepas


def test_transisi_berpagar_status_walau_kunci_terlewati():
    db = DB(); db.flag = {"kaos": {MP.FLAG}}
    _ping(db, "kaos", _bill(db, "kaos"))
    async def dua():
        a = MP.proses_tenant(C(db), "kaos", NOW); b = MP.proses_tenant(C(db), "kaos", NOW)
        return await asyncio.gather(a, b)
    h = run(dua())
    assert sum(x["tampil"] for x in h) == 1


def test_k3_pasang_ulang_satu_baris():
    db = DB(); bid = _bill(db, "kaos", due=MP.hari_ini_wib() + timedelta(days=7))
    pid = MP.rencana(db.bills[bid]["due_date"], MP.hari_ini_wib())["pilihan"][0]["id"]
    s1, i1 = run(MP.pasang(C(db), "kaos", None, bid, pid))
    s2, i2 = run(MP.pasang(C(db), "kaos", None, bid, pid))
    assert (s1, s2) == (201, 200) and i1["id"] == i2["id"] and len(db.ping) == 1


def test_pasang_pilihan_asing_422_dan_faktur_tenant_lain_404():
    db = DB(); bid = _bill(db, "kaos", due=MP.hari_ini_wib() + timedelta(days=7))
    assert run(MP.pasang(C(db), "kaos", None, bid, "rem_asal"))[0] == 422
    assert run(MP.pasang(C(db), "lain", None, bid, "rem_h1"))[0] == 404
    assert db.ping == []


def test_k4_tawaran_absen_flag_mati_dan_ada_bila_nyala():
    db = DB(); bid = _bill(db, "kaos", due=MP.hari_ini_wib() + timedelta(days=7))
    assert run(MP.tawaran(C(db), "kaos", bid, ["milkybook_draf_v5"])) is None
    ev = run(MP.tawaran(C(db), "kaos", bid, [MP.FLAG]))
    assert ev["jenis"] == "tawaran_pengingat" and ev["pilihan"][0]["id"] == "rem_h1"
    db.bills[bid]["due_date"] = None
    assert run(MP.tawaran(C(db), "kaos", bid, [MP.FLAG])) is None


def test_poller_gagal_non_fatal_dan_lanjut(monkeypatch):
    n = {"x": 0}
    async def meledak(pool, now=None):
        n["x"] += 1
        if n["x"] >= 2: raise asyncio.CancelledError
        raise RuntimeError("db lambat")
    async def tidur(_): return None
    monkeypatch.setattr(MP, "putaran", meledak); monkeypatch.setattr(MP.asyncio, "sleep", tidur)
    try:
        run(MP.poller(None, interval=0))
    except asyncio.CancelledError:
        pass
    assert n["x"] == 2  # gagal putaran 1 tak menghentikan loop


# ── migrasi, pemasangan, rute, izin ──────────────────────────────────────
def test_migrasi_v529_rls_force_cascade_dan_rollback_gagal_keras():
    up = (MIG / "V529__milkybook_pengingat.sql").read_text()
    rb = (MIG / "V529__milkybook_pengingat_ROLLBACK.sql").read_text()
    assert "FORCE ROW LEVEL SECURITY" in up and "ON DELETE CASCADE" in up and "UNIQUE (tenant_id, bill_id, kapan)" in up
    assert "RAISE EXCEPTION" in rb and "DROP TABLE" in rb


def test_lifespan_poller_latar_non_fatal():
    m = (APP / "main.py").read_text()
    i = m.index("_poller_pengingat")
    blok = m[m.rindex("try:", 0, i):m.index("except", i)]
    assert "asyncio.create_task(_poller_pengingat(" in blok and "await _poller_pengingat" not in m


def test_rute_berflag_dan_izin_salin_faktur_pembelian():
    r = (APP / "milkybook/v2/router.py").read_text()
    assert r.count("_pengguna_pengingat(request, conn)") == 3 and "MP.FLAG not in await fitur_aktif" in r
    pm = (APP / "middleware/permission_middleware.py").read_text()
    pola = re.search(r'\(r"\^/api/milkybook/v2/pengingat[^\n]*', pm).group(0)
    assert '"purchase_invoice", "R"' in pola
    from app.middleware.permission_middleware import ROUTE_PERMISSIONS  # noqa: F401  (impor modul tetap sah)


def test_setujui_tawaran_hanya_kartu_v5_dan_gagal_tak_mengubah_setuju():
    s = (APP / "milkybook/inti/putaran.py").read_text()
    i = s.index("self.tawaran_pengingat(")
    blok = s[s.rindex("if (k.status == StatusKartu.SELESAI", 0, i):i + 400]
    assert "t_kartu.siapkan_setuju is not None" in blok and "except Exception" in blok
    assert "self.tawaran_pengingat = None" in s
