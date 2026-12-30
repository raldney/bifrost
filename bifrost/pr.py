# pyright: reportPrivateUsage=false
"""Pull-request integration for an APPROVED phase (`bifrost pr open|sync|mark-merged`).

For repositories with `[merge] strategy = "pr"` in `.bifrost/config.toml`:
- `open_pr`: verifies branch HEAD == approved review `head_sha`, runs `[merge].checks`, pushes the
  phase branch to `origin`, opens (or reuses) a GitHub PR via `gh`, stores `pr_url` and `pr_sha`
  (moving the phase to `PR_OPEN`), and runs `[merge].after` hooks with `BIFROST_PR_URL`.
- `sync_prs`: inspects every `PR_OPEN` phase via `gh pr view` and marks merged PRs (including
  squash and rebase merges) as `MERGED`.
- `mark_pr_merged`: manual fallback to mark a `PR_OPEN` (or `APPROVED`) phase as `MERGED` when a
  PR was squash/rebase-merged without `gh`.
"""

import json
import os
import sqlite3
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from bifrost import core, env, merge, signals
from bifrost.config import Config
from bifrost.errors import BifrostError

GH_TIMEOUT_S = 120


def _run_gh(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["gh", *args],
            cwd=repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=GH_TIMEOUT_S,
        )
    except FileNotFoundError as e:
        raise BifrostError(
            "`gh` CLI not found in PATH; install GitHub CLI (https://cli.github.com) or use "
            "`bifrost pr mark-merged`",
            code="GH_NOT_FOUND",
        ) from e
    except subprocess.TimeoutExpired as e:
        raise BifrostError(
            f"`gh {' '.join(args)}` timed out after {GH_TIMEOUT_S}s", code="GH_TIMEOUT"
        ) from e


def _push_branch(repo: Path, branch: str) -> None:
    error = ""
    for _ in range(merge.PUSH_ATTEMPTS):
        p = core._git(repo, "push", "-u", "-q", "origin", branch, check=False)
        if p.returncode == 0:
            return
        error = (p.stderr or p.stdout).strip()
    raise BifrostError(
        f"push of branch {branch!r} failed {merge.PUSH_ATTEMPTS} times: {error}",
        code="PR_PUSH_FAILED",
    )


def _find_open_pr(repo: Path, branch: str) -> str | None:
    r = _run_gh(repo, "pr", "list", "--head", branch, "--state", "open", "--json", "url")
    if r.returncode != 0:
        return None
    try:
        items = json.loads(r.stdout or "[]")
    except json.JSONDecodeError:
        return None
    if isinstance(items, list) and items and isinstance(items[0], dict):
        first = cast(dict[str, Any], items[0])
        if first.get("url"):
            return str(first["url"])
    return None


def _default_body(f: sqlite3.Row, r: sqlite3.Row) -> str:
    parts = [
        f"Phase `{f['id']}` — {f['title']}",
        "",
        "## Summary",
        str(r["summary"]),
        "",
        "## Tests",
        str(r["tests"]),
        "",
        f"_Approved in bifrost review #{r['id']} (`{str(r['head_sha'])[:8]}`)._",
    ]
    return "\n".join(parts)


def _create_pr(repo: Path, *, base: str, branch: str, title: str, body: str, draft: bool) -> str:
    args = ["pr", "create", "--base", base, "--head", branch, "--title", title, "--body", body]
    if draft:
        args.append("--draft")
    r = _run_gh(repo, *args)
    if r.returncode != 0:
        detail = (r.stderr or r.stdout).strip()
        raise BifrostError(f"gh pr create failed: {detail}", code="PR_CREATE_FAILED")
    lines = [line.strip() for line in r.stdout.splitlines() if line.strip()]
    if not lines:
        raise BifrostError("gh pr create succeeded but returned no PR URL", code="PR_CREATE_FAILED")
    return lines[-1]


def open_pr(
    con: sqlite3.Connection,
    repo: Path,
    cfg: Config,
    phase_id: str,
    *,
    title: str = "",
    body: str = "",
    draft: bool | None = None,
) -> dict[str, Any]:
    f, r = merge.prepare(con, repo, phase_id)
    base, sha, branch = core.pr_base(con, f), r["head_sha"], f["branch"]
    # by the rules of the phase's base, even for a PR stacked on another branch
    core._update_base(repo, f["base_branch"])
    gate, _ = merge._gate(cfg, repo, f["base_branch"])
    with signals.unwinding():
        merge._checks(repo, gate, branch)
    _push_branch(repo, branch)
    pr_url = _find_open_pr(repo, branch)
    created = pr_url is None
    if pr_url is None:
        pr_title = title.strip() or f"{f['phase']}: {f['title']}"
        pr_body = body.strip() or _default_body(f, r)
        use_draft = cfg.merge.pr_draft if draft is None else draft
        pr_url = _create_pr(
            repo, base=base, branch=branch, title=pr_title, body=pr_body, draft=use_draft
        )
    with core.transaction(con):
        con.execute("UPDATE phases SET pr_url=?, pr_sha=? WHERE id=?", (pr_url, sha, phase_id))
        core._event(
            con,
            "pr_opened",
            "owner",
            phase_id,
            core._now(None),
            review=r["id"],
            pr_url=pr_url,
            sha=sha,
            reused=not created,
        )
    hook_env = {
        **os.environ,
        **env.both("BIFROST_PHASE", phase_id),
        "BIFROST_BRANCH": branch,
        "BIFROST_BASE_BRANCH": base,
        "BIFROST_REVIEW": str(r["id"]),
        "BIFROST_PR_URL": pr_url,
    }
    for cmd in gate.merge.after:
        res = merge._run_command(cmd, repo, hook_env)
        if res.returncode != 0:
            raise merge._failure("PR_HOOK_FAILED", cmd, res, repo)
    return {
        "phase": phase_id,
        "review": r["id"],
        "pr": "ok",
        "pr_url": pr_url,
        "sha": sha,
        "reused": not created,
    }


def _close_as_merged(
    con: sqlite3.Connection,
    phase_id: str,
    sha: str,
    *,
    via: str,
    merged_at: float | None,
    pr_url: str | None = None,
) -> int | None:
    r = con.execute(
        "SELECT id FROM reviews WHERE phase_id=? AND verdict='approved' ORDER BY id DESC LIMIT 1",
        (phase_id,),
    ).fetchone()
    review_id = int(r["id"]) if r is not None else None
    with core.transaction(con):
        core.set_merged(con, phase_id, sha, via=via, merged_at=merged_at, agent="owner")
        if review_id is not None:
            con.execute("UPDATE reviews SET verdict='merged', acked=0 WHERE id=?", (review_id,))
        extra: dict[str, Any] = {"verdict": "merged", "via": via}
        if review_id is not None:
            extra["review"] = review_id
        if pr_url:
            extra["pr_url"] = pr_url
        core._event(con, "review_decided", "owner", phase_id, core._now(None), **extra)
    return review_id


def _timestamp(iso: object) -> float | None:
    """`mergedAt` as epoch seconds; None when `gh` did not say."""
    try:
        return datetime.fromisoformat(str(iso)).timestamp()
    except ValueError:
        return None


def sync_prs(con: sqlite3.Connection, repo: Path) -> dict[str, Any]:
    """Checks every open PR registered in the database via `gh pr view` and marks merged PRs as
    MERGED (supporting merge commits, squash merges and rebase merges). A PR merged into another
    branch than the phase's base (the parent's, for a stacked phase) has not reached the base: it
    is listed in `merged_elsewhere` and nothing is recorded."""
    rows = con.execute(
        "SELECT * FROM phases"
        " WHERE pr_url IS NOT NULL AND merged_sha IS NULL AND dropped_at IS NULL ORDER BY id"
    ).fetchall()
    merged: list[dict[str, Any]] = []
    still_open: list[str] = []
    closed: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    elsewhere: list[dict[str, str]] = []
    for row in rows:
        phase_id, pr_url = row["id"], row["pr_url"]
        res = _run_gh(
            repo, "pr", "view", pr_url, "--json", "state,mergeCommit,baseRefName,mergedAt"
        )
        if res.returncode != 0:
            errors.append({"phase": phase_id, "error": (res.stderr or res.stdout).strip()})
            continue
        try:
            payload = json.loads(res.stdout or "{}")
        except json.JSONDecodeError as e:
            errors.append({"phase": phase_id, "error": f"invalid JSON from gh: {e}"})
            continue
        state = str(payload.get("state", "")).upper()
        target = str(payload.get("baseRefName") or "")
        parent = core.live_parent(con, row)
        if (
            state == "MERGED"
            and target
            and (target != row["base_branch"] or (parent and target == parent["branch"]))
        ):
            elsewhere.append({"phase": phase_id, "pr_url": pr_url, "base": target})
        elif state == "MERGED":
            raw_commit = payload.get("mergeCommit")
            merge_commit = cast(dict[str, Any], raw_commit) if isinstance(raw_commit, dict) else {}
            sha = str(merge_commit.get("oid") or row["pr_sha"] or "").strip()
            if not sha:
                errors.append({"phase": phase_id, "error": "PR merged but no commit SHA available"})
                continue
            merged_at = _timestamp(payload.get("mergedAt"))
            _close_as_merged(con, phase_id, sha, via="pr_sync", merged_at=merged_at, pr_url=pr_url)
            merged.append({"phase": phase_id, "pr_url": pr_url, "sha": sha})
        elif state == "CLOSED":
            closed.append({"phase": phase_id, "pr_url": pr_url})
        else:
            still_open.append(phase_id)
    return {
        "checked": len(rows),
        "merged": merged,
        "open": still_open,
        "closed": closed,
        "errors": errors,
        "merged_elsewhere": elsewhere,
    }


def mark_pr_merged(
    con: sqlite3.Connection, repo: Path, phase_id: str, *, sha: str = ""
) -> dict[str, Any]:
    """Manual fallback when a PR was squash/rebase-merged without `gh pr sync`. The commit must
    exist here; it need not be in the base, where a squash leaves another one."""
    f = core._phase(con, phase_id)
    st = core.phase_status(con, phase_id)
    if st not in ("PR_OPEN", "APPROVED"):
        raise BifrostError(
            f"phase '{phase_id}' is {st}; only PR_OPEN or APPROVED can be marked merged",
            code="PHASE_STATUS_INVALID",
        )
    chosen_sha = sha.strip() or (f["pr_sha"] or "")
    if not chosen_sha:
        r = con.execute(
            "SELECT head_sha FROM reviews WHERE phase_id=? AND verdict='approved'"
            " ORDER BY id DESC LIMIT 1",
            (phase_id,),
        ).fetchone()
        chosen_sha = str(r["head_sha"]) if r is not None else ""
    if not chosen_sha:
        raise BifrostError(
            f"phase '{phase_id}' has no approved SHA; pass --sha", code="MERGE_SHA_REQUIRED"
        )
    core._update_base(repo, f["base_branch"])  # a failure is fine: the commit may be here already
    found = core._git(
        repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{chosen_sha}^{{commit}}",
        check=False,
    )  # fmt: skip
    if found.returncode != 0:
        raise BifrostError(
            f"{chosen_sha} is not a commit of {repo}; pass the merge commit with --sha",
            code="MERGE_SHA_UNKNOWN",
        )
    chosen_sha = found.stdout.strip()
    merged_at = core.merge_date(con, repo, f, chosen_sha)
    review_id = _close_as_merged(
        con, phase_id, chosen_sha, via="pr_manual", merged_at=merged_at, pr_url=f["pr_url"]
    )
    return {
        "phase": phase_id,
        "review": review_id,
        "merge": "ok",
        "sha": chosen_sha,
        "pr_url": f["pr_url"],
    }
