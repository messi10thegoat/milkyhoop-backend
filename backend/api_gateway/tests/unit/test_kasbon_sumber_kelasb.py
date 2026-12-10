"""T5 (TESTER 2, 10 Des 2026) — uji B6 pagar akun sumber kasbon (flag kasbon_sumber_kas_v1) dari rantai/AUDIT-kelasB-uji-be-20261210.md.
Hanya tests/; tanpa ubah kode app. Unit murni (conn palsu + pembacaan sumber/SQL).
BUTUH DB NYATA (tidak ada di sini; semantik SQL_KAS_BANK): akun is_cash diterima · bank aktif diterima · rekening bank nonaktif ditolak · kartu kredit ditolak ·
akun ASSET non-kas (mis. piutang) ditolak · akun tenant lain ditolak. Di sini SQL-nya dikunci per klausa (guna menangkap pelonggaran tak sengaja)."""
import asyncio
import inspect

import pytest

from app.routers import employee_advances as R
from app.services import kasbon_sumber as K


class _C:
    def __init__(self, flag, kas):
        self.flag, self.kas, self.dipanggil = flag, kas, []

    async def fetchval(self, sql, *a):
        self.dipanggil.append((sql, a))
        return self.flag if sql == K.SQL_FLAG else self.kas


def _ditolak(c, tid="t1", akun="a1"):
    return asyncio.run(K.ditolak(c, tid, akun))


# ---------------------------------------------------------------- flag
@pytest.mark.parametrize("flag", [False, None, 0, 1, "t"])
def test_flag_bukan_True_persis_tak_menolak_dan_tak_menyentuh_akun(flag):
    c = _C(flag, False)                                              # akun BUKAN kas, tetapi flag tak nyala
    assert _ditolak(c) is False
    assert all(sql != K.SQL_KAS_BANK for sql, _ in c.dipanggil)


def test_flag_dibaca_per_tenant():
    c = _C(True, True)
    _ditolak(c, tid="tenantX")
    assert c.dipanggil[0] == (K.SQL_FLAG, ("tenantX", K.FLAG))


def test_nama_flag_dan_sql_flag():
    assert K.FLAG == "kasbon_sumber_kas_v1" and "tenant_id = $1" in K.SQL_FLAG and "enabled" in K.SQL_FLAG


# ---------------------------------------------------------------- hasil pemeriksaan akun
@pytest.mark.parametrize("kas,tolak", [(True, False), (False, True), (None, True), (0, True), (1, True)])
def test_hanya_True_persis_dianggap_kas_bank(kas, tolak):
    """`is not True` → nilai ragu-ragu (None/0/1) DITOLAK (gagal-tertutup)."""
    assert _ditolak(_C(True, kas)) is tolak


def test_akun_diperiksa_dengan_id_akun_dan_tenant_berurutan():
    c = _C(True, True)
    _ditolak(c, tid="t9", akun="akun-77")
    assert c.dipanggil[1] == (K.SQL_KAS_BANK, ("akun-77", "t9"))     # $1 = akun, $2 = tenant


# ---------------------------------------------------------------- SQL dikunci per klausa
def test_sql_hanya_akun_aset():
    assert "c.account_type = 'ASSET'" in K.SQL_KAS_BANK


def test_sql_kas_atau_rekening_bank_aktif():
    s = K.SQL_KAS_BANK
    assert "c.is_cash IS TRUE" in s and " OR EXISTS" in s
    assert "b.coa_id = c.id" in s and "b.is_active" in s


def test_sql_kartu_kredit_dikecualikan():
    assert "b.account_type <> 'credit_card'" in K.SQL_KAS_BANK


def test_sql_tenant_pada_akun_dan_rekening():
    s = K.SQL_KAS_BANK
    assert "c.id = $1" in s and "c.tenant_id = $2" in s and "b.tenant_id = c.tenant_id" in s


def test_kode_dan_pesan_galat():
    assert K.KODE == "KASBON_SOURCE_BUKAN_KAS" and K.PESAN == "Akun sumber harus akun kas atau bank."


# ---------------------------------------------------------------- kabel di rute
SRC = inspect.getsource(R._rencana_kasbon)


def test_galat_422_dengan_kode_dan_pesan_pagar():
    assert "_blok(KSB.KODE, 422, KSB.PESAN)" in SRC


def test_pagar_hanya_pada_cabang_bukan_saldo_awal():
    """Kasbon saldo awal tak memakai akun sumber → pagar TIDAK boleh berlaku di sana."""
    i_cabang = SRC.index("elif body.source_account_id and not body.opening_balance:")
    i_pagar = SRC.index("KSB.ditolak(")
    assert i_cabang < i_pagar and SRC.count("KSB.ditolak(") == 1


def test_akun_dicari_per_tenant_dan_pagar_sesudah_cek_ada():
    assert "WHERE id = $1 AND tenant_id = $2" in SRC
    assert SRC.index("if not src:") < SRC.index("elif await KSB.ditolak(")      # akun tak ada = 404, bukan 422


def test_pratinjau_dan_tulis_memakai_rencana_yang_sama():
    isi = inspect.getsource(R)
    assert isi.count("await _rencana_kasbon(conn, ctx, body") >= 2 and "pratinjau=True" in isi


def test_void_kasbon_tak_terkena_pagar():
    assert "KSB" not in inspect.getsource(R.void_advance) and "kasbon_sumber" not in inspect.getsource(R.void_advance)


def test_pagar_hanya_dipakai_di_rencana_grant():
    isi = inspect.getsource(R)
    assert isi.count("KSB.ditolak(") == 1
