import json
import os
import sqlite3
import threading
import time
import uuid

from . import config

SCHEMA = """
create table if not exists conversations (
  id text primary key,
  awb text not null,
  tms_key text,
  brand text,
  customer_name text,
  phone text,
  cod_amount real,
  reason text,
  raw_reason text,
  lang text default 'en',
  status text default 'new',
  outcome text,
  ctx text default '{}',
  takeover integer default 0,
  reminders_sent integer default 0,
  llm_calls integer default 0,
  msgs_out integer default 0,
  created_at real,
  first_contact_at real,
  last_customer_at real,
  last_bot_at real,
  resolved_at real,
  updated_at real
);
create index if not exists conv_awb on conversations(awb);
create index if not exists conv_status on conversations(status);

create table if not exists messages (
  id integer primary key autoincrement,
  conv_id text not null,
  role text not null,
  text text not null,
  ts real not null
);
create index if not exists msg_conv on messages(conv_id);

create table if not exists events (
  id integer primary key autoincrement,
  awb text not null,
  conv_id text,
  kind text not null,
  detail text,
  ts real not null
);
create index if not exists ev_awb on events(awb);

create table if not exists writes (
  id integer primary key autoincrement,
  conv_id text,
  awb text not null,
  action text not null,
  payload text,
  idem text not null unique,
  status text default 'pending',
  attempts integer default 0,
  last_error text,
  created_at real,
  done_at real
);
"""


class Store:
    def __init__(self, path=None):
        self.path = path or config.DB_PATH
        if self.path != ":memory:":
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self.local = threading.local()
        self.locks = {}
        self.locks_guard = threading.Lock()
        c = self._c()
        c.executescript(SCHEMA)
        try:  # older databases don't have this column yet
            c.execute("alter table writes add column via text")
        except sqlite3.OperationalError:
            pass
        c.commit()

    def _c(self):
        c = getattr(self.local, "c", None)
        if c is None:
            target = self.path
            if target == ":memory:":
                target = "file:memdb_%s?mode=memory&cache=shared" % id(self)
                c = sqlite3.connect(target, uri=True, timeout=30, check_same_thread=False)
            else:
                c = sqlite3.connect(target, timeout=30)
                c.execute("pragma journal_mode=wal")
            c.row_factory = sqlite3.Row
            self.local.c = c
        return c

    def conv_lock(self, conv_id):
        with self.locks_guard:
            if conv_id not in self.locks:
                self.locks[conv_id] = threading.RLock()
            return self.locks[conv_id]

    def q(self, sql, args=()):
        return [dict(r) for r in self._c().execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        r = self._c().execute(sql, args).fetchone()
        return dict(r) if r else None

    def x(self, sql, args=()):
        c = self._c()
        cur = c.execute(sql, args)
        c.commit()
        return cur

    # ------------------------------------------------------------ conversations

    def new_conversation(self, **f):
        cid = uuid.uuid4().hex[:12]
        now = time.time()
        f.setdefault("ctx", {})
        self.x(
            "insert into conversations (id,awb,tms_key,brand,customer_name,phone,cod_amount,reason,raw_reason,lang,ctx,created_at,updated_at,status)"
            " values (?,?,?,?,?,?,?,?,?,?,?,?,?,'new')",
            (cid, f["awb"], f.get("tms_key"), f.get("brand"), f.get("customer_name"), f.get("phone"),
             f.get("cod_amount"), f.get("reason"), f.get("raw_reason"), f.get("lang", "en"),
             json.dumps(f["ctx"]), now, now),
        )
        return cid

    def get(self, cid):
        r = self.one("select * from conversations where id=?", (cid,))
        if r:
            r["ctx"] = json.loads(r["ctx"] or "{}")
        return r

    def latest_for_awb(self, awb):
        r = self.one("select id from conversations where awb=? order by created_at desc limit 1", (awb,))
        return r["id"] if r else None

    def update(self, cid, **f):
        if "ctx" in f:
            f["ctx"] = json.dumps(f["ctx"])
        f["updated_at"] = time.time()
        cols = ",".join(f"{k}=?" for k in f)
        self.x(f"update conversations set {cols} where id=?", (*f.values(), cid))

    # ------------------------------------------------------------ messages / events

    def add_message(self, cid, role, text):
        self.x("insert into messages (conv_id,role,text,ts) values (?,?,?,?)", (cid, role, text, time.time()))

    def messages(self, cid, after=0):
        return self.q("select id,role,text,ts from messages where conv_id=? and id>? order by id", (cid, after))

    def event(self, awb, kind, detail=None, conv_id=None):
        self.x(
            "insert into events (awb,conv_id,kind,detail,ts) values (?,?,?,?,?)",
            (awb, conv_id, kind, json.dumps(detail or {}, default=str), time.time()),
        )

    def timeline(self, awb):
        rows = self.q("select * from events where awb=? order by id", (awb,))
        for r in rows:
            r["detail"] = json.loads(r["detail"] or "{}")
        return rows

    # ------------------------------------------------------------ outbox

    def queue_write(self, cid, awb, action, payload, idem):
        row = self.one("select * from writes where idem=?", (idem,))
        if row:
            return row["id"], False
        cur = self.x(
            "insert into writes (conv_id,awb,action,payload,idem,created_at) values (?,?,?,?,?,?)",
            (cid, awb, action, json.dumps(payload), idem, time.time()),
        )
        return cur.lastrowid, True

    def write_row(self, wid):
        r = self.one("select * from writes where id=?", (wid,))
        if r:
            r["payload"] = json.loads(r["payload"] or "{}")
        return r

    def finish_write(self, wid, status, err=None, via=None):
        self.x(
            "update writes set status=?, attempts=attempts+1, last_error=?, done_at=?, via=? where id=?",
            (status, None if status == "done" else str(err)[:300], time.time() if status == "done" else None,
             via if status == "done" else None, wid),
        )

    def set_write_status(self, wid, status):
        self.x("update writes set status=? where id=?", (status, wid))

    def writes_awaiting_approval(self):
        rows = self.q(
            "select w.*, c.brand brand, c.reason reason, c.lang lang from writes w "
            "left join conversations c on c.id = w.conv_id where w.status='awaiting_approval' order by w.id")
        for r in rows:
            r["payload"] = json.loads(r["payload"] or "{}")
        return rows

    def pending_writes(self, limit=50):
        rows = self.q("select * from writes where status='pending' order by id limit ?", (limit,))
        for r in rows:
            r["payload"] = json.loads(r["payload"] or "{}")
        return rows