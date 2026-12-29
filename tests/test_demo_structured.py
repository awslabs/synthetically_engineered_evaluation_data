"""The structured half of `seed-data demo`: the real tabular graph, scripted model, no AWS.

Like tests/test_demo.py, the run tests replace ``get_boto_session`` with a function
that raises, so any path that tried to build a Bedrock client fails the test.
"""
import ast
import csv
import json
import os
import sys

import jsonschema
import pytest

pytest.importorskip("pandas")

import seed_data.demo_structured as ds  # noqa: E402
import seed_data.utils as utils  # noqa: E402
from seed_data.demo import DEMO_LABEL, run_demo  # noqa: E402
from seed_data.demo_structured import (  # noqa: E402
    DEMO_STRUCTURED_ROWS, DEMO_W2_SAMPLES, StructuredDemoModel, run_structured_demo,
)
from seed_data.utils import bundled_schemas_dir  # noqa: E402


def _no_session(*a, **k):
    raise AssertionError("demo must not resolve a boto3 session")


@pytest.fixture
def no_aws(monkeypatch):
    monkeypatch.setattr(utils, "get_boto_session", _no_session)
    monkeypatch.delenv("BYPASS_TOOL_CONSENT", raising=False)


def _w2_schema() -> dict:
    with open(os.path.join(bundled_schemas_dir(), "w2", "schema.json")) as f:
        return json.load(f)


def _json_type(prop: dict) -> str:
    if "type" in prop:
        return prop["type"]
    return next(o["type"] for o in prop.get("anyOf", []) if o.get("type") != "null")


def _row_to_record(row: dict, schema: dict) -> dict:
    """A CSV row back into typed JSON, dropping empty (absent/null) cells."""
    rec = {}
    for name, cell in row.items():
        if cell == "":
            continue
        t = _json_type(schema["properties"][name])
        if t == "integer":
            rec[name] = int(float(cell))
        elif t == "number":
            rec[name] = float(cell)
        elif t == "boolean":
            rec[name] = {"True": True, "False": False}[cell]
        elif t in ("array", "object"):
            rec[name] = ast.literal_eval(cell)   # pandas writes Python reprs
        else:
            rec[name] = cell
    return rec


def test_structured_demo_produces_a_schema_valid_table(tmp_path, no_aws):
    r = run_structured_demo(str(tmp_path / "out"), verbose=False)

    assert r.success, r.error
    assert r.schema_name == "w2"
    assert r.row_count == DEMO_STRUCTURED_ROWS
    # Every scripted role ran once and the quality gate passed first time: no
    # retry, no schema revision (which the scripted model would refuse).
    assert r.model_calls["distribution_inference"] == 1
    assert r.model_calls["sample_generation"] == 1
    assert r.model_calls["string_fill"] >= 1
    for dim in ("diversity", "fidelity", "coverage", "structural", "completeness"):
        assert dim in r.evaluation

    schema = _w2_schema()
    with open(r.csv_path, newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == DEMO_STRUCTURED_ROWS
    for row in rows:
        jsonschema.validate(_row_to_record(row, schema), schema)
    # The samples lead the table, and the generated rows carry real values.
    assert rows[0]["EmployeeName"] == DEMO_W2_SAMPLES[0]["EmployeeName"]
    assert len({row["WagesAndTips"] for row in rows}) > DEMO_STRUCTURED_ROWS // 2


def test_structured_demo_is_reproducible_and_labelled(tmp_path, no_aws):
    a = run_structured_demo(str(tmp_path / "a"), verbose=False)
    b = run_structured_demo(str(tmp_path / "b"), verbose=False)
    assert a.success and b.success
    with open(a.csv_path) as fa, open(b.csv_path) as fb:
        assert fa.read() == fb.read()
    with open(a.schema_path) as f:
        annotated = json.load(f)
    assert annotated["_demo"] == DEMO_LABEL
    dists = {f["name"]: f["distribution"] for f in annotated["entities"][0]["fields"]}
    assert dists["WagesAndTips"]["type"] == "log_normal"


def test_canned_w2_samples_match_bundled_schema():
    schema = _w2_schema()
    for rec in DEMO_W2_SAMPLES:
        jsonschema.validate(rec, schema)
        assert round(rec["SocialSecurityWages"] * 0.062, 2) == rec["SocialSecurityTaxWithheld"]
        assert round(rec["MedicareWages"] * 0.0145, 2) == rec["MedicareTaxWithheld"]


def test_structured_demo_model_refuses_unscripted_requests():
    # Schema revision or the no-distribution bulk path means the demo no longer
    # matches the pipeline: fail loudly rather than invent content.
    m = StructuredDemoModel(ds._DemoScript(annotated_schema={}), role="data")
    msgs = [{"role": "user", "content": [{"text": "revise the schema"}]}]
    with pytest.raises(RuntimeError, match="unscripted"):
        m._next(msgs, {"FlatInferredSchema"})


def test_make_model_demo_key_routes_to_structured_model_in_a_structured_run(monkeypatch):
    monkeypatch.setattr(utils, "get_boto_session", _no_session)
    token = ds._structured_script.set(ds._DemoScript(annotated_schema={}))
    try:
        m = utils.make_model("demo", role="data")
    finally:
        ds._structured_script.reset(token)
    assert isinstance(m, StructuredDemoModel)
    with pytest.raises(RuntimeError, match="seed-data demo"):
        utils.make_model("demo", role="data")


def test_run_demo_default_runs_both(tmp_path, no_aws):
    r = run_demo(str(tmp_path / "out"), verbose=False)
    assert r.success, r.error
    assert r.verdict == "accepted" and r.pdf_path
    assert r.structured is not None and r.structured.success
    with open(r.readme_path) as f:
        readme = f.read()
    assert DEMO_LABEL in readme and "w-2.csv" in readme and "demo-invoice.pdf" in readme


def test_run_demo_only_structured(tmp_path, no_aws):
    r = run_demo(str(tmp_path / "out"), verbose=False, only="structured")
    assert r.success, r.error
    assert r.verdict == "skipped" and r.pdf_path is None
    assert r.structured.success
    assert not (tmp_path / "out" / "pdfs").exists()


def test_run_demo_rejects_unknown_part(tmp_path):
    with pytest.raises(ValueError, match="only must be"):
        run_demo(str(tmp_path), verbose=False, only="packets")


def test_structured_demo_cli_smoke(tmp_path, no_aws, monkeypatch, capsys):
    from seed_data.__main__ import main
    out = tmp_path / "cli-out"
    monkeypatch.setattr(sys, "argv", ["seed-data", "demo", "--output", str(out),
                                      "--only", "structured", "--quiet"])
    main()
    text = capsys.readouterr().out
    assert "Table:" in text and "Quality:" in text and "PDF:" not in text
    assert DEMO_LABEL in text
    assert (out / "structured" / "w-2.csv").exists()
