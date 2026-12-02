"""Standalone tier-aware CLI runner for the opaque-box wechat-ai-cs E2E suite."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys

E2E_DIR: Path = Path(__file__).resolve().parent
PROJECT_ROOT: Path = E2E_DIR.parent.parent


def _parse_args(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(
        description="Run opaque-box E2E tests for wechat-ai-cs.",
    )
    parser.add_argument(
        "--tier",
        choices=["1", "2", "3", "4", "all"],
        default="all",
        help="Select E2E tier to execute (default: all).",
    )
    parser.add_argument(
        "--require-browser",
        action="store_true",
        help="Fail instead of skipping if Playwright / Microsoft Edge is unavailable.",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Omit -v verbose output from pytest.",
    )
    return parser.parse_known_args(argv)


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))

    try:
        import pytest
    except ImportError:
        venv_python = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
        if (
            venv_python.is_file()
            and Path(sys.executable).resolve() != venv_python.resolve()
        ):
            proc = subprocess.run(
                [str(venv_python), "-m", "tests.e2e.run_e2e", *raw_argv],
                cwd=str(PROJECT_ROOT),
            )
            return int(proc.returncode)

        print(
            "Error: 'pytest' is not installed in the current Python environment "
            f"({sys.executable}), and '{venv_python}' was not found.\n"
            "请先安装依赖或使用项目虚拟环境运行：\n"
            "  .venv\\Scripts\\python.exe -m tests.e2e.run_e2e --tier all",
            file=sys.stderr,
        )
        return 2

    args, extra_args = _parse_args(raw_argv)

    if args.require_browser:
        os.environ["E2E_REQUIRE_BROWSER"] = "1"

    pytest_args: list[str] = [str(E2E_DIR)]
    if args.tier != "all":
        pytest_args.extend(["-m", f"tier{args.tier}"])
    if not args.quiet:
        pytest_args.append("-v")
    pytest_args.extend(extra_args)

    return int(pytest.main(pytest_args))


if __name__ == "__main__":
    raise SystemExit(main())
