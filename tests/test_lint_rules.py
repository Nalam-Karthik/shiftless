import pytest

from shiftless.lint.cli import main
from shiftless.lint.rules import lint_sql

LT = "SET lock_timeout = '500ms';\n"


def codes(sql: str) -> list[str]:
    return [f.rule.code for f in lint_sql(sql)]


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("CREATE INDEX ix ON patients (email);", ["SL001"]),
        ("CREATE INDEX CONCURRENTLY ix ON patients (email);", []),
        ("BEGIN; CREATE INDEX CONCURRENTLY ix ON patients (email); COMMIT;", ["SL002"]),
        ("BEGIN; DROP INDEX CONCURRENTLY ix; COMMIT;", ["SL002"]),
        (LT + "ALTER TABLE patients ALTER COLUMN phone SET NOT NULL;", ["SL003"]),
        (
            LT + "ALTER TABLE patients ADD CONSTRAINT c CHECK (phone IS NOT NULL) NOT VALID;"
            "ALTER TABLE patients VALIDATE CONSTRAINT c;"
            "ALTER TABLE patients ALTER COLUMN phone SET NOT NULL;",
            [],
        ),
        (LT + "ALTER TABLE patients ADD COLUMN token uuid DEFAULT gen_random_uuid();", ["SL004"]),
        (LT + "ALTER TABLE patients ADD COLUMN flag boolean NOT NULL;", ["SL004"]),
        (LT + "ALTER TABLE patients ADD COLUMN flag boolean NOT NULL DEFAULT false;", []),
        (LT + "ALTER TABLE patients ADD COLUMN seen_at timestamptz DEFAULT now();", []),  # now() is stable
        (LT + "ALTER TABLE patients ADD CONSTRAINT c CHECK (length(mrn) > 2);", ["SL005"]),
        (LT + "ALTER TABLE visits ADD CONSTRAINT fk FOREIGN KEY (pid) REFERENCES patients (id);", ["SL005"]),
        (
            LT + "ALTER TABLE visits ADD CONSTRAINT fk FOREIGN KEY (pid) REFERENCES patients (id) NOT VALID;",
            [],
        ),
        (LT + "ALTER TABLE patients ALTER COLUMN id TYPE bigint;", ["SL006"]),
        ("ALTER TABLE patients RENAME COLUMN phone TO mobile;", ["SL007"]),
        ("ALTER TABLE patients RENAME TO people;", ["SL007"]),
        ("UPDATE patients SET phone = trim(phone);", ["SL008"]),
        ("DELETE FROM patients WHERE email IS NULL;", ["SL008"]),
        ("ALTER TABLE patients ADD COLUMN note text;", ["SL009"]),
        (LT + "ALTER TABLE patients DROP COLUMN phone;", ["SL010"]),
        (LT + "ALTER TABLE patients ADD CONSTRAINT u UNIQUE (email);", ["SL011"]),
        (LT + "ALTER TABLE patients ADD CONSTRAINT u UNIQUE USING INDEX ix_u;", []),
    ],
)
def test_rules(sql, expected):
    assert codes(sql) == expected


def test_tables_created_in_the_same_migration_are_exempt():
    sql = (
        "CREATE TABLE visits (id bigint, pid bigint, note text);"
        "CREATE INDEX ix_visits_pid ON visits (pid);"
        "ALTER TABLE visits ALTER COLUMN note SET NOT NULL;"
        "UPDATE visits SET note = '';"
        "ALTER TABLE visits RENAME COLUMN note TO memo;"
    )
    assert codes(sql) == []


def test_alembic_version_bookkeeping_is_ignored():
    assert codes("UPDATE alembic_version SET version_num='0002' WHERE version_num = '0001';") == []


def test_finding_points_at_the_statement_line():
    [finding] = lint_sql("SELECT 1;\n\n\nCREATE INDEX ix ON patients (email);")
    assert finding.line == 4
    assert finding.statement == "CREATE INDEX ix ON patients (email)"


def test_ignore_list():
    assert lint_sql("CREATE INDEX ix ON patients (email);", ignore=frozenset({"SL001"})) == []


def test_cli_fails_the_unsafe_chain_and_passes_the_safe_one(capsys):
    assert main(["-n", "unsafe"]) == 1
    out = capsys.readouterr().out
    assert "SL001" in out and "SL003" in out and "SL008" in out
    assert main([]) == 0
    assert "0 error(s)" in capsys.readouterr().out


def test_cli_since_lints_only_newer_revisions(capsys):
    assert main(["--since", "0004"]) == 0
    assert "1 migration(s)" in capsys.readouterr().out


def test_cli_github_format_and_sql_files(tmp_path, capsys):
    f = tmp_path / "change.sql"
    f.write_text("CREATE INDEX ix ON patients (email);")
    assert main([str(f), "--format", "github"]) == 1
    assert capsys.readouterr().out.startswith(f"::error file={f},title=SL001")
