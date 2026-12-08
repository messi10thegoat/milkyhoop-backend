"""Ekspor daftar biaya: kolom/angka, void tak masuk total, rute sebelum /{expense_id}, izin baca biaya, flag."""
import inspect
import uuid
from datetime import date
from decimal import Decimal as D

from app.middleware.permission_middleware import izin_untuk_jalur
from app.routers import expenses as R
from app.services import biaya_ekspor as BE
from app.services.ekspor_laporan_persediaan import bangun_csv


def _x(**o):
    return {"expense_number": "EXP-1", "expense_date": date(2026, 12, 1), "vendor": {"name": "=jahat"}, "account_name": None, "is_itemized": True,
            "paid_through_name": "Kas", "subtotal": D("1000"), "tax_amount": D("110"), "total_amount": D("1110"), "status": "posted", "status_text": "Terbit",
            "reference": None, "notes": "n", **o}


def test_tabel_dan_total_tanpa_void():
    kolom, baris, bawah = BE.tabel([_x(), _x(expense_number="EXP-2", status="void", status_text="Dibatalkan")])
    assert bawah[1] == ["Jumlah biaya", 2] and bawah[2][1] == "1.110"
    isi = bangun_csv(kolom, baris, bawah).decode("utf-8-sig").splitlines()
    assert isi[1] == "EXP-1,2026-12-01,'=jahat,Beberapa akun,Kas,1000,110,1110,Terbit,,n"


def test_rute_izin_flag():
    jalur = [r.path for r in R.router.routes if "GET" in r.methods]
    assert jalur.index("/export") < jalur.index("/{expense_id}")
    assert izin_untuk_jalur("/api/expenses/export", "GET") == ("expense", "R")
    s = inspect.getsource(R.ekspor_expenses)
    assert s.index("BE.FLAG") < s.index("list_expenses(") and "INSERT" not in s
    par = set(inspect.signature(R.list_expenses).parameters) - {"request"}
    assert all(f"{p}=" in s for p in par), "tiap saringan daftar diteruskan"
