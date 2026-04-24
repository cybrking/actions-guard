"""CVE scanner for GitHub Actions referenced in workflow files.

Extracts `uses:` action references from workflow YAML and queries the GitHub
Advisory Database for known security advisories affecting those actions.
"""

import logging
import re
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import requests
import yaml


logger = logging.getLogger("actionsguard")


GITHUB_ADVISORIES_URL = "https://api.github.com/advisories"
DEFAULT_TIMEOUT = 15


@dataclass
class ActionReference:
    """A GitHub Action reference extracted from a workflow file."""

    action: str  # e.g. "actions/checkout"
    version: Optional[str]  # e.g. "v2", "8e5e7e5...", or None for local/docker
    source_workflow: Optional[str] = None  # path to workflow file

    @property
    def key(self) -> str:
        """Normalized identity used for de-duplication."""
        return f"{self.action}@{self.version or ''}"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class CVEFinding:
    """A security advisory affecting a GitHub Action."""

    action: str
    version: Optional[str]
    ghsa_id: str
    cve_id: Optional[str]
    summary: str
    severity: str  # critical, high, medium, low, unknown
    html_url: str
    published_at: Optional[str] = None
    vulnerable_version_range: Optional[str] = None
    patched_versions: Optional[str] = None
    source_workflows: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# Regex for extracting "owner/repo[/path]@ref" from a `uses:` value.
# Rejects docker:// and ./local paths.
_USES_PATTERN = re.compile(
    r"^(?P<action>[A-Za-z0-9][\w.-]*/[\w.-]+(?:/[\w./-]+)?)@(?P<version>[\w.\-+/]+)$"
)


def extract_action_references(
    workflow_yaml: str, source_path: Optional[str] = None
) -> List[ActionReference]:
    """Extract all `uses:` action references from a workflow YAML document.

    Local (`./path`) and Docker (`docker://`) references are ignored.
    """
    if not workflow_yaml:
        return []

    try:
        data = yaml.safe_load(workflow_yaml)
    except yaml.YAMLError as exc:
        logger.warning(f"Failed to parse workflow YAML {source_path or ''}: {exc}")
        return []

    if not isinstance(data, dict):
        return []

    refs: List[ActionReference] = []
    jobs = data.get("jobs")
    if not isinstance(jobs, dict):
        return []

    for job in jobs.values():
        if not isinstance(job, dict):
            continue

        # Reusable workflow: `uses:` at job level
        job_uses = job.get("uses")
        if isinstance(job_uses, str):
            ref = _parse_uses(job_uses, source_path)
            if ref:
                refs.append(ref)

        steps = job.get("steps")
        if not isinstance(steps, list):
            continue

        for step in steps:
            if not isinstance(step, dict):
                continue
            uses = step.get("uses")
            if isinstance(uses, str):
                ref = _parse_uses(uses, source_path)
                if ref:
                    refs.append(ref)

    return refs


def _parse_uses(value: str, source_path: Optional[str]) -> Optional[ActionReference]:
    value = value.strip()
    if not value or value.startswith("./") or value.startswith("docker://"):
        return None

    match = _USES_PATTERN.match(value)
    if not match:
        # Action reference without a version (rare but valid for local actions)
        return None

    return ActionReference(
        action=match.group("action"),
        version=match.group("version"),
        source_workflow=source_path,
    )


class CVEScanner:
    """Queries the GitHub Advisory Database for CVEs affecting GitHub Actions."""

    def __init__(
        self,
        token: Optional[str] = None,
        session: Optional[requests.Session] = None,
        timeout: int = DEFAULT_TIMEOUT,
    ):
        self.token = token
        self.timeout = timeout
        self.session = session or requests.Session()
        self._cache: Dict[str, List[Dict[str, Any]]] = {}

    def _headers(self) -> Dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def fetch_advisories_for_action(self, action: str) -> List[Dict[str, Any]]:
        """Fetch all global advisories affecting the given action.

        Uses the GitHub Advisory Database REST endpoint filtered by the
        `actions` ecosystem.
        """
        if action in self._cache:
            return self._cache[action]

        params = {
            "ecosystem": "actions",
            "affects": action,
            "per_page": 100,
        }
        advisories: List[Dict[str, Any]] = []

        try:
            resp = self.session.get(
                GITHUB_ADVISORIES_URL,
                headers=self._headers(),
                params=params,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            logger.warning(f"Failed to query advisories for {action}: {exc}")
            self._cache[action] = []
            return []

        if resp.status_code == 403 and "rate limit" in resp.text.lower():
            logger.warning("GitHub Advisory API rate limit hit. Provide a token to raise limits.")
            self._cache[action] = []
            return []

        if not resp.ok:
            logger.warning(
                f"Advisory API returned {resp.status_code} for {action}: {resp.text[:200]}"
            )
            self._cache[action] = []
            return []

        try:
            advisories = resp.json() or []
        except ValueError:
            logger.warning(f"Non-JSON advisory response for {action}")
            advisories = []

        self._cache[action] = advisories
        return advisories

    def find_cves(
        self, references: Iterable[ActionReference]
    ) -> Tuple[List[CVEFinding], List[ActionReference]]:
        """Return CVE findings for the given action references.

        The second tuple element contains the deduplicated list of actions
        that were actually queried (useful for reporting coverage).
        """
        # Deduplicate by action+version while preserving all source workflows.
        grouped: Dict[str, List[ActionReference]] = {}
        for ref in references:
            grouped.setdefault(ref.key, []).append(ref)

        queried: List[ActionReference] = []
        findings: List[CVEFinding] = []

        # Query once per unique action (not per version)
        actions_seen: Set[str] = set()
        action_advisories: Dict[str, List[Dict[str, Any]]] = {}
        for key, refs in grouped.items():
            action = refs[0].action
            queried.append(refs[0])
            if action not in actions_seen:
                actions_seen.add(action)
                action_advisories[action] = self.fetch_advisories_for_action(action)

        # Match each unique action+version against advisories for that action
        for key, refs in grouped.items():
            action = refs[0].action
            version = refs[0].version
            source_workflows = sorted({r.source_workflow for r in refs if r.source_workflow})

            for advisory in action_advisories.get(action, []):
                if not _advisory_affects(advisory, action, version):
                    continue
                findings.append(_advisory_to_finding(advisory, action, version, source_workflows))

        findings.sort(key=lambda f: (_severity_rank(f.severity), f.action), reverse=True)
        return findings, queried


def _advisory_affects(advisory: Dict[str, Any], action: str, version: Optional[str]) -> bool:
    """Return True if the advisory covers the given action (and version, if known)."""
    vulnerabilities = advisory.get("vulnerabilities") or []
    action_lower = action.lower()

    for vuln in vulnerabilities:
        pkg = (vuln or {}).get("package") or {}
        if (pkg.get("ecosystem") or "").lower() != "actions":
            continue
        name = (pkg.get("name") or "").lower()
        if name != action_lower:
            continue

        # No version known -> report against all advisories for the action.
        if not version:
            return True

        vulnerable_range = vuln.get("vulnerable_version_range") or ""
        if not vulnerable_range:
            # GitHub sometimes omits the range; be conservative and flag it.
            return True

        if _version_in_range(version, vulnerable_range):
            return True

    return False


def _advisory_to_finding(
    advisory: Dict[str, Any],
    action: str,
    version: Optional[str],
    source_workflows: List[str],
) -> CVEFinding:
    vuln_range = None
    patched = None
    for vuln in advisory.get("vulnerabilities") or []:
        pkg = (vuln or {}).get("package") or {}
        if (pkg.get("name") or "").lower() == action.lower():
            vuln_range = vuln.get("vulnerable_version_range")
            patched = vuln.get("patched_versions")
            break

    cve_id = advisory.get("cve_id")
    severity = (advisory.get("severity") or "unknown").lower()

    return CVEFinding(
        action=action,
        version=version,
        ghsa_id=advisory.get("ghsa_id") or "",
        cve_id=cve_id,
        summary=advisory.get("summary") or "",
        severity=severity,
        html_url=advisory.get("html_url") or "",
        published_at=advisory.get("published_at"),
        vulnerable_version_range=vuln_range,
        patched_versions=patched,
        source_workflows=source_workflows,
    )


_SEMVER_LIKE = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[-+][\w.-]+)?$")
_SHA_LIKE = re.compile(r"^[0-9a-f]{7,40}$")


def _version_in_range(version: str, vulnerable_range: str) -> bool:
    """Best-effort check whether `version` satisfies a vulnerable range string.

    Supports the common GHSA formats: "<= 1.2.3", "< 1.2.3", ">= 1.0, < 2.0",
    and "= 1.2.3". If the version isn't semver-like (e.g. a commit SHA), we
    return True so the caller surfaces the advisory for manual review.
    """
    version_tuple = _parse_semver(version)
    if version_tuple is None:
        # Commit SHA or unrecognized version — surface advisory for review.
        return True

    # A range is a comma-separated list of comparators, all of which must match.
    for part in vulnerable_range.split(","):
        part = part.strip()
        if not part:
            continue
        match = re.match(r"^(<=|>=|<|>|=)\s*([\w.\-+]+)$", part)
        if not match:
            return True  # Unknown syntax — be conservative.
        op, raw = match.group(1), match.group(2)
        target = _parse_semver(raw)
        if target is None:
            return True
        cmp = (version_tuple > target) - (version_tuple < target)
        if op == "<" and not cmp < 0:
            return False
        if op == "<=" and not cmp <= 0:
            return False
        if op == ">" and not cmp > 0:
            return False
        if op == ">=" and not cmp >= 0:
            return False
        if op == "=" and cmp != 0:
            return False
    return True


def _parse_semver(value: str) -> Optional[Tuple[int, int, int]]:
    stripped = value.strip()
    # Commit SHAs (hex strings with letters) are not semver.
    if _SHA_LIKE.match(stripped) and any(c.isalpha() for c in stripped):
        return None
    match = _SEMVER_LIKE.match(stripped)
    if not match:
        return None
    major = int(match.group(1))
    minor = int(match.group(2) or 0)
    patch = int(match.group(3) or 0)
    return major, minor, patch


_SEVERITY_ORDER = {
    "critical": 4,
    "high": 3,
    "medium": 2,
    "moderate": 2,
    "low": 1,
    "unknown": 0,
}


def _severity_rank(severity: str) -> int:
    return _SEVERITY_ORDER.get((severity or "").lower(), 0)
