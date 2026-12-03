"""B1b GIRO cairkan / tolak (flag aksipage_giro_v1). Tolak = penulis void penerimaan yang ADA; cair = Dr Bank / Cr Giro + mutasi bank."""
import asyncio
import inspect
from datetime import date
from decimal import Decimal

import pytest

from app.middleware import permission_middleware as PM
from app.routers import cheques as CH
from app.routers import receive_payments as RP
from app.services import giro_aksi as GA
from app.services.galat_berkode import GalatBerkode

LEMBAR = {"id": "cek-1", "cheque_type": "received", "reference_type": "payment_receipt", "reference_id": "rp-1", "status": "pending",
          "amount": Decimal("1000"), "received_date": date(2026, 12, 3), "cheque_number": "GR-1", "party_name": "Toko"}
RP_OK = {"id": "rp-1", "payment_number": "RCV-1", "status": "posted", "payment_method": "giro", "bank_account_id": "giro-coa",
         "journal_id": "jr-1", "customer_name": "Toko"}
BANK = {"id": "ba-1", "account_name": "BCA", "coa_id": "bca-coa", "account_type": "ASSET"}


class Conn:
    def __init__(self, lembar=None, rp=None, bank=BANK):
        self.lembar, self.rp, self.bank, self.exec = lembar, rp, bank, []

    async def fetchrow(self, sql, *a):
        if "FROM cheques" in sql:
            return self.lembar
        if "FROM receive_payments" in sql:
            return self.rp
        if "FROM bank_accounts" in sql:
            return self.bank

    async def execute(self, sql, *a):
        self.exec.append((sql, a))


CTX = {"tenant_id": "t", "user_id": "u"}
run = asyncio.run


def test_cair_jurnal_dr_bank_cr_giro_seimbang():
    b = GA.baris_cair(Decimal("1000"), "bca-coa", "giro-coa", "GR-1")
    assert [(x["account_id"], x["debit"], x["credit"]) for x in b] == [("bca-coa", Decimal("1000"), 0), ("giro-coa", 0, Decimal("1000"))]
    assert sum(x["debit"] for x in b) == sum(x["credit"] for x in b)


def test_rencana_cair_sah_dan_akun_giro_dari_penerimaan():
    r = run(GA.rencana_cair(Conn(dict(LEMBAR), dict(RP_OK)), CTX, "cek-1", "ba-1", date(2026, 12, 10)))
    assert r["blocks"] == [] and r["baris"][1]["account_id"] == "giro-coa" and r["baris"][0]["account_id"] == "bca-coa"


@pytest.mark.parametrize("lembar,rp,bank,tgl,kode", [
    ({**LEMBAR, "reference_type": None}, None, BANK, date(2026, 12, 10), "GIRO_JALUR_LAMA"),
    (LEMBAR, {**RP_OK, "payment_method": "bank_transfer"}, BANK, date(2026, 12, 10), "GIRO_JALUR_LAMA"),
    ({**LEMBAR, "status": "cleared"}, RP_OK, BANK, date(2026, 12, 10), "GIRO_STATUS_TIDAK_SAH"),
    (LEMBAR, {**RP_OK, "status": "voided"}, BANK, date(2026, 12, 10), "GIRO_PENERIMAAN_TIDAK_AKTIF"),
    (LEMBAR, RP_OK, BANK, date(2026, 12, 1), "GIRO_TANGGAL_SEBELUM_TERIMA"),
    (LEMBAR, RP_OK, None, date(2026, 12, 10), "GIRO_REKENING_TIDAK_SAH"),
])
def test_rencana_cair_blok(lembar, rp, bank, tgl, kode):
    r = run(GA.rencana_cair(Conn(dict(lembar), dict(rp) if rp else None, bank), CTX, "cek-1", "ba-1", tgl))
    assert kode in [b["code"] for b in r["blocks"]]


def test_tulis_cair_jurnal_mutasi_bank_dan_status():
    c = Conn(dict(LEMBAR), dict(RP_OK))
    r = run(GA.rencana_cair(c, CTX, "cek-1", "ba-1", date(2026, 12, 10)))
    catat = {}

    async def jurnal(conn, tid, tgl, memo, st, sid, baris, uid):
        catat["jurnal"] = (st, sid, baris)
        return "jr-cair"

    async def bank(conn, **k):
        catat["bank"] = k

    d = run(GA.tulis_cair(c, CTX, r, jurnal, bank))
    assert catat["jurnal"][0] == "CHEQUE_DEPOSIT" and catat["jurnal"][1] == "cek-1"
    assert catat["bank"]["transaction_type"] == "deposit" and catat["bank"]["amount"] == Decimal("1000") and catat["bank"]["journal_id"] == "jr-cair"
    assert d["status"] == "cleared" and "status = 'cleared'" in c.exec[-1][0]


@pytest.mark.parametrize("lembar,alasan,kode", [
    (LEMBAR, " ", "GIRO_ALASAN_WAJIB"),
    ({**LEMBAR, "status": "cleared", "bank_account_id": None, "clear_journal_id": None}, "kosong", "GIRO_CAIR_TIDAK_LENGKAP"),
    ({**LEMBAR, "status": "bounced"}, "kosong", "GIRO_STATUS_TIDAK_SAH"),
])
def test_rencana_tolak_blok(lembar, alasan, kode):
    r = run(GA.rencana_tolak(Conn(dict(lembar), dict(RP_OK)), CTX, "cek-1", alasan))
    assert kode in [b["code"] for b in r["blocks"]]


def test_tolak_lewat_penulis_void_yang_ada_tanpa_jurnal_piutang_baru():
    t = inspect.getsource(CH.tolak_giro)
    assert "RP._tulis_void_pembayaran(" in t and 'f"RECEIVE_PAYMENT_VOID:{ref}"' in t
    assert t.index("RECEIVE_PAYMENT_VOID") < t.index("_rencana_tolak_lengkap(")
    assert "INSERT INTO journal" not in inspect.getsource(GA)
    # B1d-a: satu-satunya jurnal baru di jalur tolak = pengembalian bank (Giro/Bank), tanpa baris piutang
    assert t.count("create_journal_entry") == 1 and "GA.tulis_balik_cair(" in t
    assert "_rencana_void_pembayaran(" in inspect.getsource(CH._rencana_tolak_lengkap)


def test_void_penerimaan_giro_cair_diblok_dan_lembar_ikut_batal():
    k = inspect.getsource(RP._rencana_void_pembayaran)
    assert 'if payment.get("payment_method") == "giro" and not giro_cair_dibalik:' in k and "blok_void_penerimaan_giro(" in k
    assert "batalkan_lembar_bila_void(" in inspect.getsource(RP._tulis_void_pembayaran)

    class C:
        async def fetchval(self, sql, *a):
            return "cleared"
    assert run(GA.blok_void_penerimaan_giro(C(), "t", "rp-1"))["code"] == "GIRO_SUDAH_CAIR"


def test_flag_mati_409_dan_pratinjau_readonly():
    class C:
        async def fetch(self, sql, *a):
            return []
    with pytest.raises(GalatBerkode) as e:
        run(CH._wajib_flag_giro(C(), "t"))
    assert e.value.code == "GIRO_BELUM_AKTIF"
    for fn in (CH.preview_cairkan_giro, CH.preview_tolak_giro):
        s = inspect.getsource(fn)
        assert "transaction(readonly=True)" in s and "kunci=False" in (s + inspect.getsource(CH._pratinjau_cair))
    assert "_wajib_flag_giro(" in inspect.getsource(CH.cairkan_giro) and "_wajib_flag_giro(" in inspect.getsource(CH.tolak_giro)


def test_izin_salinan_clear_dan_bounce():
    peta = {(p, tuple(m)): (mod, a) for p, m, mod, a in PM.ENDPOINT_PERMISSION_MAP} if hasattr(PM, "ENDPOINT_PERMISSION_MAP") else None
    src = inspect.getsource(PM)
    for pola, aksi in (("cairkan$", '"P"'), ("cairkan/preview$", '"P"'), ("tolak$", '"V"'), ("tolak/preview$", '"V"')):
        baris = [l for l in src.splitlines() if f'/api/cheques/[^/]+/{pola}"' in l]
        assert baris and '"kas_bank"' in baris[0] and aksi in baris[0], pola


def test_izin_setara_persis_clear_bounce_dan_berjangkar():
    """Syarat GO MASTER butir 6: regex berjangkar ^...$ dan (modul, aksi, metode) == rute sumber."""
    import re as _re
    baris = [l.strip() for l in inspect.getsource(PM).splitlines() if l.strip().startswith('(r"^/api/cheques/')]
    def ent(akhir):
        l = [x for x in baris if f'/api/cheques/[^/]+/{akhir}$"' in x]
        assert len(l) == 1, akhir
        m = _re.match(r'\(r"(\^[^"]+\$)", \[([^\]]+)\], "([a-z_]+)", "([A-Z])"\),', l[0])
        assert m, l[0]
        return m.group(1), m.group(2), m.group(3), m.group(4)
    for baru, sumber in (("cairkan", "clear"), ("cairkan/preview", "clear"), ("tolak", "bounce"), ("tolak/preview", "bounce")):
        b, s = ent(baru), ent(sumber)
        assert b[0].startswith("^") and b[0].endswith("$") and b[1:] == s[1:], (baru, b, s)


def test_peringatan_cair_sebelum_jatuh_tempo_bukan_blok():
    c = {**LEMBAR, "cheque_date": date(2026, 12, 20)}
    p = GA.peringatan_cair(c, date(2026, 12, 3))
    assert [x["code"] for x in p] == ["GIRO_CAIR_SEBELUM_JATUH_TEMPO"] and "20 Des 2026" in p[0]["message"] and "-12-" not in p[0]["message"]
    assert GA.peringatan_cair(c, date(2026, 12, 20)) == []
    r = run(GA.rencana_cair(Conn(c, dict(RP_OK)), CTX, "cek-1", "ba-1", date(2026, 12, 3)))
    assert r["blocks"] == []  # penulis tetap boleh
    assert '"peringatan": GA.peringatan_cair(c, body.tanggal)' in inspect.getsource(CH._pratinjau_cair)


def test_penulis_jurnal_cheques_kolom_nyata():
    s = inspect.getsource(CH.create_journal_entry)
    assert "TO_CHAR($1::date, 'YYMM')" in s and "description" in s
    for hantu in ("posted_by", "posted_at", "updated_by", "journal_date, memo,"):
        assert hantu not in s, hantu


def test_tolak_melewati_pembatalan_lembar_riwayat_pending_ke_bounced():
    assert "lewati_lembar_giro=True" in inspect.getsource(CH.tolak_giro)
    w = inspect.getsource(RP._tulis_void_pembayaran)
    assert 'if payment.get("payment_method") == "giro" and not lewati_lembar_giro:' in w and "lewati_lembar_giro: bool = False" in w


def test_daftar_giro_tanggal_terima_dan_beri():
    s = inspect.getsource(CH.list_cheques)
    assert "cheque_type, received_date, issued_date," in s and '"received_date": row["received_date"]' in s


def test_response_model_pratinjau_cairkan_tolak_menampung_isi_utuh():
    from app.schemas.cheques import GiroPratinjauResponse, CairkanGiroRequest
    for fn in (CH.preview_cairkan_giro, CH.preview_tolak_giro):
        route = [r for r in CH.router.routes if getattr(r, "endpoint", None) is fn][0]
        assert route.response_model is GiroPratinjauResponse

    class C(Conn):
        async def fetch(self, sql, *a):
            return [{"id": "bca-coa", "account_code": "1-10201", "name": "BCA"}, {"id": "giro-coa", "account_code": "1-10480", "name": "Giro Diterima"}]
    body = CairkanGiroRequest(bank_account_id="00000000-0000-0000-0000-000000000001", tanggal=date(2026, 12, 3))
    d = run(CH._pratinjau_cair(C({**LEMBAR, "cheque_date": date(2026, 12, 20)}, dict(RP_OK)), CTX, "cek-1", body))
    m = GiroPratinjauResponse.model_validate(d).model_dump()
    assert m["journals"][0]["lines"][0]["account_code"] == "1-10201" and m["peringatan"][0]["code"] == "GIRO_CAIR_SEBELUM_JATUH_TEMPO"
    assert m["bank_transactions"][0]["amount"] == 1000.0 and m["payload"] == d["payload"] and set(d) <= set(m)
    blok = run(CH._pratinjau_cair(C({**LEMBAR, "status": "cleared", "cheque_date": None}, dict(RP_OK)), CTX, "cek-1", body))
    assert GiroPratinjauResponse.model_validate(blok).blocks[0].code == "GIRO_STATUS_TIDAK_SAH"
