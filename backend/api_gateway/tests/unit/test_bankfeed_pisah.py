"""G17 pisah/gabungkan baris rekening koran: jumlah sama persis, hanya baris belum diputus, nol jurnal."""
import asyncio
import uuid
from datetime import date
from decimal import Decimal as D

import pytest

from app.services import bankfeed_aksi as BA
from app.services import bankfeed_tersedia as TS
from app.services.bayar_keluar_rencana import Blok

T, REK, MID, INDUK = "t", uuid.uuid4(), uuid.uuid4(), uuid.uuid4()


class _K:
    def __init__(self, status="untuk_ditinjau", induk=None, anak=()):
        self.m = {"id": MID, "bank_account_id": REK, "tanggal": date(2026, 10, 10), "keterangan": "TRSF", "arah": "keluar", "nominal": D("100000.50"), "status": status,
                  "cara": None, "diputus_oleh": None, "diputus_pada": None}
        self.induk, self.anak = induk, list(anak)

    async def fetchrow(self, sql, *a):
        if sql.startswith(BA.SQL_MUTASI):
            return self.m
        if sql == BA.SQL_PECAH_INFO:
            return {"induk_id": self.induk, "keterangan_normal": "trsf", "sidik": "s"}
        if sql.startswith(BA.SQL_INDUK):
            return {"id": self.induk, "nominal": D("100000.50")}
        raise AssertionError(sql)

    async def fetch(self, sql, *a):
        return self.anak


def _r(aksi, k, body):
    return asyncio.run(BA.RENCANA[aksi](k, T, REK, MID, body, Blok(True), False))


def _kode(h):
    return [b["code"] for b in h["blocks"]]


def _bagian(*n):
    return {"bagian": [{"nominal": x} for x in n]}


def test_pisah_sah_dan_keterangan_bawaan():
    h = _r("pisah", _K(), {"bagian": [{"nominal": "97500", "keterangan": " Vendor "}, {"nominal": "2500.50"}]})
    assert _kode(h) == [] and [b["keterangan"] for b in h["bagian"]] == ["Vendor", "TRSF"] and h["versi"]


@pytest.mark.parametrize("body,kode", [(_bagian("100000", "1"), "JUMLAH_BEDA"), (_bagian("100000.50"), "BAGIAN_TAK_SAH"),
                                       (_bagian("100000.50", "0"), "BAGIAN_TAK_SAH"), (_bagian("100000.495", "0.005"), "BAGIAN_TAK_SAH")])
def test_pisah_bagian_salah_ditolak(body, kode):
    assert _kode(_r("pisah", _K(), body)) == [kode]


def test_pisah_anak_dan_mungkin_duplikat_ditolak():
    sah = _bagian("100000", "0.50")
    assert _kode(_r("pisah", _K(induk=INDUK), sah)) == ["SUDAH_PECAHAN"]
    assert _kode(_r("pisah", _K(status="mungkin_duplikat"), sah)) == ["TINJAU_DUPLIKAT_DULU"]


def test_gabungkan_hanya_bila_semua_bagian_belum_diputus():
    bebas = {"id": MID, "nominal": D("1"), "status": "untuk_ditinjau", "rekonsiliasi_id": None}
    h = _r("gabungkan", _K(induk=INDUK, anak=[bebas]), {})
    assert _kode(h) == [] and h["anak"] == [MID]
    diputus = {**bebas, "status": "dicatat"}
    assert _kode(_r("gabungkan", _K(induk=INDUK, anak=[bebas, diputus]), {})) == ["PECAHAN_SUDAH_DIPUTUS"]
    assert _kode(_r("gabungkan", _K(), {})) == ["BUKAN_PECAHAN"]


def test_aksi_tersedia_pisah_atau_gabungkan_dan_ikut_mati():
    izin = TS.izin_semua()
    baris = {"status": "untuk_ditinjau", "cara": None, "rekonsiliasi_id": None}
    assert "pisah" in TS.aksi_tersedia(baris, [], izin) and "gabungkan" not in TS.aksi_tersedia(baris, [], izin)
    anak = TS.aksi_tersedia({**baris, "induk_id": INDUK}, [], izin)
    assert "gabungkan" in anak and "pisah" not in anak
    assert TS.matikan(anak)["gabungkan"]["ok"] is False
    assert "pisah" not in TS.aksi_tersedia({**baris, "status": "mungkin_duplikat"}, [], izin)


def test_sql_selalu_bertenant_dan_rute_dipagari_flag():
    from pathlib import Path
    for s in (BA.SQL_PECAH_INFO, BA.SQL_PECAH_BARU, BA.SQL_PECAH_INDUK, BA.SQL_ANAK, BA.SQL_ANAK_SEMBUNYI, BA.SQL_INDUK, BA.SQL_INDUK_KEMBALI):
        assert "tenant_id = $1" in s
    src = (Path(__file__).resolve().parents[2] / "app" / "services" / "bankfeed_aksi.py").read_text()
    g17 = src[src.index("PISAH / GABUNGKAN (G17)"):src.index('RENCANA = {"cocokkan"')]
    assert "journal" not in g17 and "DELETE" not in g17
