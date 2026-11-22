"""Static checks for migration SQL that would block traffic or break the running app.

Input is the SQL a migration actually executes (Alembic renders it with `upgrade --sql`), parsed
with pglast, which wraps libpg_query, i.e. Postgres's own parser. So the checks see exactly the
statements Postgres will run, not regex guesses at Python code.

Each rule is about a lock or a rewrite:
  ACCESS EXCLUSIVE  blocks reads and writes   (most ALTER TABLE forms)
  SHARE             blocks writes             (CREATE INDEX)
  rewrite / scan    holds that lock for time proportional to table size
A table created earlier in the same migration is exempt: it's new and empty, so nobody is
waiting on it.
"""

from dataclasses import dataclass, field
from enum import StrEnum

from pglast import ast, parse_sql
from pglast.enums import AlterTableType, ConstrType, ObjectType, TransactionStmtKind


class Severity(StrEnum):
    ERROR = "error"
    WARNING = "warning"


@dataclass(frozen=True)
class Rule:
    code: str
    severity: Severity
    title: str
    fix: str


RULES = {
    r.code: r
    for r in [
        Rule(
            "SL001",
            Severity.ERROR,
            "CREATE INDEX without CONCURRENTLY",
            "takes a SHARE lock: every INSERT/UPDATE/DELETE waits for the whole index build. Use "
            "CREATE INDEX CONCURRENTLY in an autocommit block (postgresql_concurrently=True).",
        ),
        Rule(
            "SL002",
            Severity.ERROR,
            "CONCURRENTLY inside a transaction",
            "Postgres refuses CREATE/DROP INDEX CONCURRENTLY in a transaction block. Wrap it in "
            "op.get_context().autocommit_block().",
        ),
        Rule(
            "SL003",
            Severity.ERROR,
            "SET NOT NULL without a validated CHECK",
            "scans the whole table under ACCESS EXCLUSIVE. First ADD CONSTRAINT ... CHECK (col IS "
            "NOT NULL) NOT VALID, then VALIDATE CONSTRAINT (doesn't block reads or writes); "
            "Postgres 12+ then skips the scan for SET NOT NULL.",
        ),
        Rule(
            "SL004",
            Severity.ERROR,
            "ADD COLUMN that rewrites or fails",
            "a volatile DEFAULT (random(), gen_random_uuid(), clock_timestamp()) rewrites every row "
            "under ACCESS EXCLUSIVE, and NOT NULL without a DEFAULT fails on a non-empty table. Add "
            "the column nullable, backfill in batches, then add the constraint.",
        ),
        Rule(
            "SL005",
            Severity.ERROR,
            "constraint added without NOT VALID",
            "validates every existing row while holding the lock. Add it NOT VALID (only new rows "
            "are checked), then VALIDATE CONSTRAINT in a later step.",
        ),
        Rule(
            "SL006",
            Severity.ERROR,
            "column type change",
            "most type changes rewrite the table under ACCESS EXCLUSIVE. Add a new column, "
            "dual-write, backfill, switch reads, then drop the old column.",
        ),
        Rule(
            "SL007",
            Severity.ERROR,
            "rename of a column or table",
            "the running app still uses the old name and starts failing the moment this commits. "
            "Expand/contract: add the new name, write both, migrate reads, drop the old one later.",
        ),
        Rule(
            "SL008",
            Severity.WARNING,
            "data backfill inside the migration",
            "one UPDATE/DELETE over an existing table locks every row it touches until the "
            "migration commits. Run it as a batched backfill (shiftless-backfill) outside the "
            "migration.",
        ),
        Rule(
            "SL009",
            Severity.WARNING,
            "no lock_timeout before DDL",
            "if a long transaction holds the table, the ALTER queues behind it, and every query "
            "after it queues behind the ALTER, so the whole table stalls. SET lock_timeout first and "
            "retry instead of waiting.",
        ),
        Rule(
            "SL010",
            Severity.WARNING,
            "DROP COLUMN",
            "fine only once no deployed version reads the column (the contract step). Check that "
            "the previous release no longer selects it.",
        ),
        Rule(
            "SL011",
            Severity.ERROR,
            "UNIQUE / PRIMARY KEY built under lock",
            "builds the index while blocking writes. CREATE UNIQUE INDEX CONCURRENTLY first, then "
            "ADD CONSTRAINT ... USING INDEX.",
        ),
    ]
}

VOLATILE_FUNCTIONS = {
    "random",
    "gen_random_uuid",
    "uuid_generate_v4",
    "clock_timestamp",
    "nextval",
    "timeofday",
    "txid_current",
}


@dataclass(frozen=True)
class Finding:
    rule: Rule
    statement: str
    line: int

    def __str__(self) -> str:
        return (
            f"{self.rule.code} {self.rule.severity}: {self.rule.title}\n    {self.statement}\n    fix: {self.rule.fix}"
        )


@dataclass
class _State:
    in_transaction: bool = False
    lock_timeout_set: bool = False
    created: set[str] = field(default_factory=set)
    validated: set[str] = field(default_factory=set)  # tables with a VALIDATE CONSTRAINT so far


def _func_name(node: object) -> str | None:
    if isinstance(node, ast.FuncCall):
        return node.funcname[-1].sval.lower()
    if isinstance(node, ast.TypeCast):
        return _func_name(node.arg)
    return None


def _alter_table(stmt: ast.AlterTableStmt, table: str, st: _State) -> list[str]:
    hits: list[str] = []
    for cmd in stmt.cmds or ():
        sub = cmd.subtype
        if sub == AlterTableType.AT_SetNotNull and table not in st.validated:
            hits.append("SL003")
        elif sub == AlterTableType.AT_AddColumn and isinstance(cmd.def_, ast.ColumnDef):
            cons = cmd.def_.constraints or ()
            default = next((c for c in cons if c.contype == ConstrType.CONSTR_DEFAULT), None)
            not_null = any(c.contype == ConstrType.CONSTR_NOTNULL for c in cons)
            if (default is not None and _func_name(default.raw_expr) in VOLATILE_FUNCTIONS) or (
                not_null and default is None
            ):
                hits.append("SL004")
        elif sub == AlterTableType.AT_AddConstraint and isinstance(cmd.def_, ast.Constraint):
            con = cmd.def_
            if con.contype in (ConstrType.CONSTR_CHECK, ConstrType.CONSTR_FOREIGN) and not con.skip_validation:
                hits.append("SL005")
            elif con.contype in (ConstrType.CONSTR_UNIQUE, ConstrType.CONSTR_PRIMARY) and not con.indexname:
                hits.append("SL011")
        elif sub == AlterTableType.AT_ValidateConstraint:
            st.validated.add(table)
        elif sub == AlterTableType.AT_AlterColumnType:
            hits.append("SL006")
        elif sub == AlterTableType.AT_DropColumn:
            hits.append("SL010")
    return hits


def _check(stmt: object, st: _State) -> list[str]:
    """Rule codes violated by one statement; updates the running state."""
    if isinstance(stmt, ast.TransactionStmt):
        if stmt.kind in (TransactionStmtKind.TRANS_STMT_BEGIN, TransactionStmtKind.TRANS_STMT_START):
            st.in_transaction = True
        elif stmt.kind in (TransactionStmtKind.TRANS_STMT_COMMIT, TransactionStmtKind.TRANS_STMT_ROLLBACK):
            st.in_transaction = False
        return []
    if isinstance(stmt, ast.VariableSetStmt):
        if stmt.name == "lock_timeout":
            st.lock_timeout_set = True
        return []
    if isinstance(stmt, ast.CreateStmt):
        st.created.add(stmt.relation.relname)
        return []

    hits: list[str] = []
    if isinstance(stmt, ast.IndexStmt):
        table = stmt.relation.relname
        if stmt.concurrent and st.in_transaction:
            hits.append("SL002")
        if not stmt.concurrent and table not in st.created:
            hits.append("SL001")
        return hits
    if isinstance(stmt, ast.DropStmt) and stmt.concurrent and st.in_transaction:
        return ["SL002"]

    if isinstance(stmt, ast.AlterTableStmt) and stmt.objtype == ObjectType.OBJECT_TABLE:
        table = stmt.relation.relname
        if table in st.created:
            return []
        if not st.lock_timeout_set:
            hits.append("SL009")
        return hits + _alter_table(stmt, table, st)
    if (
        isinstance(stmt, ast.RenameStmt)
        and stmt.renameType in (ObjectType.OBJECT_COLUMN, ObjectType.OBJECT_TABLE)
        and stmt.relation is not None
        and stmt.relation.relname not in st.created
    ):
        return ["SL007"]
    if isinstance(stmt, ast.UpdateStmt | ast.DeleteStmt):
        table = stmt.relation.relname
        if table not in st.created and table != "alembic_version":
            return ["SL008"]
    return hits


def lint_sql(sql: str, ignore: frozenset[str] = frozenset()) -> list[Finding]:
    findings: list[Finding] = []
    st = _State()
    for raw in parse_sql(sql):
        start = raw.stmt_location or 0
        chunk = sql[start : start + raw.stmt_len] if raw.stmt_len else sql[start:]
        start += len(chunk) - len(chunk.lstrip())  # point at the statement, not the blank line before it
        text = " ".join(chunk.split())
        line = sql.count("\n", 0, start) + 1
        for code in _check(raw.stmt, st):
            if code not in ignore:
                findings.append(Finding(RULES[code], text[:160], line))
    return findings
