"""Tests for the CVE scanner module."""

from unittest.mock import MagicMock

import pytest

from actionsguard.cve_scanner import (
    ActionReference,
    CVEScanner,
    _advisory_affects,
    _version_in_range,
    extract_action_references,
)


SAMPLE_WORKFLOW = """
name: CI
on: [push]
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v3
      - uses: actions/setup-node@v4.0.0
      - name: Local
        uses: ./my-action
      - name: Docker
        uses: docker://alpine:3.18
      - run: echo hello
  call:
    uses: owner/reusable/.github/workflows/reusable.yml@v1
"""


def test_extract_action_references_parses_steps():
    refs = extract_action_references(SAMPLE_WORKFLOW, source_path="ci.yml")

    by_action = {r.action: r for r in refs}
    assert "actions/checkout" in by_action
    assert by_action["actions/checkout"].version == "v3"
    assert by_action["actions/checkout"].source_workflow == "ci.yml"

    assert "actions/setup-node" in by_action
    assert by_action["actions/setup-node"].version == "v4.0.0"

    # Reusable workflow is parsed
    assert "owner/reusable/.github/workflows/reusable.yml" in by_action

    # Local and docker references are skipped
    assert all("docker" not in r.action for r in refs)
    assert all(not r.action.startswith("./") for r in refs)


def test_extract_action_references_empty_and_invalid():
    assert extract_action_references("") == []
    assert extract_action_references("not: [valid: yaml") == []
    assert extract_action_references("just a string") == []


def test_parse_uses_requires_version():
    refs = extract_action_references(
        "jobs:\n  j:\n    steps:\n      - uses: actions/checkout\n"
    )
    assert refs == []


def test_version_in_range_semver():
    assert _version_in_range("1.0.0", "< 2.0.0")
    assert not _version_in_range("2.0.0", "< 2.0.0")
    assert _version_in_range("1.5.0", ">= 1.0.0, < 2.0.0")
    assert not _version_in_range("2.1.0", ">= 1.0.0, < 2.0.0")
    assert _version_in_range("v1.2.3", "= 1.2.3")


def test_version_in_range_sha_is_conservative():
    # Non-semver (commit SHA) -> conservative True so users inspect manually
    assert _version_in_range("8e5e7e5ab8b370d6c329ec480221332ada57f0ab", "< 4.0.0")


def test_advisory_affects_matches_action_and_version():
    advisory = {
        "ghsa_id": "GHSA-xxxx",
        "vulnerabilities": [
            {
                "package": {"ecosystem": "actions", "name": "actions/checkout"},
                "vulnerable_version_range": "< 2.0.0",
            }
        ],
    }
    assert _advisory_affects(advisory, "actions/checkout", "1.0.0")
    assert not _advisory_affects(advisory, "actions/checkout", "2.0.0")
    assert not _advisory_affects(advisory, "actions/setup-node", "1.0.0")


def test_advisory_affects_no_version_matches():
    advisory = {
        "vulnerabilities": [
            {
                "package": {"ecosystem": "actions", "name": "actions/checkout"},
                "vulnerable_version_range": "< 2.0.0",
            }
        ],
    }
    # No version known -> still report for the action
    assert _advisory_affects(advisory, "actions/checkout", None)


def test_advisory_affects_ignores_other_ecosystems():
    advisory = {
        "vulnerabilities": [
            {
                "package": {"ecosystem": "npm", "name": "actions/checkout"},
                "vulnerable_version_range": "< 2.0.0",
            }
        ],
    }
    assert not _advisory_affects(advisory, "actions/checkout", "1.0.0")


def test_cve_scanner_find_cves_dedupes_and_matches():
    advisory = {
        "ghsa_id": "GHSA-aaaa-bbbb-cccc",
        "cve_id": "CVE-2024-99999",
        "summary": "Test advisory",
        "severity": "high",
        "html_url": "https://github.com/advisories/GHSA-aaaa-bbbb-cccc",
        "published_at": "2024-01-01T00:00:00Z",
        "vulnerabilities": [
            {
                "package": {"ecosystem": "actions", "name": "actions/checkout"},
                "vulnerable_version_range": "< 2.0.0",
                "patched_versions": "2.0.0",
            }
        ],
    }

    session = MagicMock()
    response = MagicMock()
    response.ok = True
    response.status_code = 200
    response.json.return_value = [advisory]
    session.get.return_value = response

    scanner = CVEScanner(session=session)

    references = [
        ActionReference("actions/checkout", "1.0.0", "a.yml"),
        ActionReference("actions/checkout", "1.0.0", "b.yml"),
        ActionReference("actions/checkout", "2.5.0", "c.yml"),
        ActionReference("actions/setup-node", "4.0.0", "a.yml"),
    ]

    findings, queried = scanner.find_cves(references)

    # Only one unique action should have been queried per action name
    unique_actions_queried = {r.action for r in queried}
    assert unique_actions_queried == {"actions/checkout", "actions/setup-node"}

    # Only the 1.0.0 checkout ref is vulnerable
    assert len(findings) == 1
    f = findings[0]
    assert f.action == "actions/checkout"
    assert f.version == "1.0.0"
    assert f.cve_id == "CVE-2024-99999"
    assert f.severity == "high"
    assert f.patched_versions == "2.0.0"
    assert sorted(f.source_workflows) == ["a.yml", "b.yml"]


def test_cve_scanner_handles_api_error():
    session = MagicMock()
    response = MagicMock()
    response.ok = False
    response.status_code = 500
    response.text = "server error"
    session.get.return_value = response

    scanner = CVEScanner(session=session)
    findings, queried = scanner.find_cves(
        [ActionReference("actions/checkout", "1.0.0")]
    )
    assert findings == []
    assert len(queried) == 1


def test_cve_scanner_uses_token_in_headers():
    session = MagicMock()
    response = MagicMock()
    response.ok = True
    response.json.return_value = []
    session.get.return_value = response

    scanner = CVEScanner(token="secret-token", session=session)
    scanner.fetch_advisories_for_action("actions/checkout")

    _, kwargs = session.get.call_args
    assert kwargs["headers"]["Authorization"] == "Bearer secret-token"
    assert kwargs["params"]["ecosystem"] == "actions"
    assert kwargs["params"]["affects"] == "actions/checkout"
