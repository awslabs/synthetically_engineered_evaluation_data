"""The structured half of ``seed-data demo``: the real tabular pipeline, no AWS.

Runs the *real* structured graph (``distribution_inference -> sample_generation
-> bulk_generation -> evaluate -> export``, the same ``run_structured`` that
``seed-data generate-structured`` calls) on the bundled ``w2`` schema with
``StructuredDemoModel``, a scripted ``strands.models.Model`` that plays the
pipeline's three model roles from fixed constants:

- distribution inference: the ``DEMO_W2_DISTRIBUTIONS`` table, applied to the
  bundled schema and returned through the real ``FlatInferredSchema``
  structured-output tool;
- sample generation: ``DEMO_W2_SAMPLES`` through the ``GeneratedSamples`` tool;
- free-text fill: names, addresses and EINs cycled from ``DEMO_PEOPLE`` /
  ``DEMO_EMPLOYERS``, answered as the JSON list the real fill parser reads.

What is real: the schema conversion, the numpy/scipy sampling of every numeric
column (seeded, so a re-run reproduces them), post-processing validation and
correction, the quality evaluation and its gate, and the pandas export. Needs the
``[structured]`` extra.
"""
from __future__ import annotations

import ast
import contextvars
import json
import os
import re
import threading
from dataclasses import dataclass, field

from strands.models import Model

from seed_data.demo import _NO_USAGE, DEMO_LABEL, DEMO_MODEL_KEY
from seed_data.metering import metered

DEMO_STRUCTURED_SCHEMA = "w2"
DEMO_STRUCTURED_ROWS = 25
DEMO_STRUCTURED_SEED = 20260418

# The distribution-inference role's answer: (distribution, min_value, max_value)
# per numeric W-2 box. Ranges are plausible US W-2 values, not tax law.
DEMO_W2_DISTRIBUTIONS: dict[str, tuple[dict, float, float]] = {
    "TaxYear": ({"type": "uniform", "params": {"low": 2023, "high": 2025}}, 2023, 2025),
    "WagesAndTips": ({"type": "log_normal", "params": {"mu": 11.0, "sigma": 0.4}}, 25000, 150000),
    "FederalIncomeTaxWithheld": ({"type": "normal", "params": {"mean": 8500, "std": 3000}}, 1500, 16000),
    "SocialSecurityWages": ({"type": "log_normal", "params": {"mu": 11.0, "sigma": 0.35}}, 25000, 140000),
    "SocialSecurityTaxWithheld": ({"type": "normal", "params": {"mean": 3700, "std": 1200}}, 1500, 6500),
    "MedicareWages": ({"type": "log_normal", "params": {"mu": 11.0, "sigma": 0.4}}, 25000, 150000),
    "MedicareTaxWithheld": ({"type": "normal", "params": {"mean": 870, "std": 300}}, 360, 1600),
    "SocialSecurityTips": ({"type": "exponential", "params": {"lambda": 0.001}}, 0, 3000),
    "StateWages": ({"type": "log_normal", "params": {"mu": 11.0, "sigma": 0.4}}, 25000, 150000),
    "StateIncomeTax": ({"type": "normal", "params": {"mean": 2800, "std": 1100}}, 0, 5500),
}

# The sample-generation role's answer. Valid against schemas/w2/schema.json, and
# the FICA boxes are exact (6.2% social security, 1.45% Medicare).
DEMO_W2_SAMPLES: list[dict] = [
    {
        "TaxYear": 2024, "EmployeeName": "Priya Raman",
        "EmployeeAddress": "1820 Alder St, Apt 4B, Portland, OR 97205",
        "EmployeeSSN": "XXX-XX-4417", "EmployerName": "Cascade Freight Logistics Inc",
        "EmployerAddress": "9000 NE Airport Way, Portland, OR 97220", "EmployerEIN": "93-4410287",
        "WagesAndTips": 68250.00, "FederalIncomeTaxWithheld": 7420.00,
        "SocialSecurityWages": 72000.00, "SocialSecurityTaxWithheld": 4464.00,
        "MedicareWages": 72000.00, "MedicareTaxWithheld": 1044.00,
        "SocialSecurityTips": 0.0, "StateWages": 68250.00, "StateIncomeTax": 5310.00,
        "State": "OR", "RetirementPlan": True,
        "Box12Codes": [{"Code": "D", "Amount": 3750.00}],
        "WageSummaryNarrative": "Full-year salaried wages; 401(k) deferrals reduce Box 1.",
        "TaxWithholdingNarrative": "Withholding follows the 2024 W-4 on file.",
        "RetirementNarrative": "Participates in the employer 401(k) plan.",
    },
    {
        "TaxYear": 2024, "EmployeeName": "Marcus Ellison",
        "EmployeeAddress": "47 Harbor View Rd, Bremerton, WA 98312",
        "EmployeeSSN": "XXX-XX-0932", "EmployerName": "Sound Harbor Marine Services LLC",
        "EmployerAddress": "310 Washington Ave, Bremerton, WA 98337", "EmployerEIN": "91-2276510",
        "WagesAndTips": 41380.00, "FederalIncomeTaxWithheld": 3195.00,
        "SocialSecurityWages": 41380.00, "SocialSecurityTaxWithheld": 2565.56,
        "MedicareWages": 41380.00, "MedicareTaxWithheld": 600.01,
        "SocialSecurityTips": 1240.00, "StateWages": 41380.00, "StateIncomeTax": 0.0,
        "State": "WA", "RetirementPlan": False, "Box12Codes": [],
        "WageSummaryNarrative": "Hourly wages including reported tips.",
        "TaxWithholdingNarrative": "No state income tax withheld in Washington.",
        "RetirementNarrative": "Not enrolled in a retirement plan.",
    },
    {
        "TaxYear": 2023, "EmployeeName": "Elena Vasquez",
        "EmployeeAddress": "5512 Sunset Blvd, Unit 12, Boise, ID 83706",
        "EmployeeSSN": "XXX-XX-7781", "EmployerName": "Treasure Valley Health Partners",
        "EmployerAddress": "1200 W Main St, Boise, ID 83702", "EmployerEIN": "82-0619934",
        "WagesAndTips": 94600.00, "FederalIncomeTaxWithheld": 12880.00,
        "SocialSecurityWages": 101000.00, "SocialSecurityTaxWithheld": 6262.00,
        "MedicareWages": 101000.00, "MedicareTaxWithheld": 1464.50,
        "SocialSecurityTips": 0.0, "StateWages": 94600.00, "StateIncomeTax": 5440.00,
        "State": "ID", "RetirementPlan": True,
        "Box12Codes": [{"Code": "E", "Amount": 6400.00}, {"Code": "DD", "Amount": 9120.00}],
        "WageSummaryNarrative": "Salaried wages; 403(b) deferrals reduce Box 1.",
        "TaxWithholdingNarrative": "Federal and Idaho withholding per elections on file.",
        "RetirementNarrative": "Contributes to the employer 403(b) plan.",
    },
]

# The free-text fill role's pools. Employer name, address and EIN travel together.
DEMO_PEOPLE: list[tuple[str, str]] = [
    ("Jordan Okafor", "212 Pine St, Seattle, WA 98101"),
    ("Hannah Lindqvist", "88 Orchard Ln, Spokane, WA 99201"),
    ("Daniel Cho", "1450 Mission Ave, Apt 3, San Diego, CA 92116"),
    ("Aisha Rahman", "702 Elm Ct, Eugene, OR 97401"),
    ("Tomas Herrera", "39 Juniper Way, Bend, OR 97702"),
    ("Grace Whitaker", "1677 Cedar Ridge Dr, Reno, NV 89509"),
    ("Kenji Watanabe", "905 Kapiolani Blvd, Unit 1802, Honolulu, HI 96814"),
    ("Sofia Moreau", "24 Birch Hollow Rd, Missoula, MT 59801"),
    ("Malik Johnson", "3310 S Grand Ave, Los Angeles, CA 90007"),
    ("Ingrid Halvorsen", "611 Lakeview Ter, Coeur d'Alene, ID 83814"),
    ("Ravi Subramanian", "4021 Stevens Creek Blvd, San Jose, CA 95129"),
    ("Chloe Bennett", "77 Riverside Dr, Salem, OR 97301"),
    ("Mateo Alvarez", "1290 W Flamingo Rd, Las Vegas, NV 89103"),
    ("Naomi Fischer", "58 Quarry Hill Rd, Bellingham, WA 98225"),
    ("Owen Gallagher", "2204 Fremont Ave N, Seattle, WA 98103"),
    ("Leila Haddad", "9 Canyon View Pl, Boulder, CO 80302"),
    ("Samuel Adeyemi", "1735 Broadway, Apt 9C, Denver, CO 80202"),
]
DEMO_EMPLOYERS: list[tuple[str, str, str]] = [
    ("Evergreen Data Systems Inc", "500 Union St, Seattle, WA 98101", "91-3378214"),
    ("Pacific Crest Outfitters LLC", "1401 SE Water Ave, Portland, OR 97214", "93-1820456"),
    ("Golden Bear Analytics Corp", "250 Montgomery St, San Francisco, CA 94104", "94-5512093"),
    ("High Desert Solar Co", "18 Basin Rd, Reno, NV 89502", "88-0734561"),
    ("Big Sky Veterinary Group", "3020 Reserve St, Missoula, MT 59801", "81-4467120"),
    ("Front Range Builders Inc", "1660 Lincoln St, Denver, CO 80264", "84-2290377"),
    ("Aloha Coast Hospitality LLC", "2255 Kalakaua Ave, Honolulu, HI 96815", "99-0581246"),
]

_MAX_TURNS = 6


@dataclass
class _DemoScript:
    """The scripted answers for one structured demo run, plus what was asked."""
    annotated_schema: dict
    calls: dict[str, int] = field(default_factory=dict)
    filled: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def count(self, role: str) -> None:
        with self.lock:
            self.calls[role] = self.calls.get(role, 0) + 1


# Published by ``run_structured_demo`` for the run; unset outside it. The graph's
# nodes and the parallel fill workers copy the context, so they see it too.
_structured_script: contextvars.ContextVar[_DemoScript | None] = contextvars.ContextVar(
    "seed_structured_demo_script", default=None,
)


def active_script() -> _DemoScript | None:
    return _structured_script.get()


def annotate_schema(schema_dict: dict) -> dict:
    """Apply ``DEMO_W2_DISTRIBUTIONS`` to an ``InferredSchema`` dump (a copy)."""
    out = json.loads(json.dumps(schema_dict))
    for entity in out["entities"]:
        for f in entity["fields"]:
            if f["name"] in DEMO_W2_DISTRIBUTIONS:
                dist, lo, hi = DEMO_W2_DISTRIBUTIONS[f["name"]]
                f["distribution"] = dist
                f["min_value"] = lo
                f["max_value"] = hi
    return out


def _fill_values(field_name: str, i: int):
    person = DEMO_PEOPLE[i % len(DEMO_PEOPLE)]
    employer = DEMO_EMPLOYERS[i % len(DEMO_EMPLOYERS)]
    return {
        "EmployeeName": person[0],
        "EmployeeAddress": person[1],
        "EmployerName": employer[0],
        "EmployerAddress": employer[1],
        "EmployerEIN": employer[2],
    }.get(field_name)


class StructuredDemoModel(Model):
    """A scripted Strands model for the structured pipeline's three roles.

    It picks its answer from the structured-output tool the agent offers
    (``FlatInferredSchema`` -> distributions, ``GeneratedSamples`` -> samples) or,
    with no tools, from the free-text fill prompt. Any other request (schema
    revision, the no-distribution LLM bulk path) means the demo no longer matches
    the pipeline, and fails loudly instead of improvising content.
    """

    def __init__(self, script: _DemoScript, role: str = ""):
        self.script = script
        self.role = role
        self.turns = 0

    def update_config(self, **model_config):
        pass

    def get_config(self):
        return {"model_id": DEMO_MODEL_KEY, "role": self.role}

    async def structured_output(self, *args, **kwargs):  # pragma: no cover - unused
        raise NotImplementedError("StructuredDemoModel answers structured output via the tool path")

    @staticmethod
    def _prompt(messages) -> str:
        return "\n".join(
            block["text"] for block in messages[-1].get("content", []) if "text" in block
        )

    def _fill(self, prompt: str) -> str:
        fields_m = re.search(r"^Fields to fill: (\[.*\])$", prompt, re.MULTILINE)
        count_m = re.search(r"Return a JSON list of (\d+) objects", prompt)
        if not (fields_m and count_m):
            raise RuntimeError("StructuredDemoModel: unrecognised free-text fill prompt")
        fields = ast.literal_eval(fields_m.group(1))
        n = int(count_m.group(1))
        with self.script.lock:
            start = self.script.filled
            self.script.filled += n
        return json.dumps([
            {f: _fill_values(f, start + k) for f in fields} for k in range(n)
        ])

    def _next(self, messages, offered: set[str]):
        used = {
            block["toolUse"]["name"]
            for m in messages for block in m.get("content", [])
            if "toolUse" in block
        }
        if offered and offered & used:
            return ("text", "DONE")
        prompt = self._prompt(messages)
        if "FlatInferredSchema" in offered and "distribution specifications" in prompt:
            self.script.count("distribution_inference")
            return ("tool", "FlatInferredSchema", self.script.annotated_schema)
        if "GeneratedSamples" in offered and "Generate 3-5 diverse" in prompt:
            self.script.count("sample_generation")
            return ("tool", "GeneratedSamples", {"data": {"W-2": DEMO_W2_SAMPLES}})
        if not offered and "Fields to fill:" in prompt:
            self.script.count("string_fill")
            return ("text", self._fill(prompt))
        raise RuntimeError(
            f"StructuredDemoModel ({self.role or 'unknown role'}): unscripted request "
            f"(tools offered: {sorted(offered)}); the demo script no longer matches the pipeline."
        )

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs):
        self.turns += 1
        if self.turns > _MAX_TURNS:
            raise RuntimeError(
                f"StructuredDemoModel ({self.role or 'unknown role'}): more than {_MAX_TURNS} turns."
            )
        offered = {spec["name"] for spec in tool_specs or []}
        kind, *rest = self._next(messages, offered)

        yield {"messageStart": {"role": "assistant"}}
        if kind == "tool":
            name, tool_input = rest
            yield {"contentBlockStart": {"start": {"toolUse": {
                "toolUseId": f"demo-structured-{self.role}-{self.turns}", "name": name}}}}
            yield {"contentBlockDelta": {"delta": {"toolUse": {"input": json.dumps(tool_input)}}}}
            yield {"contentBlockStop": {}}
            yield {"messageStop": {"stopReason": "tool_use"}}
        else:
            (text,) = rest
            yield {"contentBlockStart": {"start": {}}}
            yield {"contentBlockDelta": {"delta": {"text": text}}}
            yield {"contentBlockStop": {}}
            yield {"messageStop": {"stopReason": "end_turn"}}
        yield {"metadata": {"usage": dict(_NO_USAGE), "metrics": {"latencyMs": 0}}}


_MeteredStructuredDemoModel = metered(StructuredDemoModel)


def structured_demo_model(script: _DemoScript, role: str = "") -> Model:
    return _MeteredStructuredDemoModel(script, role)


# --- the runner --------------------------------------------------------------

@dataclass
class StructuredDemoResult:
    success: bool
    schema_name: str
    csv_path: str | None
    schema_path: str | None
    row_count: int
    evaluation: dict[str, float]
    model_calls: dict[str, int]
    output_dir: str
    error: str | None = None


def run_structured_demo(output_dir: str = "./demo-output", verbose: bool = True) -> StructuredDemoResult:
    """Run the structured pipeline on the bundled W-2 schema, offline.

    Writes ``structured/w-2.csv`` (``DEMO_STRUCTURED_ROWS`` rows) and
    ``structured/w-2.schema.json`` (the schema with the scripted distributions)
    under ``output_dir``. Raises ``ImportError`` naming the extra when the
    ``[structured]`` dependencies are not installed.
    """
    from seed_data.common.deps import require_structured

    require_structured("the structured part of `seed-data demo`")

    from seed_data.schema.io import from_schema_dir
    from seed_data.stages.base import ModelConfig
    from seed_data.structured import run_structured
    from seed_data.utils import bundled_schemas_dir

    output_dir = os.path.abspath(output_dir)
    structured_dir = os.path.join(output_dir, "structured")
    os.makedirs(structured_dir, exist_ok=True)

    schema = from_schema_dir(os.path.join(bundled_schemas_dir(), DEMO_STRUCTURED_SCHEMA))
    script = _DemoScript(annotated_schema=annotate_schema(schema.model_dump(mode="json")))

    schema_path = os.path.join(structured_dir, "w-2.schema.json")
    with open(schema_path, "w") as f:
        json.dump({"_demo": DEMO_LABEL, **script.annotated_schema}, f, indent=2)

    if verbose:
        print(DEMO_LABEL)
        print(f"Schema:     {DEMO_STRUCTURED_SCHEMA} (structured)   Models: scripted ({DEMO_MODEL_KEY})")
        print(f"Output:     {structured_dir}")
        print("=" * 60)

    models = ModelConfig(**{k: DEMO_MODEL_KEY for k in ModelConfig.model_fields})
    token = _structured_script.set(script)
    try:
        r = run_structured(
            schema, target_count=DEMO_STRUCTURED_ROWS, export_format="csv",
            output_dir=structured_dir, models=models, seed=DEMO_STRUCTURED_SEED,
            verbose=verbose,
        )
    finally:
        _structured_script.reset(token)

    csv_path = r.output_paths[0] if r.output_paths else None
    return StructuredDemoResult(
        success=r.success,
        schema_name=DEMO_STRUCTURED_SCHEMA,
        csv_path=csv_path,
        schema_path=schema_path,
        row_count=sum(r.row_counts.values()),
        evaluation=dict(r.evaluation),
        model_calls=dict(script.calls),
        output_dir=structured_dir,
        error=r.error,
    )
