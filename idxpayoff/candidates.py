"""Candidate index enumeration from a live schema plus the workload SQL text.

The extractor is deliberately lexical: it maps column references in each
statement back to the tables in that statement's FROM and JOIN clauses, and
records the role each column plays (equality, range, join, order). Roles decide
which multi column candidates are worth measuring. Anything the extractor
cannot attribute unambiguously is skipped, and users can always add explicit
candidates through the workload's extra_candidates list.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Set, Tuple

from .workload import Workload

IDENT = r"[A-Za-z_][A-Za-z_0-9]*"
_TABLE_REF = re.compile(
    r"\b(?:from|join)\s+(" + IDENT + r")\s*(?:as\s+(" + IDENT + r")|(" + IDENT + r"))?",
    re.IGNORECASE,
)
_KEYWORDS = {
    "select", "from", "where", "and", "or", "not", "join", "left", "right", "inner",
    "outer", "on", "group", "by", "order", "limit", "offset", "as", "count", "sum",
    "avg", "min", "max", "distinct", "case", "when", "then", "else", "end", "asc",
    "desc", "in", "between", "like", "is", "null", "exists", "union", "all", "having",
    "insert", "into", "values", "update", "set", "delete", "with", "recursive", "cast",
}


@dataclass(frozen=True)
class IndexCandidate:
    table: str
    columns: Tuple[str, ...]

    @property
    def name(self) -> str:
        return "idxpayoff_%s__%s" % (self.table, "_".join(self.columns))

    @property
    def ddl(self) -> str:
        return "CREATE INDEX %s ON %s(%s)" % (self.name, self.table, ", ".join(self.columns))

    @property
    def label(self) -> str:
        return "%s(%s)" % (self.table, ", ".join(self.columns))


def read_schema(conn: sqlite3.Connection) -> Dict[str, List[str]]:
    """Map user table name to its column names."""
    tables = {}
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    for (name,) in rows:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(%s)" % name).fetchall()]
        tables[name] = cols
    return tables


def rowid_aliases(conn: sqlite3.Connection, table: str) -> Set[str]:
    """Columns that are already the rowid, so indexing them buys nothing."""
    aliased = set()
    for row in conn.execute("PRAGMA table_info(%s)" % table).fetchall():
        if row[5] and str(row[2]).upper() == "INTEGER":
            aliased.add(row[1])
    return aliased


def _referenced_tables(sql: str, schema: Dict[str, List[str]]) -> Dict[str, str]:
    """Return alias (and table name) to table name for every table in the SQL."""
    out = {}
    for m in _TABLE_REF.finditer(sql):
        table = m.group(1)
        if table not in schema:
            continue
        alias = m.group(2) or m.group(3)
        out[table] = table
        if alias and alias.lower() not in _KEYWORDS:
            out[alias] = table
    return out


def _roles(sql: str) -> Dict[str, Set[str]]:
    """Map a textual column reference to the set of roles it plays."""
    roles: Dict[str, Set[str]] = {}

    def add(ref: str, role: str) -> None:
        if ref.lower().split(".")[-1] in _KEYWORDS:
            return
        roles.setdefault(ref.lower(), set()).add(role)

    ref = r"((?:" + IDENT + r"\.)?" + IDENT + r")"
    for m in re.finditer(ref + r"\s*={1,2}\s*", sql):
        add(m.group(1), "eq")
    for m in re.finditer(r"={1,2}\s*" + ref, sql):
        add(m.group(1), "eq")
    for m in re.finditer(ref + r"\s*(?:<=|>=|<|>)", sql):
        add(m.group(1), "range")
    for m in re.finditer(ref + r"\s+between\b", sql, re.IGNORECASE):
        add(m.group(1), "range")
    for clause in re.finditer(r"\border\s+by\s+(.+?)(?:\blimit\b|$)", sql, re.IGNORECASE | re.DOTALL):
        for m in re.finditer(ref, clause.group(1)):
            add(m.group(1), "order")
    for clause in re.finditer(
        r"\bgroup\s+by\s+(.+?)(?:\border\b|\blimit\b|\bhaving\b|$)", sql, re.IGNORECASE | re.DOTALL
    ):
        for m in re.finditer(ref, clause.group(1)):
            add(m.group(1), "group")
    for m in re.finditer(ref + r"\s*={1,2}\s*" + ref, sql):
        if "." in m.group(1) and "." in m.group(2):
            add(m.group(1), "join")
            add(m.group(2), "join")
    return roles


def _resolve(
    ref: str, aliases: Dict[str, str], schema: Dict[str, List[str]]
) -> Optional[Tuple[str, str]]:
    """Resolve a textual reference to (table, column), or None if ambiguous."""
    if "." in ref:
        qualifier, col = ref.split(".", 1)
        table = aliases.get(qualifier)
        if table is None:
            for key, value in aliases.items():
                if key.lower() == qualifier.lower():
                    table = value
                    break
        if table is None:
            return None
        for real in schema.get(table, []):
            if real.lower() == col.lower():
                return table, real
        return None
    owners = []
    for table in sorted(set(aliases.values())):
        for real in schema.get(table, []):
            if real.lower() == ref.lower():
                owners.append((table, real))
    if len(owners) == 1:
        return owners[0]
    return None


def statement_columns(sql: str, schema: Dict[str, List[str]]) -> Dict[str, Dict[str, Set[str]]]:
    """Per table, map column name to the roles it plays in this statement."""
    aliases = _referenced_tables(sql, schema)
    found: Dict[str, Dict[str, Set[str]]] = {}
    for ref, roles in _roles(sql).items():
        resolved = _resolve(ref, aliases, schema)
        if resolved is None:
            continue
        table, col = resolved
        found.setdefault(table, {}).setdefault(col, set()).update(roles)
    return found


def select_columns(sql: str, schema: Dict[str, List[str]]) -> Dict[str, Set[str]]:
    """Per table, the columns this statement's select list reads.

    Appending these to a filter column turns the index into a covering index, so
    SQLite answers the statement from the index alone and never touches the table.
    """
    aliases = _referenced_tables(sql, schema)
    m = re.search(r"\bselect\b(.*?)\bfrom\b", sql, re.IGNORECASE | re.DOTALL)
    if not m:
        return {}
    body = m.group(1)
    if "*" in body:
        return {}
    out: Dict[str, Set[str]] = {}
    ref = r"((?:" + IDENT + r"\.)?" + IDENT + r")"
    for token in re.finditer(ref, body):
        resolved = _resolve(token.group(1), aliases, schema)
        if resolved is None:
            continue
        table, col = resolved
        out.setdefault(table, set()).add(col)
    return out


def existing_indexes(conn: sqlite3.Connection) -> Set[Tuple[str, Tuple[str, ...]]]:
    """Index definitions already present, as (table, lowercased columns)."""
    out = set()
    rows = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"
    ).fetchall()
    for (sql,) in rows:
        m = re.search(r"on\s+(" + IDENT + r")\s*\((.*)\)\s*$", sql, re.IGNORECASE | re.DOTALL)
        if m:
            cols = tuple(c.strip().strip('"').lower() for c in m.group(2).split(","))
            out.add((m.group(1).lower(), cols))
    return out


def enumerate_candidates(
    conn: sqlite3.Connection, workload: Workload, max_candidates: int = 48
) -> List[IndexCandidate]:
    """Build the candidate set: single columns plus useful two column prefixes."""
    schema = read_schema(conn)
    skip = {table: rowid_aliases(conn, table) for table in schema}
    existing = existing_indexes(conn)

    per_table: Dict[str, Dict[str, Set[str]]] = {}
    for stmt in list(workload.reads) + list(workload.writes):
        for table, cols in statement_columns(stmt.sql, schema).items():
            for col, roles in cols.items():
                per_table.setdefault(table, {}).setdefault(col, set()).update(roles)

    scored: List[Tuple[float, IndexCandidate]] = []
    seen: Set[IndexCandidate] = set()

    def push(table: str, cols: Sequence[str], score: float) -> None:
        cols = tuple(cols)
        if any(c in skip.get(table, set()) for c in cols):
            return
        if (table.lower(), tuple(c.lower() for c in cols)) in existing:
            return
        cand = IndexCandidate(table, cols)
        if cand in seen:
            return
        seen.add(cand)
        scored.append((score, cand))

    role_weight = {"eq": 3.0, "join": 3.0, "range": 2.0, "order": 1.5, "group": 1.0}
    for table, cols in per_table.items():
        for col, roles in cols.items():
            push(table, [col], max(role_weight.get(r, 0.5) for r in roles))
        leads = sorted(c for c, r in cols.items() if r & {"eq", "join"})
        tails = sorted(c for c, r in cols.items() if r & {"range", "order", "group"})
        for lead in leads:
            for tail in tails:
                if tail != lead:
                    push(table, [lead, tail], 4.0)
            for second in leads:
                if second != lead:
                    push(table, [lead, second], 3.5)

    for stmt in workload.reads:
        cols_by_table = statement_columns(stmt.sql, schema)
        payload_by_table = select_columns(stmt.sql, schema)
        for table, cols in cols_by_table.items():
            leads = sorted(c for c, r in cols.items() if r & {"eq", "join"})
            payload = sorted(payload_by_table.get(table, set()) - set(leads)
                             - skip.get(table, set()))
            for lead in leads:
                covering = [lead] + [c for c in payload if c != lead]
                if 1 < len(covering) <= 4:
                    push(table, covering, 4.5)

    for spec in workload.extra_candidates:
        m = re.match(r"\s*(" + IDENT + r")\s*\((.*)\)\s*$", spec)
        if not m:
            raise ValueError("extra candidate %r must look like table(col, col)" % spec)
        push(m.group(1), [c.strip() for c in m.group(2).split(",")], 10.0)

    scored.sort(key=lambda sc: (-sc[0], sc[1].label))
    return [cand for _, cand in scored[:max_candidates]]
