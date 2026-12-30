#!/usr/bin/env python3
"""Discover actionable updates to the go-mod-replacer global policy file.

This script reads `global_overrides.json` (the global policy consumed by
`tools/go-mod-replacer`) and, for each module already tracked there, checks
whether:

  * OSV.dev has a newer fixed advisory than the module's current
    `targetVersion`, in which case the override should be bumped and the new
    CVE id(s) appended, or
  * one of the module's currently-listed CVE ids has been withdrawn/disputed
    upstream, in which case that CVE id (or the whole entry, if it was the
    last one) should be dropped, or
  * every `rancher/image-build-*` consumer repo that actually requires the
    module in its upstream `go.mod` already resolves to a version at or
    above `targetVersion` on its own, making the override dead weight that
    `go-mod-replacer`'s `plan()` would never apply.

Each finding becomes one discrete "action" with a rendered prompt suitable
for dispatching to a single Copilot agent task (one task = one focused PR),
mirroring `rancher/ingress-nginx`'s `nginx_cve_monitor.py`. This script only
ever acts on modules already present in `global_overrides.json`; widening the
watchlist to currently-untracked modules is intentionally out of scope.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

GITHUB_API_URL = "https://api.github.com"
OSV_API_URL = "https://api.osv.dev/v1"
GOPROXY_URL = "https://proxy.golang.org"
USER_AGENT = "rancher-image-build-base-go-mod-overrides-monitor"

CVE_PATTERN = re.compile(r"^CVE-\d{4}-\d{4,}$", re.IGNORECASE)
ACTION_MARKER_PATTERN = re.compile(
    r"<!--\s*go-mod-overrides-monitor:\s*(\S+)\s*-->", re.IGNORECASE
)
SEMVER_PATTERN = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
GO_DIRECTIVE_PATTERN = re.compile(r"(?m)^go\s+(\d+\.\d+(?:\.\d+)?)\s*$")
GIT_CLONE_URL_PATTERN = re.compile(
    r"https://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?(?=[\s'\"]|$)"
)
TERMINAL_COPILOT_STATES = {"cancelled", "failed", "timed_out"}

# Modules where every observed release has historically shipped at least one
# security fix. For these, skip OSV.dev CVE scanning as the trigger and act
# on any newer released version instead; the dispatched agent still looks up
# and records the specific CVE id(s), since the policy schema forbids an
# empty `cves` string.
FAST_TRACK_MODULES = {"golang.org/x/net", "golang.org/x/text", "golang.org/x/crypto"}


class Unresolved:
    """Sentinel: a consumer's requirement for a module could not be determined.

    Distinct from `None`, which means the consumer's `go.mod` was read
    successfully and positively does not require the module at all.
    """

    def __repr__(self) -> str:  # pragma: no cover - debugging aid only
        return "UNRESOLVED"


UNRESOLVED = Unresolved()


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-GitHub-Api-Version": "2022-11-28"}


def request_json(url: str, headers: dict[str, str] | None = None, data: bytes | None = None) -> Any:
    merged_headers = {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
        **({"Content-Type": "application/json"} if data else {}),
        **(headers or {}),
    }
    request = urllib.request.Request(url, data=data, headers=merged_headers)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{url} returned HTTP {error.code}: {body}") from error
    except urllib.error.URLError as error:
        raise RuntimeError(f"Unable to request {url}: {error.reason}") from error


def request_text(url: str, headers: dict[str, str] | None = None) -> str:
    merged_headers = {"User-Agent": USER_AGENT, **(headers or {})}
    request = urllib.request.Request(url, headers=merged_headers)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"{url} returned HTTP {error.code}") from error
    except urllib.error.URLError as error:
        raise RuntimeError(f"Unable to request {url}: {error.reason}") from error


def fetch_repo_file(repo_full_name: str, path: str, github_token: str, ref: str | None = None) -> str | None:
    url = f"{GITHUB_API_URL}/repos/{repo_full_name}/contents/{path}"
    if ref:
        url += f"?ref={urllib.parse.quote(ref)}"
    try:
        result = request_json(url, auth_headers(github_token))
    except RuntimeError:
        return None
    if not isinstance(result, dict) or result.get("encoding") != "base64":
        return None
    try:
        return base64.b64decode(result["content"]).decode("utf-8", errors="replace")
    except (KeyError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Policy file handling
# ---------------------------------------------------------------------------


def load_policy(path: Path) -> dict[str, dict[str, str]]:
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    return data.get("modules", {})


def normalize_cves(raw: str) -> list[str]:
    """Split a `cves` string into a sorted, case-insensitively de-duped list."""
    seen: dict[str, str] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        seen.setdefault(part.upper(), part.upper())
    return sorted(seen.values())


def semver_key(version: str) -> tuple[int, int, int] | None:
    match = SEMVER_PATTERN.match(version)
    if not match:
        return None
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def semver_gt(a: str, b: str) -> bool:
    ka, kb = semver_key(a), semver_key(b)
    return ka is not None and kb is not None and ka > kb


def semver_ge(a: str, b: str) -> bool:
    ka, kb = semver_key(a), semver_key(b)
    return ka is not None and kb is not None and ka >= kb


def normalize_v_prefix(version: str) -> str:
    return version if version.startswith("v") else f"v{version}"


def escape_module_path(module_path: str) -> str:
    """Apply the Go module proxy's `!lower` escaping for uppercase letters."""
    return re.sub(r"[A-Z]", lambda m: "!" + m.group(0).lower(), module_path)


# ---------------------------------------------------------------------------
# OSV.dev: advisory discovery and status checks
# ---------------------------------------------------------------------------


def query_osv_vulns(module_name: str) -> list[dict[str, Any]]:
    payload = json.dumps({"package": {"name": module_name, "ecosystem": "Go"}}).encode("utf-8")
    result = request_json(f"{OSV_API_URL}/query", data=payload)
    return result.get("vulns", []) if isinstance(result, dict) else []


def fetch_osv_vuln(vuln_id: str) -> dict[str, Any] | None:
    try:
        result = request_json(f"{OSV_API_URL}/vulns/{urllib.parse.quote(vuln_id)}")
    except RuntimeError:
        return None
    return result if isinstance(result, dict) else None


def cve_id_for(vuln: dict[str, Any]) -> str | None:
    candidate = vuln.get("id", "")
    if CVE_PATTERN.match(candidate):
        return candidate.upper()
    for alias in vuln.get("aliases", []) or []:
        if CVE_PATTERN.match(alias):
            return alias.upper()
    return None


def fixed_versions_for(vuln: dict[str, Any], module_name: str) -> list[str]:
    fixed = []
    for affected in vuln.get("affected", []) or []:
        package = affected.get("package", {}) or {}
        if package.get("ecosystem") != "Go" or package.get("name") != module_name:
            continue
        for value_range in affected.get("ranges", []) or []:
            if value_range.get("type") != "SEMVER":
                continue
            for event in value_range.get("events", []) or []:
                if "fixed" in event:
                    fixed.append(event["fixed"])
    return fixed


def find_update(module_name: str, entry: dict[str, str], vulns: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return `{"target_version": ..., "new_cves": [...]}` or None if no action is needed."""
    current_cves = set(normalize_cves(entry["cves"]))
    target = entry["targetVersion"]

    cve_fixes: dict[str, str] = {}
    for vuln in vulns:
        if vuln.get("withdrawn"):
            continue
        cve_id = cve_id_for(vuln)
        if not cve_id:
            continue
        candidates = [normalize_v_prefix(v) for v in fixed_versions_for(vuln, module_name)]
        candidates = [v for v in candidates if semver_key(v) is not None]
        if not candidates:
            continue
        fixed_v = max(candidates, key=semver_key)  # type: ignore[arg-type]
        if not semver_gt(fixed_v, target):
            continue
        existing = cve_fixes.get(cve_id)
        if existing is None or semver_gt(fixed_v, existing):
            cve_fixes[cve_id] = fixed_v

    if not cve_fixes:
        return None

    best_version = max(cve_fixes.values(), key=semver_key)  # type: ignore[arg-type]
    new_cves = sorted(
        cve_id for cve_id, fixed_v in cve_fixes.items()
        if cve_id not in current_cves and semver_ge(best_version, fixed_v)
    )
    if not new_cves:
        return None
    return {"target_version": best_version, "new_cves": new_cves}


def find_rejected_cves(entry: dict[str, str]) -> list[str]:
    """Return the subset of this entry's CVE ids that OSV.dev marks withdrawn.

    Conservative: a CVE id OSV.dev has no record of (404, or simply unknown)
    is left alone, since that's not evidence it was rejected.
    """
    rejected = []
    for cve_id in normalize_cves(entry["cves"]):
        vuln = fetch_osv_vuln(cve_id)
        if vuln is not None and vuln.get("withdrawn"):
            rejected.append(cve_id)
    return rejected


def fetch_minimum_go(module_name: str, version: str) -> str | None:
    url = f"{GOPROXY_URL}/{escape_module_path(module_name)}/@v/{version}.mod"
    text = request_text(url)
    match = GO_DIRECTIVE_PATTERN.search(text)
    if not match:
        return None
    go_version = match.group(1)
    return go_version if go_version.count(".") == 2 else f"{go_version}.0"


def fetch_latest_version(module_name: str) -> str | None:
    """Return the Go module proxy's latest known released version, if canonical."""
    url = f"{GOPROXY_URL}/{escape_module_path(module_name)}/@latest"
    result = request_json(url)
    version = result.get("Version") if isinstance(result, dict) else None
    if not version or semver_key(version) is None:
        return None
    return version


def find_version_bump(entry: dict[str, str], latest_version: str) -> str | None:
    """Return `latest_version` if it is newer than the entry's current targetVersion."""
    return latest_version if semver_gt(latest_version, entry["targetVersion"]) else None


# ---------------------------------------------------------------------------
# Consumer discovery and "redundant override" detection
# ---------------------------------------------------------------------------


def discover_consumers(org: str, github_token: str) -> list[str]:
    query = urllib.parse.quote(f'"go-mod-replacer -local" org:{org}')
    headers = auth_headers(github_token)
    repos: set[str] = set()
    page = 1
    while True:
        url = f"{GITHUB_API_URL}/search/code?q={query}&per_page=100&page={page}"
        result = request_json(url, headers)
        items = result.get("items", []) if isinstance(result, dict) else []
        for item in items:
            repos.add(item["repository"]["full_name"])
        if len(items) < 100:
            break
        page += 1
    return sorted(repos)


def _join_line_continuations(text: str) -> str:
    return re.sub(r"\\\s*\n\s*", " ", text)


def extract_upstream_source(dockerfile_text: str) -> tuple[str, str, str | None] | None:
    """Find the single `git clone .../<org>/<repo>` upstream source in a Dockerfile.

    Returns `(org, repo, branch)` where `branch` is the literal `-b` argument
    if one is present and not a shell expansion, else `None`. Returns `None`
    (unresolved) if zero or more than one distinct clone is found.
    """
    matches = []
    for line in _join_line_continuations(dockerfile_text).splitlines():
        if "git clone" not in line or "github.com" not in line:
            continue
        url_match = GIT_CLONE_URL_PATTERN.search(line)
        if not url_match:
            continue
        branch_match = re.search(r"-b\s+(\S+)", line)
        branch = branch_match.group(1) if branch_match else None
        if branch and "$" in branch:
            branch = None  # shell-expanded; fall back to the wrapper's own release tag
        matches.append((url_match.group(1), url_match.group(2), branch))
    distinct = {(org, repo) for org, repo, _branch in matches}
    if len(distinct) != 1:
        return None
    return matches[0]


def latest_release_version(repo_full_name: str, github_token: str) -> str | None:
    headers = auth_headers(github_token)
    tag = None
    try:
        result = request_json(f"{GITHUB_API_URL}/repos/{repo_full_name}/releases/latest", headers)
        tag = result.get("tag_name") if isinstance(result, dict) else None
    except RuntimeError:
        pass
    if not tag:
        try:
            tags = request_json(f"{GITHUB_API_URL}/repos/{repo_full_name}/tags?per_page=1", headers)
            tag = tags[0]["name"] if isinstance(tags, list) and tags else None
        except RuntimeError:
            pass
    if not tag:
        return None
    match = re.match(r"v?(\d+\.\d+\.\d+)", tag)
    return f"v{match.group(1)}" if match else None


def parse_required_version(gomod_text: str, module_name: str) -> str | None:
    """Return the highest version `module_name` is required at in a `go.mod`."""
    in_block = False
    best = None
    for raw_line in gomod_text.splitlines():
        line = raw_line.split("//", 1)[0].strip()
        if not line:
            continue
        if line == "require (":
            in_block = True
            continue
        if in_block:
            if line == ")":
                in_block = False
                continue
            target_line = line
        elif line.startswith("require "):
            target_line = line[len("require "):].strip()
        else:
            continue
        match = re.match(r"^(\S+)\s+(v\S+)$", target_line)
        if not match:
            continue
        name, version = match.groups()
        if name == module_name and semver_key(version) is not None:
            if best is None or semver_key(version) > semver_key(best):  # type: ignore[operator]
                best = version
    return best


def resolve_consumer_requirements(
    repo_full_name: str, watchlist: list[str], github_token: str
) -> dict[str, str | None] | Unresolved:
    """Resolve, for one consumer repo, the upstream-required version of each
    watchlisted module (or `None` if the upstream `go.mod` doesn't require it).

    Returns `UNRESOLVED` if the consumer's upstream source or `go.mod` can't be
    determined at all, per-module; the whole consumer is then excluded from
    every "redundant override" decision (conservative by design).
    """
    dockerfile = fetch_repo_file(repo_full_name, "Dockerfile", github_token)
    if dockerfile is None:
        return UNRESOLVED
    source = extract_upstream_source(dockerfile)
    if source is None:
        return UNRESOLVED
    org, repo, branch = source
    ref = branch or latest_release_version(f"{org}/{repo}", github_token)
    if ref is None:
        return UNRESOLVED
    gomod = fetch_repo_file(f"{org}/{repo}", "go.mod", github_token, ref=ref)
    if gomod is None:
        return UNRESOLVED
    return {module_name: parse_required_version(gomod, module_name) for module_name in watchlist}


def find_redundant_modules(
    policy: dict[str, dict[str, str]], per_consumer: dict[str, dict[str, str | None] | Unresolved]
) -> list[str]:
    """Pure decision function: which modules' overrides are dead weight.

    A module is redundant only if at least one consumer imports it, every
    importing consumer already satisfies `targetVersion` on its own, and no
    consumer was left unresolved (we can't rule out it imports the module).
    """
    if any(result is UNRESOLVED for result in per_consumer.values()):
        return []
    redundant = []
    for module_name, entry in policy.items():
        target = entry["targetVersion"]
        importer_versions = [
            result[module_name]  # type: ignore[index]
            for result in per_consumer.values()
            if result.get(module_name) is not None  # type: ignore[union-attr]
        ]
        if not importer_versions:
            continue
        if all(semver_ge(version, target) for version in importer_versions):
            redundant.append(module_name)
    return redundant


# ---------------------------------------------------------------------------
# Prompt rendering
# ---------------------------------------------------------------------------


def make_add_action(module_name: str, entry: dict[str, str], update: dict[str, Any]) -> dict[str, str]:
    key = f"{module_name}:add:{'+'.join(update['new_cves'])}"
    cves_combined = sorted(set(normalize_cves(entry["cves"])) | set(update["new_cves"]))
    minimum_go = fetch_minimum_go(module_name, update["target_version"])
    minimum_go_hint = (
        f'`"{minimum_go}"` (read from `{module_name}`\'s `go.mod` at `{update["target_version"]}`)'
        if minimum_go
        else "read directly from the module's own `go.mod` `go` directive at the new version "
        "(this script could not fetch it; do not guess)"
    )
    prompt = f"""<!-- go-mod-overrides-monitor: {key} -->

Update the `go-mod-replacer` global override policy for **`{module_name}`** in
`global_overrides.json`.

## Evidence

- Current policy: `targetVersion: {entry['targetVersion']}`, `cves: {entry['cves']}`
- OSV.dev reports a fix for {', '.join(update['new_cves'])} at or below
  `{update['target_version']}`: https://osv.dev/list?ecosystem=Go&q={urllib.parse.quote(module_name)}

## Required edit

In `global_overrides.json`, for the `"{module_name}"` entry:
- Set `"targetVersion"` to `"{update['target_version']}"`.
- Set `"cves"` to the union of the existing CVE ids and the new one(s),
  de-duplicated case-insensitively, as a comma-separated string:
  `{', '.join(cves_combined)}`. Never overwrite or drop an existing CVE id.
- Set `"minimumGo"` to {minimum_go_hint}.

## Validation

1. Confirm the edited `global_overrides.json` still satisfies `loadPolicy()` in
   `tools/go-mod-replacer/main.go` (canonical semver `targetVersion`, non-empty
   `cves`, valid `minimumGo`).
2. From `tools/go-mod-replacer`, run `go build ./...` and `go test ./...`.
   Update fixtures in `main_test.go` only if they reference this module's old
   values.
3. Open a PR against `master` summarizing the CVE(s) addressed and the
   evidence above. Do not change any other module's entry.
"""
    return {"key": key, "module": module_name, "type": "add", "prompt": prompt}


def make_bump_action(module_name: str, entry: dict[str, str], target_version: str) -> dict[str, str]:
    """Build a version-only bump action for a FAST_TRACK_MODULES entry.

    No OSV.dev scan gates this: a newer released version is itself the
    trigger. The dispatched agent still records the specific CVE id(s),
    since the schema forbids an empty `cves` string.
    """
    key = f"{module_name}:bump:{target_version}"
    minimum_go = fetch_minimum_go(module_name, target_version)
    minimum_go_hint = (
        f'`"{minimum_go}"` (read from `{module_name}`\'s `go.mod` at `{target_version}`)'
        if minimum_go
        else "read directly from the module's own `go.mod` `go` directive at the new version "
        "(this script could not fetch it; do not guess)"
    )
    prompt = f"""<!-- go-mod-overrides-monitor: {key} -->

A newer version of **`{module_name}`** is available than the policy's
current `targetVersion` in `global_overrides.json`.

## Why no CVE scan gated this

`{module_name}` is fast-tracked: every release of `golang.org/x/net`,
`golang.org/x/text`, and `golang.org/x/crypto` has historically shipped at
least one security fix, so this automation checks only for a newer released
version (via `https://proxy.golang.org/{module_name}/@latest`) rather than
scanning OSV.dev first. You must still do the CVE lookup yourself below,
since `global_overrides.json`'s schema forbids an empty `"cves"` string.

## Evidence

- Current policy: `targetVersion: {entry['targetVersion']}`, `cves: {entry['cves']}`
- Latest released version per the Go module proxy: `{target_version}`

## Required edit

In `global_overrides.json`, for the `"{module_name}"` entry:
- Set `"targetVersion"` to `"{target_version}"`.
- Identify the CVE id(s) fixed between `{entry['targetVersion']}` and
  `{target_version}` (check https://vuln.go.dev/ and
  https://osv.dev/list?ecosystem=Go&q={urllib.parse.quote(module_name)}, and
  the module's own release notes/commit history). Append them to `"cves"`,
  de-duplicated case-insensitively, as a comma-separated string. Never
  overwrite or drop an existing CVE id.
- Set `"minimumGo"` to {minimum_go_hint}.

## If you cannot find a CVE

If you genuinely cannot identify any CVE fixed by this version bump after a
thorough search, do not fabricate one and do not edit the policy file (an
entry can never have an empty `"cves"` string). Instead, stop without
opening a PR and report that finding.

## Validation

1. Confirm the edited `global_overrides.json` still satisfies `loadPolicy()` in
   `tools/go-mod-replacer/main.go` (canonical semver `targetVersion`,
   non-empty `cves`, valid `minimumGo`).
2. From `tools/go-mod-replacer`, run `go build ./...` and `go test ./...`.
   Update fixtures in `main_test.go` only if they reference this module's old
   values.
3. Open a PR against `master` summarizing the version bump, the CVE(s)
   addressed, and the evidence above. Do not change any other module's
   entry.
"""
    return {"key": key, "module": module_name, "type": "bump", "prompt": prompt}


def make_remove_rejected_action(module_name: str, entry: dict[str, str], cve_id: str) -> dict[str, str]:
    key = f"{module_name}:remove-rejected:{cve_id}"
    remaining = [cve for cve in normalize_cves(entry["cves"]) if cve != cve_id]
    if remaining:
        instruction = f'Remove just `{cve_id}` from `"cves"`, keeping: {", ".join(remaining)}.'
    else:
        instruction = (
            f'Remove the entire `"{module_name}"` entry from `global_overrides.json`: '
            f"`{cve_id}` was its only listed CVE and the schema forbids an empty "
            '`"cves"` string.'
        )
    prompt = f"""<!-- go-mod-overrides-monitor: {key} -->

`{cve_id}` is withdrawn/disputed/rejected upstream (OSV.dev marks it
`withdrawn`: https://osv.dev/vulnerability/{cve_id}) but is still listed
against **`{module_name}`** in `global_overrides.json`.

## Required edit

{instruction}

## Validation

1. Re-confirm `{cve_id}` is still withdrawn/disputed at the URL above before
   making the change (status can be re-instated).
2. Confirm the edited `global_overrides.json` still satisfies `loadPolicy()` in
   `tools/go-mod-replacer/main.go` (an entry can never have an empty `cves`
   string).
3. From `tools/go-mod-replacer`, run `go build ./...` and `go test ./...`.
   Update fixtures in `main_test.go` only if they reference this module's old
   values.
4. Open a PR against `master` explaining that `{cve_id}` is withdrawn/disputed
   and linking the OSV.dev record above. Do not change any other module's
   entry.
"""
    return {"key": key, "module": module_name, "type": "remove-rejected", "prompt": prompt}


def make_remove_redundant_action(
    module_name: str, entry: dict[str, str], per_consumer: dict[str, dict[str, str | None] | Unresolved]
) -> dict[str, str]:
    key = f"{module_name}:remove-redundant"
    evidence_lines = []
    for repo in sorted(per_consumer):
        requirements = per_consumer[repo]
        if requirements is UNRESOLVED:
            continue
        version = requirements.get(module_name)  # type: ignore[union-attr]
        if version:
            evidence_lines.append(f"- `{repo}` requires `{module_name}@{version}`")
    evidence = "\n".join(evidence_lines) if evidence_lines else "(see the workflow run logs for consumer resolution)"
    prompt = f"""<!-- go-mod-overrides-monitor: {key} -->

The global override for **`{module_name}`** (`targetVersion: {entry['targetVersion']}`)
appears redundant: every `rancher/image-build-*` consumer repository found via
`"go-mod-replacer -local" org:rancher` that actually requires `{module_name}`
in its upstream `go.mod` already resolves to a version at or above
`{entry['targetVersion']}` on its own, so `go-mod-replacer`'s `plan()` would
never apply this override to any of them.

## Evidence

{evidence}

## Required edit

Remove the entire `"{module_name}"` entry from `global_overrides.json`.

## Validation

1. Re-check that each consumer above still resolves `{module_name}` to a
   version at or above `{entry['targetVersion']}` before removing the entry
   (consumers may have changed since this task was dispatched). If you find a
   consumer that does NOT satisfy `{entry['targetVersion']}`, or a consumer
   this script could not resolve, stop and do not open a PR; report that
   finding instead.
2. From `tools/go-mod-replacer`, run `go build ./...` and `go test ./...`.
   Update fixtures in `main_test.go` only if they reference this module's old
   values.
3. Open a PR against `master` listing the consumers checked and their
   resolved versions. Do not change any other module's entry.
"""
    return {"key": key, "module": module_name, "type": "remove-redundant", "prompt": prompt}


# ---------------------------------------------------------------------------
# Dedup against already-open work
# ---------------------------------------------------------------------------


def tracked_in_github(repository: str, key: str, github_token: str) -> bool:
    headers = auth_headers(github_token)
    for kind in ("is:issue", "is:pr"):
        query = urllib.parse.quote(f'repo:{repository} {kind} "{key}"')
        result = request_json(f"{GITHUB_API_URL}/search/issues?q={query}", headers)
        if isinstance(result, dict) and int(result.get("total_count", 0)) > 0:
            return True
    return False


def tracked_in_copilot_tasks(repository: str, copilot_token: str) -> set[str]:
    headers = auth_headers(copilot_token)
    base_url = f"{GITHUB_API_URL}/agents/repos/{repository}/tasks"
    tasks: list[dict[str, Any]] = []
    page = 1
    while True:
        result = request_json(f"{base_url}?per_page=100&page={page}", headers)
        page_tasks = result.get("tasks", []) if isinstance(result, dict) else result
        if not page_tasks:
            break
        tasks.extend(page_tasks)
        if len(page_tasks) < 100:
            break
        page += 1

    tracked: set[str] = set()
    for task in tasks:
        if task.get("state") in TERMINAL_COPILOT_STATES or not task.get("id"):
            continue
        try:
            details = request_json(f"{base_url}/{task['id']}", headers)
        except RuntimeError as error:
            print(f"Skipping copilot task {task['id']}: {error}", file=sys.stderr)
            continue
        for session in details.get("sessions", []) if isinstance(details, dict) else []:
            match = ACTION_MARKER_PATTERN.search(session.get("prompt") or "")
            if match:
                tracked.add(match.group(1))
    return tracked


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def build_actions(policy: dict[str, dict[str, str]], org: str, github_token: str) -> list[dict[str, str]]:
    actions = []
    for module_name in sorted(policy):
        entry = policy[module_name]
        if module_name in FAST_TRACK_MODULES:
            latest = fetch_latest_version(module_name)
            target_version = find_version_bump(entry, latest) if latest else None
            if target_version:
                actions.append(make_bump_action(module_name, entry, target_version))
        else:
            vulns = query_osv_vulns(module_name)
            update = find_update(module_name, entry, vulns)
            if update:
                actions.append(make_add_action(module_name, entry, update))
        for cve_id in find_rejected_cves(entry):
            actions.append(make_remove_rejected_action(module_name, entry, cve_id))

    consumers = discover_consumers(org, github_token)
    per_consumer = {
        repo: resolve_consumer_requirements(repo, sorted(policy), github_token) for repo in consumers
    }
    for module_name in find_redundant_modules(policy, per_consumer):
        actions.append(make_remove_redundant_action(module_name, policy[module_name], per_consumer))

    return actions


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Find go-mod-replacer global_overrides.json updates that need Copilot assessment."
    )
    parser.add_argument("--policy", type=Path, default=Path("global_overrides.json"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--org", default="rancher")
    args = parser.parse_args()

    repository = os.environ.get("GITHUB_REPOSITORY")
    github_token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    copilot_token = os.environ.get("COPILOT_AGENT_TOKEN")
    if not repository:
        raise RuntimeError("GITHUB_REPOSITORY is required")
    if not github_token:
        raise RuntimeError("GITHUB_TOKEN or GH_TOKEN is required")
    if not copilot_token:
        raise RuntimeError("COPILOT_AGENT_TOKEN is required")

    policy = load_policy(args.policy)
    actions = build_actions(policy, args.org, github_token)

    already_dispatched = tracked_in_copilot_tasks(repository, copilot_token)
    candidates = []
    for action in actions:
        if action["key"] in already_dispatched:
            continue
        if tracked_in_github(repository, action["key"], github_token):
            continue
        candidates.append(action)
    candidates.sort(key=lambda action: action["key"])

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(candidates, indent=2) + "\n", encoding="utf-8")
    print(f"Found {len(actions)} candidate action(s); queued {len(candidates)} for Copilot assessment.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, ValueError, OSError, json.JSONDecodeError) as error:
        print(f"go-mod-overrides monitor failed: {error}", file=sys.stderr)
        sys.exit(1)
