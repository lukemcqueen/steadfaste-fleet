"""Prepare bounded Git review requests and check exact verdicts."""
from __future__ import annotations

import hashlib
import json
import os
import selectors
import subprocess
import time


class ReviewPatchTooLarge(ValueError):
    pass


def review_entry_size_error(path, limit, *, entry_bytes=None):
    measured = f" ({entry_bytes} bytes)" if entry_bytes is not None else ""
    return ReviewPatchTooLarge(f"The review entry for {path!r} exceeds the individual file limit "
                      f"of {limit} bytes{measured}. Reduce the replacement patch "
                      "or revert unrelated changes to the target branch, then rerun focused tests.")


def read_git_patch(repo, args, deadline: float, max_bytes: int) -> str:
    """Return complete text or refuse, with the same deadline for read and exit."""
    deadline = min(deadline, time.monotonic() + 15)
    argv = ["git", "-C", str(repo), "--no-replace-objects", *args]
    env = {**os.environ, "LC_ALL": "C"}
    # Git allows the legacy option to override the requested context length.
    env.pop("GIT_DIFF_OPTS", None)

    def time_left():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(argv, 15)
        return remaining

    output = bytearray()
    with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env) as proc:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    if not selector.select(time_left()):
                        raise subprocess.TimeoutExpired(argv, 15)
                    chunk = os.read(proc.stdout.fileno(), min(8192, max_bytes + 1 - len(output)))
                    if not chunk:
                        break
                    output.extend(chunk)
                    if len(output) > max_bytes:
                        raise ReviewPatchTooLarge()
            if proc.wait(timeout=time_left()) != 0:
                raise subprocess.CalledProcessError(proc.returncode, argv)
        finally:
            if proc.poll() is None:
                proc.kill()
    return output.decode("utf-8")



def unwritten_groups(context, fallback=()):
    if not context:
        return {tuple(sorted(fallback))}
    if isinstance(context[0], str):
        return {tuple(sorted(context))}
    return {tuple(sorted(group)) for group in context}


def unwritten_versions(marker):
    """Recover every exact blocked version, including lock records from older Fleet releases."""
    versions = {path: dict(entries) for path, entries in marker.get("unrecorded_history", {}).items()}
    contexts = marker.get("unrecorded_context") or {}
    for path, blob in (marker.get("unrecorded_blobs") or {}).items():
        versions.setdefault(path, {})[blob] = contexts.get(path, [])
    return versions


def _write_unwritten_versions(marker, versions):
    blobs, contexts, history = {}, {}, {}
    for path, entries in versions.items():
        if not entries:
            continue
        latest = next(reversed(entries))
        blobs[path], contexts[path] = latest, entries[latest]
        if len(entries) > 1:
            history[path] = {blob: scope for blob, scope in entries.items() if blob != latest}
    if blobs:
        marker.update(unrecorded_blobs=blobs, unrecorded_context=contexts)
    else:
        marker.pop("unrecorded_blobs", None)
        marker.pop("unrecorded_context", None)
    if history:
        marker["unrecorded_history"] = history
    else:
        marker.pop("unrecorded_history", None)


def remember_unwritten_blockers(marker, previous, blobs, contexts):
    versions = unwritten_versions(previous)
    for path, blob in (blobs or {}).items():
        entries = versions.setdefault(path, {})
        saved = entries.pop(blob, None)
        scope = (contexts or {}).get(path)
        if not scope or saved == []:
            entries[blob] = []
            continue
        groups = unwritten_groups(scope)
        if saved:
            groups.update(unwritten_groups(saved))
        entries[blob] = [list(group) for group in sorted(groups)]
    _write_unwritten_versions(marker, versions)


def retire_unwritten_group(marker, group, live):
    versions = unwritten_versions(marker)
    for path, (blob, groups) in live.items():
        if group not in groups or blob not in versions.get(path, {}):
            continue
        remaining = groups - {group}
        if remaining:
            versions[path][blob] = [list(scope) for scope in sorted(remaining)]
        else:
            versions[path].pop(blob)
    _write_unwritten_versions(marker, versions)


def pack_review_entries(metadata, candidates, max_files, max_bytes, required_paths):
    """Keep exact entries whole and reject original groups that exceed a request."""
    files, oversized = [], []
    envelope_size = len(json.dumps({**metadata, "files": []}, ensure_ascii=False).encode())
    if required_paths:
        sizes = {entry["path"]: size for entry, size in candidates}
        if len(required_paths) > max_files:
            return [], [f"The original blocking review requires {len(required_paths)} paths, "
                        f"over the {max_files}-path limit. Reduce the range by reverting unrelated "
                        "changes in the original group to the target branch, then rerun focused tests."]
        missing = sorted(required_paths - sizes.keys())
        if missing:
            return [], ["The original blocking review lacks required paths: " + ", ".join(missing)]
        required_bytes = envelope_size + sum(sizes[path] for path in required_paths)
        if required_bytes > max_bytes:
            return [], [f"The original blocking review requires {required_bytes} bytes together, "
                        f"over the {max_bytes}-byte batch limit. Reduce the replacement "
                        "patches or revert unrelated changes in the original group to the target branch, "
                        "then rerun focused tests and retry the complete group."]
        candidates = sorted(candidates, key=lambda item: item[0]["path"] not in required_paths)
    material_bytes = envelope_size
    for entry, size in candidates:
        if envelope_size + size > max_bytes:
            oversized.append(f"The review entry for {entry['path']!r} cannot fit in the batch.")
            continue
        if len(files) >= max_files or material_bytes + size > max_bytes:
            break
        material_bytes += size
        files.append(entry)
    return sorted(files, key=lambda file: file["path"]), oversized


def valid_review_findings(findings) -> bool:
    severities = {"critical", "high", "medium", "low", "info"}
    return isinstance(findings, list) and all(
        isinstance(finding, dict) and isinstance(finding.get("severity"), str)
        and finding["severity"].lower() in severities for finding in findings)


def validate_review_reply(reply, wave: list[tuple[str, str]], blocking_severities) -> dict[str, dict]:
    """Check every exact path and blob before treating any verdict as coverage."""
    if not isinstance(reply, dict) or set(reply) != {"files"} or not isinstance(reply["files"], list):
        raise ValueError("review batch must return one files list")
    pending = dict(wave)
    rows: dict[str, dict] = {}
    finding_ids = set()
    for item in reply["files"]:
        if not isinstance(item, dict) or set(item) != {"path", "blob_sha", "verdict", "findings"}:
            raise ValueError("review batch contains a malformed file verdict")
        path, sha = item["path"], item["blob_sha"]
        if not isinstance(path, str) or path not in pending or pending.pop(path) != sha:
            raise ValueError("review batch returned an unknown, duplicate or mismatched path or blob SHA")
        findings = item["findings"]
        if not valid_review_findings(findings):
            raise ValueError("review batch contains a malformed finding")
        for finding in findings:
            if any(not isinstance(finding.get(field), str) or not finding[field].strip()
                   for field in ("finding_id", "technique", "target", "evidence", "recommendation")):
                raise ValueError("review batch finding is missing required details")
            finding_id = finding["finding_id"].strip()
            if finding_id in finding_ids:
                raise ValueError("review batch contains a duplicate finding ID")
            finding_ids.add(finding_id)
        blocking = any(f["severity"].lower() in blocking_severities for f in findings)
        if item["verdict"] not in ("CLEAN", "FINDINGS") or (item["verdict"] == "FINDINGS" and not blocking):
            raise ValueError("review batch contains an unusable verdict")
        marked = [dict(finding, _batch_review=True) for finding in findings]
        rows[path] = {"verdict": "FINDINGS" if blocking else "CLEAN",
                      "findings_json": json.dumps(marked)}
    if pending:
        raise ValueError(f"review batch omitted {len(pending)} requested file verdict(s)")
    return rows



def bulk_context_matches(path, encoded_context, keys, review_range) -> bool:
    try:
        context = json.loads(encoded_context)
    except (ValueError, TypeError):
        return False
    return (isinstance(context, dict) and path in context
            and all(identity == (list(keys[p][2:4]) if p in keys else ["unchanged", *review_range])
                    for p, identity in context.items()))


def bulk_diff_identity(diff: str) -> str:
    return hashlib.sha256(b"rendered-git-patch-v1\0" + diff.encode("utf-8")).hexdigest()


def unwritten_blocker_state(marker):
    state = {"blobs": dict(marker.get("unrecorded_blobs") or {}),
             "groups": dict(marker.get("unrecorded_context") or {})}
    if history := marker.get("unrecorded_history"):
        state["history"] = history
    return state


def bulk_reviewer_label(rows) -> str:
    return ", ".join(sorted({row["reviewer_model"] for row in rows if row.get("reviewer_model")}))


def bulk_seconds_left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("the close window was exhausted during bulk review preparation")
    return left


def bulk_recorded_rows(conn, keys, deadline):
    rows = {}
    for path, key in keys.items():
        bulk_seconds_left(deadline)
        recorded = conn.execute(
            "SELECT verdict, findings_json, reviewer_model, batch_context, write_id, part_state FROM bulk_path_reviews"
            " WHERE repo_key=? AND path=? AND blob_sha=? AND diff_hash=? AND rules_rev=?", key).fetchone()
        if recorded:
            rows[path] = dict(recorded)
    return rows


def bulk_git_timeout(deadline, limit=15):
    return limit if deadline is None else min(limit, bulk_seconds_left(deadline))


def build_review_entry(repo, base, head, path, sha, deadline, limit, *, deleted, read_patch):
    status_filter = "--diff-filter=D" if deleted else "--diff-filter=AMT"
    flags = ("--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
             "--no-color", "--ignore-submodules=dirty", "--submodule=short", "--diff-algorithm=myers",
             "--no-indent-heuristic", "--no-function-context", "--full-index", "--patch",
             "--numstat", "-U3", status_filter, f"{base}..{head}", "--", path)
    diff = read_patch(repo, path, flags, deadline)
    bulk_seconds_left(deadline)
    if not diff.strip():
        raise ValueError(f"No review diff is available for {path!r}.")
    if "\0" in diff or diff.lstrip("\n").startswith("-\t-\t"):
        raise ValueError(f"A binary diff for {path!r} cannot be reviewed as text.")
    entry = {"path": path, "blob_sha": sha, "diff": diff}
    if limit is None:
        return entry, 0
    entry_bytes = len(json.dumps(entry, ensure_ascii=False).encode())
    if entry_bytes > limit:
        raise review_entry_size_error(path, limit, entry_bytes=entry_bytes)
    return entry, entry_bytes + 2


def review_part(entry, identity, limit, previous, deadline):
    """Return one exact UTF-8 section. Only the selected section survives preparation."""
    diff = entry["diff"]
    header = {**entry, "diff": "", "part": len(diff), "parts": len(diff), "part_id": "0" * 64}
    capacity = limit - len(json.dumps(header, ensure_ascii=False).encode())
    if capacity < 8:
        raise review_entry_size_error(entry["path"], limit)
    start = index = 0
    selected = None
    while start < len(diff):
        bulk_seconds_left(deadline)
        end = min(start + capacity, len(diff))
        if len(json.dumps(diff[start:end], ensure_ascii=False).encode()) - 2 > capacity:
            low, high = start, end
            while low + 1 < high:
                mid = (low + high) // 2
                if len(json.dumps(diff[start:mid], ensure_ascii=False).encode()) - 2 <= capacity:
                    low = mid
                else:
                    high = mid
            end = low
        if end < len(diff):
            boundary = diff.rfind("\n", start + (end - start) // 2, end)
            if boundary >= 0:
                end = boundary + 1
        index += 1
        if index == previous + 1:
            selected = diff[start:end]
        start = end
    if selected is None:
        raise ValueError("Invalid saved review section count")
    part = previous + 1
    part_id = hashlib.sha256(f"{identity}:{limit}:{part}:{index}".encode()).hexdigest()
    section = {**entry, "diff": selected, "part": part, "parts": index, "part_id": part_id}
    return section, len(json.dumps(section, ensure_ascii=False).encode()) + 2


def read_bounded_review_patch(repo, path, args, deadline, limit):
    try:
        return read_git_patch(repo, args, deadline, limit)
    except ReviewPatchTooLarge as exc:
        raise review_entry_size_error(path, limit) from exc


def next_bulk_blocker_scope(rows, paths, available, siblings):
    scopes = set()
    pending = set(paths)
    visited = set()
    while pending:
        path = pending.pop()
        visited.add(path)
        scope = frozenset(siblings(rows, (path,)) & available)
        if scope:
            scopes.add(scope)
            pending.update(scope - visited)
    terminal = [scope for scope in scopes if not (siblings(rows, scope) & available) - scope]
    if scopes and not terminal:
        raise ValueError("The durable blocking review scopes form a cycle and cannot be replaced independently.")
    return min(terminal, key=lambda scope: tuple(sorted(scope)), default=frozenset())


def bulk_blocker_siblings(rows, paths, is_blocking):
    siblings = set()
    for path in paths:
        row = rows.get(path)
        if row and is_blocking(row):
            siblings.update(json.loads(row["batch_context"] or "{}").keys())
    return siblings


def published_review_base(remote, head, git):
    """Verify the published baseline. A Git self-remote has no upstream to query."""
    if remote not in git("remote").splitlines():
        return ""
    prefix = f"refs/remotes/{remote}/"
    main = prefix + "main"
    ref = main
    live_tip = None
    if git("remote", "get-url", remote).strip() == ".":
        if not git("rev-parse", "--verify", "--quiet", f"{main}^{{commit}}", allow_status=(1,)).strip():
            default = git("symbolic-ref", "--quiet", prefix + "HEAD", allow_status=(1,)).strip()
            if default.startswith(prefix):
                ref = default
            elif git("rev-parse", "--verify", "--quiet", f"{prefix}master^{{commit}}", allow_status=(1,)).strip():
                ref = prefix + "master"
    else:
        advertised = {}
        default = ""
        reply = git("ls-remote", "--symref", remote, "HEAD", "refs/heads/main", "refs/heads/master")
        for line in reply.splitlines():
            value, separator, name = line.partition("\t")
            if separator and name == "HEAD" and value.startswith("ref: refs/heads/"):
                default = value.removeprefix("ref: refs/heads/")
            elif separator and len(value) in (40, 64):
                advertised[name] = value
        branch = "main" if "refs/heads/main" in advertised else default or "master"
        ref = prefix + branch
        live_tip = advertised.get(f"refs/heads/{branch}") or (advertised.get("HEAD") if branch == default else None)
        tracked_tip = git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", allow_status=(1,)).strip()
        if not live_tip or live_tip != tracked_tip:
            raise ValueError(f"{remote}/{branch} is missing or stale; fetch the published baseline before closing")
    base = git("merge-base", live_tip or ref, head, allow_status=(1, 128)).strip()
    if not base:
        name = ref.removeprefix("refs/remotes/")
        raise ValueError(f"{name} has no usable review base; fetch the published baseline before closing")
    return base


def extract_range_reply(text, load_review_json, is_blocking):
    if not isinstance(text, str) or not text.strip():
        return "UNJUDGED", "[]"
    try:
        obj = load_review_json(text)
    except (ValueError, RecursionError):
        return "UNJUDGED", "[]"
    if not isinstance(obj, dict):
        return "UNJUDGED", "[]"
    findings = obj.get("findings")
    verdict = obj.get("verdict")
    if (verdict not in ("CLEAN", "FINDINGS")
            or not valid_review_findings(findings)
            or (verdict == "FINDINGS" and not findings)):
        return "UNJUDGED", "[]"
    findings_json = json.dumps(findings)
    return ("FINDINGS" if is_blocking(findings_json) else verdict), findings_json


def bulk_reverted_siblings(base, head, paths, tree_entry):
    reverted = {}
    for path in sorted(paths):
        before, after = (tree_entry(ref, path) for ref in (base, head))
        if before != after:
            raise ValueError(f"Original blocking review sibling {path!r} has a change outside the prepared range.")
        reverted[path] = before.partition("\t")[0] or "absent at both revisions"
    return reverted


def bulk_matching_rows(rows, keys, required_models, review_range, blocking):
    return {path: row for path, row in rows.items()
            if blocking(row)
            or ((not required_models or row["reviewer_model"] in required_models)
                and bulk_context_matches(path, row["batch_context"], keys, review_range))}
