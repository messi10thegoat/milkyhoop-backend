"""B6a: GET /api/kasbank/kandidat-sumber -- tagihan terbuka (compute_ap_outstanding) sebagai kandidat dokumen sumber Uang keluar. BACA SAJA.
Izin = kas_bank R (middleware) DAN baca Tagihan (purchase_invoice R) di rute; peran hanya kas_bank R -> 403 berkode, tanpa kueri data."""
import asyncio
import inspect
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

from app.middleware import permission_middleware as PM
from app.routers import kasbank as R
from app.services import kasbank_kandidat_sumber as KKS
from app.services.galat_berkode import GalatBerkode

H = date(2026, 12, 11)
V = uuid4()


def _r(no, bill_date, due, total, paid, sisa):
    return {"bill_id": uuid4(), "bill_number": no, "vendor_id": V, "vendor_name": "PT Kain", "bill_date": bill_date, "due_date": due,
            "bill_total": Decimal(total), "paid_amount": Decimal(paid), "outstanding": Decimal(sisa)}


class _Req:
    def __init__(self):
        self.state = type("S", (), {"user": {"tenant_id": "t1", "user_id": str(uuid4()), "role": "USER"}})()


class _Conn:
    def __init__(self, flag=True, rows=()):
        self.flag, self.rows, self.q = flag, list(rows), []

    async def fetchval(self, sql, *a):
        self.q.append(sql)
        if "tenant_features" in sql:
            return self.flag
        return H

    async def fetch(self, sql, *a):
        self.q.append(sql)
        return self.rows


class _Pool:
    def __init__(self, c):
        self.c = c

    def acquire(self):
        c = self.c

        class _A:
            async def __aenter__(self):
                return c

            async def __aexit__(self, *e):
                return False
        return _A()


def _jalan(monkeypatch, boleh_tagihan, conn, vendor_id=None):
    async def izin(user, jalur, method="GET"):
        assert jalur == ["/api/bills"] and method == "GET"
        return {"/api/bills": boleh_tagihan}

    async def gp():
        return _Pool(conn)

    async def tgl(c, tid):
        return H
    monkeypatch.setattr(PM, "izin_rute_pengguna", izin)
    monkeypatch.setattr(R, "get_pool", gp)
    monkeypatch.setattr(R, "tanggal_dokumen", tgl)
    return asyncio.run(R.kandidat_sumber(_Req(), vendor_id=vendor_id))


def test_peran_hanya_kas_bank_r_ditolak_403_tanpa_kueri(monkeypatch):
    c = _Conn(rows=[_r("PB-2612-0001", H, H, 100, 0, 100)])
    with pytest.raises(GalatBerkode) as e:
        _jalan(monkeypatch, False, c)
    assert (e.value.status_code, e.value.code) == (403, "IZIN_TAGIHAN_DIPERLUKAN") and c.q == []


def test_flag_mati_404(monkeypatch):
    with pytest.raises(GalatBerkode) as e:
        _jalan(monkeypatch, True, _Conn(flag=False))
    assert (e.value.status_code, e.value.code) == (404, "FITUR_BELUM_AKTIF")


def test_isi_sisa_teks_jatuh_tempo_dan_aksi(monkeypatch):
    rows = [_r("PB-2611-0007", date(2026, 11, 1), date(2026, 12, 1), 1500000, 500000, 1000000),
            _r("PB-2612-0002", date(2026, 12, 5), None, 250000, 0, 250000)]
    out = _jalan(monkeypatch, True, _Conn(rows=rows), vendor_id=str(V))["data"]
    a, b = out["kandidat"]
    assert (a["sisa"], a["sisa_text"], a["telat"], a["jatuh_tempo_text"], a["aksi"]) == (1000000, "1.000.000", True, "1 Des 2026, lewat tempo", "bayar_tagihan")
    assert b["jatuh_tempo"] == "2026-12-05" and b["telat"] is True           # tanpa due_date -> tanggal tagihan (jatuh tempo efektif), sudah lewat per 11 Des
    assert (out["total_sisa"], out["jumlah"], out["terpotong"], out["vendor_id"]) == (1250000, 2, False, str(V))


def test_vendor_id_rusak_422(monkeypatch):
    with pytest.raises(GalatBerkode) as e:
        _jalan(monkeypatch, True, _Conn(), vendor_id="bukan-uuid")
    assert e.value.code == "DATA_TIDAK_SAH"


def test_sql_jurnal_per_tenant_baca_saja_dan_izin_middleware():
    q = KKS.SQL_KANDIDAT
    assert "FROM compute_ap_outstanding($1)" in q and "o.outstanding > 0" in q and "bill_id IS NOT NULL" in q
    assert not any(k in q.upper() for k in ("INSERT", "UPDATE", "DELETE", "SUM("))
    assert PM.izin_untuk_jalur("/api/kasbank/kandidat-sumber", "GET") == ("kas_bank", "R")
    assert PM.izin_untuk_jalur("/api/bills", "GET") == ("purchase_invoice", "R")
    src = inspect.getsource(R.kandidat_sumber)
    assert src.index("izin_rute_pengguna(") < src.index("pool.acquire()")
