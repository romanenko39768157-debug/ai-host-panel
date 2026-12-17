"""Daily aggregates for POST /v1. Never store prompts, responses or credentials."""
import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

# Host clock independent. The panel displays the same offset as the counter.
ZONE = timezone(timedelta(hours=3))


def day_window():
    now = datetime.now(ZONE)
    reset = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    return now.date().isoformat(), math.ceil((reset - now).total_seconds())


class Usage:
    def __init__(self, path):
        self.path = path
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS daily(
                day TEXT, key_id TEXT, requests INTEGER DEFAULT 0, errors INTEGER DEFAULT 0,
                measured INTEGER DEFAULT 0, input INTEGER DEFAULT 0, output INTEGER DEFAULT 0,
                timed_tokens INTEGER DEFAULT 0, decode_ms REAL DEFAULT 0,
                PRIMARY KEY(day, key_id))""")

    def connect(self):
        return sqlite3.connect(self.path, timeout=2)

    def reserve(self, day, key_id, limit):
        # Admission and increment are one statement, even for simultaneous streams.
        with closing(self.connect()) as db, db:
            cur = db.execute("""INSERT INTO daily(day,key_id,requests) VALUES(?,?,1)
                ON CONFLICT(day,key_id) DO UPDATE SET requests=requests+1
                WHERE ?=0 OR requests<?""", (day, key_id, limit, limit))
            return cur.rowcount == 1

    def finish(self, day, key_id, meter, failed):
        with closing(self.connect()) as db, db:
            db.execute("""UPDATE daily SET errors=errors+?, measured=measured+?,
                input=input+?, output=output+?, timed_tokens=timed_tokens+?,
                decode_ms=decode_ms+? WHERE day=? AND key_id=?""",
                (int(failed), int(meter.measured), meter.prompt, meter.output,
                 meter.timed_tokens, meter.decode_ms, day, key_id))

    def snapshot(self):
        day, _ = day_window()
        with closing(self.connect()) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT * FROM daily WHERE day=?", (day,)).fetchall()
            history = db.execute("""SELECT day, SUM(requests) AS requests, SUM(errors) AS errors,
                SUM(input) AS input, SUM(output) AS output, SUM(measured) AS measured,
                SUM(timed_tokens) AS timed_tokens, SUM(decode_ms) AS decode_ms FROM daily
                WHERE day BETWEEN date(?, '-6 days') AND ? GROUP BY day""", (day, day)).fetchall()
        return dict(day=day, keys={r['key_id']: dict(r) for r in rows},
                    history=[dict(r) for r in history])


class Meter:
    """Observe bounded JSON or SSE frames while forwarding the original bytes."""
    def __init__(self, content_type="", encoding=""):
        self.sse = "text/event-stream" in content_type
        self.skip = encoding not in ("", "identity") or not (self.sse or "json" in content_type)
        self.buffer = bytearray()
        self.measured = False
        self.prompt = self.output = self.timed_tokens = 0
        self.decode_ms = 0.0

    def feed(self, chunk):
        if self.skip:
            return
        self.buffer.extend(chunk)
        if self.sse:
            lines = self.buffer.split(b"\n")
            self.buffer = lines.pop()
            for line in lines:
                self._parse(line)
        if len(self.buffer) > 2**20:
            self.buffer.clear()
            self.skip = True

    def end(self):
        if not self.skip:
            self._parse(self.buffer)
        self.buffer.clear()

    def _parse(self, line):
        if self.sse:
            if not line.startswith(b'data:'):
                return
            line = line[5:].strip()
        if not line or line == b'[DONE]' or len(line) > 2**20:
            return
        try:
            event = json.loads(line)
            if not isinstance(event, dict):
                return
            if isinstance(event.get('response'), dict):
                event = event['response']
            u, t = event.get('usage') or {}, event.get('timings') or {}
            if not isinstance(u, dict) or not isinstance(t, dict):
                return
            prompt = u.get('prompt_tokens', u.get('input_tokens', t.get('prompt_n')))
            output = u.get('completion_tokens', u.get('output_tokens', t.get('predicted_n')))
            if all(type(v) is int and 0 <= v < 2**40 for v in (prompt, output)):
                self.measured = True
                self.prompt, self.output = prompt, output
            n, ms = t.get('predicted_n'), t.get('predicted_ms')
            if type(n) is int and 0 < n < 2**40 and isinstance(ms, (int,float)) and 0 < ms < 1e10:
                self.timed_tokens, self.decode_ms = n, ms
        except (ValueError, RecursionError):
            pass
