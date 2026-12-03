import argparse
import os
import subprocess
from pathlib import PurePosixPath


TESTS_DIR = PurePosixPath("frontend/src/tests")
LEGACY_TESTS = {
    TESTS_DIR / "project/utils.test.js",
    TESTS_DIR / "portal/color-utils.test.js",
}


def main():
    parser = argparse.ArgumentParser(description="Check frontend test locations.")
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--staged", action="store_true", help="Check the Git index")
    modes.add_argument("--pr", nargs=2, metavar=("BASE_SHA", "HEAD_SHA"), help="Check a PR diff")
    args = parser.parse_args()

    if args.staged:
        diff_range = ["--cached"]
    else:
        base, head = args.pr
        diff_range = [f"{base}...{head}"]

    # Check rename destinations by treating each rename as a deletion and addition.
    changed = subprocess.check_output([
        "git", "diff", "--name-only", "--no-renames", "--diff-filter=AMT", "-z",
        *diff_range, "--", "frontend/src/",
    ])

    forbidden = []
    for entry in filter(None, changed.split(b"\0")):
        path = PurePosixPath(os.fsdecode(entry))
        # Match the Jest test conventions in frontend/package.json.
        if path.suffix not in {".js", ".jsx", ".ts", ".tsx"}:
            continue
        if not (
            path.stem.endswith((".test", ".spec"))
            or "__tests__" in path.parent.parts
        ):
            continue

        in_utils = (
            path.is_relative_to(TESTS_DIR)
            and "utils" in path.parent.relative_to(TESTS_DIR).parts
        )
        if not in_utils and path not in LEGACY_TESTS:
            forbidden.append(path)

    if forbidden:
        prefix = "" if args.staged else "::error::"
        print(f"{prefix}Frontend tests must be under a utils directory in {TESTS_DIR}/")
        for path in forbidden:
            print(f"  {str(path)!r}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
