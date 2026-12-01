"""Pipeline orchestration — wires stages into a graph and runs one document.

This is the thin orchestrator at the heart of the package: it builds a
``StageContext``, assembles a self-contained graph from stage builders (each node
holds its own ctx), invokes it, and returns a typed ``GeneratedDoc``. Batch and
packet generation compose this same graph.
"""
from __future__ import annotations

import json
import os
import uuid

from pydantic import BaseModel, Field
from strands.multiagent import GraphBuilder

from seed_data.utils import load_schema_dir, sha256_file
from seed_data.stages.base import StageContext, ModelConfig, verdict_of, accepted, rejected
from seed_data.stages import data as data_stage
from seed_data.stages import document as doc_stage
from seed_data.common.deps import require_augment
from seed_data.stages import augment_stage


class GeneratedDoc(BaseModel):
    """Typed result of generating one document."""
    success: bool
    doc_id: str
    doctype: str
    pdf_path: str | None = None
    data_json_path: str | None = None
    augmented_path: str | None = None
    verdict: str = "unknown"          # accepted | rejected | error | unknown
    score: int | None = None
    sha256: str | None = None
    size_bytes: int = 0
    execution_order: list[str] = Field(default_factory=list)
    token_usage: dict = Field(default_factory=lambda: {"inputTokens": 0, "outputTokens": 0, "totalTokens": 0})
    error: str | None = None

    @property
    def data(self) -> dict | None:
        """The ground-truth JSON label for this document, loaded lazily.

        This is the paired label eval users want alongside the PDF. Returns None
        if the data file is missing.
        """
        if not self.data_json_path or not os.path.exists(self.data_json_path):
            return None
        with open(self.data_json_path) as f:
            return json.load(f)


def build_context(
    schema_dir: str | None = None,
    output_dir: str = "./output",
    extra: str = "",
    models: ModelConfig | None = None,
    threshold: int = 7,
    renderer: str = "xhtml2pdf",
    critic_samples: bool = True,
    doc_id: str | None = None,
    session=None,
    *,
    resolved: tuple[dict, str, list[str]] | None = None,
) -> StageContext:
    """Assemble the StageContext for one document.

    Provide either ``schema_dir`` (loaded from disk) or a pre-``resolved``
    ``(schema_dict, steering, sample_pdfs)`` triple (e.g. from a ``Schema``).
    """
    if resolved is not None:
        schema, steering, sample_pdfs = resolved
    elif schema_dir is not None:
        schema, steering, sample_pdfs = load_schema_dir(schema_dir)
    else:
        raise ValueError("build_context requires either schema_dir or resolved=...")
    doc_id = doc_id or uuid.uuid4().hex

    pdfs_dir = os.path.join(output_dir, "pdfs")
    data_dir = os.path.join(output_dir, "data")
    scripts_dir = os.path.join(output_dir, "generation_scripts")
    config_dir = os.path.join(output_dir, "config")
    for d in (pdfs_dir, data_dir, scripts_dir, config_dir):
        os.makedirs(d, exist_ok=True)

    script_ext = ".html" if renderer in doc_stage.HTML_RENDERERS else ".py"
    return StageContext(
        schema_dict=schema, steering=steering, sample_pdfs=sample_pdfs, extra=extra,
        output_path=os.path.join(pdfs_dir, f"{doc_id}.pdf"),
        data_json_path=os.path.join(data_dir, f"{doc_id}.json"),
        # The vended write/read/edit tools reject relative paths, so hand the
        # doc agent an absolute one even when output_dir is relative.
        script_path=os.path.abspath(os.path.join(scripts_dir, f"{doc_id}{script_ext}")),
        models=models or ModelConfig(),
        threshold=threshold, renderer=renderer, critic_samples=critic_samples,
        output_dir=output_dir, session=session,
    )


class _EmptyResult:
    """Stand-in with no node results, for a run that produced nothing.

    Lives here rather than in `batch`, which imports from this module — both the
    batch aggregator and the single-document error path need it, and the reverse
    import would be circular.
    """
    results: dict = {}
    execution_order: list = []


_EMPTY_RESULT = _EmptyResult()


def _collect_tokens(result) -> dict:
    """Recursively sum token usage across the graph and sub-graphs."""
    usage = {"inputTokens": 0, "outputTokens": 0, "totalTokens": 0}

    def _walk(res):
        if not hasattr(res, "results"):
            return
        for node_result in res.results.values():
            # Exclusive: `get_agent_results()` already flattens a nested graph's
            # agents, so also recursing counted every nested node twice (a 500-token
            # run reported 800). Recurse only where there is a sub-graph to descend
            # into, and read agent metrics only where there is not.
            nr = getattr(node_result, "result", None)
            if hasattr(nr, "results"):
                _walk(nr)
                continue
            for agent_result in node_result.get_agent_results():
                metrics = getattr(agent_result, "metrics", None)
                acc = getattr(metrics, "accumulated_usage", None) if metrics else None
                if acc:
                    usage["inputTokens"] += acc.get("inputTokens", 0)
                    usage["outputTokens"] += acc.get("outputTokens", 0)

    _walk(result)
    usage["totalTokens"] = usage["inputTokens"] + usage["outputTokens"]
    return usage


# The task string handed to a pipeline graph's entry node.
PIPELINE_TASK = (
    "Generate realistic {doctype} data as JSON and save it using save_json_file. "
    "The doc_generator will use your output to render the PDF."
)


def build_pipeline_graph(
    ctx: StageContext,
    *,
    max_attempts: int = 5,
    timeout: int = 3600,
    node_timeout: int = 600,
    augment: bool = False,
):
    """Build the full single-document pipeline as a self-contained Graph.

    Every node has ``ctx`` baked in, so this graph needs no external
    ``invocation_state`` and can be invoked directly *or* composed as a node
    inside a larger graph (e.g. batch fan-out, where N of these run concurrently).

    data_generator → data_critic → [doc render loop] → (augment stage).

    ``node_timeout`` is a hard per-node cap (via Strands' ``asyncio.wait_for``
    wrapper). Unlike ``set_execution_timeout`` — which is only checked *between*
    node executions and so cannot interrupt a node that has wedged mid-run — this
    fires while a node is stuck. It is the safety net against an infinite hang
    (e.g. a stalled vision/structured-output call, or the augment loop). The
    default (600s) sits well above a legitimately slow node (a full doc render
    loop is typically well under 300s) while bounding any wedge.
    """
    builder = GraphBuilder()
    builder.add_node(data_stage.build_generator(ctx), data_stage.GENERATOR_NAME)
    builder.add_node(data_stage.build_critic(ctx), data_stage.CRITIC_NAME)
    builder.add_node(doc_stage.build_loop(ctx, timeout=timeout), "doc_loop")

    builder.add_edge(data_stage.GENERATOR_NAME, data_stage.CRITIC_NAME)
    builder.add_edge(data_stage.CRITIC_NAME, data_stage.GENERATOR_NAME,
                     condition=rejected(data_stage.CRITIC_NAME))
    builder.add_edge(data_stage.CRITIC_NAME, "doc_loop", condition=accepted(data_stage.CRITIC_NAME))

    if augment:
        require_augment("augmentation (augment=True / --augment)")
        augment_stage.add_to_graph(builder, ctx, after_node="doc_loop")

    aug_budget = 8 if augment else 0
    builder.set_max_node_executions(max_attempts * 2 + 4 + aug_budget)
    builder.set_execution_timeout(timeout)
    if node_timeout:
        builder.set_node_timeout(node_timeout)
    builder.reset_on_revisit(True)
    builder.set_entry_point(data_stage.GENERATOR_NAME)
    return builder.build()


def generate(
    schema_dir: str | None = None,
    output_dir: str = "./output",
    extra: str = "",
    models: ModelConfig | None = None,
    threshold: int = 7,
    max_attempts: int = 5,
    timeout: int = 3600,
    renderer: str = "xhtml2pdf",
    critic_samples: bool = True,
    augment: bool = False,
    verbose: bool = True,
    session=None,
    *,
    resolved: tuple[dict, str, list[str]] | None = None,
) -> GeneratedDoc:
    """Generate one document through the staged pipeline.

    data_generator → data_critic → [doc render loop] → (augment stage) → done.

    Provide either ``schema_dir`` or a pre-``resolved`` schema triple.
    """
    ctx = build_context(
        schema_dir=schema_dir, output_dir=output_dir, extra=extra,
        models=models, threshold=threshold, renderer=renderer,
        critic_samples=critic_samples, resolved=resolved, session=session,
    )
    doc_id = os.path.splitext(os.path.basename(ctx.output_path))[0]

    # `node_timeout=timeout`: the per-node cap exists to unwedge a stuck node,
    # but left at its 600s default it silently overrode the user's --timeout —
    # the whole doc render loop lives inside ONE node (`doc_loop`), so three
    # legitimate 3-minute generate->render->critique cycles blew the cap and the
    # run failed despite `--timeout 7200`. The user's timeout is the bound they
    # asked for; a wedged node still dies, just at that bound.
    graph = build_pipeline_graph(
        ctx, max_attempts=max_attempts, timeout=timeout, augment=augment,
        node_timeout=timeout,
    )

    if verbose:
        print(f"Doctype:    {ctx.doctype}")
        print(f"Output:     {ctx.output_path}")
        print(f"Models:     data={ctx.models.data}  doc={ctx.models.doc}  critic={ctx.models.critic}")
        if augment:
            print(f"Augment:    enabled (model={ctx.models.aug})")
        print(f"Threshold:  {ctx.threshold}/10   Renderer: {ctx.renderer}")
        print("=" * 60)

    # --- Execute. The graph is self-contained: ctx is baked into its nodes,
    # so no invocation_state is needed and the graph is safe to fan out. ---
    try:
        result = graph(PIPELINE_TASK.format(doctype=ctx.doctype))
    except Exception as e:
        # A raise here does not mean nothing was produced: the graph may have
        # rendered and accepted the PDF and then failed in a later node (augment,
        # say). Returning `success=False, pdf_path=None` unconditionally threw away
        # finished, paid-for work that is sitting on disk. `result_from` reads the
        # filesystem, so let it report what actually exists and only synthesize a
        # failure when there is genuinely no document.
        if os.path.exists(ctx.output_path):
            doc = result_from(ctx, _EMPTY_RESULT, augment=augment)
            # `success=False`, even though the PDF exists and `pdf_path` is reported.
            # The run did not complete, and every CLI success branch prints the paths
            # without ever printing `error` and exits 0 — so leaving `success=True`
            # here reported a crashed run as a clean one. Keeping `pdf_path` populated
            # means the finished work is still discoverable; `success` answers "did
            # this run do what it was asked", which it did not.
            return doc.model_copy(update={
                "success": False,
                "verdict": "error",
                "error": (
                    f"Pipeline raised after the document was produced: {e}. "
                    f"The PDF at {ctx.output_path} is complete and usable; "
                    "token usage is unavailable because the graph did not return."
                ),
            })
        return GeneratedDoc(
            success=False, doc_id=doc_id, doctype=ctx.doctype,
            data_json_path=ctx.data_json_path, verdict="error", error=str(e),
        )

    return result_from(ctx, result, augment=augment)


def result_from(ctx: StageContext, result, *, augment: bool = False) -> GeneratedDoc:
    """Build a typed GeneratedDoc from a pipeline graph's result + its context.

    Shared by single-document runs and by the batch aggregator (which passes each
    worker's own sub-result). ``result`` is a Strands GraphResult/MultiAgentResult
    whose ``.results`` contains the pipeline's nodes (``doc_loop`` / ``doc_critic``).
    """
    doc_id = os.path.splitext(os.path.basename(ctx.output_path))[0]
    tokens = _collect_tokens(result)
    execution_order = [n.node_id for n in getattr(result, "execution_order", [])]

    if os.path.exists(ctx.output_path):
        v = verdict_of(result, "doc_loop") or verdict_of(result, doc_stage.CRITIC_NAME)
        aug_path = augment_stage._aug_output_path(ctx)
        return GeneratedDoc(
            success=True, doc_id=doc_id, doctype=ctx.doctype,
            pdf_path=ctx.output_path, data_json_path=ctx.data_json_path,
            augmented_path=aug_path if augment and os.path.exists(aug_path) else None,
            verdict="accepted" if (v and v.accepted) else ("rejected" if v else "unknown"),
            score=v.score if v else None,
            sha256=sha256_file(ctx.output_path),
            size_bytes=os.path.getsize(ctx.output_path),
            execution_order=execution_order, token_usage=tokens,
        )

    # Name the stage that stopped, when one left a verdict. A critic that could not
    # judge (guardrail refusal -> retryable=False) halts the graph before the doc
    # stage, so "PDF was not created" is true but says nothing about why; its summary
    # is the only record of the real cause.
    #
    # "doc_loop", not `doc_stage.CRITIC_NAME`, for the same reason the success path
    # above prefers it: `doc_critic` is a node of the *nested* loop graph, so it is
    # never a key of the top-level result and looking it up here always missed —
    # falling through to the accepted data verdict, which then failed the
    # `not accepted` test and enriched nothing.
    halted = (verdict_of(result, "doc_loop")
              or verdict_of(result, data_stage.CRITIC_NAME))
    error = "PDF was not created"
    if halted is not None and not halted.accepted and halted.summary:
        error = f"{error}: {halted.summary}"

    return GeneratedDoc(
        success=False, doc_id=doc_id, doctype=ctx.doctype,
        data_json_path=ctx.data_json_path, verdict="error",
        execution_order=execution_order, token_usage=tokens,
        error=error,
    )
