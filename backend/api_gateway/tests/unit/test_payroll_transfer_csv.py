"""Berkas transfer gaji: bersih per karyawan, tunai tak ikut, transfer tanpa rekening dilaporkan, nol di depan nomor rekening terjaga."""
import inspect
import uuid
from decimal import Decimal as D

from app.middleware.permission_middleware import izin_untuk_jalur
from app.routers import payroll_runs as PR
from app.services import gaji_transfer as GT
from app.services.ekspor_laporan_persediaan import bangun_csv

A_, B_, C_, E_ = (uuid.uuid4() for _ in range(4))


def _s(e, tipe, n):
    return {"employee_id": e, "component_type": tipe, "amount": n}


def _k(i, nama, rek, metode=None):
    return {"id": i, "name": nama, "bank_name": "BCA", "bank_account_number": rek, "payment_method": metode}


def test_bersih_dan_susunan():
    net = GT.bersih_per_karyawan([_s(A_, "earning", 3000000), _s(A_, "deduction", 250000), _s(A_, "employer_cost", 99), _s(B_, "earning", 1000),
                                  _s(C_, "earning", 500), _s(E_, "earning", 100), _s(E_, "deduction", 100)])
    assert net[A_] == D(2750000) and net[E_] == 0
    kolom, baris, bawah, kurang = GT.susun("PAY-1", net, [_k(A_, "Ani", "0123"), _k(B_, "Budi", " ", "transfer"), _k(C_, "Cici", None), _k(E_, "Eko", "9")])
    assert [r[0] for r in baris] == ["Ani"] and kurang == ["Budi"] and baris[0][4] == "Gaji PAY-1"
    isi = bangun_csv(kolom, baris, bawah).decode("utf-8-sig").splitlines()
    assert isi == ["Nama karyawan,Bank,Nomor rekening,Jumlah,Keterangan", "Ani,BCA,0123,2750000,Gaji PAY-1"]


def test_izin_flag_dan_cakupan():
    assert izin_untuk_jalur(f"/api/payroll/{A_}/transfer/export", "GET") == izin_untuk_jalur(f"/api/payroll/{A_}/slips", "GET") == ("payroll", "R")
    s = inspect.getsource(PR.ekspor_transfer_gaji)
    assert s.index("GT.FLAG") < s.index("_baris_slip(") and "INSERT" not in s and "UPDATE" not in s


def test_formula_dinetralkan_di_csv_dan_xlsx():
    import io
    from openpyxl import load_workbook
    from app.services.ekspor_laporan_persediaan import bangun_xlsx
    net = {A_: D(10)}
    kolom, baris, bawah, _ = GT.susun("PAY-1", net, [{"id": A_, "name": "=HYPERLINK(1)", "bank_name": "@x", "bank_account_number": "+6=2", "payment_method": None}])
    assert baris[0][:3] == ["'=HYPERLINK(1)", "'@x", "'+6=2"]
    ws = load_workbook(io.BytesIO(bangun_xlsx("t", kolom, baris, bawah))).active
    assert [ws.cell(2, i).data_type for i in (1, 2, 3)] == ["s", "s", "s"]
