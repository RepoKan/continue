#!/usr/bin/env python3
import pathlib
import re
import sys

REQUIRED_HEADINGS = [
    "# KTC Payment Change Review",
    "## Executive summary",
    "## Inspection identity",
    "## Findings",
    "## Validation matrix",
    "## Rollback",
    "## Evidence gaps",
    "## Final verdict",
]

VERDICTS = [
    "READY TO APPLY",
    "HOLD - IMPACT NOT PROVEN",
    "BLOCK - BUSINESS RULE VIOLATION",
    "NO CHANGE REQUIRED",
]


def without_fenced_code(text: str) -> str:
    lines = []
    in_fence = False
    fence_char = ""
    for line in text.splitlines():
        match = re.match(r"^\s*(```+|~~~+)", line)
        if match:
            marker = match.group(1)[0]
            if not in_fence:
                in_fence = True
                fence_char = marker
            elif marker == fence_char:
                in_fence = False
                fence_char = ""
            continue
        if not in_fence:
            lines.append(line)
    return "\n".join(lines)


def section_lines(lines: list[str], heading: str) -> list[str]:
    start = None
    for index, line in enumerate(lines):
        if line.strip() == heading:
            start = index + 1
            break
    if start is None:
        return []
    result = []
    for line in lines[start:]:
        if re.match(r"^\s*#{1,6}\s+", line):
            break
        result.append(line)
    return result


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: validate_review_report.py <report.md>", file=sys.stderr)
        return 2

    path = pathlib.Path(sys.argv[1])
    if not path.is_file():
        print(f"error: file not found: {path}", file=sys.stderr)
        return 2

    text = path.read_text(encoding="utf-8")
    visible = without_fenced_code(text)
    lines = visible.splitlines()
    errors = []

    stripped_lines = {line.strip() for line in lines}
    for heading in REQUIRED_HEADINGS:
        if heading not in stripped_lines:
            errors.append(f"missing heading: {heading}")

    verdict_lines = section_lines(lines, "## Final verdict")
    found = []
    if verdict_lines:
        for line in verdict_lines:
            candidate = line.strip()
            if candidate.startswith(("- ", "* ")):
                candidate = candidate[2:].strip()
            candidate = candidate.strip("`").strip()
            if candidate in VERDICTS:
                found.append(candidate)
    if len(found) != 1:
        errors.append("final verdict section must contain exactly one allowed verdict on its own line")

    if len(found) == 1 and found[0] == "HOLD - IMPACT NOT PROVEN" and "## Evidence gaps" not in stripped_lines:
        errors.append("HOLD verdict requires an Evidence gaps section")

    if errors:
        print("INVALID")
        for item in errors:
            print(f"- {item}")
        return 1

    print("VALID")
    print(f"verdict: {found[0]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
