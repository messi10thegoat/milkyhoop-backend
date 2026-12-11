"""A8 lanjutan (11 Des 2026): nomor JURNAL (get_next_journal_number) + nomor uang muka turunan (OVP/KRD) ikut TANGGAL DOKUMEN
bila flag penomoran_tanggal_dokumen_v1 NYALA. Flag MATI = SQL + argumen PERSIS lama (nomor identik). 0 migrasi (V302 p_date, V542 p_tanggal)."""
import asyncio
import inspect
import re
from datetime import date

import pytest

from app.services import nomor_dokumen as NOMOR
from app.services import bills_service as BS
from app.routers import receive_payments as RP
from app.routers import credit_notes as CN
from app.routers import customer_deposits as CD
from app.routers import vendor_credits as VC

T = "t1"
HARI_INI = date(2026, 12, 11)
BULAN_LALU = date(2026, 11, 20)


class _Seq:
    """Tiruan generator DB V302: penghitung per (awalan, yymm), tanggal NULL = tanggal bisnis hari ini."""
    def __init__(self, flag):
        self.flag, self.seq, self.panggil = flag, {}, []

    async def fetchval(self, sql, *a):
        if "tenant_features" in sql:
            return self.flag and a == (T, NOMOR.FLAG_TANGGAL)
        self.panggil.append((sql, a))
        m = re.fullmatch(r"SELECT get_next_journal_number\(\$1, '([A-Z-]+)'(, \$2::date)?\)", sql)
        assert m, sql
        tgl = a[1] if m.group(2) else HARI_INI
        k = (m.group(1), tgl.strftime("%y%m"))
        self.seq[k] = self.seq.get(k, 0) + 1
        return f"{k[0]}-{k[1]}-{self.seq[k]:04d}"


def Q(awalan):
    return f"SELECT get_next_journal_number($1, '{awalan}')"


def run(c):
    return asyncio.run(c)


@pytest.mark.parametrize("awalan", ["RCV", "COGS-CN", "RF", "DPJ", "DA", "DR", "RR", "PJ"])
def test_flag_mati_sql_dan_argumen_persis_lama(awalan):
    c = _Seq(flag=False)
    n = run(NOMOR.nomor_jurnal(c, T, Q(awalan), BULAN_LALU))
    assert c.panggil == [(f"SELECT get_next_journal_number($1, '{awalan}')", (T,))]
    assert n == f"{awalan}-2612-0001"   # bulan hari ini = perilaku lama


@pytest.mark.parametrize("awalan", ["RCV", "COGS-CN", "RF", "DPJ", "DA", "DR", "RR", "PJ"])
def test_flag_nyala_nomor_ikut_bulan_dokumen(awalan):
    c = _Seq(flag=True)
    assert run(NOMOR.nomor_jurnal(c, T, Q(awalan), BULAN_LALU)) == f"{awalan}-2611-0001"
    assert c.panggil[-1][1] == (T, BULAN_LALU)


@pytest.mark.parametrize("tgl", [None, "bukan-tanggal"])
def test_tanggal_tak_terbaca_jatuh_ke_perilaku_lama(tgl):
    c = _Seq(flag=True)
    assert run(NOMOR.nomor_jurnal(c, T, Q("RCV"), tgl)) == "RCV-2612-0001"


def test_tanggal_iso_dan_datetime_terbaca():
    from datetime import datetime
    c = _Seq(flag=True)
    assert run(NOMOR.nomor_jurnal(c, T, Q("DA"), "2026-11-03")) == "DA-2611-0001"
    assert run(NOMOR.nomor_jurnal(c, T, Q("DA"), datetime(2026, 11, 4, 9))) == "DA-2611-0002"


def test_urutan_dua_dokumen_bulan_lalu_tak_bentrok_dan_tak_mengganggu_bulan_ini():
    c = _Seq(flag=True)
    a = run(NOMOR.nomor_jurnal(c, T, Q("RCV"), BULAN_LALU))
    b = run(NOMOR.nomor_jurnal(c, T, Q("RCV"), date(2026, 11, 28)))
    k = run(NOMOR.nomor_jurnal(c, T, Q("RCV"), HARI_INI))
    assert (a, b, k) == ("RCV-2611-0001", "RCV-2611-0002", "RCV-2612-0001")
    assert len({a, b, k}) == 3


def test_konkurensi_serentak_bulan_lalu_nomor_unik():
    c = _Seq(flag=True)

    async def dua():
        return await asyncio.gather(*[NOMOR.nomor_jurnal(c, T, Q("DPJ"), BULAN_LALU) for _ in range(5)])
    hasil = run(dua())
    assert sorted(hasil) == [f"DPJ-2611-{i:04d}" for i in range(1, 6)]


def test_sql_tak_sah_ditolak():
    for buruk in [Q("rcv"), "SELECT get_next_journal_number($1, 'RCV'); DROP TABLE x", "SELECT get_next_journal_number($1, $2)", "", Q("A" * 20)]:
        with pytest.raises(AssertionError):
            run(NOMOR.nomor_jurnal(_Seq(flag=True), T, buruk, BULAN_LALU))


# --- kabel per titik: memakai pembantu dengan TANGGAL DOKUMEN yang benar, bukan SQL lama tanpa tanggal ---
KABEL = [
    (RP._post_payment, """NOMOR.nomor_jurnal(conn, ctx["tenant_id"], "SELECT get_next_journal_number($1, 'RCV')", payment["payment_date"])"""),
    (RP._post_payment, '''NOMOR.nomor_otomatis(
            conn, ctx["tenant_id"], "SELECT generate_customer_deposit_number($1, 'OVP')", payment["payment_date"]'''),
    (CN.posting_nota_kredit, '''NOMOR.nomor_otomatis(conn, ctx["tenant_id"], "SELECT generate_customer_deposit_number($1, 'KRD')", cn["credit_note_date"])'''),
    (CN.posting_nota_kredit, """NOMOR.nomor_jurnal(conn, ctx["tenant_id"], "SELECT get_next_journal_number($1, 'COGS-CN')", cn["credit_note_date"])"""),
    (CN.refund_nota_kredit_core, """NOMOR.nomor_jurnal(conn, ctx["tenant_id"], "SELECT get_next_journal_number($1, 'RF')", body.refund_date)"""),
    (CD._post_deposit, """NOMOR.nomor_jurnal(conn, ctx["tenant_id"], "SELECT get_next_journal_number($1, 'DPJ')", dep["deposit_date"])"""),
    (CD.apply_deposit_core, """NOMOR.nomor_jurnal(conn, ctx["tenant_id"], "SELECT get_next_journal_number($1, 'DA')", j["journal_date"])"""),
    (CD.refund_deposit_core, """NOMOR.nomor_jurnal(conn, ctx["tenant_id"], "SELECT get_next_journal_number($1, 'DR')", j["journal_date"])"""),
    (VC.receive_refund, """NOMOR.nomor_jurnal(conn, ctx["tenant_id"], "SELECT get_next_journal_number($1, 'RR')", body.refund_date)"""),
    (BS.BillsService.create_bill_v2, """NOMOR.nomor_jurnal(conn, tenant_id, "SELECT get_next_journal_number($1, 'PJ')", issue_date)"""),
    (BS.BillsService.post_bill, """NOMOR.nomor_jurnal(conn, tenant_id, "SELECT get_next_journal_number($1, 'PJ')", bill["issue_date"])"""),
]


@pytest.mark.parametrize("fn,potongan", KABEL, ids=[f"{f.__name__}-{i}" for i, (f, _) in enumerate(KABEL)])
def test_kabel_titik(fn, potongan):
    assert potongan in inspect.getsource(fn)


@pytest.mark.parametrize("fn,awalan", [(RP._post_payment, "RCV"), (CN.posting_nota_kredit, "COGS-CN"), (CN.refund_nota_kredit_core, "RF"),
                                       (CD._post_deposit, "DPJ"), (CD.apply_deposit_core, "DA"), (CD.refund_deposit_core, "DR"),
                                       (VC.receive_refund, "RR"), (BS.BillsService.create_bill_v2, "PJ"), (BS.BillsService.post_bill, "PJ")])
def test_sql_lama_tanpa_tanggal_hilang_dari_titik(fn, awalan):
    """Tiap kemunculan SQL awalan itu di fungsi titik harus lewat NOMOR.nomor_jurnal (bukan conn.fetchval langsung)."""
    baris = [b for b in inspect.getsource(fn).splitlines() if f"get_next_journal_number($1, '{awalan}')" in b]
    assert baris and all("NOMOR.nomor_jurnal(" in b for b in baris), baris
