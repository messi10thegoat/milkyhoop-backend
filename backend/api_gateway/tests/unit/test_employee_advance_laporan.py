"""L5 laporan kasbon per karyawan: logika murni + koherensi (== /balances) + MATRIKS PAGAR pay-group untuk tiap rute DAN tiap ekspor."""
import asyncio
import pathlib
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.routers import employee_advances as E
from app.services import employee_advance_laporan as L
from app.services.ekspor_laporan_persediaan import Angka


def _m(emp, nama, adv, jenis, amt, tgl, payroll=None, nomor=None, gaji=None, st="active"):
    return {"id": f"{adv}{jenis}{tgl}", "advance_id": adv, "advance_number": nomor or adv, "status": st, "granted_date": date(2026, 9, 1), "employee_id": emp,
            "employee_name": nama, "movement_type": jenis, "amount": Decimal(amt), "payroll_id": payroll, "created_at": None, "payroll_number": gaji, "tgl": tgl}


# Budi: kasbon K1 1.000 (1 Sep) dipotong 300 (1 Okt) dan 200 (1 Nov) -> sisa 500.  Sari: K2 400 (5 Sep) lunas -> sisa 0.  Dewi: K3 600 (1 Nov), potongan 100 dibatalkan.
ROWS = [
    _m("b", "Budi", "K1", "grant", "1000", date(2026, 9, 1), nomor="KB-1"),
    _m("s", "Sari", "K2", "grant", "400", date(2026, 9, 5), nomor="KB-2"),
    _m("b", "Budi", "K1", "deduction", "-300", date(2026, 10, 1), payroll="p1", nomor="KB-1", gaji="G-10"),
    _m("s", "Sari", "K2", "deduction", "-400", date(2026, 10, 1), payroll="p1", nomor="KB-2", gaji="G-10"),
    _m("b", "Budi", "K1", "deduction", "-200", date(2026, 11, 1), payroll="p2", nomor="KB-1", gaji="G-11"),
    _m("d", "Dewi", "K3", "grant", "600", date(2026, 11, 1), nomor="KB-3"),
    _m("d", "Dewi", "K3", "deduction", "-100", date(2026, 11, 20), payroll="p2", nomor="KB-3", gaji="G-11"),
    _m("d", "Dewi", "K3", "reversal", "100", date(2026, 11, 25), payroll="p2", nomor="KB-3", gaji="G-11"),
]


def test_piutang_sisa_adalah_pokok_dikurangi_dipotong_dan_nol_dibuang():
    r = L.susun_piutang(ROWS, date(2026, 12, 3))
    assert [o["nama"] for o in r["karyawan"]] == ["Dewi", "Budi"]            # urut sisa turun; Sari lunas (sisa 0) tak tampil
    b = next(o for o in r["karyawan"] if o["nama"] == "Budi")
    assert (b["pokok"], b["dipotong"], b["sisa"], b["jumlah_kasbon"]) == (1000, 500, 500, 1)
    assert all(o["sisa"] == o["pokok"] - o["dipotong"] for o in r["karyawan"])
    assert r["sisa"] == 1100 and r["jumlah_karyawan"] == 2


def test_piutang_per_tanggal_mundur_memotong_gerakan_sesudahnya():
    r = L.susun_piutang(ROWS, date(2026, 10, 15))
    assert {o["nama"]: o["sisa"] for o in r["karyawan"]} == {"Budi": 700}      # Sari sudah lunas 1 Okt; Dewi belum ada


def test_koherensi_piutang_sama_dengan_rumus_balances():
    bal = {}
    for r in ROWS:
        bal[r["employee_id"]] = bal.get(r["employee_id"], 0) + r["amount"]
    esp = {k: v for k, v in bal.items() if v != 0}                            # /balances: SUM(amount) per karyawan HAVING <> 0
    r = L.susun_piutang(ROWS, date(2026, 12, 3))
    assert {o["employee_id"]: o["sisa"] for o in r["karyawan"]} == esp and r["sisa"] == sum(esp.values())


def test_angsuran_sisa_sesudah_dihitung_dari_semua_gerakan_bukan_hanya_periode():
    r = L.susun_angsuran(ROWS, date(2026, 11, 1), date(2026, 11, 30))
    b = next(e for e in r["karyawan"] if e["nama"] == "Budi")
    assert len(b["baris"]) == 1 and b["baris"][0]["jumlah"] == 200 and b["baris"][0]["sisa_sesudah"] == 500   # 1000-300-200, walau potongan 300 di luar periode
    d = next(e for e in r["karyawan"] if e["nama"] == "Dewi")
    assert [(x["jenis"], x["jumlah"]) for x in d["baris"]] == [("potongan", 100), ("potongan_batal", -100)] and d["total"] == 0
    assert r["total"] == 200 and "Sari" not in [e["nama"] for e in r["karyawan"]]


def test_history_saldo_berjalan_dan_sisa_akhir_sama_dengan_piutang():
    rows_b = [x for x in ROWS if x["employee_id"] == "b"]
    h = L.susun_history(rows_b)
    assert [b["saldo"] for b in h["baris"]] == [1000, 700, 500] and h["sisa_akhir"] == 500
    assert h["kasbon"][0]["pokok"] == 1000 and h["kasbon"][0]["sisa"] == 500
    assert h["sisa_akhir"] == next(o["sisa"] for o in L.susun_piutang(ROWS, date(2026, 12, 3))["karyawan"] if o["employee_id"] == "b")
    assert L.susun_history([])["baris"] == [] and L.susun_history([])["sisa_akhir"] == 0


def test_koherensi_angsuran_sama_dengan_total_potongan_di_data():
    r = L.susun_angsuran(ROWS, date(2026, 1, 1), date(2026, 12, 31))
    assert r["total"] == -sum(x["amount"] for x in ROWS if x["payroll_id"])


def test_ekspor_angka_mesin_sama_dengan_layar():
    """Sel Angka (nilai mesin) pada ekspor dijumlahkan == total di layar (pola 28eb1496b)."""
    p = L.susun_piutang(ROWS, date(2026, 12, 3))
    k, b, _ = L.tabel_piutang(p, 0)
    assert k[-1] == "Sisa" and sum(r[-1].nilai for r in b) == p["sisa"] and len(b) == p["jumlah_karyawan"]
    an = L.susun_angsuran(ROWS, date(2026, 1, 1), date(2026, 12, 31))
    k, b, _ = L.tabel_angsuran(an, 0)
    assert k[5] == "Jumlah" and sum(r[5].nilai for r in b) == an["total"] and len(b) == sum(e["jumlah_baris"] for e in an["karyawan"])
    h = L.susun_history([x for x in ROWS if x["employee_id"] == "b"])
    k, b, _ = L.tabel_history(h, 0)
    assert k[-1] == "Saldo" and b[-1][-1].nilai == h["sisa_akhir"] and sum(r[4].nilai for r in b) == h["sisa_akhir"]
    assert all(isinstance(c, Angka) for r in b for c in r[4:])


# ------------------------------------------------------------------ MATRIKS PAGAR (rute layar DAN ekspor melewati _ambil_gerakan)
MARKER = "m.employee_id IN (SELECT 'CAKUPAN')"


class _Conn:
    def __init__(self, ada, boleh):
        self.ada, self.boleh, self.sql = set(ada), set(boleh), []

    async def fetchval(self, q, *a):
        return 1 if a[0] in self.ada else None

    async def fetch(self, q, *a):
        self.sql.append((q, a))
        rows = ROWS
        if MARKER in q:                              # meniru klausa pay-group: hanya karyawan dalam cakupan
            rows = [r for r in rows if r["employee_id"] in self.boleh]
        if "m.employee_id = $2" in q:
            rows = [r for r in rows if r["employee_id"] == a[1]]
        return rows


def _pasang(monkeypatch, mode, boleh=("b",)):
    """mode: owner | grup | tanpa. Mengembalikan conn palsu."""
    conn = _Conn(ada={"b", "s", "d"}, boleh=boleh if mode == "grup" else {"b", "s", "d"})

    class Pool:
        def acquire(self):
            outer = self

            class Cm:
                async def __aenter__(self_):
                    return conn

                async def __aexit__(self_, *x):
                    return False
            return Cm()

    async def get_pool():
        return Pool()

    async def saring(c, ctx, alias, params):
        return {"owner": None, "tanpa": "", "grup": MARKER}[mode]

    async def in_scope(c, tid, uid, emp):
        return mode == "owner" or (mode == "grup" and emp in conn.boleh)

    async def presisi(c, t):
        return 0

    monkeypatch.setattr(E, "get_pool", get_pool)
    monkeypatch.setattr(E, "_saring_pay_group", saring)
    import app.services.pay_group_access as pga
    import app.services.uang_presisi as up
    monkeypatch.setattr(pga, "employee_in_scope", in_scope)
    monkeypatch.setattr(up, "presisi_tenant", presisi)
    return conn


REQ = SimpleNamespace(state=SimpleNamespace(user={"tenant_id": "t1", "user_id": "u1"}))
HARI = date(2026, 12, 3)


def _jalan(c):
    return asyncio.run(c)


def _nama(lap, kunci="karyawan"):
    return sorted(o["nama"] for o in lap[kunci])


def test_matriks_daftar_owner_grup_tanpa_layar_dan_ekspor(monkeypatch):
    conn = _pasang(monkeypatch, "owner")
    assert _nama(_jalan(E.laporan_piutang_karyawan(REQ, HARI))["data"]) == ["Budi", "Dewi"]
    conn = _pasang(monkeypatch, "grup", boleh=("b",))
    assert _nama(_jalan(E.laporan_piutang_karyawan(REQ, HARI))["data"]) == ["Budi"]                 # grup A: hanya Budi
    a = _jalan(E.laporan_angsuran_per_karyawan(REQ, date(2026, 1, 1), date(2026, 12, 31), None))["data"]
    assert _nama(a) == ["Budi"]
    r = _jalan(E.laporan_piutang_karyawan_export(REQ, HARI, "csv"))
    isi = r.body.decode()
    assert "Budi" in isi and "Dewi" not in isi and "Sari" not in isi                              # ekspor pengguna terbatas = hanya karyawannya
    r2 = _jalan(E.laporan_angsuran_per_karyawan_export(REQ, date(2026, 1, 1), date(2026, 12, 31), None, "csv"))
    assert "Budi" in r2.body.decode() and "Dewi" not in r2.body.decode()
    conn = _pasang(monkeypatch, "tanpa")
    assert _jalan(E.laporan_piutang_karyawan(REQ, HARI))["data"]["karyawan"] == [] and conn.sql == []   # tanpa akses: kosong, TANPA kueri data
    assert "Budi" not in _jalan(E.laporan_piutang_karyawan_export(REQ, HARI, "csv")).body.decode() and conn.sql == []


def test_matriks_per_karyawan_404_sama_untuk_luar_cakupan_dan_tak_ada_di_semua_rute_dan_ekspor(monkeypatch):
    _pasang(monkeypatch, "grup", boleh=("b",))
    rute = [lambda e: E.laporan_history_per_karyawan(REQ, e), lambda e: E.laporan_history_per_karyawan_export(REQ, e, "csv"),
            lambda e: E.laporan_angsuran_per_karyawan(REQ, date(2026, 1, 1), date(2026, 12, 31), e),
            lambda e: E.laporan_angsuran_per_karyawan_export(REQ, date(2026, 1, 1), date(2026, 12, 31), e, "csv")]
    for f in rute:
        galat = []
        for emp in ("d", "tidak-ada"):                      # d = ada tapi di luar cakupan; tidak-ada = tak pernah ada
            with pytest.raises(HTTPException) as x:
                _jalan(f(emp))
            galat.append((x.value.status_code, x.value.detail))
        assert galat[0] == galat[1] == (404, "Karyawan tidak ditemukan")      # SAMA persis: keberadaan tak bocor
    ok = _jalan(E.laporan_history_per_karyawan(REQ, "b"))["data"]
    assert ok["sisa_akhir"] == 500 and ok["nama"] == "Budi"


def test_owner_karyawan_tak_ada_tetap_404(monkeypatch):
    _pasang(monkeypatch, "owner")
    with pytest.raises(HTTPException) as x:
        _jalan(E.laporan_history_per_karyawan(REQ, "tidak-ada"))
    assert x.value.status_code == 404


def test_tanpa_akses_per_karyawan_404(monkeypatch):
    _pasang(monkeypatch, "tanpa")
    with pytest.raises(HTTPException) as x:
        _jalan(E.laporan_history_per_karyawan(REQ, "b"))
    assert x.value.status_code == 404


def test_periode_tak_sah_dan_format_tak_sah_422(monkeypatch):
    _pasang(monkeypatch, "owner")
    with pytest.raises(HTTPException) as x:
        _jalan(E.laporan_angsuran_per_karyawan(REQ, date(2026, 12, 31), date(2026, 1, 1), None))
    assert x.value.status_code == 422 and x.value.detail["code"] == "PERIODE_TIDAK_SAH"
    with pytest.raises(HTTPException) as y:
        _jalan(E.laporan_piutang_karyawan_export(REQ, HARI, "pdf"))
    assert y.value.status_code == 422


def test_struktural_hanya_satu_tempat_membaca_gerakan_dan_semua_rute_lewat_pagar():
    src = (pathlib.Path(E.__file__)).read_text()
    assert src.count("SQL_GERAKAN") == 1                                       # tak ada rute yang membaca gerakan sendiri (melewati pagar)
    a = src.index("async def _ambil_gerakan(")
    b = src.index("def _hari_ini(")
    assert "SQL_GERAKAN" in src[a:b] and "employee_in_scope" in src[a:b] and "_saring_pay_group" in src[a:b] and "m.tenant_id" in L.SQL_GERAKAN
    for fn in ("_lap_piutang", "_lap_angsuran", "_lap_history"):
        i = src.index(f"async def {fn}(")
        assert "_ambil_gerakan(" in src[i:i + 600]
    for r in ("laporan_piutang_karyawan_export", "laporan_angsuran_per_karyawan_export", "laporan_history_per_karyawan_export"):
        i = src.index(f"async def {r}(")
        assert "_lap_" in src[i:i + 500] and "conn.fetch" not in src[i:i + 500]


def test_izin_payroll_baca_untuk_rute_laporan_dan_urutan_sebelum_id():
    from app.middleware.permission_middleware import izin_untuk_jalur as f
    for p in ("piutang-karyawan", "angsuran-per-karyawan", "history-per-karyawan"):
        assert f(f"/api/employee-advances/laporan/{p}", "GET") == ("payroll", "R") == f(f"/api/employee-advances/laporan/{p}/export", "GET")
    assert f("/api/employee-advances/balances", "GET") == ("payroll", "R")
    paths = [r.path for r in E.router.routes]
    assert paths.index("/laporan/piutang-karyawan") < paths.index("/{advance_id}")


def test_tenant_dan_cakupan_ada_di_sql():
    assert "WHERE m.tenant_id = $1" in L.SQL_GERAKAN and "a.tenant_id = m.tenant_id" in L.SQL_GERAKAN and "e.tenant_id = m.tenant_id" in L.SQL_GERAKAN
