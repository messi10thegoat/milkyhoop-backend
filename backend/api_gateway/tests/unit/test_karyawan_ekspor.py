"""Ekspor karyawan: tanpa data pribadi, formula netral, rute sebelum /{id}, izin baca karyawan, flag dulu, audit."""
import inspect
import uuid
from datetime import date

from app.middleware.permission_middleware import izin_untuk_jalur
from app.routers import employees as R
from app.services import karyawan_ekspor as KE
from app.services.ekspor_laporan_persediaan import bangun_csv


def test_kolom_tanpa_data_pribadi_dan_formula_netral():
    assert not {"nik", "npwp", "address", "phone", "email", "date_of_birth"} & set(KE.SQL_RINCI.replace(",", " ").split())
    kolom, baris, bawah = KE.tabel([{"employee_code": "-1", "name": "=jahat", "department": None, "position": "Jahit", "ptkp_status": "TK0", "employee_type": "tidak_tetap",
                                     "join_date": date(2026, 1, 2), "bank_name": "@b", "bank_account_number": "0012", "payment_method": None, "is_active": True}])
    isi = bangun_csv(kolom, baris, bawah).decode("utf-8-sig").splitlines()
    assert isi[1] == "'-1,'=jahat,,Jahit,TK0,Tidak tetap,2026-01-02,'@b,0012,Transfer,Ya"


def test_rute_izin_flag_cakupan_audit():
    jalur = [r.path for r in R.router.routes if "GET" in r.methods]
    assert jalur.index("/export") < jalur.index("/{employee_id}")
    assert izin_untuk_jalur("/api/employees/export", "GET") == izin_untuk_jalur("/api/employees", "GET") == ("employee", "R")
    s = inspect.getsource(R.ekspor_employees)
    assert s.index("KE.FLAG") < s.index("await list_employees(") < s.index("KE.SQL_RINCI") < s.index('"EMPLOYEE_EXPORT"') < s.index("respons_ekspor(")
    assert "tenant_id = $1" in KE.SQL_RINCI
