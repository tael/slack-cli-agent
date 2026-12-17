"""WORKFLOW.md loader and validator, request-header rendering, resume-turn rules.

Front matter of `workflows/<id>/WORKFLOW.md`:

    id            must equal the directory name
    description   when to use and when not, with example utterances (one line). Input of the semantic
                  classifier, so it must differ by meaning, not by utterance length
    capabilities  capability names; a name missing from the source registry rejects the workflow
    model         optional
    effort        optional. low|medium|high|xhigh|max
    verify        off | standard | strict (completion review strength)

This module is not wired into the pipeline. Wiring is a separate change, made once
`RuntimeSettings.workflows_enabled` is on.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .common import (
    RegistryError,
    Rejection,
    check_capability_names,
    check_keys,
    check_name,
    reject_secret,
    require_list,
    require_text,
    scan_directory,
)
from .frontmatter import parse_document
from .sources import load_sources

WORKFLOW_FILE = "WORKFLOW.md"
EFFORTS = ("low", "medium", "high", "xhigh", "max")
VERIFY_LEVELS = ("off", "standard", "strict")
_KEYS = frozenset({"id", "description", "capabilities", "model", "effort", "verify"})
_SUMMARY_LIMIT = 120


class WorkflowError(RegistryError):
    pass


@dataclass(frozen=True)
class Workflow:
    id: str
    description: str
    capabilities: tuple[str, ...]
    model: str
    effort: str
    verify: str
    body: str
    path: Path


def parse_workflow(text: str, dir_name: str, path: Path, known_capabilities: frozenset[str]) -> Workflow:
    try:
        reject_secret(text)
        meta, body = parse_document(text)
        check_keys(meta, _KEYS)
        wid = require_text(meta, "id")
        check_name(wid, dir_name, "id")
        caps = require_list(meta, "capabilities")
        check_capability_names(caps)
        unknown = [c for c in caps if c not in known_capabilities]
        if unknown:
            raise WorkflowError(f"레지스트리에 없는 능력: {', '.join(unknown)}")
        effort = require_text(meta, "effort", required=False)
        if effort and effort not in EFFORTS:
            raise WorkflowError(f"effort 는 {'|'.join(EFFORTS)} 중 하나여야 한다: {effort!r}")
        verify = require_text(meta, "verify")
        if verify not in VERIFY_LEVELS:
            raise WorkflowError(f"verify 는 {'|'.join(VERIFY_LEVELS)} 중 하나여야 한다: {verify!r}")
        if not body.strip():
            raise WorkflowError("본문이 비어 있다. 조회 순서·완료 조건·금지 사항을 적는다")
        return Workflow(
            id=wid,
            description=require_text(meta, "description"),
            capabilities=caps,
            model=require_text(meta, "model", required=False),
            effort=effort,
            verify=verify,
            body=body,
            path=path,
        )
    except WorkflowError:
        raise
    except RegistryError as exc:
        raise WorkflowError(str(exc)) from exc


@dataclass(frozen=True)
class WorkflowRegistry:
    """Load result. enabled=False means the whole workflow feature is off and reason says why.

    The caller raises alerts; this object only returns values.
    """

    enabled: bool
    reason: str
    workflows: Mapping[str, Workflow]
    rejected: tuple[Rejection, ...]
    #: Capabilities no enabled source provides: registered but unusable now.
    _unavailable: frozenset[str] = frozenset()

    def unavailable_capabilities(self, workflow_id: str) -> tuple[str, ...]:
        wf = self.workflows.get(workflow_id)
        if wf is None:
            return ()
        return tuple(c for c in wf.capabilities if c in self._unavailable)


def _disabled(reason: str) -> WorkflowRegistry:
    return WorkflowRegistry(False, reason, {}, ())


def load_workflows(workflows_root: Path, sources_root: Path) -> WorkflowRegistry:
    loaded = load_sources(sources_root)
    if loaded.error:
        return _disabled(f"소스 레지스트리 오류: {loaded.error}")
    known = frozenset(c for s in loaded.sources for c in s.capabilities)
    live = frozenset(c for s in loaded.sources if s.enabled for c in s.capabilities)

    def parse(text: str, dir_name: str, path: Path) -> Workflow:
        return parse_workflow(text, dir_name, path, known)

    items, rejected, error = scan_directory(workflows_root, WORKFLOW_FILE, parse)
    if error:
        return _disabled(f"workflows 디렉터리 오류: {error}")
    return WorkflowRegistry(True, "", {w.id: w for w in items}, tuple(rejected), known - live)


def classification_candidates(registry: WorkflowRegistry) -> dict[str, str]:
    """Candidates for the planning call (guard/plan_start) to classify: `{id: description}`.

    A disabled registry gives an empty dict, and an empty dict means no classification.
    """
    if not registry.enabled:
        return {}
    return {w.id: " ".join(w.description.split()) for w in registry.workflows.values()}


def render_workflow_block(workflow: Workflow) -> str:
    """Block attached whole to the request header (prompt/request_header.render_request_header).

    Holds only id, one-line summary, capabilities and body path; the model opens the body with Read.
    It goes in the request header, not the system instruction, because claude --resume drops
    --append-system-prompt (session/manager.py). Pure function.
    """
    summary = " ".join(workflow.description.split())
    if len(summary) > _SUMMARY_LIMIT:
        summary = summary[: _SUMMARY_LIMIT - 1] + "…"
    caps = ", ".join(workflow.capabilities) or "없음"
    return "\n".join(
        [
            f"[workflow] {workflow.id}",
            summary,
            f"능력: {caps}",
            f"본문: {workflow.path} (필요하면 Read 로 연다)",
        ]
    )


@dataclass(frozen=True)
class ResumeDecision:
    workflow_id: str
    capabilities: tuple[str, ...]
    widened: bool


def resume_decision(registry: WorkflowRegistry, *, opened: str, routed: str) -> ResumeDecision | None:
    """Workflow and capabilities for a resumed turn. The rule is "widen only".

    opened is the workflow id of the turn that opened the session, routed the id the router chose this turn
    (both may be ""). None means no workflow applies (feature off, or both ids unknown).

    - routed capabilities a subset of opened ones: keep the opened workflow
    - otherwise widen to the union of capabilities and take this turn's routed id
    - never narrow

    Widening, not keeping the opened workflow, because a tool referenced by earlier tool calls in the
    transcript must not vanish from the allow list mid-session (same reason as core/mcp_routing.py),
    and a short follow-up can be routed to a different workflow each turn.
    Cost: a widened session never shrinks, which weakens least privilege until the session TTL ends.
    Model and effort are not handled here.
    """
    if not registry.enabled:
        return None
    opened_wf = registry.workflows.get(opened) if opened else None
    routed_wf = registry.workflows.get(routed) if routed else None
    if opened_wf is None and routed_wf is None:
        return None
    if opened_wf is None or routed_wf is None:
        only = opened_wf or routed_wf
        assert only is not None
        return ResumeDecision(only.id, only.capabilities, False)
    if set(routed_wf.capabilities) <= set(opened_wf.capabilities):
        return ResumeDecision(opened_wf.id, opened_wf.capabilities, False)
    extra = tuple(c for c in routed_wf.capabilities if c not in opened_wf.capabilities)
    return ResumeDecision(routed_wf.id, (*opened_wf.capabilities, *extra), True)
