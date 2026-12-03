"""Impor OFX sesi rekonsiliasi lewat RUTE HTTP NYATA (FastAPI + router asli + unggahan multipart sungguhan), ofxparse DIPAKSA tidak ada = prod.
Hanya lapisan DB yang ditiru. Sebelum perbaikan: SETIAP unggahan .ofx = 500 "OFX parsing not available" (3 Des 2026)."""
import json
import sys
import uuid
from datetime import date

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers import bank_reconciliation as R

from tests.unit.test_rekon_impor_ofx_stdlib import SGML, XML

SID = str(uuid.uuid4())
URL = f"/api/bank-reconciliation/sessions/{SID}/import"


class Conn:
    def __init__(self, status="in_progress", ada=True):
        self.status, self.ada, self.inserts, self.updates, self.sql = status, ada, [], [], []

    async def execute(self, q, *a):
        self.sql.append(q)
        if "INSERT INTO bank_statement_lines_v2" in q:
            self.inserts.append(a)
        elif q.lstrip().upper().startswith("UPDATE"):
            self.updates.append((q, a))

    async def fetchrow(self, q, *a):
        if "FROM reconciliation_sessions" in q:
            return {"status": self.status, "account_id": uuid.uuid4()} if self.ada else None
        if "FROM bank_statement_lines_v2" in q:
            return {"total": 0, "matched": 0}
        return None


@pytest.fixture
def klien(monkeypatch):
    monkeypatch.setitem(sys.modules, "ofxparse", None)          # = prod: pustaka tak ada
    conn = Conn()

    class Pool:
        def acquire(self):
            class Cm:
                async def __aenter__(self_):
                    return conn

                async def __aexit__(self_, *x):
                    return False
            return Cm()

    async def get_pool():
        return Pool()

    async def stats(c, sid):
        return None

    monkeypatch.setattr(R, "get_pool", get_pool)
    monkeypatch.setattr(R, "update_reconciliation_session_stats", stats)
    app = FastAPI()

    @app.middleware("http")
    async def user(request, call_next):
        request.state.user = {"tenant_id": "t1", "user_id": str(uuid.UUID(int=1))}
        return await call_next(request)

    app.include_router(R.router, prefix="/api/bank-reconciliation")
    c = TestClient(app, raise_server_exceptions=False)
    c.conn = conn
    return c


def _kirim(c, isi, nama="mutasi.ofx", fmt="ofx"):
    return c.post(URL, files={"file": (nama, isi, "application/x-ofx")}, data={"config": json.dumps({"format": fmt})})


def test_unggah_ofx_sgml_sukses_tanpa_ofxparse(klien):
    r = _kirim(klien, SGML.encode())
    assert r.status_code == 200, r.text
    assert "OFX parsing not available" not in r.text
    j = r.json()
    assert j["lines_imported"] == 3 and j["total_credits"] == 1500075 and j["total_debits"] == 250000
    assert j["skipped_benign"] == 1 and j["skipped_benign_reasons"] == {"zero_amount_transaction": 1}        # nominal 0 = benign (SITUS 1209)
    assert j["skipped_error"] == 2 and j["errors_total"] == 2 and [e["reason"] for e in j["errors"]] == ["unparseable_date", "unparseable_amount"]
    assert j["date_range"] == {"start_date": "2026-11-03", "end_date": "2026-11-08"}
    assert len(klien.conn.inserts) == 3


def test_baris_tersimpan_dengan_kolom_yang_benar(klien):
    _kirim(klien, SGML.encode())
    # (id, tenant, session, date, description, reference, amount, type)
    a, b, c = (x[1:] for x in klien.conn.inserts)
    assert a == ("t1", uuid.UUID(SID), date(2026, 11, 3), "PELUNASAN INV-1", "A1", 1500000, "credit")
    assert b == ("t1", uuid.UUID(SID), date(2026, 11, 5), "BIAYA ADM", "A2", 250000, "debit")
    assert (c[3], c[4], c[5], c[6]) == ("No description", "A6", 75, "credit")


def test_xml_2x_dan_format_auto_dari_nama_berkas(klien):
    r = _kirim(klien, XML.encode(), fmt="ofx")
    assert r.status_code == 200 and r.json()["lines_imported"] == 2
    klien.conn.inserts.clear()
    r2 = _kirim(klien, XML.encode(), nama="Mutasi.OFX", fmt="auto")                                          # format auto -> dikenali dari .ofx
    assert r2.status_code == 200 and r2.json()["lines_imported"] == 2


def test_berkas_bukan_ofx_400_bukan_500(klien):
    for isi in (b"bukan ofx sama sekali", b"<OFX><BANKTRANLIST></BANKTRANLIST></OFX>", b""):
        r = _kirim(klien, isi)
        assert r.status_code == 400 and "Failed to parse OFX" in r.text and "OFX parsing not available" not in r.text
    assert klien.conn.inserts == []


def test_semua_baris_rusak_400_kontrak_status_lama(klien):
    rusak = "<OFX><BANKTRANLIST><STMTTRN><DTPOSTED>x<TRNAMT>1</STMTTRN><STMTTRN><DTPOSTED>20261101<TRNAMT>abc</STMTTRN></BANKTRANLIST></OFX>"
    r = _kirim(klien, rusak.encode())
    d = r.json()["detail"]
    assert r.status_code == 400 and d["skipped_error"] == 2                                                     # kelas PARSE -> 400 (bukan 500)
    assert [e["reason"] for e in d["errors"]] == ["unparseable_date", "unparseable_amount"]


def test_hanya_nominal_nol_tetap_200_benign(klien):
    nol = "<OFX><BANKTRANLIST><STMTTRN><TRNTYPE>OTHER<DTPOSTED>20261101<TRNAMT>0.00<NAME>SALDO</STMTTRN></BANKTRANLIST></OFX>"
    r = _kirim(klien, nol.encode())
    assert r.status_code == 200 and r.json()["lines_imported"] == 0 and r.json()["skipped_benign"] == 1 and klien.conn.inserts == []


def test_sesi_tak_ada_404_dan_bukan_in_progress_400(klien):
    klien.conn.ada = False
    assert _kirim(klien, SGML.encode()).status_code == 404
    klien.conn.ada, klien.conn.status = True, "completed"
    assert _kirim(klien, SGML.encode()).status_code == 400
