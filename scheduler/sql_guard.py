"""Validation for ad-hoc SQL written by an agent.

This is the first of three independent layers. A query that passes still runs as a role
that can only SELECT from two tables, inside a READ ONLY transaction with a timeout.

Everything is an allowlist: any syntax node, function, type or table not named here is
rejected, so new or obscure Postgres syntax fails closed. The SQL that runs is
regenerated from the validated tree, never the original text.
"""

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from .domain import QueryRejected

TABLES = {"appointments", "appointment_members"}
MAX_SQL_LENGTH = 4000
MAX_PARAMS = 50

_NODES = {
    exp.Select, exp.Union, exp.Intersect, exp.Except, exp.Subquery, exp.With, exp.CTE,
    exp.From, exp.Join, exp.Where, exp.Group, exp.Having, exp.Order, exp.Ordered,
    exp.Limit, exp.Offset, exp.Distinct, exp.Filter,
    exp.Table, exp.TableAlias, exp.Alias, exp.Column, exp.Identifier, exp.Star, exp.Var, exp.Tuple,
    exp.Literal, exp.Parameter, exp.Null, exp.Boolean, exp.Interval,
    exp.And, exp.Or, exp.Not, exp.Paren,
    exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Is, exp.In, exp.Between,
    exp.Like, exp.ILike, exp.Exists, exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Neg,
    exp.Case, exp.If, exp.Cast, exp.DataType,
    # Functions
    exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max, exp.Coalesce, exp.Nullif, exp.Round,
    exp.Lower, exp.Upper, exp.Length, exp.Extract, exp.TimestampTrunc, exp.CurrentTimestamp,
    exp.Window, exp.RowNumber,
}  # fmt: skip
_TYPES = {"INT", "BIGINT", "DECIMAL", "DOUBLE", "TEXT", "VARCHAR", "BOOLEAN", "DATE", "TIMESTAMPTZ", "UUID", "INTERVAL"}


def validate(sql: str, params: list, row_limit: int) -> str:
    """Return safe SQL to run, or raise QueryRejected saying what to fix."""
    if len(sql) > MAX_SQL_LENGTH:
        raise QueryRejected(f"Query is longer than {MAX_SQL_LENGTH} characters")
    if len(params) > MAX_PARAMS:
        raise QueryRejected(f"More than {MAX_PARAMS} parameters")
    try:
        statements = sqlglot.parse(sql, dialect="postgres")
    except (SqlglotError, RecursionError) as e:
        raise QueryRejected("Could not parse the query as PostgreSQL") from e
    if len(statements) != 1 or statements[0] is None:
        raise QueryRejected("Exactly one statement is allowed")
    tree = statements[0]
    if not isinstance(tree, (exp.Select, exp.SetOperation)):
        raise QueryRejected("Only SELECT queries are allowed")

    ctes = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
    if bad := {c for c in ctes if c in TABLES or c.startswith("pg_")}:
        raise QueryRejected(f"CTE name not allowed: {', '.join(sorted(bad))}")

    used_params = set()
    for node in tree.walk():
        _check_node(node, ctes)
        if isinstance(node, exp.Parameter):
            used_params.add(_param_index(node))
    if used_params != set(range(1, len(params) + 1)):
        raise QueryRejected("Placeholders must be $1..$n and match the number of params")

    inner = tree.sql(dialect="postgres", comments=False)
    return f"SELECT * FROM ({inner}) AS q LIMIT {row_limit + 1}"


def _param_index(node: exp.Parameter) -> int:
    index = node.this
    if isinstance(index, exp.Literal) and not index.is_string and index.this.isdigit():
        return int(index.this)
    raise QueryRejected("Placeholders must be numbered: $1, $2, ...")


def _check_node(node: exp.Expression, ctes: set[str]) -> None:
    if type(node) not in _NODES:
        what = node.name if isinstance(node, exp.Anonymous) else type(node).__name__
        raise QueryRejected(f"Not allowed in a read-only query: {what}")

    if isinstance(node, exp.Literal) and node.is_string and not isinstance(node.parent, exp.Interval):
        raise QueryRejected("Pass text values through params ($1, $2, ...) instead of writing them in the SQL")

    if isinstance(node, exp.Table):
        if not isinstance(node.this, exp.Identifier):
            raise QueryRejected("Table functions are not allowed")
        if node.catalog or node.db not in ("", "public"):
            raise QueryRejected("Only the public schema can be queried")
        if node.name.lower() not in TABLES | ctes:
            raise QueryRejected(f"Unknown table {node.name!r}. Available: {', '.join(sorted(TABLES))}")

    if isinstance(node, exp.With) and node.recursive:
        raise QueryRejected("Recursive queries are not allowed")

    if isinstance(node, exp.DataType):
        kind = node.this.value if isinstance(node.this, exp.DataType.Type) else str(node.this)
        if kind not in _TYPES:
            raise QueryRejected(f"Type not allowed: {kind}")
