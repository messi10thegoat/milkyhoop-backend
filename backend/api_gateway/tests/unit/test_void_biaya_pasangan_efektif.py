"""Regresi (MASTER 3 Des): void biaya TIDAK boleh meninggalkan asli VOID + pembalik POSTED (selisih Arus Kas vs Rekening kaos 65.218 = sisa data Sept lama).
Kontrak: asli tetap POSTED + diberi reversed_by_id (=> tak efektif), pembalik POSTED bertaut reversal_of_id; tak ada UPDATE journal_entries ke status VOID.
Struktural (sumber _batal_biaya (dipanggil void_expense)); bukti DB nyata = ukur read-only kaos/nyawit (hanya 16 pasangan Sept 2026, nol sesudah perbaikan 12 Sep)."""
import inspect
import re

from app.routers import expenses as E


def _src():
    return inspect.getsource(E._batal_biaya)


def test_asli_tetap_posted_dan_ditandai_dibalik():
    s = _src()
    assert "SET reversed_by_id = $2, reversed_at = NOW()" in s  # asli dibalik => tak efektif
    for sql in re.findall(r"UPDATE journal_entries(.*?)(?:\"\"\"|\",)", s, re.S):                          # tiap UPDATE jurnal berdiri sendiri
        assert not re.search(r"status\s*=\s*'VOID'", sql, re.I)                                           # jurnal tak pernah di-VOID


def test_pembalik_posted_bertaut_ke_asli_dan_bersumber_expense_reversal():
    s = _src()
    assert "'EXPENSE_REVERSAL'" in s and "reversal_of_id" in s
    assert "SET status = 'POSTED' WHERE id = $1" in s                       # DRAFT -> POSTED setelah semua baris pembalik (Law 20)


def test_hanya_status_dokumen_biaya_yang_void():
    s = _src()
    assert "UPDATE expenses" in s and "operational_status = 'VOID'" in s     # yang VOID = dokumen biaya, bukan jurnal
