"""Pratinjau Bank Feed: peringatan[] (catat) + kembali_ke_text (lepaskan/batalkan); audit akun bawaan vs dipakai."""
import inspect

from app.services import bankfeed_aksi as BA


def _r(**k):
    return {"blocks": [], "mutasi": None, "kalimat": None, "versi": None, **k}


def test_peringatan_catat_diteruskan():
    w = [{"code": "SALDO_MINUS", "message": "x"}]
    assert BA._keluaran(_r(peringatan=w), "catat", {})["peringatan"] == w
    assert BA._keluaran(_r(), "catat", {})["peringatan"] == []
    assert "peringatan" not in BA._keluaran(_r(), "cocokkan", {})


def test_kembali_ke_text():
    assert BA._keluaran(_r(kembali_ke="untuk_ditinjau"), "lepaskan", {})["kembali_ke_text"] == BA.BD.STATUS_TEKS["untuk_ditinjau"]
    assert BA._keluaran(_r(kembali_ke=None), "batalkan", {})["kembali_ke_text"] is None


def test_rencana_catat_membandingkan_akun_bawaan_dan_audit_mencatat():
    s = inspect.getsource(BA.rencana_catat)
    assert 'TB.bawaan_bca(m["keterangan"], m["arah"], m["nominal"]) if wajib_arah' in s and "AKUN_LAWAN_BUKAN_BAWAAN" in s
    t = inspect.getsource(BA._tulis_catat)
    assert '"akun_dipakai"' in t and '"akun_bawaan"' in t


def test_akun_lawan_bukan_bawaan_diperingatkan_bukan_diblok(monkeypatch):
    from tests.unit import test_bankfeed_catat as T

    T._rencana_stub(monkeypatch)

    async def bawaan(*a):
        return {"admin": {"id": "00000000-0000-0000-0000-0000000000aa", "kode": "5-20850", "nama": "Biaya Administrasi Bank"}}

    monkeypatch.setattr(BA.TB, "akun_bawaan", bawaan)
    body = {"jenis": "uang_keluar", "akun_id": str(T.LAWAN)}
    h = T._prev(T._K(T._m(keterangan="BIAYA ADM")), "catat", body)
    assert h["blocks"] == [] and [w["code"] for w in h["peringatan"]] == ["AKUN_LAWAN_BUKAN_BAWAAN"]
    h = T._prev(T._K(T._m()), "catat", body)                      # baris tanpa pola bawaan
    assert h["peringatan"] == []
