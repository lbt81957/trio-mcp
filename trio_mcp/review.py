"""Assemble read-only review inputs and parse final verdicts."""

from __future__ import annotations

import re
import uuid
from pathlib import Path

from trio_mcp.config import Peer, load_settings, resolve_route, validate_peer_model
from trio_mcp.delivery import capture_git_diff, comparison_base, diff_excerpt as bound_diff, needs_worktree_prep
from trio_mcp.store import IN_PROGRESS, ConversationRecord, TrioStore, utc_now_iso
from trio_mcp.workspace import find_git_root, review_files

REVIEW_INSTRUCTION = "Line 1 of your FINAL message MUST be exactly PASS or REVISE."
_REVIEW_LIMIT = 64_000


def parse_review_verdict(text: str) -> str:
    lines = text.splitlines()
    first = next((line for line in lines if line.strip()), "")
    match = re.match(r"^\s*\**(PASS|REVISE)\**\b", first)
    if match:
        return match.group(1)
    for line in lines:
        match = re.fullmatch(r"\s*Verdict:\s*\**(PASS|REVISE)\**\s*", line)
        if match:
            return match.group(1)
    return "UNKNOWN"


def _review_target(store: TrioStore, conv_id: str) -> ConversationRecord:
    """Validate the dispatch before reading any diff, including in mixed requests."""
    target = store.get_conversation(conv_id)
    if target.mode != "dispatch":
        raise ValueError(f"Review target {conv_id} must be a dispatch worker.")
    if target.status in IN_PROGRESS:
        raise RuntimeError(f"Worker {conv_id} is {target.status}. Review its changes after it finishes.")
    cwd = Path(target.worktree_path or target.cwd)
    if target.cleaned or not cwd.is_dir():
        raise RuntimeError(f"Worker directory for {conv_id} is missing or cleaned up.")
    resolved = cwd.resolve()
    if target.worktree_path:
        if resolved == store.repo_root or find_git_root(cwd) != resolved:
            raise RuntimeError(f"Worktree for {conv_id} is no longer a Git root separate from the checkout.")
    elif needs_worktree_prep(target) or target.snapshot_sha or target.branch_name or resolved != store.repo_root:
        # An interrupted worktree launch can still have the caller's checkout as cwd.
        raise RuntimeError(f"Worker {conv_id} has no prepared worktree.")
    if any(active.mode == "dispatch" and not needs_worktree_prep(active) for active in store.active_runs_at(str(cwd))):
        raise RuntimeError(f"Another worker is still editing the directory for {conv_id}.")
    return target


def prepare_review(
    store: TrioStore,
    *,
    peer: Peer | None = None,
    to: str | None = None,
    target_conv_id: str | None = None,
    review: list[str] | None = None,
    focus: str | None = None,
    effort: str | None = None,
    model: str | None = None,
    timeout_sec: int | None = None,
    files: list[str] | None = None,
    baseline_dir: str | Path | None = None,
) -> tuple[ConversationRecord, str | None]:
    """Build a fresh review conversation and its supplied diff or file inputs."""
    cfg = resolve_route(load_settings(store.repo_root), "review", "review", peer=peer, to=to)
    validate_peer_model(peer, model)
    eff_effort = effort if effort is not None else cfg.effort
    eff_model = model if model is not None else cfg.model
    eff_timeout = timeout_sec if timeout_sec is not None else cfg.timeout_sec

    review_root = store.repo_root
    base_sha = None
    target_conv = None
    if review is None and target_conv_id:
        target_conv = _review_target(store, target_conv_id)
        review_root = Path(target_conv.worktree_path or target_conv.cwd)
        base_sha = comparison_base(target_conv)

    store.init_workspace()
    if review == []:
        diff_stat, diff_excerpt = capture_git_diff(review_root)
    elif review is not None:
        targets, paths = [], []
        for entry in dict.fromkeys(review):
            try:
                targets.append(_review_target(store, entry))
            except KeyError:
                paths.append(entry)
        if len(targets) == 1 and not paths:
            target = targets[0]
            review_root = Path(target.worktree_path or target.cwd)
            base_sha = comparison_base(target)
            diff_stat, diff_excerpt = _review_target_diff(target)
        else:
            sections = [(conv.conv_id, *_review_target_diff(conv)) for conv in targets]
            if paths:
                sections.append(("Repository files", *review_files(review_root, paths, None, limit=_REVIEW_LIMIT)))
            diff_stat = "\n\n".join(f"{label}\n{stat}" for label, stat, _ in sections if stat)
            diff_excerpt = "\n\n".join(f"{label}\n{diff}" for label, _, diff in sections if diff)
    elif files is not None:
        if not files:
            raise ValueError("files must contain at least one review path.")
        baseline = (store.repo_root / baseline_dir).resolve() if baseline_dir is not None else None
        if baseline is not None and not baseline.is_dir():
            raise ValueError(f"Review baseline directory does not exist: {baseline}")
        diff_stat, diff_excerpt = review_files(review_root, files, baseline, limit=_REVIEW_LIMIT)
    else:
        if baseline_dir is not None:
            raise ValueError("baseline_dir requires files.")
        diff_stat, diff_excerpt = (
            _review_target_diff(target_conv) if target_conv else capture_git_diff(review_root)
        )
    diff_stat = bound_diff(diff_stat)
    diff_excerpt = bound_diff(diff_excerpt, limit=_REVIEW_LIMIT)
    conv_id = f"rev_{uuid.uuid4().hex[:8]}"
    now = utc_now_iso()
    conv = ConversationRecord(
        conv_id=conv_id,
        peer=peer,
        harness=cfg.harness,
        role=cfg.role,
        mode="review",
        cwd=str(review_root),
        effort=eff_effort,
        model=eff_model,
        timeout_sec=eff_timeout,
        base_sha=base_sha,
        diff_stat=diff_stat,
        diff_excerpt=diff_excerpt,
        created_at=now,
        updated_at=now,
    )

    if not diff_stat.strip() and not diff_excerpt.strip():
        conv.verdict = "UNKNOWN"
        conv.last_summary = conv.last_response = "No changes detected relative to the review base."
        return conv, None

    focus_block = f"\nExtra focus requested by user:\n{focus.strip()}\n" if focus and focus.strip() else ""
    review_context = f"Review only the supplied changes and files:\n{diff_stat}\n\n{diff_excerpt}"
    prompt = (
        "You are an independent read-only code reviewer with zero prior conversation context.\n"
        "Severity calibration:\n"
        "- Return PASS unless there is a concrete bug, logic regression, security/data-loss risk, or broken test/contract.\n"
        "- Do NOT reject for style nits, theoretical edge cases unlikely in practice, or unrequested refactors.\n"
        "- Line 1 of your FINAL message MUST be exactly PASS or REVISE. Follow by concise bullet points with file/line evidence.\n"
        f"{focus_block}\n"
        f"{review_context}"
    )

    conv.original_prompt = prompt
    return conv, prompt


def _review_target_diff(conv: ConversationRecord) -> tuple[str, str]:
    cwd = Path(conv.worktree_path or conv.cwd)
    return capture_git_diff(cwd, comparison_base(conv))
