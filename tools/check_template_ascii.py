#!/usr/bin/env python3
"""CI guard: no non-ASCII characters in synthesized CloudFormation.

CloudFormation DOWNGRADES non-ASCII characters when it stores a template
string: an em-dash goes in and a literal "?" comes back out. The deployed
value therefore never matches the source, and every future `cdk diff`
reports the same pending change forever — a phantom diff that buries the
real ones.

Worse, `cdk diff` HIDES this class by default. It prints

    Omitted 1 changes because they are likely mangled non-ASCII characters

and then reports "There were no differences" anyway. Only `--strict`
shows it. That is how the 2026-10-25 sweep (6f96c37) looked complete
while both stacks still carried a pending AlarmDescription change: the
sweep fixed the two properties we knew about (stack descriptions,
CfnOutput descriptions) and nothing could tell us about the third.

So this guard checks the SYNTHESIZED TEMPLATES, not the TypeScript. Any
string that reaches CloudFormation is in scope no matter which property
carries it, which is exactly the generality the hand sweep lacked.

Fix a violation by using ASCII in the template-bound string ("-" for an
em-dash, "..." for an ellipsis). Comments and synth-time error messages
keep their typography — they never reach a template.

Run: `python tools/check_template_ascii.py [dir-or-file ...]`
     (default: infra/cdk.out; exit 0 = clean). Needs a prior `cdk synth`.
"""

import json
import sys
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TARGET = ROOT / "infra" / "cdk.out"

# Escape hatch, empty on purpose: JSON-pointer-ish paths to allow through
# (e.g. "Resources.Foo.Properties.Bar"). A deliberate non-ASCII value in a
# template would also need a note on why CFN's downgrade is acceptable
# there — the phantom diff does not go away just because it was expected.
_ALLOWED_PATHS: set[str] = set()


def _offenders(s: str) -> list[str]:
    """Human-readable description of each non-ASCII char in s."""
    out = []
    for ch in dict.fromkeys(c for c in s if ord(c) > 127):
        name = unicodedata.name(ch, "unnamed")
        out.append(f"{ch!r} (U+{ord(ch):04X} {name})")
    return out


def _walk(node: object, path: str):
    """Yield (path, string) for every string in the template — values AND
    keys, since a logical id or property name could carry one too."""
    if isinstance(node, dict):
        for k, v in node.items():
            if isinstance(k, str):
                yield f"{path}.{k}", k
            yield from _walk(v, f"{path}.{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _walk(v, f"{path}[{i}]")
    elif isinstance(node, str):
        yield path, node


def check_template(f: Path) -> list[str]:
    problems = []
    try:
        template = json.loads(f.read_text())
    except (OSError, json.JSONDecodeError) as e:
        return [f"{f.name}: could not read as JSON ({e})"]
    for path, s in _walk(template, ""):
        bad = _offenders(s)
        if not bad or path.lstrip(".") in _ALLOWED_PATHS:
            continue
        problems.append(
            f"{f.name}{path}: {', '.join(bad)}\n"
            f"      in: {s if len(s) <= 110 else s[:107] + '...'}"
        )
    return problems


def main(argv: list[str]) -> int:
    targets = [Path(a) for a in argv[1:]] or [DEFAULT_TARGET]
    files: list[Path] = []
    for t in targets:
        if t.is_dir():
            files.extend(sorted(t.glob("*.template.json")))
        elif t.exists():
            files.append(t)

    # A guard that passes when it checked nothing is not a guard. CI runs
    # this after `cdk synth`, so an empty cdk.out means the synth step
    # moved or failed, not that the templates are clean.
    if not files:
        print(
            f"No *.template.json found in {', '.join(str(t) for t in targets)} — "
            "run `cdk synth` first (a guard with nothing to check is not a pass).",
            file=sys.stderr,
        )
        return 1

    problems = [p for f in files for p in check_template(f)]
    if problems:
        print("Non-ASCII characters in synthesized CloudFormation:\n", file=sys.stderr)
        for p in problems:
            print(f"  x {p}", file=sys.stderr)
        print(
            "\nCloudFormation stores these downgraded (em-dash -> '?'), so the "
            "deployed value can never match the source and every later `cdk diff` "
            "reports the same phantom change — hidden unless you pass --strict. "
            "Use ASCII in template-bound strings; comments keep their typography.",
            file=sys.stderr,
        )
        return 1

    print(
        f"Template ASCII OK ({len(files)} template(s) checked; "
        "no phantom-diff characters)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
