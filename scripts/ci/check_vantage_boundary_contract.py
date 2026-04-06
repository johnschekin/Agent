#!/usr/bin/env python3
"""Fail closed if the corpus repo boundary contract drifts from the Vantage repo model."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

EXPECTED_REPO_SLUG = "vantage-corpus"
EXPECTED_PLATFORM_REPO_SLUG = "vantage-platform"
EXPECTED_SIBLING_SLUGS = {"vantage-parser", "vantage-extraction"}
EXPECTED_ENV_VARS = {
    "VANTAGE_PLATFORM_ROOT",
    "VANTAGE_CORPUS_ROOT",
    "VANTAGE_PARSER_ROOT",
    "VANTAGE_EXTRACTION_ROOT",
    "VANTAGE_RELEASE_CACHE_ROOT",
}
EXPECTED_RELEASE_INPUTS = {
    "VANTAGE_CORPUS_MANIFEST_URI",
    "VANTAGE_RAW_ASSET_MIRROR_URI",
    "VANTAGE_PARSER_RELEASE_URI",
}


def _resolve_repo_root() -> Path:
    override = os.environ.get("VANTAGE_BOUNDARY_CONTRACT_ROOT")
    if override and override.strip():
        return Path(override).expanduser().resolve()
    return Path(__file__).resolve().parents[2]


REPO_ROOT = _resolve_repo_root()
CONTRACT_PATH = REPO_ROOT / "contracts" / "platform_boundary" / "boundary_contract.json"


def main() -> int:
    issues: list[dict[str, object]] = []
    if not CONTRACT_PATH.exists():
        issues.append({"path": str(CONTRACT_PATH), "label": "missing boundary contract"})
    else:
        payload = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
        if payload.get("canonical_repo_slug") != EXPECTED_REPO_SLUG:
            issues.append(
                {
                    "path": str(CONTRACT_PATH),
                    "label": "unexpected canonical_repo_slug",
                    "needle": EXPECTED_REPO_SLUG,
                }
            )
        if payload.get("platform_repo_slug") != EXPECTED_PLATFORM_REPO_SLUG:
            issues.append(
                {
                    "path": str(CONTRACT_PATH),
                    "label": "unexpected platform_repo_slug",
                    "needle": EXPECTED_PLATFORM_REPO_SLUG,
                }
            )
        sibling_slugs = {str(item) for item in payload.get("sibling_repo_slugs", []) if str(item)}
        for slug in sorted(EXPECTED_SIBLING_SLUGS.difference(sibling_slugs)):
            issues.append(
                {
                    "path": str(CONTRACT_PATH),
                    "label": "missing sibling_repo_slug",
                    "needle": slug,
                }
            )
        required_env_vars = {
            str(item) for item in payload.get("required_env_vars", []) if str(item)
        }
        for env_var in sorted(EXPECTED_ENV_VARS.difference(required_env_vars)):
            issues.append(
                {
                    "path": str(CONTRACT_PATH),
                    "label": "missing required_env_var",
                    "needle": env_var,
                }
            )
        required_release_inputs = {
            str(item) for item in payload.get("required_release_inputs", []) if str(item)
        }
        for input_name in sorted(EXPECTED_RELEASE_INPUTS.difference(required_release_inputs)):
            issues.append(
                {
                    "path": str(CONTRACT_PATH),
                    "label": "missing required_release_input",
                    "needle": input_name,
                }
            )

    rendered = json.dumps({"passed": len(issues) == 0, "issues": issues}, indent=2) + "\n"
    if issues:
        sys.stderr.write(rendered)
        return 1
    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
