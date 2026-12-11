"""PONTE-013 / V543 (BE4): journal_type 'manual'|'adjustment' = LABEL; source_type TETAP 'MANUAL' (jangan 'ADJUSTMENT': melewati pagar periode CLOSED & pagar K2)."""
import pathlib
import pytest
from pydantic import ValidationError

from app.schemas.journals import CreateJournalRequest, JournalListItem, JournalResponse

APP = pathlib.Path(__file__).resolve().parents[2] / "app"
BARIS = [{"account_id": "a", "debit": "10", "credit": "0"}, {"account_id": "b", "debit": "0", "credit": "10"}]


def _req(**k):
    return CreateJournalRequest(entry_date="2026-12-10", description="x", lines=BARIS, **k)


def test_tipe_opsional_dan_terbatas():
    assert _req().journal_type is None
    assert _req(journal_type="adjustment").journal_type == "adjustment"
    assert _req(journal_type="manual").journal_type == "manual"
    with pytest.raises(ValidationError):
        _req(journal_type="closing")


def test_respons_default_manual():
    f = JournalListItem.model_fields
    assert f["journal_type"].default == "manual"
    assert JournalResponse.model_fields["journal_type"].default == "manual"


def test_insert_tipe_tapi_source_type_tetap_manual():
    s = (APP / "routers" / "journals.py").read_text()
    i = s.index("INSERT INTO journal_entries (\n            tenant_id, journal_number")
    blok = s[i:i + 700]
    assert "'MANUAL'" in blok and "journal_type" in blok and "$9" in blok
    assert "'ADJUSTMENT'" not in blok and "body.journal_type or \"manual\"" in s


def test_filter_daftar_aman_untuk_panggilan_langsung():
    s = (APP / "routers" / "journals.py").read_text()
    assert "isinstance(journal_type, str) and journal_type" in s
