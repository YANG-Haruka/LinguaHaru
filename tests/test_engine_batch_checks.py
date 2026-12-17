"""A batch of short labels that slips by one (issue #80): the model skips or
merges one cell and every later cell gets its neighbour's text."""
import json
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.llm import llm_wrapper as lw

LABELS = ["Part number", "Description", "Material", "Supplier", "Currency", "Net weight", "Gross weight",
          "Scrap rate", "Unit price", "Quantity", "Total cost", "Cycle time", "Cavities", "Machine", "Labour rate",
          "Setup time", "Lot size", "Overhead", "Profit", "Packaging", "Freight", "Customs", "Tooling", "Tool life",
          "Revision", "Painting", "Assembly", "Inspection", "Operators", "Remarks", "Plant", "Handling"]
CODE = re.compile(r"[0-9A-F]{8}\Z")


def zh(s):
    return s if CODE.match(s) else "译" + s          # a code is copied as it is


def skip(v, i):
    return v[:i] + v[i + 1:] + [v[-1]]


def merge(v, i):
    return v[:i] + [v[i] + v[i + 1]] + v[i + 2:] + [v[-1]]


def delay(v, i):
    return v[:i] + [v[i - 1]] + v[i:-1]


def _batch(n=len(LABELS)):
    return {str(100 + i): s for i, s in enumerate(LABELS[:n])}


def _sent(batch):
    seg, checks = lw._add_checks("```json\n" + json.dumps(batch) + "\n```")
    return lw._seg_items(seg), checks


@pytest.mark.parametrize("slip", [skip, merge, delay])
def test_no_text_is_accepted_under_another_id(slip):
    batch = _batch()
    sent, checks = _sent(batch)
    for i in range(1, len(sent) - 2):
        vals = slip([zh(v) for v in sent.values()], i)
        kept = json.loads(lw._drop_unaligned(json.dumps(dict(zip(sent, vals))), checks))
        assert all(t == zh(batch[k]) for k, t in kept.items()), i
        assert len(kept) < len(batch)                    # ... and the rest goes to the retry rounds


def test_a_good_reply_is_kept_whole_and_without_the_codes():
    batch = _batch()
    sent, checks = _sent(batch)
    assert len(checks) == 4 and [k for k in sent if not k.startswith("chk")] == list(batch)
    reply = "Here it is:\n```json\n" + json.dumps({k: zh(v) for k, v in sent.items()}, ensure_ascii=False) + "\n```"
    assert json.loads(lw._drop_unaligned(reply, checks)) == {k: zh(v) for k, v in batch.items()}
    # an empty item is suspect together with its stretch, not with the whole batch
    got = {k: zh(v) for k, v in sent.items()}
    got["112"] = ""
    kept = json.loads(lw._drop_unaligned(json.dumps(got), checks))
    assert set(batch) - set(kept) == {str(k) for k in range(110, 120)}


def test_a_model_that_ignores_the_codes_is_judged_as_before():
    """Nothing to hold against it: failing such a reply would send every item
    of the document one by one."""
    batch = _batch(12)
    sent, checks = _sent(batch)
    for other in ({}, {cid: "（无需翻译）" for _ids, cid, _c in checks}):
        reply = json.dumps({**{k: zh(v) for k, v in batch.items()}, **other})
        assert json.loads(lw._drop_unaligned(reply, checks)) == {k: zh(v) for k, v in batch.items()}
    assert lw._drop_unaligned("not json at all", checks) == "not json at all"
    for small in ('{"1": "a", "2": "b"}', {"1": "one paragraph"}, "plain text"):
        assert lw._add_checks(small) == (small, [])


def test_a_sheet_of_labels_survives_a_model_that_slips(tmp_path, monkeypatch):
    """The whole way: extraction, batches, retries, write-back; every cell."""
    import openpyxl
    import core.engine.base_translator as bt
    from core import retention
    from core.translators.excel_translator import ExcelTranslator
    monkeypatch.setattr(bt, "cache_store_validated", lambda *a, **k: None)
    monkeypatch.setattr(retention, "sweep_after_task", lambda: None)
    slips = []

    def model(messages, _model):                         # skips its third item whenever a batch is long
        body = messages[1]["content"]
        d = json.loads(body[body.rindex("```json") + 7:body.rindex("```")])
        vals = [zh(v) for v in d.values()]
        if len(vals) > 12:
            slips.append(len(vals))
            vals = skip(vals, 2)
        return json.dumps(dict(zip(d, vals)), ensure_ascii=False), True, None
    monkeypatch.setattr(lw, "translate_offline", model)
    wb = openpyxl.Workbook()
    ws = wb.active
    for r, label in enumerate(LABELS, 2):
        ws.cell(r, 2, label)
        ws.cell(r, 3, r * 1.5)
    src = str(tmp_path / "cost.xlsx")
    wb.save(src)
    d = {n: str(tmp_path / n) for n in ("temp", "result", "log", "history")}
    for p in d.values():
        os.makedirs(p)
    tr = ExcelTranslator(src, "fake", False, "", "en", "zh", False, max_token=4096, max_retries=4, thread_count=1,
                         glossary_path=None, temp_dir=d["temp"], result_dir=d["result"], session_lang="en",
                         log_dir=d["log"], history_dir=d["history"])
    out, missing = tr.process(os.path.splitext(src)[0], ".xlsx")
    got = openpyxl.load_workbook(out).active
    assert slips and not missing
    assert [got.cell(r, 2).value for r in range(2, 2 + len(LABELS))] == [zh(s) for s in LABELS]
    assert [got.cell(r, 3).value for r in range(2, 2 + len(LABELS))] == [r * 1.5 for r in range(2, 2 + len(LABELS))]


def test_the_polish_pass_is_checked_too(monkeypatch):
    first = json.dumps(_batch())

    def offline(messages, _model):
        d = json.loads(messages[1]["content"].split("\n", 1)[1].strip().removeprefix("```json").removesuffix("```"))
        return json.dumps(dict(zip(d, skip([zh(v) for v in d.values()], 5)))), True, None
    monkeypatch.setattr(lw, "translate_offline", offline)
    assert lw.polish_translation(first, "en", "m", False, "")[0] == first          # slipped: the first pass stays


def test_excel_needs_the_openpyxl_that_has_rich_text():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "requirements", "base.txt"), encoding="utf-8") as f:
        spec = re.search(r"^openpyxl>=(\d+)\.(\d+)", f.read(), re.M)
    assert (int(spec[1]), int(spec[2])) >= (3, 1)


def test_chinese_is_no_translation_into_english():
    """No script check guarded a Latin-script target: other cells' Chinese text
    passed as their English translation (issue #80)."""
    from core.engine.translation_checker import is_translation_valid as ok
    for src, dst in (("产品料号", "鱼骨夹号"), ("文件号", "倒角方向"),
                     ("注意事项：␊1、作业时应做好静电防护", "注意事项：␊1、作业时应做好静电防护，戴好")):
        assert not ok(src, dst, "auto", "en") and not ok(src, dst, "zh", "fr"), dst
    for src, dst in (("产品名称", "Product name"), ("联讯自动上下料机台", "Lianxun (联讯) automatic loader"),
                     ("Burn in前测试", "Pre-burn-in test"), ("图1", "Figure 1"), ("产品料号", "Part number")):
        assert ok(src, dst, "auto", "en"), dst
    assert ok("Part number", "零件号", "en", "zh") and ok("Part number", "部品番号", "en", "ja")


def test_a_missing_library_is_named_not_called_an_unsupported_type(monkeypatch):
    """With openpyxl 3.0 every .xlsx was "Unsupported file type '.xlsx'"."""
    from core import backend
    real = backend.import_module

    def old_openpyxl(name):
        if name == "core.translators.excel_translator":
            raise ModuleNotFoundError("No module named 'openpyxl.cell.rich_text'")
        return real(name)
    monkeypatch.setattr(backend, "import_module", old_openpyxl)
    with pytest.raises(RuntimeError, match=r"openpyxl\.cell\.rich_text.*requirements/base\.txt"):
        backend.get_translator_class(".xlsx")
    assert backend.get_translator_class(".docx") is not None
    assert backend.get_translator_class(".nope") is None

