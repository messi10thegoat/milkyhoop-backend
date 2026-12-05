"""V530 riwayat obrolan PERMANEN (pemilik LANGSUNG 5 Des): Redis = sesi aktif; Postgres milkybook_percakapan = tulis-tembus + daftar Riwayat.
Uji: simpan menulis PG · Redis kedaluwarsa → ambil/kartu dipulihkan dari PG · daftar dari PG (terbaru dulu, arsip) · ruang tenant×pengguna ·
PG gagal tak menggagalkan giliran · set_config tenant sebelum tiap kueri (RLS)."""
import json
import time

from app.milkybook.inti.penyimpanan import PenyimpananSesiPermanen
from .test_router_penyimpanan import RedisPalsu, _sesi_berkartu

T = "kaos-biru-konveksi"


class _Tx:
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False


class PG:
    def __init__(self): self.baris, self.rusak, self.cfg = {}, False, []


class C:
    def __init__(self, pg): self.pg, self.tid = pg, None
    def transaction(self): return _Tx()

    def _cek(self, t):
        if self.pg.rusak: raise ConnectionError("pg mati")
        assert self.tid == t, "RLS: set_config tenant wajib sebelum kueri"

    async def execute(self, sql, *a):
        if "set_config" in sql:
            if self.pg.rusak: raise ConnectionError("pg mati")
            self.tid = a[0]; self.pg.cfg.append(a[0]); return
        self._cek(a[0])
        if sql.startswith("INSERT INTO milkybook_percakapan"):
            t, u, s, j, isi = a
            lama = self.pg.baris.get((t, u, s))
            time.sleep(0.002)
            self.pg.baris[(t, u, s)] = {"judul": (lama or {}).get("judul") or j, "diarsip": (lama or {}).get("diarsip", False),
                                        "isi": isi, "dibuat": (lama or {}).get("dibuat", time.time()), "diubah": time.time()}
            return
        if sql.startswith("UPDATE milkybook_percakapan"):
            t, u, s, j, ar = a
            b = self.pg.baris[(t, u, s)]
            if j is not None: b["judul"] = j
            if ar is not None: b["diarsip"] = ar
            return
        raise AssertionError(sql[:60])

    async def fetchrow(self, sql, *a):
        self._cek(a[0]); b = self.pg.baris.get(tuple(a[:3]))
        if not b: return None
        return {"isi": b["isi"], "judul": b["judul"], "diarsip": b["diarsip"], "dibuat": b["dibuat"], "diubah": b["diubah"]}

    async def fetchval(self, sql, *a):
        self._cek(a[0])
        for (t, u, s), b in sorted(self.pg.baris.items(), key=lambda x: -x[1]["diubah"]):
            if (t, u) == a[:2] and a[2] in json.loads(b["isi"]).get("kartu", {}): return s
        return None

    async def fetch(self, sql, *a):
        self._cek(a[0]); t, u, ar, n = a
        rows = [{"sesi_id": s, **b} for (tt, uu, s), b in self.pg.baris.items() if (tt, uu) == (t, u) and b["diarsip"] == ar]
        return sorted(rows, key=lambda r: -r["diubah"])[:n]


def toko():
    pg = PG()
    class Pool:
        def acquire(self):
            class A:
                async def __aenter__(s): return C(pg)
                async def __aexit__(s, *x): return False
            return A()
    async def pool(): return Pool()
    r = RedisPalsu()
    return PenyimpananSesiPermanen(r, pool), r, pg


def _hapus_redis_sesi(r):
    for k in [k for k in r.d if ":sesi:" in k or ":kartu:" in k]: del r.d[k]


async def test_simpan_menulis_pg_dan_ambil_pulih_sesudah_redis_kedaluwarsa():
    st, r, pg = toko()
    s = await _sesi_berkartu(st)
    assert (T, "u1", s.sesi_id) in pg.baris
    _hapus_redis_sesi(r)  # TTL 6 jam lewat
    s2 = await st.ambil(T, "u1", s.sesi_id)
    assert s2 is not None and s2.messages == s.messages
    (k,) = s.kartu.values()
    assert any(":sesi:" in x for x in r.d)  # dipulihkan ke Redis (giliran berikut cepat)
    _hapus_redis_sesi(r)
    assert await st.sesi_untuk_kartu(T, "u1", k.kartu_id) == s.sesi_id


async def test_ruang_tenant_dan_pengguna():
    st, r, pg = toko()
    s = await _sesi_berkartu(st)
    _hapus_redis_sesi(r)
    assert await st.ambil("tenant-lain", "u1", s.sesi_id) is None
    assert await st.ambil(T, "u2", s.sesi_id) is None
    assert set(pg.cfg) <= {T, "tenant-lain"}


async def test_daftar_dari_pg_terbaru_dulu_dan_arsip():
    st, r, pg = toko()
    a = await _sesi_berkartu(st)
    b = await _sesi_berkartu(st)
    r.d.clear()  # Redis kosong total (restart tanpa volume) → Riwayat TETAP ada
    d = await st.daftar(T, "u1")
    assert [x["sesi_id"] for x in d] == [b.sesi_id, a.sesi_id]
    await st.ubah_meta(T, "u1", a.sesi_id, diarsip=True)
    assert [x["sesi_id"] for x in await st.daftar(T, "u1")] == [b.sesi_id]
    assert [x["sesi_id"] for x in await st.daftar(T, "u1", arsip=True)] == [a.sesi_id]


async def test_pg_gagal_tak_menggagalkan_giliran_dan_daftar_jatuh_ke_redis():
    st, r, pg = toko()
    pg.rusak = True
    s = await _sesi_berkartu(st)  # simpan tak melempar
    assert pg.baris == {}
    assert await st.ambil(T, "u1", s.sesi_id) is not None  # Redis
    assert [x["sesi_id"] for x in await st.daftar(T, "u1")] == [s.sesi_id]
