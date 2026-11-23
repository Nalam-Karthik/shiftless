"""shiftless-lint: lint each Alembic revision's rendered SQL, or plain .sql files.

  shiftless-lint                         # every revision of alembic.ini [alembic]
  shiftless-lint -n unsafe               # another section of alembic.ini
  shiftless-lint --since c3e5a7b90003    # only revisions after this one (e.g. what a PR adds)
  shiftless-lint path/to/change.sql
  shiftless-lint --format github         # ::error annotations for GitHub Actions

Each revision is rendered on its own (`upgrade <down>:<rev> --sql`), so "created in this
migration" means this revision: a table from an earlier revision already has production data.
Exit status 1 if any error-level finding is reported.
"""

import argparse
import io
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from shiftless.lint.rules import Finding, Severity, lint_sql


@dataclass(frozen=True)
class Target:
    name: str  # revision id or file path
    path: str
    sql: str


def render_revision(cfg_path: str, section: str, revision: str, down: str | None) -> str:
    buffer = io.StringIO()
    cfg = Config(cfg_path, ini_section=section, output_buffer=buffer)
    command.upgrade(cfg, f"{down}:{revision}" if down else revision, sql=True)
    return buffer.getvalue()


def alembic_targets(cfg_path: str, section: str, since: str | None) -> list[Target]:
    script = ScriptDirectory.from_config(Config(cfg_path, ini_section=section))
    revisions = list(reversed(list(script.walk_revisions())))  # base -> head
    if since:
        ids = [r.revision for r in revisions]
        revisions = revisions[ids.index(since) + 1 :]
    return [
        Target(
            rev.revision,
            os.path.relpath(rev.path),
            render_revision(cfg_path, section, rev.revision, rev.down_revision),
        )
        for rev in revisions
    ]


def report(target: Target, findings: list[Finding], fmt: str) -> None:
    for f in findings:
        if fmt == "github":
            print(f"::{f.rule.severity} file={target.path},title={f.rule.code} {f.rule.title}::{f.rule.fix}")
        else:
            print(f"{target.path} [{target.name}]\n  {f}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="shiftless-lint")
    parser.add_argument("files", nargs="*", help=".sql files; default: the Alembic revisions")
    parser.add_argument("-c", "--config", default="alembic.ini")
    parser.add_argument("-n", "--name", default="alembic", help="alembic.ini section")
    parser.add_argument("--since", help="lint only revisions after this one")
    parser.add_argument("--ignore", default="", help="comma-separated rule codes")
    parser.add_argument("--format", choices=["text", "github"], default="text")
    args = parser.parse_args(argv)

    ignore = frozenset(code.strip() for code in args.ignore.split(",") if code.strip())
    targets = (
        [Target(f, f, Path(f).read_text()) for f in args.files]
        if args.files
        else alembic_targets(args.config, args.name, args.since)
    )
    errors = warnings = 0
    for target in targets:
        findings = lint_sql(target.sql, ignore)
        report(target, findings, args.format)
        errors += sum(f.rule.severity == Severity.ERROR for f in findings)
        warnings += sum(f.rule.severity == Severity.WARNING for f in findings)
    print(f"shiftless-lint: {len(targets)} migration(s), {errors} error(s), {warnings} warning(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
