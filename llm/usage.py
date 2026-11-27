"""Every LLM attempt with its tokens, cost, prompt and raw reply, in SQLite.

The table sits in the database the caller passes (the season database in
production). It is created with CREATE TABLE IF NOT EXISTS and leaves the
ledger's user_version alone. Costs are exact Decimal text, NULL when unpriced.
"""
from datetime import UTC
from decimal import Decimal

from engine.ledger import connect

SCHEMA = """
CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    competitor_id TEXT NOT NULL,
    run_id TEXT,
    slot TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    used_backup INTEGER NOT NULL,
    attempt INTEGER NOT NULL,
    outcome TEXT NOT NULL,
    error TEXT,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    latency_ms INTEGER NOT NULL,
    cost_usd TEXT,
    system_prompt TEXT NOT NULL,
    prompt TEXT NOT NULL,
    reply TEXT
)
"""
COLUMNS = (
    "created_at", "competitor_id", "run_id", "slot", "provider", "model", "used_backup",
    "attempt", "outcome", "error", "input_tokens", "output_tokens", "latency_ms", "cost_usd",
    "system_prompt", "prompt", "reply",
)


class UsageStore:
    def __init__(self, db_path, clock):
        self.clock = clock
        self.conn = connect(db_path)
        self.conn.execute(SCHEMA)

    def close(self):
        self.conn.close()

    def record(self, *, competitor_id, run_id, slot, provider, model, used_backup, attempt,
               outcome, error, input_tokens, output_tokens, latency_ms, cost_usd,
               system_prompt, prompt, reply):
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("clock returned a naive datetime")
        values = (
            now.astimezone(UTC).isoformat(), competitor_id, run_id, slot, provider, model,
            int(used_backup), attempt, outcome, error, input_tokens, output_tokens, latency_ms,
            None if cost_usd is None else str(cost_usd), system_prompt, prompt, reply,
        )
        placeholders = ", ".join("?" for _ in COLUMNS)
        self.conn.execute(f"INSERT INTO llm_calls ({', '.join(COLUMNS)}) VALUES ({placeholders})", values)

    def totals(self, competitor_id=None):
        """One dict per competitor, ordered by id. Costs are summed exactly in Python."""
        sql = "SELECT competitor_id, outcome, input_tokens, output_tokens, cost_usd FROM llm_calls"
        params = ()
        if competitor_id is not None:
            sql += " WHERE competitor_id = ?"
            params = (competitor_id,)
        totals = {}
        for cid, outcome, input_tokens, output_tokens, cost in self.conn.execute(sql, params):
            t = totals.setdefault(cid, {
                "competitor_id": cid, "calls": 0, "failed_calls": 0, "input_tokens": 0,
                "output_tokens": 0, "cost_usd": Decimal(0), "unpriced_calls": 0,
            })
            t["calls"] += 1
            t["failed_calls"] += outcome != "ok"
            t["input_tokens"] += input_tokens
            t["output_tokens"] += output_tokens
            if cost is None:
                t["unpriced_calls"] += 1
            else:
                t["cost_usd"] += Decimal(cost)
        return [totals[cid] for cid in sorted(totals)]

    def calls(self, competitor_id, run_id=None):
        """Stored rows for a competitor (and run, when given), oldest first."""
        sql = "SELECT * FROM llm_calls WHERE competitor_id = ?"
        params = [competitor_id]
        if run_id is not None:
            sql += " AND run_id = ?"
            params.append(run_id)
        cursor = self.conn.execute(sql + " ORDER BY created_at, id", params)
        names = [d[0] for d in cursor.description]
        return [dict(zip(names, row, strict=True)) for row in cursor]
