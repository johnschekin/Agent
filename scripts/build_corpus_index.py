#!/usr/bin/env python3
"""Build a DuckDB corpus index — delegates to build_corpus_ray_v2.py.

This script is a thin wrapper that translates the legacy CLI interface
into the Ray v2 build pipeline.  All corpus builds now go through
``build_corpus_ray_v2.py`` which supports:

  - Local Ray (``--local``) for single-machine builds
  - AWS Ray cluster for distributed builds (~5 min for 3K docs)
  - S3 or local corpus as input
  - Parquet-sharded architecture with checkpoint/resume

Usage (local corpus, local Ray):
    python3 scripts/build_corpus_index.py \\
        --corpus-dir corpus/ \\
        --output corpus_index/corpus.duckdb \\
        --force -v

Usage (S3 corpus, local Ray):
    python3 scripts/build_corpus_ray_v2.py \\
        --bucket edgar-pipeline-documents-216213517387 \\
        --doc-prefix documents-local-3106 \\
        --meta-prefix metadata-local-3106 \\
        --output corpus_index/corpus.duckdb \\
        --local --force -v

Usage (S3 corpus, AWS cluster):
    ray up ray-cluster.yaml --yes
    ray exec ray-cluster.yaml \\
        '/home/ubuntu/venv/bin/python3 /home/ubuntu/agent/scripts/build_corpus_ray_v2.py \\
        --bucket edgar-pipeline-documents-216213517387 \\
        --doc-prefix documents-local-3106 \\
        --meta-prefix metadata-local-3106 \\
        --output /home/ubuntu/corpus_index/corpus.duckdb \\
        --s3-upload s3://edgar-pipeline-documents-216213517387/corpus_index/corpus.duckdb \\
        --batch-size 100 --force -v'
    ray down ray-cluster.yaml --yes
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description="Build DuckDB corpus index (delegates to build_corpus_ray_v2.py)",
    )
    parser.add_argument(
        "--corpus-dir",
        type=Path,
        help="Local corpus directory (contains documents/ and metadata/ sub-dirs)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Path to output DuckDB file",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite output file without confirmation",
    )
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Verbose logging",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Process only first N documents (for testing)",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=100,
        help="Documents per Parquet shard batch (default: 100)",
    )
    parser.add_argument(
        "--one-per-cik",
        action="store_true",
        help="Keep only the most recent filing per CIK",
    )
    # Legacy args accepted but ignored
    parser.add_argument("--workers", type=int, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--incremental", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--tables", type=str, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--manifest", type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--template-classifications", type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--anomaly-output", type=Path, default=None, help=argparse.SUPPRESS)

    args = parser.parse_args()

    # Warn about legacy args
    if args.workers is not None:
        print("WARNING: --workers is ignored; Ray manages parallelism automatically", file=sys.stderr)
    if args.incremental:
        print("WARNING: --incremental is ignored; use checkpoint/resume in build_corpus_ray_v2.py", file=sys.stderr)
    if args.tables is not None:
        print("WARNING: --tables is ignored; Ray v2 always rebuilds all tables", file=sys.stderr)

    # Build the Ray v2 command
    ray_v2_script = Path(__file__).resolve().parent / "build_corpus_ray_v2.py"
    if not ray_v2_script.exists():
        print(f"ERROR: {ray_v2_script} not found", file=sys.stderr)
        sys.exit(1)

    cmd = [
        sys.executable,
        str(ray_v2_script),
        "--local",
        "--output", str(args.output.resolve()),
    ]

    if args.corpus_dir:
        cmd.extend(["--local-corpus", str(args.corpus_dir.resolve())])
        cmd.extend(["--doc-prefix", "documents"])
        cmd.extend(["--meta-prefix", "metadata"])
    else:
        print("ERROR: --corpus-dir is required for local builds", file=sys.stderr)
        sys.exit(1)

    if args.force:
        cmd.append("--force")
    if args.verbose:
        cmd.append("--verbose")
    if args.limit is not None:
        cmd.extend(["--limit", str(args.limit)])
    if args.batch_size:
        cmd.extend(["--batch-size", str(args.batch_size)])
    if args.one_per_cik:
        cmd.append("--one-per-cik")

    print(f"Delegating to Ray v2 build: {' '.join(cmd)}", file=sys.stderr)

    env = os.environ.copy()
    # Ensure PYTHONPATH includes src/
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    existing = env.get("PYTHONPATH", "")
    if src_dir not in existing:
        env["PYTHONPATH"] = f"{src_dir}:{existing}" if existing else src_dir

    result = subprocess.run(cmd, env=env)
    sys.exit(result.returncode)


if __name__ == "__main__":
    main()
