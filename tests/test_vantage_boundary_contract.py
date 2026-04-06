from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "ci" / "check_vantage_boundary_contract.py"


def test_boundary_contract_passes_for_canonical_payload(tmp_path: Path) -> None:
    repo_root = tmp_path / "vantage-corpus"
    contract_path = repo_root / "contracts" / "platform_boundary" / "boundary_contract.json"
    contract_path.parent.mkdir(parents=True, exist_ok=True)
    contract_path.write_text(
        json.dumps(
            {
                "audit_version": 1,
                "canonical_repo_name": "Vantage Corpus",
                "canonical_repo_slug": "vantage-corpus",
                "platform_repo_slug": "vantage-platform",
                "sibling_repo_slugs": ["vantage-parser", "vantage-extraction"],
                "required_env_vars": [
                    "VANTAGE_PLATFORM_ROOT",
                    "VANTAGE_CORPUS_ROOT",
                    "VANTAGE_PARSER_ROOT",
                    "VANTAGE_EXTRACTION_ROOT",
                    "VANTAGE_RELEASE_CACHE_ROOT",
                ],
                "required_release_inputs": [
                    "VANTAGE_CORPUS_MANIFEST_URI",
                    "VANTAGE_RAW_ASSET_MIRROR_URI",
                    "VANTAGE_PARSER_RELEASE_URI",
                ],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["VANTAGE_BOUNDARY_CONTRACT_ROOT"] = str(repo_root)
    result = subprocess.run(
        [sys.executable, str(SCRIPT_PATH)],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert '"passed": true' in result.stdout.lower()


def test_boundary_contract_fails_when_required_values_are_missing(tmp_path: Path) -> None:
    repo_root = tmp_path / "vantage-corpus"
    contract_path = repo_root / "contracts" / "platform_boundary" / "boundary_contract.json"
    contract_path.parent.mkdir(parents=True, exist_ok=True)
    contract_path.write_text(
        json.dumps(
            {
                "audit_version": 1,
                "canonical_repo_name": "Vantage Corpus",
                "canonical_repo_slug": "agent",
                "platform_repo_slug": "vantage-platform",
                "sibling_repo_slugs": ["vantage-parser"],
                "required_env_vars": ["VANTAGE_PLATFORM_ROOT"],
                "required_release_inputs": ["VANTAGE_CORPUS_MANIFEST_URI"],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["VANTAGE_BOUNDARY_CONTRACT_ROOT"] = str(repo_root)
    result = subprocess.run(
        [sys.executable, str(SCRIPT_PATH)],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "canonical_repo_slug" in result.stderr
    assert "VANTAGE_CORPUS_ROOT" in result.stderr
