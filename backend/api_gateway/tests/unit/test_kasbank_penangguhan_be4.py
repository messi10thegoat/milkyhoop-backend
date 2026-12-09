"""BUG-510 (BE4): Akui penangguhan manual. Fake conn: SQL dikenali lewat potongan teks. Sisa = nilai baris asal - pengakuan POSTED (Law 1/16), kunci advisory, jurnal seimbang."""
import asyncio
from datetime import date
from decimal import Decimal as D
from uuid import uuid4

import pytest

from app.services import kasbank_penangguhan as KPG
from app.services.bayar_keluar_rencana import Blok
from app.services.galat_berkode import GalatBerkode

T = "t1"
TX, JID, BANK, DIMUKA, BEBAN, PEND = (uuid4() for _ in range(6))
HARI = date(2026, 12, 31)


class _Conn:
    def __init__(self, flag=True, tipe_tx="withdrawal", asal_sah=True, status="POSTED", diakui=0, lines=None, tipe_dimuka=None, tujuan=None):
        self.flag, self.diakui, self.sql, self.exec = flag, D(diakui), [], []
        self.tx = {"id": TX, "journal_id": JID, "bank_coa_id": BANK, "transaction_type": tipe_tx, "asal_sah": asal_sah, "status": status}
        self.lines = lines if lines is not None else ([{"account_id": DIMUKA, "debit": D(1200000), "credit": D(0)}, {"account_id": BANK, "debit": D(0), "credit": D(1200000)}]
                                                      if tipe_tx != "deposit" else
                                                      [{"account_id": BANK, "debit": D(1200000), "credit": D(0)}, {"account_id": DIMUKA, "debit": D(0), "credit": D(1200000)}])
        self.tipe_dimuka = tipe_dimuka or ("ASSET" if tipe_tx != "deposit" else "LIABILITY")
        self.tujuan = tujuan if tujuan is not None else {"id": BEBAN if tipe_tx != "deposit" else PEND, "account_type": "EXPENSE" if tipe_tx != "deposit" else "REVENUE", "is_header": False}

    async def fetchval(self, sql, *a):
        self.sql.append((sql, a))
        if "tenant_features" in sql:
            return self.flag
        if "SUM(jl.credit - jl.debit)" in sql:
            return self.diakui if self.tx["transaction_type"] != "deposit" else -self.diakui
        if "COUNT(*)" in sql:
            return 0
        return None

    async def fetchrow(self, sql, *a):
        if "FROM bank_transactions bt" in sql:
            return self.tx
        if "FROM journal_entries" in sql:
            return {"id": JID, "journal_number": "JV-1", "reversed_by_id": None}
        if "chart_of_accounts" in sql:
            return {"id": DIMUKA, "account_type": self.tipe_dimuka} if a[0] == DIMUKA else self.tujuan
        if "fiscal_periods" in sql:
            return None
        return None

    async def fetch(self, sql, *a):
        return self.lines

    async def execute(self, sql, *a):
        self.exec.append((sql, a))


def _body(**k):
    d = dict(akun_pengakuan_id=str(BEBAN), jumlah=D(100000), tanggal=HARI)
    d.update(k)
    return KPG.AkuiPenangguhanRequest(**d)


def _r(conn, body=None, pratinjau=True):
    bl = Blok(pratinjau)
    return asyncio.run(KPG.rencana_akui(conn, T, TX, body or _body(), bl)), bl


def _kode(bl):
    return [b["code"] for b in bl.daftar]


def test_flag_mati_ditolak_tanpa_menyentuh_mutasi():
    _, bl = _r(_Conn(flag=False))
    assert _kode(bl) == ["FITUR_PENANGGUHAN_MATI"]


def test_keluar_beban_dr_beban_cr_dimuka_seimbang_sisa_dari_jurnal():
    r, bl = _r(_Conn(diakui=300000))
    assert not bl.daftar and r["sisa"] == D(900000)
    assert r["baris"][0][:3] == (BEBAN, D(100000), D(0)) and r["baris"][1][:3] == (DIMUKA, D(0), D(100000))
    assert sum(b[1] for b in r["baris"]) == sum(b[2] for b in r["baris"])


def test_masuk_pendapatan_dr_dimuka_cr_pendapatan():
    r, bl = _r(_Conn(tipe_tx="deposit", diakui=0), _body(akun_pengakuan_id=str(PEND)))
    assert not bl.daftar and r["baris"][0][:3] == (DIMUKA, D(100000), D(0)) and r["baris"][1][:3] == (PEND, D(0), D(100000))


@pytest.mark.parametrize("diakui,jumlah,ok", [(1100000, 100000, True), (1100000, 100001, False), (0, 1200000, True), (0, 1200001, False)])
def test_batas_sisa(diakui, jumlah, ok):
    _, bl = _r(_Conn(diakui=diakui), _body(jumlah=D(jumlah)))
    assert (not bl.daftar) is ok and (ok or _kode(bl) == ["SISA_TANGGUHAN_KURANG"])


def test_penjaga_asal_dan_akun():
    assert _kode(_r(_Conn(asal_sah=False))[1]) == ["BUKAN_MUTASI_MANUAL"]
    assert _kode(_r(_Conn(status="VOIDED"))[1]) == ["MUTASI_SUDAH_DIBATALKAN"]
    assert _kode(_r(_Conn(tipe_dimuka="EXPENSE"))[1]) == ["AKUN_BUKAN_PENANGGUHAN"]
    assert _kode(_r(_Conn(tujuan={"id": BEBAN, "account_type": "ASSET", "is_header": False}))[1]) == ["AKUN_PENGAKUAN_SALAH_JENIS"]
    assert _kode(_r(_Conn(tujuan={"id": BEBAN, "account_type": "EXPENSE", "is_header": True}))[1]) == ["AKUN_PENGAKUAN_SALAH_JENIS"]
    multi = [{"account_id": DIMUKA, "debit": D(600000), "credit": D(0)}, {"account_id": uuid4(), "debit": D(600000), "credit": D(0)}, {"account_id": BANK, "debit": D(0), "credit": D(1200000)}]
    assert _kode(_r(_Conn(lines=multi))[1]) == ["AKUN_DIMUKA_TIDAK_TUNGGAL"]


def test_tulis_blok_pertama_dilempar():
    with pytest.raises(GalatBerkode):
        _r(_Conn(diakui=1200000), pratinjau=False)


def test_kueri_sisa_saring_tenant_sumber_dan_hanya_posted():
    c = _Conn()
    _r(c)
    sql = next(s for s, _ in c.sql if "SUM(jl.credit - jl.debit)" in s)
    assert "e.tenant_id = $1" in sql and "e.source_type = $2" in sql and "e.source_id = $3" in sql and "e.status = 'POSTED'" in sql and "jl.account_id = $4" in sql


def test_kunci_advisory_per_mutasi():
    c = _Conn()
    asyncio.run(KPG.kunci_akui(c, TX))
    assert "pg_advisory_xact_lock" in c.exec[0][0] and c.exec[0][1] == (f"BANK_TX_AKUI:{TX}",)


def test_tulis_jurnal_pengakuan_seimbang_posted_sumber_benar():
    c = _Conn(diakui=300000)
    r, bl = _r(c, pratinjau=True)
    c.exec.clear()
    ctx = {"tenant_id": T, "user_id": str(uuid4())}
    w = asyncio.run(KPG.tulis_akui(c, ctx, TX, _body(), r))
    kepala = next(a for s, a in c.exec if "INSERT INTO journal_entries" in s)
    assert KPG.SUMBER in kepala and TX in kepala and "KASBANK_AKUI" == KPG.SUMBER
    baris = [a for s, a in c.exec if "INSERT INTO journal_lines" in s]
    assert len(baris) == 2 and sum(b[4] for b in baris) == sum(b[5] for b in baris) == D(100000)
    assert any("status = 'POSTED'" in s for s, _ in c.exec) and w["sisa_sesudah"] == D(800000)


# ---------------------------------------------------------------- celah FE6 (9 Des): sisa di pratinjau, tersedia, batal pengakuan, kolom daftar
def test_pratinjau_membawa_sisa_tangguhan_lewat_keluaran():
    from app.services import kasbank_tulis as KT
    r, _ = _r(_Conn(diakui=300000))
    assert r["sisa_tangguhan"] == D(900000)

    class _K:
        async def fetch(self, sql, *a):
            return [{"id": BEBAN, "account_name": "Beban"}, {"id": DIMUKA, "account_name": "Dimuka"}]
    out = asyncio.run(KT.keluaran(_K(), T, r, {}))
    assert out["sisa_tangguhan"] == "900000.00" and out["ok"] is True


def test_tersedia_flag_mati_habis_dan_normal():
    assert asyncio.run(KPG.tersedia(_Conn(flag=False), T, TX))["tersedia"] is False
    habis = asyncio.run(KPG.tersedia(_Conn(diakui=1200000), T, TX))
    assert habis == {"tersedia": False, "alasan": "Seluruh penangguhan sudah diakui.", "sisa": "0"}
    ok = asyncio.run(KPG.tersedia(_Conn(diakui=200000), T, TX))
    assert ok["tersedia"] is True and D(ok["sisa"]) == D(1000000) and ok["alasan"] is None


def test_ada_pengakuan_hanya_yang_aktif():
    c = _Conn()
    asyncio.run(KPG.ada_pengakuan(c, T, TX))
    sql = c.sql[-1][0]
    assert "reversal_of_id IS NULL" in sql and "reversed_by_id IS NULL" in sql and "tenant_id = $1" in sql and "source_id = $3" in sql and "status = 'POSTED'" in sql


JE_AKUI = uuid4()


class _ConnBatal(_Conn):
    def __init__(self, je=None, **k):
        super().__init__(**k)
        self.je = {"id": JE_AKUI, "journal_number": "AKUI-JV-1-1", "journal_date": HARI, "reversal_of_id": None, "reversed_by_id": None, **(je or {})}

    async def fetchrow(self, sql, *a):
        if "source_type = $3" in sql and "FROM journal_entries" in sql:
            self.sql.append((sql, a))
            return self.je if a[0] == JE_AKUI and a[3] == TX else None
        return await super().fetchrow(sql, *a)

    async def fetch(self, sql, *a):
        return [{"account_id": BEBAN, "debit": D(100000), "credit": D(0), "memo": "m"}, {"account_id": DIMUKA, "debit": D(0), "credit": D(100000), "memo": "m"}]


def _batal(conn, pratinjau=True, jid=None):
    from app.services import kasbank_tulis as KT

    async def hari(c, t):
        return HARI
    KT.tanggal_dokumen = hari
    bl = Blok(pratinjau)
    return asyncio.run(KPG.rencana_batal_akui(conn, T, TX, jid or JE_AKUI, bl)), bl


def test_batal_pengakuan_baris_tertukar_seimbang_dan_saring_tenant_sumber():
    c = _ConnBatal()
    r, bl = _batal(c)
    assert not bl.daftar and r["jumlah"] == D(100000)
    assert [b[:3] for b in r["baris"]] == [(BEBAN, D(0), D(100000)), (DIMUKA, D(100000), D(0))]
    sql = next(s for s, _ in c.sql if "source_type = $3" in s)
    assert "tenant_id = $2" in sql and "source_id = $4" in sql and "status = 'POSTED'" in sql


@pytest.mark.parametrize("je,kode", [({"reversal_of_id": uuid4()}, "PENGAKUAN_ITU_PEMBALIK"), ({"reversed_by_id": uuid4()}, "PENGAKUAN_SUDAH_DIBATALKAN")])
def test_batal_pengakuan_penjaga(je, kode):
    _, bl = _batal(_ConnBatal(je=je))
    assert _kode(bl) == [kode]


def test_batal_pengakuan_tak_ditemukan_flag_mati_dan_tulis():
    assert _kode(_batal(_ConnBatal(), jid=uuid4())[1]) == ["PENGAKUAN_TIDAK_DITEMUKAN"]
    assert _kode(_batal(_ConnBatal(flag=False))[1]) == ["FITUR_PENANGGUHAN_MATI"]
    c = _ConnBatal()
    r, _ = _batal(c)
    c.exec.clear()
    ctx = {"tenant_id": T, "user_id": str(uuid4())}
    w = asyncio.run(KPG.tulis_batal_akui(c, ctx, TX, "salah akui", r))
    kepala = next(a for s, a in c.exec if "INSERT INTO journal_entries" in s)
    assert KPG.SUMBER in kepala and TX in kepala and JE_AKUI in kepala              # source sama + reversal_of_id = pengakuan asli
    assert any("reversed_by_id = $2" in s and "tenant_id = $3" in s for s, _ in c.exec) and any("status = 'POSTED'" in s for s, _ in c.exec)
    baris = [a for s, a in c.exec if "INSERT INTO journal_lines" in s]
    assert sum(b[4] for b in baris) == sum(b[5] for b in baris) == D(100000) and w["reversal_number"]


def test_daftar_baris_manual_is_manual_dan_can_akui():
    from datetime import datetime
    from app.services import kasbank_daftar as KD
    r = {"id": TX, "nomor": "MT-1", "tgl": HARI, "net": D(-1200000), "batal": False, "jenis": "withdrawal", "ba_id": uuid4(), "account_name": "Kas", "account_type": "cash",
         "lawan_id": DIMUKA, "lawan_kode": "1-1", "lawan_nama": "Dimuka", "lawan_tipe": "ASSET", "pihak": None, "description": "x", "void_reason": None, "journal_id": JID, "journal_number": "JV-1"}
    b = KD.baris_manual(r)
    assert b["is_manual"] is True and b["can_akui"] is True and b["akun_lawan"]["tipe"] == "ASSET"
    assert KD.baris_manual({**r, "lawan_tipe": "EXPENSE"})["can_akui"] is False
    assert KD.baris_manual({**r, "batal": True})["can_akui"] is False
    assert KD.baris_manual({**r, "jenis": "adjustment"})["is_manual"] is False and KD.baris_manual({**r, "jenis": "adjustment"})["can_akui"] is False
    masuk = {**r, "net": D(500000), "jenis": "deposit", "lawan_tipe": "LIABILITY"}
    assert KD.baris_manual(masuk)["can_akui"] is True and KD.baris_manual({**masuk, "lawan_tipe": "ASSET"})["can_akui"] is False


class _ConnDaftar:
    def __init__(self, tipe="withdrawal", ada=True):
        self.tipe, self.ada, self.sql = tipe, ada, []
        self.j1, self.j2, self.rv = uuid4(), uuid4(), uuid4()

    async def fetchrow(self, sql, *a):
        self.sql.append((sql, a))
        return {"id": TX, "transaction_type": self.tipe} if self.ada else None

    async def fetch(self, sql, *a):
        self.sql.append((sql, a))
        if "FROM journal_entries e" in sql and "FROM journal_lines" not in sql:
            return [{"id": self.j1, "journal_number": "AKUI-1", "journal_date": HARI, "reversed_by_id": None, "created_at": None},
                    {"id": self.j2, "journal_number": "AKUI-2", "journal_date": HARI, "reversed_by_id": self.rv, "created_at": None}]
        return [{"journal_id": self.j1, "account_id": BEBAN, "account_code": "6-1", "name": "Beban Sewa", "debit": D(100000), "credit": D(0)},
                {"journal_id": self.j1, "account_id": DIMUKA, "account_code": "1-5", "name": "Dimuka", "debit": D(0), "credit": D(100000)},
                {"journal_id": self.j2, "account_id": BEBAN, "account_code": "6-1", "name": "Beban Sewa", "debit": D(50000), "credit": D(0)},
                {"journal_id": self.j2, "account_id": DIMUKA, "account_code": "1-5", "name": "Dimuka", "debit": D(0), "credit": D(50000)}]


def test_daftar_akui_item_status_akun_jumlah_dan_saring_tenant():
    c = _ConnDaftar()
    d = asyncio.run(KPG.daftar_akui(c, T, TX))
    a, b = d["items"]
    assert d["total"] == 2 and a["status"] == "POSTED" and a["reversal_journal_id"] is None and a["jumlah"] == "100000" and a["akun"]["kode"] == "6-1"
    assert b["status"] == "VOID" and b["reversal_journal_id"] == str(c.rv) and b["jumlah"] == "50000"
    for sql, args in c.sql:
        assert "tenant_id = $1" in sql and (args[0] == T)
    kop = next(s for s, _ in c.sql if "FROM journal_entries e" in s and "journal_lines" not in s)
    assert "e.source_type = $2" in kop and "e.source_id = $3" in kop and "reversal_of_id IS NULL" in kop and "status = 'POSTED'" in kop
    assert asyncio.run(KPG.daftar_akui(_ConnDaftar(ada=False), T, TX)) is None


def test_daftar_akui_masuk_akun_dari_sisi_kredit():
    class _M(_ConnDaftar):
        async def fetch(self, sql, *a):
            r = await super().fetch(sql, *a)
            if "journal_lines" in sql:
                return [{"journal_id": self.j1, "account_id": DIMUKA, "account_code": "2-5", "name": "Diterima", "debit": D(70000), "credit": D(0)},
                        {"journal_id": self.j1, "account_id": PEND, "account_code": "4-1", "name": "Pendapatan", "debit": D(0), "credit": D(70000)}]
            return r
    d = asyncio.run(KPG.daftar_akui(_M(tipe="deposit"), T, TX))
    assert d["items"][0]["akun"]["kode"] == "4-1" and d["items"][0]["jumlah"] == "70000"
