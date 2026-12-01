"""Lambda code asset: crawl2rag package + chosen config files + pydantic/pyyaml.

Bundles locally with pip (cross-installing arm64 wheels), so `cdk synth` works
without Docker; falls back to the Lambda Python bundling image if that fails.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import jsii
from aws_cdk import BundlingOptions, ILocalBundling
from aws_cdk import aws_lambda as lambda_

ROOT = Path(__file__).resolve().parents[1]
REQUIREMENTS = "requirements-lambda.txt"
ASSET_EXCLUDE = [
    ".venv", ".git", "cdk.out", "tests", "eval", "scripts", "infra", "docker", "docs", "web", "demo",
    "**/__pycache__", ".pytest_cache", "*.md", ".env", "*.xlsx",
]


@jsii.implements(ILocalBundling)
class LocalPipBundling:
    def __init__(self, sites_file: str, schema_file: str):
        self.sites_file = sites_file
        self.schema_file = schema_file

    def try_bundle(self, output_dir: str, *, image=None, **_kwargs) -> bool:  # noqa: ANN001
        try:
            subprocess.run(
                [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                 "--target", output_dir, "--platform", "manylinux2014_aarch64", "--implementation", "cp",
                 "--python-version", "3.12", "--only-binary=:all:", "-r", str(ROOT / REQUIREMENTS)],
                check=True,
            )
            shutil.copytree(ROOT / "src" / "crawl2rag", Path(output_dir) / "crawl2rag",
                            ignore=shutil.ignore_patterns("__pycache__"), dirs_exist_ok=True)
            config_dir = Path(output_dir) / "config"
            config_dir.mkdir(exist_ok=True)
            shutil.copyfile(ROOT / self.sites_file, config_dir / "sites.yaml")
            shutil.copyfile(ROOT / self.schema_file, config_dir / "metadata_schema.json")
            return True
        except Exception as exc:  # noqa: BLE001 - fall back to Docker bundling
            print(f"local bundling failed ({exc}); falling back to Docker", file=sys.stderr)
            return False


def lambda_code(sites_file: str, schema_file: str) -> lambda_.Code:
    docker_cmd = (
        f"pip install --no-cache-dir -r {REQUIREMENTS} -t /asset-output && "
        "cp -r src/crawl2rag /asset-output/ && mkdir -p /asset-output/config && "
        f"cp {sites_file} /asset-output/config/sites.yaml && "
        f"cp {schema_file} /asset-output/config/metadata_schema.json"
    )
    return lambda_.Code.from_asset(
        str(ROOT),
        exclude=ASSET_EXCLUDE,
        bundling=BundlingOptions(
            image=lambda_.Runtime.PYTHON_3_12.bundling_image,
            platform="linux/arm64",
            command=["bash", "-c", docker_cmd],
            local=LocalPipBundling(sites_file, schema_file),
        ),
    )
