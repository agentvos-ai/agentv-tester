"""Run the standard CodeQL Python suite against the Git index."""

import json
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

PYTHON_QUERY_SUITE = "codeql/python-queries:codeql-suites/python-code-scanning.qls"


def main() -> int:
    local_bundle = Path(".agent_workspace") / "tools" / "codeql"
    codeql = shutil.which("codeql") or shutil.which(
        "codeql", path=str(local_bundle.resolve())
    )
    if codeql is None:
        print("Install the CodeQL CLI bundle and add codeql to PATH.", file=sys.stderr)
        return 1

    try:
        with TemporaryDirectory(prefix="agentv-codeql-") as directory:
            workspace = Path(directory)
            source = workspace / "source"
            source.mkdir()
            # Use the index so the analysis matches the content Git will commit.
            subprocess.run(
                ["git", "checkout-index", "--all", f"--prefix={source.as_posix()}/"],
                check=True,
            )

            database = workspace / "database"
            report = workspace / "codeql.sarif"
            subprocess.run(
                [
                    codeql,
                    "database",
                    "create",
                    str(database),
                    "--language=python",
                    "--build-mode=none",
                    f"--source-root={source}",
                ],
                check=True,
            )
            subprocess.run(
                [
                    codeql,
                    "database",
                    "analyze",
                    str(database),
                    PYTHON_QUERY_SUITE,
                    "--format=sarifv2.1.0",
                    f"--output={report}",
                ],
                check=True,
            )
            runs = json.loads(report.read_text(encoding="utf-8"))["runs"]
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError) as error:
        print(f"CodeQL scan failed ({error})", file=sys.stderr)
        return 1

    for run in runs:
        for finding in run.get("results", []):
            print(f"{finding['ruleId']} {finding['message']['text']}")
            for location in finding.get("locations", []):
                physical = location.get("physicalLocation", {})
                uri = physical.get("artifactLocation", {}).get("uri", "")
                line = physical.get("region", {}).get("startLine")
                if uri:
                    print(f"  {uri}:{line}" if line is not None else f"  {uri}")

    return int(any(run.get("results") for run in runs))


if __name__ == "__main__":
    sys.exit(main())
