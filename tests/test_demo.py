"""`seed-data demo`: the real pipeline graph driven by a scripted model, no AWS.

The run test replaces ``get_boto_session`` with a function that raises, so any
code path that tried to build a Bedrock client would fail the test.
"""
import csv
import json
import os
import sys

import jsonschema
import pytest

import seed_data.demo as demo
import seed_data.utils as utils
from seed_data.demo import DEMO_INVOICE, DEMO_LABEL, DemoModel, run_demo


def _no_session(*a, **k):
    raise AssertionError("demo must not resolve a boto3 session")


@pytest.fixture
def no_aws(monkeypatch):
    monkeypatch.setattr(utils, "get_boto_session", _no_session)
    monkeypatch.delenv("BYPASS_TOOL_CONSENT", raising=False)


def test_demo_produces_pdf_label_and_csv(tmp_path, no_aws):
    r = run_demo(str(tmp_path / "out"), verbose=False)

    assert r.success, r.error
    assert r.verdict == "accepted"
    with open(r.pdf_path, "rb") as f:
        head = f.read(5)
    assert head == b"%PDF-"
    assert os.path.getsize(r.pdf_path) > 1024

    with open(r.data_json_path) as f:
        assert json.load(f) == DEMO_INVOICE

    with open(r.csv_path, newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == len(DEMO_INVOICE["line_items"])
    assert {row["invoice_number"] for row in rows} == {"INV-20260418-NW"}

    # The flag is set only for the run; it must not leak into the caller's env.
    assert "BYPASS_TOOL_CONSENT" not in os.environ


def test_demo_outputs_are_labelled(tmp_path, no_aws):
    r = run_demo(str(tmp_path / "out"), verbose=False)
    assert r.success, r.error
    with open(r.readme_path) as f:
        assert DEMO_LABEL in f.read()
    html = os.path.join(r.output_dir, "generation_scripts", "demo-invoice.html")
    with open(html) as f:
        assert DEMO_LABEL in f.read()


def test_canned_invoice_matches_bundled_schema():
    from seed_data.utils import bundled_schemas_dir
    with open(os.path.join(bundled_schemas_dir(), "invoice", "schema.json")) as f:
        schema = json.load(f)
    jsonschema.validate(DEMO_INVOICE, schema)

    items = DEMO_INVOICE["line_items"]
    for li in items:
        assert round(li["quantity"] * li["unit_price"], 2) == li["amount"]
    t = DEMO_INVOICE["totals"]
    assert round(sum(li["amount"] for li in items), 2) == t["subtotal"]
    assert round(t["subtotal"] * t["tax_rate"], 2) == t["tax"]
    assert round(t["subtotal"] + t["tax"], 2) == t["total"]


def test_make_model_demo_key_only_inside_a_demo_run(monkeypatch):
    monkeypatch.setattr(utils, "get_boto_session", _no_session)
    # Outside run_demo the key is refused, so ModelConfig(data="demo") cannot
    # silently drive the normal pipeline with the scripted model.
    with pytest.raises(RuntimeError, match="seed-data demo"):
        utils.make_model("demo", role="data")

    token = demo._demo_paths.set(demo.DemoPaths("/d.json", "/s.html", "/o.pdf"))
    try:
        m = utils.make_model("demo", role="data")
    finally:
        demo._demo_paths.reset(token)
    assert isinstance(m, DemoModel)
    assert m.role == "data"


def test_other_model_keys_unchanged(monkeypatch):
    # The demo branch must not change how any real key is resolved.
    seen = {}

    def fake_session():
        seen["called"] = True
        return object()

    monkeypatch.setattr(utils, "get_boto_session", fake_session)
    monkeypatch.setattr(utils, "_MeteredBedrockModel", lambda **kw: kw)
    kw = utils.make_model("sonnet", role="critic")
    assert seen.get("called")
    assert kw["model_id"] == utils.MODELS["sonnet"]["model_id"]


def test_demo_without_structured_extra_skips_that_part(tmp_path, no_aws, monkeypatch):
    import seed_data.common.deps as deps
    monkeypatch.setattr(deps, "structured_available", lambda: False)

    r = run_demo(str(tmp_path / "out"), verbose=False)
    assert r.success, r.error              # the document demo alone still succeeds
    assert r.structured is None and "[structured]" in r.structured_skipped
    with open(r.readme_path) as f:
        assert "Structured demo skipped" in f.read()

    only = run_demo(str(tmp_path / "only"), verbose=False, only="structured")
    assert not only.success and "[structured]" in only.error


def test_demo_cli_smoke(tmp_path, no_aws, monkeypatch, capsys):
    from seed_data.__main__ import main
    out = tmp_path / "cli-out"
    monkeypatch.setattr(sys, "argv", ["seed-data", "demo", "--output", str(out), "--quiet"])
    main()
    text = capsys.readouterr().out
    assert "PDF:" in text and "CSV:" in text
    assert DEMO_LABEL in text
    assert (out / "pdfs" / "demo-invoice.pdf").exists()
