"""B1c GIRO KELUAR: bayar pemasok dengan giro (GO B1 pemilik LANGSUNG 2 Des; flag aksipage_giro_v1; ikut Accurate)."""
import asyncio
import inspect
from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.routers import bill_payments as BP
from app.routers import cheques as CH
from app.schemas.bill_payments import CreateBillPaymentRequest
from app.services import bayar_keluar_rencana as BKR
from app.services import giro_aksi as GA
from app.services import giro_keluar as GK
from app.services.galat_berkode import GalatBerkode

DASAR = dict(vendor_id="22222222-2222-2222-2222-222222222222", payment_date=date(2026, 12, 3), total_amount=Decimal("1000"),
             allocations=[{"bill_id": "11111111-1111-1111-1111-111111111111", "amount_applied": Decimal("1000")}])
GIRO = {"nomor": "GK-001", "tanggal_jatuh_tempo": date(2027, 1, 10), "bank": "BCA"}
AKUN_OK = {"id": "33333333-3333-3333-3333-333333333333", "account_type": "LIABILITY", "is_header": False, "is_active": True}


def _body(**kw):
    return CreateBillPaymentRequest(**{**DASAR, "payment_method": "giro", "giro": GIRO, **kw})


def _jalan(c):
    return asyncio.run(c)


class Conn:
    def __init__(self, flag=True, akun=AKUN_OK, nomor_ada=False, peran_ada=True):
        self.flag, self.akun, self.nomor_ada, self.peran_ada = flag, akun, nomor_ada, peran_ada
        self.dibuat, self.sisip, self.riwayat = [], [], []

    async def fetch(self, sql, *a):
        return [{"feature": GK.FLAG}] if self.flag else []

    async def fetchrow(self, sql, *a):
        assert "FROM chart_of_accounts" in sql
        return self.akun

    async def execute(self, sql, *a):
        self.riwayat.append((sql, a))

    async def fetchval(self, sql, *a):
        if sql.lstrip().startswith("INSERT INTO cheques"):
            self.sisip.append(a)
            return "cek-1"
        if "pastikan_akun_giro" in sql:
            self.dibuat.append(a)
            return AKUN_OK["id"]
        if "FROM account_roles" in sql:
            return AKUN_OK["id"] if self.peran_ada else None
        return 1 if self.nomor_ada else None


def test_skema_giro_aditif_metode_lama_utuh():
    assert _body().bank_account_id == "" and _body().giro.nomor == "GK-001"
    with pytest.raises(ValidationError):
        CreateBillPaymentRequest(**{**DASAR, "payment_method": "bank_transfer", "giro": GIRO})  # giro tanpa metode giro
    with pytest.raises(ValidationError):
        CreateBillPaymentRequest(**DASAR)  # tanpa giro: rekening wajib (perilaku lama)
    with pytest.raises(ValidationError):
        _body(giro={**GIRO, "liar": 1})
    lama = CreateBillPaymentRequest(**{**DASAR, "payment_method": "giro", "bank_account_id": "bk"})  # metode giro lama = kredit bank
    assert lama.giro is None and lama.bank_account_id == "bk"


def test_flag_mati_409():
    with pytest.raises(GalatBerkode) as e:
        _jalan(GK.periksa_giro_keluar(Conn(flag=False), "t", _body()))
    assert e.value.code == "GIRO_BELUM_AKTIF" and e.value.status_code == 409


@pytest.mark.parametrize("kw,kode", [({"save_as_draft": True}, "GIRO_TANPA_DRAF"),
                                     ({"discount_amount": Decimal("5")}, "GIRO_TANPA_POTONGAN"),
                                     ({"bank_fee_amount": Decimal("5")}, "GIRO_TANPA_BIAYA_BANK"),
                                     ({"pph_tax_code_id": "x"}, "GIRO_TANPA_PPH")])
def test_bentuk_belum_didukung(kw, kode):
    with pytest.raises(GalatBerkode) as e:
        _jalan(GK.periksa_giro_keluar(Conn(), "t", _body(**kw)))
    assert e.value.code == kode


@pytest.mark.parametrize("akun", [None, {**AKUN_OK, "account_type": "ASSET"}, {**AKUN_OK, "is_header": True},
                                  {**AKUN_OK, "is_active": False}])
def test_akun_giro_diberikan_wajib_liabilitas_aktif(akun):
    with pytest.raises(GalatBerkode) as e:
        _jalan(GK.periksa_giro_keluar(Conn(akun=akun), "t", _body()))
    assert e.value.code == "GIRO_AKUN_BELUM_DIATUR"


def test_nomor_terpakai_dan_akun_malas_pratinjau_baca_saja():
    with pytest.raises(GalatBerkode) as e:
        _jalan(GK.periksa_giro_keluar(Conn(nomor_ada=True), "t", _body()))
    assert e.value.code == "GIRO_NOMOR_TERPAKAI"
    c = Conn(peran_ada=False)
    assert _jalan(GK.periksa_giro_keluar(c, "t", _body())) == {"akun_id": AKUN_OK["id"]} and c.dibuat == [("t", "CHEQUE_PAYABLE")]
    c2 = Conn(peran_ada=False)
    with pytest.raises(GalatBerkode):
        _jalan(GK.periksa_giro_keluar(c2, "t", _body(), tulis=False))
    assert c2.dibuat == []


def test_alokasi_persis():
    with pytest.raises(GalatBerkode) as e:
        GK.periksa_alokasi([], 0)
    assert e.value.code == "GIRO_TANPA_FAKTUR"
    with pytest.raises(GalatBerkode) as e:
        GK.periksa_alokasi([1], Decimal("1"))
    assert e.value.code == "GIRO_LEBIH_BAYAR"


class ConnJurnal:
    async def fetchrow(self, sql, *a):
        raise AssertionError("giro tidak boleh membaca bank_accounts")

    async def fetchval(self, sql, *a):
        return None


def test_jurnal_dr_hutang_cr_giro_diberikan_tanpa_bank(monkeypatch):
    async def peran(conn, tid, role):
        return "ap"
    monkeypatch.setattr(BKR, "resolve_account_id_by_role", peran)
    baris, total = _jalan(BKR.baris_jurnal_bayar(ConnJurnal(), "t", payment_number="BP-1", vendor_name="V", bank_account_id=None,
                                                 total_amount=Decimal("1000"), allocated_amount=Decimal("1000"),
                                                 kredit_giro_id=AKUN_OK["id"]))
    assert baris[0] == ("ap", Decimal("1000"), 0, "Pelunasan hutang usaha - V")
    assert str(baris[1][0]) == AKUN_OK["id"] and baris[1][2] == Decimal("1000") and baris[1][3] == "Giro diberikan - BP-1"
    assert sum(b[1] for b in baris) == sum(b[2] for b in baris) == total


def test_kait_penulis_tanpa_cermin_bank_dan_lembar_sesudah_posting():
    k = inspect.getsource(BP.create_bill_payment)
    assert 'bank_account_id=None if _giro else payload.bank_account_id' in k and k.count("None if _giro else") == 2
    assert 'kredit_giro_id=_giro["akun_id"] if _giro else None' in k
    assert k.index("efek_posting_bayar(") < k.index("catat_lembar_giro_keluar(")
    assert "payload.bank_account_id or None" in k
    r = inspect.getsource(BKR.rencana_bayar)
    assert "periksa_giro_keluar(conn, tid, payload, tulis=not pratinjau)" in r and "GK.periksa_alokasi(" in r
    assert 'kredit_giro_id=(giro or {}).get("akun_id")' in r and "if payload.bank_account_id and not giro:" in r


def test_lembar_issued_tertaut_pembayaran():
    c = Conn()
    cid = _jalan(GK.catat_lembar_giro_keluar(c, {"tenant_id": "t", "user_id": "u"}, _body(), "Vendor", "bp-1", "BP-1", "jr-1"))
    a = c.sisip[0]
    assert cid == "cek-1" and a[1] == "GK-001" and a[2] == date(2027, 1, 10) and a[6] == "Vendor" and a[7] == "bp-1"
    assert a[9] == date(2026, 12, 3) and a[10] == "jr-1"
    assert "'issued'" in inspect.getsource(GK.catat_lembar_giro_keluar) and "'bill_payment'" in inspect.getsource(GK.catat_lembar_giro_keluar)
    assert "'Giro diberikan'" in c.riwayat[0][0]
    with pytest.raises(GalatBerkode):
        _jalan(GK.catat_lembar_giro_keluar(c, {"tenant_id": "t"}, _body(), "V", "bp", "BP", None))


def test_void_blok_bila_cair_dan_batalkan_lembar_pending():
    r = inspect.getsource(BKR.rencana_batal_bayar)
    assert "GIRO_SUDAH_CAIR" in r and "cheque_type = 'issued' AND status = 'cleared'" in r
    assert "GK.batalkan_lembar_bila_void(conn" in inspect.getsource(BP._tulis_batal_bayar)
    assert "_tulis_batal_bayar(conn, ctx, payment_id, r, payload.void_reason)" in inspect.getsource(BP.void_bill_payment)
    assert "status = 'pending'" in inspect.getsource(GK.batalkan_lembar_bila_void)


def test_cair_keluar_dr_giro_cr_bank_mutasi_keluar():
    b = GA.baris_cair_keluar(Decimal("1000"), "bank", "giro", "GK-1")
    assert [(x["account_id"], x["debit"], x["credit"]) for x in b] == [("giro", Decimal("1000"), 0), ("bank", 0, Decimal("1000"))]
    assert GA.jenis_cair(True) == {"source": "CHEQUE_ISSUED", "bt_type": "payment_made", "tanda": -1}
    assert GA.jenis_cair(False) == {"source": "CHEQUE_DEPOSIT", "bt_type": "deposit", "tanda": 1}
    src = inspect.getsource(GA.rencana_cair)
    assert 'akun_giro_ada(conn, tid, "CHEQUE_PAYABLE")' in src and "tolak_kas_minus_baris(" in src
    assert "_j[\"tanda\"] * c[\"amount\"]" in inspect.getsource(CH._pratinjau_cair)


def test_aksi_tersedia_giro_keluar():
    c = {"cheque_type": "issued", "reference_type": "bill_payment", "status": "pending"}
    a = GA.aksi_tersedia(c, "giro", True)
    assert a["cairkan"]["tersedia"] and not a["tolak"]["tersedia"] and "batalkan pembayaran" in a["tolak"]["alasan"]
    assert GA.aksi_tersedia(c, "giro", False) == {} and GA.aksi_tersedia(c, "bank_transfer", True) == {}
    cair = GA.aksi_tersedia({**c, "status": "cleared"}, "giro", True)
    assert set(cair) == {"cairkan", "tolak"}
