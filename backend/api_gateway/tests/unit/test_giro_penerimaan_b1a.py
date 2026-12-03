"""B1a GIRO metode bayar penerimaan (V522, flag aksipage_giro_v1). Putusan pemilik LANGSUNG 2 Des + GO MASTER 3 Des."""
import asyncio
import inspect
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.routers import receive_payments as RP
from app.schemas.receive_payments import CreateReceivePaymentRequest
from app.services import giro_penerimaan as G
from app.services import role_resolver as RR
from app.services.galat_berkode import GalatBerkode
from app.utils.metode_pembayaran import label_metode

DASAR = dict(customer_id="c1", payment_date=date(2026, 12, 3), total_amount=Decimal("1000"),
             allocations=[{"invoice_id": "11111111-1111-1111-1111-111111111111", "amount_applied": Decimal("1000")}])
GIRO = {"nomor": "GR-001", "tanggal_jatuh_tempo": date(2027, 1, 10), "bank": "BCA"}


def _body(**kw):
    return CreateReceivePaymentRequest(**{**DASAR, "payment_method": "giro", "giro": GIRO, **kw})


class Conn:
    def __init__(self, flag=True, akun=None, nomor_ada=False, peran_ada=True):
        self.flag, self.akun, self.nomor_ada, self.peran_ada, self.sisip, self.dibuat = flag, akun, nomor_ada, peran_ada, [], []

    async def fetch(self, sql, *a):
        return [{"feature": G.FLAG}] if self.flag else []

    async def fetchrow(self, sql, *a):
        assert "FROM chart_of_accounts" in sql and a[1] == "giro-coa"
        return self.akun

    async def execute(self, sql, *a):
        self.riwayat = getattr(self, "riwayat", []) + [(sql, a)]

    async def fetchval(self, sql, *a):
        if sql.lstrip().startswith("INSERT INTO cheques"):
            self.sisip.append(a)
            return "cek-1"
        if "pastikan_akun_giro" in sql:
            self.dibuat.append(a)
            return "giro-coa"
        if "FROM account_roles" in sql:
            return "giro-coa" if self.peran_ada else None
        return 1 if self.nomor_ada else None


AKUN_OK = {"id": "giro-coa", "account_type": "ASSET", "is_header": False, "is_active": True}


def _jalan(c):
    return asyncio.get_event_loop().run_until_complete(c) if False else asyncio.run(c)


def test_skema_giro_berpasangan_dan_akun_kas_tetap_wajib_tanpa_giro():
    assert _body().bank_account_id == ""
    with pytest.raises(ValidationError):
        CreateReceivePaymentRequest(**{**DASAR, "payment_method": "giro"})  # tanpa data giro
    with pytest.raises(ValidationError):
        CreateReceivePaymentRequest(**{**DASAR, "bank_account_id": "x", "giro": GIRO})  # data giro tanpa metode giro
    with pytest.raises(ValidationError):
        CreateReceivePaymentRequest(**DASAR)  # perilaku lama: rekening wajib
    with pytest.raises(ValidationError):
        _body(giro={**GIRO, "liar": 1})  # extra=forbid
    assert CreateReceivePaymentRequest(**{**DASAR, "bank_account_id": "kas"}).giro is None


def test_flag_mati_409_nol_tulisan():
    c = Conn(flag=False, akun=AKUN_OK)
    with pytest.raises(GalatBerkode) as e:
        _jalan(G.periksa_giro(c, "t", _body()))
    assert e.value.code == "GIRO_BELUM_AKTIF" and e.value.status_code == 409 and not c.sisip


@pytest.mark.parametrize("akun", [None, {**AKUN_OK, "account_type": "LIABILITY"}, {**AKUN_OK, "is_header": True},
                                  {**AKUN_OK, "is_active": False}])
def test_akun_peran_tak_sah_409(akun):
    with pytest.raises(GalatBerkode) as e:
        _jalan(G.periksa_giro(Conn(akun=akun), "t", _body()))
    assert e.value.code == "GIRO_AKUN_BELUM_DIATUR"


@pytest.mark.parametrize("kw,kode", [({"save_as_draft": True}, "GIRO_TANPA_DRAF"),
                                     ({"discount_amount": Decimal("5")}, "GIRO_TANPA_POTONGAN")])
def test_bentuk_tak_didukung_ditolak(kw, kode):
    with pytest.raises(GalatBerkode) as e:
        _jalan(G.periksa_giro(Conn(akun=AKUN_OK), "t", _body(**kw)))
    assert e.value.code == kode


def test_nomor_terpakai_409_dan_akun_dari_peran():
    with pytest.raises(GalatBerkode) as e:
        _jalan(G.periksa_giro(Conn(akun=AKUN_OK, nomor_ada=True), "t", _body()))
    assert e.value.code == "GIRO_NOMOR_TERPAKAI"
    assert _jalan(G.periksa_giro(Conn(akun=AKUN_OK), "t", _body())) == {"akun_id": "giro-coa"}


def test_alokasi_wajib_persis():
    with pytest.raises(GalatBerkode) as e:
        G.periksa_alokasi_giro([], Decimal("0"))
    assert e.value.code == "GIRO_TANPA_FAKTUR"
    with pytest.raises(GalatBerkode) as e:
        G.periksa_alokasi_giro([{"amount_applied": 900}], Decimal("100"))
    assert e.value.code == "GIRO_LEBIH_BAYAR"
    G.periksa_alokasi_giro([{"amount_applied": 1000}], Decimal("0"))


def test_jurnal_dr_giro_cr_piutang_sama_dengan_alokasi():
    """Subledger = GL per konstruksi: Cr Piutang = Σ alokasi (= total, tanpa lebih bayar), Dr = akun Giro Diterima, nol baris kelebihan."""
    p = {"source_type": "cash", "bank_account_id": "giro-coa", "total_amount": Decimal("1000"), "discount_amount": Decimal("0"),
         "allocated_amount": Decimal("1000"), "unapplied_amount": Decimal("0"), "payment_number": "RCV-1", "customer_name": "Toko"}
    d = RP._baris_debit_penerimaan(p, "um")
    k = RP._baris_piutang_penerimaan(p, "ar")
    assert d == [{"account_id": "giro-coa", "debit": Decimal("1000"), "credit": 0, "memo": "Terima Pembayaran - RCV-1"}]
    assert k[0]["account_id"] == "ar" and k[0]["credit"] == Decimal("1000")
    assert RP._baris_kelebihan_penerimaan(p, "um") == []
    assert sum(x["debit"] for x in d) == sum(x["credit"] for x in k)


def test_lembar_giro_ditautkan_ke_penerimaan_dan_jurnal():
    c = Conn()
    b = _body()
    b.customer_name = "Toko"
    cid = _jalan(G.catat_lembar_giro(c, {"tenant_id": "t", "user_id": "u"}, b, "rp-1", "RCV-1", "jr-1"))
    a = c.sisip[0]
    assert "INSERT INTO cheque_status_history" in c.riwayat[0][0] and "NULL, 'pending'" in c.riwayat[0][0] and c.riwayat[0][1] == ("cek-1", "u", "jr-1")
    assert cid == "cek-1" and a[1] == "GR-001" and a[2] == date(2027, 1, 10) and a[7] == "rp-1" and a[8] == "RCV-1" and a[10] == "jr-1"
    with pytest.raises(GalatBerkode):
        _jalan(G.catat_lembar_giro(c, {"tenant_id": "t"}, b, "rp-1", "RCV-1", None))


def test_kait_router_giro_di_pemeriksa_dan_penulis():
    k = inspect.getsource(RP._periksa_penerimaan)
    assert 'if body.payment_method == "giro":' in k and 'body.bank_account_id = giro["akun_id"]' in k
    assert 'metode = "giro" if giro else await tentukan_metode(' in k and "periksa_alokasi_giro(" in k
    b = inspect.getsource(RP.buat_penerimaan)
    assert b.index("_post_payment(conn, ctx, payment_id)") < b.index("catat_lembar_giro(")
    assert "K Piutang" not in inspect.getsource(G) or "receive_payments" in inspect.getsource(G)


def test_peran_katalog_label_dan_migrasi():
    assert RR.is_valid_role("CHEQUE_RECEIVABLE") and RR.is_valid_role("CHEQUE_PAYABLE")
    assert label_metode("giro") == "Giro"
    mig = Path(__file__).resolve().parents[3] / "migrations"
    s = (mig / "V522__akun_peran_giro.sql").read_text()
    for f in ("''1-10480'', ''Giro Diterima''", "''2-10160'', ''Giro Diberikan''", "'CHEQUE_RECEIVABLE'", "'giro'",
              "RAISE EXCEPTION 'V522: jumlah jurnal berubah'"):
        assert f in s, f
    assert "BEGIN;" not in s and "COMMIT;" not in s
    assert (mig / "V522__akun_peran_giro_ROLLBACK.sql").exists()


def test_akun_malas_tulis_membuat_pratinjau_hanya_membaca():
    c = Conn(akun=AKUN_OK, peran_ada=False)
    assert _jalan(G.periksa_giro(c, "t", _body())) == {"akun_id": "giro-coa"} and c.dibuat == [("t", "CHEQUE_RECEIVABLE")]
    c2 = Conn(akun=AKUN_OK, peran_ada=False)
    with pytest.raises(GalatBerkode) as e:
        _jalan(G.periksa_giro(c2, "t", _body(), tulis=False))
    assert e.value.code == "GIRO_AKUN_BELUM_DIATUR" and c2.dibuat == []
    assert 'periksa_giro(conn, str(ctx["tenant_id"]), body, tulis=kunci)' in inspect.getsource(RP._periksa_penerimaan)


def test_v522_skema_saja_tanpa_baris_tenant():
    s = (Path(__file__).resolve().parents[3] / "migrations" / "V522__akun_peran_giro.sql").read_text()
    kode = "\n".join(l for l in s.splitlines() if not l.lstrip().startswith("--"))
    badan_fungsi = kode[kode.index("CREATE OR REPLACE FUNCTION pastikan_akun_giro"):kode.index("END $fn$;")]
    luar = kode.replace(badan_fungsi, "")
    assert "INSERT INTO chart_of_accounts" not in luar and "INSERT INTO account_roles" not in luar
    assert "chart_of_accounts BERUBAH (migrasi skema-saja)" in s and "account_roles BERUBAH (migrasi skema-saja)" in s and "FOR v_n IN v_awal..v_akhir LOOP" in badan_fungsi
