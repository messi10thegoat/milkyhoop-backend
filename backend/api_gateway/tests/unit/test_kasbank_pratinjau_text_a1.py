"""Audit kontrak K&B 12 Des #1: KT.keluaran (bentuk SATU pratinjau Tinjau uang masuk/keluar, transfer, void, hitung fisik, mutasi-bank, setoran) memuat teks
siap tampil dari server. ADITIF: medan lama (debit, credit, sebelum, sesudah, selisih, minus) tak berubah."""
import asyncio
from decimal import Decimal as D
from uuid import uuid4

from app.services import kasbank_tulis as KT

A1, A2 = uuid4(), uuid4()


class _C:
    async def fetch(self, sql, *a):
        return [{"id": A1, "account_name": "Kas"}, {"id": A2, "account_name": "Beban Listrik"}]


def _r(**k):
    r = {"blocks": [], "peringatan": [], "baris": [(A1, D("0"), D("1250000"), "kredit kas"), (A2, D("1250000.5"), D("0"), None)],
         "saldo": [{"bank_account_id": str(uuid4()), "account_name": "BCA", "sebelum": D("5000000"), "sesudah": D("3750000")}]}
    r.update(k)
    return r


def _k(r):
    return asyncio.run(KT.keluaran(_C(), "t1", r, {"p": 1}))


def test_jurnal_saldo_total_dan_ringkasan_text_serta_medan_lama_tetap():
    d = _k(_r())
    j0, j1 = d["jurnal"]
    assert (j0["debit_text"], j0["credit_text"]) == ("", "1.250.000") and (j1["debit_text"], j1["credit_text"]) == ("1.250.000,50", "")
    assert (j0["debit"], j0["credit"], j1["debit"]) == ("0.00", "1250000.00", "1250000.50")             # lama utuh (string sen)
    s = d["saldo"][0]
    assert (s["sebelum_text"], s["sesudah_text"], s["sebelum"], s["sesudah"], s["minus"]) == ("5.000.000", "3.750.000", "5000000.00", "3750000.00", False)
    assert (d["total_debit_text"], d["total_credit_text"]) == ("1.250.000,50", "1.250.000")
    assert d["ringkasan_text"] == "BCA: 5.000.000 → 3.750.000" and d["payload"] == {"p": 1} and d["ok"] is True


def test_saldo_minus_bertanda_dan_selisih_text_hitung_fisik():
    d = _k(_r(saldo=[{"account_name": "Kas", "sebelum": D("100"), "sesudah": D("-5000")}], selisih=D("-5000")))
    assert d["saldo"][0]["sesudah_text"] == "(5.000)" and d["saldo"][0]["minus"] is True
    assert d["selisih"] == "-5000.00" and d["selisih_text"] == "(5.000)"


def test_tanpa_saldo_ringkasan_kosong_dan_tanpa_selisih_tak_ada_selisih_text():
    d = _k(_r(saldo=[]))
    assert d["ringkasan_text"] == "" and d["saldo"] == [] and "selisih_text" not in d and "selisih" not in d


def test_blok_tetap_dan_ok_false():
    d = _k(_r(blocks=[{"code": "SALDO_KURANG", "message": "Saldo tidak cukup.", "status": 400}]))
    assert d["ok"] is False and d["blocks"] == [{"code": "SALDO_KURANG", "message": "Saldo tidak cukup."}]


def test_format_satu_sumber_sama_dengan_laporan_dan_uang_text():
    from app.services import kasbank_setor as KS, laporan_kasbank as LK, teks_giro_anggaran as TG
    for x in (D("1250000"), D("-5000"), D("1250000.5"), D("0")):
        assert KT._rp_text(x) == KS.rp_text(x) == TG.uang_text(x) == LK.tg.angka_laporan(x, 2)
