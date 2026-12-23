import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "addon" / "app"))
os.environ["MED_DATA_DIR"] = tempfile.mkdtemp()
os.environ["MED_ALLOW_LOCAL"] = "1"

from store import Store  # noqa: E402
import main  # noqa: E402

SAMPLE = """JAHISTC08,1
1,鈴木 太郎,1,19580303,,,,,,,
5,20261223,1
11,工業会薬局,13,4,1234567,,,,1
51,工業会病院,13,1,1234567,1
201,1,テスト錠1mg,1,錠,2,620000001,1,,,
301,1,頓服時1錠服用,10,回分,3,1,,1
"""


def test_preview_prn_and_patient_redacted():
    d = main.preview_candidates([SAMPLE])
    assert d["candidates"][0]["amount_per_intake"] == 1
    assert d["candidates"][0]["remaining"] == 10
    assert "鈴木" not in str(d["summary"])


def test_intake_idempotent_and_undo():
    store = Store(Path(tempfile.mkdtemp()) / "t.sqlite3")
    med = store.upsert_medicine({"name": "テスト錠", "unit": "錠",
                                 "amount_per_intake": 1, "remaining": 10})
    intake, created = store.add_intake(med["id"], idempotency_key="k1")
    again, created2 = store.add_intake(med["id"], idempotency_key="k1")
    assert created and not created2 and intake["id"] == again["id"]
    assert store.get_medicine(med["id"])["remaining"] == 9
    assert store.status()[0]["count_today"] == 1
    assert store.delete_intake(intake["id"])
    assert store.get_medicine(med["id"])["remaining"] == 10
    assert store.status()[0]["count_today"] == 0


def test_reimport_tops_up_remaining():
    store = Store(Path(tempfile.mkdtemp()) / "t.sqlite3")
    cand = {"name": "テスト錠", "code_type": "2", "code": "620000001",
            "unit": "錠", "amount_per_intake": 1, "remaining": 10}
    med = store.upsert_medicine(cand)
    store.add_intake(med["id"])
    store.upsert_medicine(cand, mode="add")  # refill: 9 + 10
    assert store.get_medicine(med["id"])["remaining"] == 19
    assert len(store.list_medicines()) == 1
