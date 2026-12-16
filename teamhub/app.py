"""TeamHub - 사내 캘린더 & 업무지시 시스템 (FastAPI + SQLite)."""
import asyncio
import email
import functools
import hashlib
import re
import json
import os
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import List, Optional

import html
from contextlib import asynccontextmanager

import uvicorn
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel

import ecount
import mailer
import ai_mail
import mailin
import unipass
import webpush

BASE_DIR = Path(__file__).parent
DB_PATH = os.getenv("TEAMHUB_DB", str(BASE_DIR / "teamhub.db"))


@asynccontextmanager
async def lifespan(_app):
    mailer.start_scheduler(run_daily_reminders)
    threading.Thread(target=unipass_loop, daemon=True).start()
    threading.Thread(target=ecweb_loop, daemon=True).start()
    threading.Thread(target=imp_auto_loop, daemon=True).start()
    threading.Thread(target=settle_auto_refee, daemon=True).start()
    threading.Thread(target=settle_kind_fill, daemon=True).start()
    threading.Thread(target=cost_supplier_fix, daemon=True).start()
    threading.Thread(target=cost_date_fix, daemon=True).start()
    threading.Thread(target=cost_bad_reset, daemon=True).start()
    threading.Thread(target=cost_parse_mark, daemon=True).start()
    try:
        with db() as c:
            merge_auto_bl_shipments(c)       # 예전에 따로 생긴 B/L 자동 등록 건 정리
            set_item_tags(get_setting(c, "item_tags_extra", ""))  # 품목 이름에서 뗄 단어 (관리자가 더 넣은 것)
            if get_setting(c, "ups_bl_fix_v", "") != "1":   # UPS 를 운송장(1Z…)으로 UNI-PASS 조회하던 건 → 메일에서 938V… B/L 찾아 바꿈
                fixed = []
                for sh in c.execute("SELECT id, hbl_no, status FROM shipments WHERE hbl_no LIKE '1Z%'").fetchall():
                    m = c.execute("SELECT subject, body FROM mail_items WHERE body LIKE ? OR subject LIKE ? ORDER BY id DESC LIMIT 5",
                                  (f"%{sh['hbl_no']}%", f"%{sh['hbl_no']}%")).fetchall()
                    bl = next((b for b in (mailin.ups_bl(f"{x['subject']}\n{x['body']}") for x in m) if b), "")
                    c.execute("UPDATE shipments SET track_no = ? WHERE id = ?", (sh["hbl_no"], sh["id"]))
                    if bl:
                        c.execute("UPDATE shipments SET hbl_no = ?, cs_error = '', cs_checked_at = '' WHERE id = ?", (bl, sh["id"]))
                        if sh["status"] != "arrived":
                            fixed.append(sh["id"])
                set_setting(c, "ups_bl_fix_v", "1")
                for sid in fixed:
                    unipass_soon(sid)
            settle_auto_soon()               # 원가계산서가 없는 정산서 자동 작성 (AI 키가 있을 때)
            if get_setting(c, "mail_topics_v", "") != "4":      # 업무 분류 바뀜(수입·통관/해외 영업/발주 문의…) → 다시 분류
                for r in c.execute("SELECT id, subject, body FROM mail_items WHERE status != 'merged' AND topic_set = 0"
                                   " AND (topic = '' OR topic NOT IN ('finance', 'quality'))").fetchall():   # noqa
                    c.execute("UPDATE mail_items SET topic = ? WHERE id = ?", (mailin.topic_of(r["subject"], r["body"]), r["id"]))
                c.execute("UPDATE mail_items SET topic = 'order' WHERE topic = 'sales'")
                ver = get_setting(c, "mail_topics_v", "")
                for u in c.execute("SELECT id, name, mail_topics FROM users").fetchall():
                    t = str(u["mail_topics"] or "").replace("sales", "order")
                    seed = MAIL_TOPIC_SEED.get(u["name"].replace(" ", ""), "")
                    if not t:
                        t = seed
                    elif "freight" in seed and "freight" not in t:     # 운임 문의 업무가 새로 생김 → 담당자에 추가
                        t += ",freight"
                    c.execute("UPDATE users SET mail_topics = ? WHERE id = ?", (t, u["id"]))
                set_setting(c, "mail_topics_v", "4")
            for r in c.execute("SELECT id, cs_events, cs_checked_at FROM shipments WHERE cs_cargo_no != '' AND bl_found_at = ''").fetchall():
                try:
                    ats = [e["at"] for e in json.loads(r["cs_events"] or "[]") if e.get("at")]
                except ValueError:
                    ats = []
                c.execute("UPDATE shipments SET bl_found_at = ? WHERE id = ?", (min(ats) if ats else (r["cs_checked_at"] or "")[:16], r["id"]))
            if get_setting(c, "bonded_fix_v", "") != "1":    # 예전에 보세운송 반출을 '반출'로 저장한 것 바로잡기
                for r in c.execute("SELECT id, cs_events, cs_cleared_at FROM shipments WHERE cs_out_at != ''").fetchall():
                    try:
                        evs = json.loads(r["cs_events"] or "[]")
                    except ValueError:
                        continue
                    ok = [e for e in evs if "반출" in str(e.get("kind", "")).replace(" ", "")
                          and "보세운송" not in (str(e.get("kind", "")) + str(e.get("memo", ""))).replace(" ", "")
                          and (not r["cs_cleared_at"] or str(e.get("at", "")) >= r["cs_cleared_at"])]
                    c.execute("UPDATE shipments SET cs_out_at = ? WHERE id = ?", (ok[0]["at"] if ok else "", r["id"]))
                set_setting(c, "bonded_fix_v", "1")
            if get_setting(c, "clear_fix_v", "") != "1":     # 인바운딩 Clear 날짜가 있던 기존 건 → 통관완료
                for r in c.execute("SELECT id, note FROM shipments WHERE src_key != '' AND cs_cleared_at = ''"
                                   " AND status != 'arrived'").fetchall():
                    m = re.search(r"통관 ([^·]+)", r["note"] or "")
                    raw = m[1].strip() if m else ""
                    if raw and not raw.startswith("→") and not re.search(r"eta|예정", raw, re.I):
                        d = inb_date(raw) or (now()[:10] if re.fullmatch(r"(?i)o|ok|완료|통관완료|cleared|done|v|✓|✔", raw) else "")
                        if d:
                            c.execute("UPDATE shipments SET cs_cleared_at = ? WHERE id = ?", (d, r["id"]))
                set_setting(c, "clear_fix_v", "1")
            if get_setting(c, "mail_watch_v", "") != "1":
                recompute_watch(c)
                set_setting(c, "mail_watch_v", "1")
            for r in c.execute("SELECT id, subject, body FROM mail_items WHERE topic = '' AND status != 'merged'").fetchall():
                c.execute("UPDATE mail_items SET topic = ? WHERE id = ?", (mailin.topic_of(r["subject"], r["body"]), r["id"]))
    except Exception as e:  # noqa: BLE001
        print("[TeamHub] merge error:", e)
    yield


app = FastAPI(title="TeamHub", version="1.1.0", lifespan=lifespan)

PRIORITIES = ("low", "normal", "high", "urgent")
STATUSES = ("todo", "doing", "done", "hold")
SCOPES = ("company", "dept", "private")
STATUS_LABEL = {"todo": "대기", "doing": "진행중", "done": "완료", "hold": "보류"}


# ---------------------------------------------------------------- DB
@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def hash_pw(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 200_000).hex()


def init_db():
    with db() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                dept TEXT NOT NULL DEFAULT '',
                position TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL DEFAULT 'member',
                pw_hash TEXT NOT NULL,
                salt TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                start TEXT NOT NULL,
                end TEXT NOT NULL,
                all_day INTEGER NOT NULL DEFAULT 0,
                color TEXT NOT NULL DEFAULT '#3b82f6',
                scope TEXT NOT NULL DEFAULT 'company',
                dept TEXT NOT NULL DEFAULT '',
                created_by INTEGER NOT NULL REFERENCES users(id),
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                assigner_id INTEGER NOT NULL REFERENCES users(id),
                assignee_id INTEGER NOT NULL REFERENCES users(id),
                priority TEXT NOT NULL DEFAULT 'normal',
                status TEXT NOT NULL DEFAULT 'todo',
                due_date TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT
            );
            CREATE TABLE IF NOT EXISTS task_comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id),
                body TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                message TEXT NOT NULL,
                task_id INTEGER REFERENCES tasks(id) ON DELETE CASCADE,
                is_read INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS mail_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER REFERENCES tasks(id) ON DELETE CASCADE,
                kind TEXT NOT NULL,
                recipient TEXT NOT NULL,
                subject TEXT NOT NULL,
                result TEXT NOT NULL,
                error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS quotes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                quote_no TEXT UNIQUE NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                customer_name TEXT NOT NULL,
                customer_contact TEXT NOT NULL DEFAULT '',
                customer_phone TEXT NOT NULL DEFAULT '',
                customer_email TEXT NOT NULL DEFAULT '',
                quote_date TEXT NOT NULL,
                valid_until TEXT NOT NULL DEFAULT '',
                delivery TEXT NOT NULL DEFAULT '',
                payment_terms TEXT NOT NULL DEFAULT '',
                vat_mode TEXT NOT NULL DEFAULT 'separate',
                note TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'draft',
                supply_total INTEGER NOT NULL DEFAULT 0,
                vat_total INTEGER NOT NULL DEFAULT 0,
                grand_total INTEGER NOT NULL DEFAULT 0,
                task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
                created_by INTEGER NOT NULL REFERENCES users(id),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS quote_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                quote_id INTEGER NOT NULL REFERENCES quotes(id) ON DELETE CASCADE,
                seq INTEGER NOT NULL,
                name TEXT NOT NULL,
                spec TEXT NOT NULL DEFAULT '',
                unit TEXT NOT NULL DEFAULT '',
                qty REAL NOT NULL DEFAULT 0,
                unit_price REAL NOT NULL DEFAULT 0,
                supply INTEGER NOT NULL DEFAULT 0,
                vat INTEGER NOT NULL DEFAULT 0,
                note TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_quotes_task ON quotes(task_id);
            CREATE TABLE IF NOT EXISTS shipments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item TEXT NOT NULL,
                spec TEXT NOT NULL DEFAULT '',
                supplier TEXT NOT NULL DEFAULT '',
                customer TEXT NOT NULL DEFAULT '',
                qty REAL NOT NULL DEFAULT 0,
                unit TEXT NOT NULL DEFAULT '',
                eta TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'ordered',
                bl_no TEXT NOT NULL DEFAULT '',
                warehouse TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                arrived_at TEXT,
                created_by INTEGER NOT NULL REFERENCES users(id),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_shipments_eta ON shipments(eta);
            CREATE TABLE IF NOT EXISTS inv_lots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sheet TEXT NOT NULL DEFAULT '',
                row_no INTEGER NOT NULL DEFAULT 0,
                item TEXT NOT NULL,
                cas TEXT NOT NULL DEFAULT '',
                fema TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL DEFAULT '',
                location TEXT NOT NULL DEFAULT '',
                info TEXT NOT NULL DEFAULT '',
                order_note TEXT NOT NULL DEFAULT '',
                lot_no TEXT NOT NULL DEFAULT '',
                bat_no TEXT NOT NULL DEFAULT '',
                packing TEXT NOT NULL DEFAULT '',
                origin TEXT NOT NULL DEFAULT '',
                mfg_date TEXT NOT NULL DEFAULT '',
                expiry TEXT NOT NULL DEFAULT '',
                transport TEXT NOT NULL DEFAULT '',
                customs_date TEXT NOT NULL DEFAULT '',
                import_qty REAL,
                cost_fx REAL,
                rate REAL,
                cost_krw REAL,
                cost_est INTEGER NOT NULL DEFAULT 0,
                stock_qty REAL,
                stock_amt REAL
            );
            CREATE TABLE IF NOT EXISTS inv_ships (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lot_id INTEGER NOT NULL REFERENCES inv_lots(id) ON DELETE CASCADE,
                ship_date TEXT NOT NULL,
                customer TEXT NOT NULL DEFAULT '',
                qty REAL NOT NULL DEFAULT 0,
                price REAL,
                note TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_inv_ships_date ON inv_ships(ship_date);
            CREATE TABLE IF NOT EXISTS imp_docs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL,
                size INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'new',
                extract TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                uploaded_by TEXT NOT NULL DEFAULT '',
                uploaded_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS lot_docs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lot_key TEXT NOT NULL,
                item TEXT NOT NULL DEFAULT '',
                lot_no TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL DEFAULT '',
                doc_date TEXT NOT NULL DEFAULT '',
                new_expiry TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                filename TEXT NOT NULL DEFAULT '',
                created_by INTEGER,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_lot_docs_key ON lot_docs(lot_key);
            CREATE INDEX IF NOT EXISTS idx_inv_ships_lot ON inv_ships(lot_id);
            CREATE TABLE IF NOT EXISTS settlements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT UNIQUE NOT NULL,
                doc_date TEXT NOT NULL DEFAULT '',
                supplier TEXT NOT NULL DEFAULT '',
                size INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'new',
                extract TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                cost_filename TEXT NOT NULL DEFAULT '',
                uploaded_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cost_sheets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL,
                company TEXT NOT NULL DEFAULT '',
                supplier TEXT NOT NULL DEFAULT '',
                doc_no TEXT NOT NULL DEFAULT '',
                remit_date TEXT NOT NULL DEFAULT '',
                customs_date TEXT NOT NULL DEFAULT '',
                rate REAL,
                invoice TEXT NOT NULL DEFAULT '',
                item TEXT NOT NULL,
                qty REAL NOT NULL DEFAULT 0,
                unit_fx REAL,
                unit_krw REAL,
                landed REAL,
                uploaded_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_cost_item ON cost_sheets(item);
            CREATE TABLE IF NOT EXISTS ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                year INTEGER NOT NULL,
                month INTEGER NOT NULL,
                day INTEGER NOT NULL,
                date TEXT NOT NULL,
                item TEXT NOT NULL,
                item_base TEXT NOT NULL DEFAULT '',
                qty REAL NOT NULL DEFAULT 0,
                customer TEXT NOT NULL DEFAULT '',
                supplier TEXT NOT NULL DEFAULT '',
                sale_price REAL,
                buy_price REAL,
                origin TEXT NOT NULL DEFAULT '',
                sales REAL NOT NULL DEFAULT 0,
                purchase REAL NOT NULL DEFAULT 0,
                profit REAL NOT NULL DEFAULT 0,
                note TEXT NOT NULL DEFAULT '',
                src_row INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_ledger_date ON ledger(year, date);
            CREATE TABLE IF NOT EXISTS mail_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                uniq TEXT UNIQUE NOT NULL,
                from_addr TEXT NOT NULL DEFAULT '',
                from_name TEXT NOT NULL DEFAULT '',
                subject TEXT NOT NULL DEFAULT '',
                sent_at TEXT NOT NULL DEFAULT '',
                body TEXT NOT NULL DEFAULT '',
                candidates TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'new',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_mail_items_owner ON mail_items(owner_id, status, sent_at);
            CREATE TABLE IF NOT EXISTS mail_archive (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER,
                uniq TEXT UNIQUE NOT NULL,
                folder TEXT NOT NULL DEFAULT '',
                from_name TEXT NOT NULL DEFAULT '',
                from_addr TEXT NOT NULL DEFAULT '',
                to_addr TEXT NOT NULL DEFAULT '',
                cc TEXT NOT NULL DEFAULT '',
                subject TEXT NOT NULL DEFAULT '',
                sent_at TEXT NOT NULL DEFAULT '',
                body TEXT NOT NULL DEFAULT '',
                attach TEXT NOT NULL DEFAULT '',
                size INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_mail_archive_sent ON mail_archive(sent_at);
            CREATE TABLE IF NOT EXISTS bank_tx (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                uniq TEXT UNIQUE NOT NULL,
                tx_at TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                memo TEXT NOT NULL DEFAULT '',
                amount_in REAL NOT NULL DEFAULT 0,
                amount_out REAL NOT NULL DEFAULT 0,
                balance REAL,
                account TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_bank_tx_at ON bank_tx(tx_at);
            CREATE TABLE IF NOT EXISTS bl_watch (
                number TEXT PRIMARY KEY,
                kind TEXT NOT NULL DEFAULT '',
                owner_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                mail_id INTEGER,
                subject TEXT NOT NULL DEFAULT '',
                sender TEXT NOT NULL DEFAULT '',
                eta_hint TEXT NOT NULL DEFAULT '',
                item_hint TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL DEFAULT 'wait',
                shipment_id INTEGER,
                tries INTEGER NOT NULL DEFAULT 0,
                last_try TEXT NOT NULL DEFAULT '',
                message TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS push_subs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                endpoint TEXT UNIQUE NOT NULL,
                p256dh TEXT NOT NULL,
                auth TEXT NOT NULL,
                ua TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ecount_products (
                code TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '', spec TEXT NOT NULL DEFAULT '',
                unit TEXT NOT NULL DEFAULT '', price REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS ecount_customers (
                code TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS ecount_warehouses (
                code TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS ecount_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                quote_id INTEGER REFERENCES quotes(id) ON DELETE SET NULL,
                kind TEXT NOT NULL,
                ok INTEGER NOT NULL,
                slip_nos TEXT NOT NULL DEFAULT '',
                message TEXT NOT NULL DEFAULT '',
                user_id INTEGER REFERENCES users(id),
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_tasks_assignee ON tasks(assignee_id);
            CREATE INDEX IF NOT EXISTS idx_tasks_assigner ON tasks(assigner_id);
            CREATE INDEX IF NOT EXISTS idx_events_start ON events(start);
            CREATE INDEX IF NOT EXISTS idx_notif_user ON notifications(user_id, is_read);
            """
        )
        cols = {r["name"] for r in c.execute("PRAGMA table_info(users)")}
        if "email" not in cols:
            c.execute("ALTER TABLE users ADD COLUMN email TEXT NOT NULL DEFAULT ''")
        for table, col, ddl in (("quotes", "cust_cd", "TEXT NOT NULL DEFAULT ''"),
                                ("quotes", "ecount_quote_slip", "TEXT NOT NULL DEFAULT ''"),
                                ("quotes", "ecount_sale_slip", "TEXT NOT NULL DEFAULT ''"),
                                ("quote_items", "prod_cd", "TEXT NOT NULL DEFAULT ''"),
                                ("ecount_customers", "memo", "TEXT NOT NULL DEFAULT ''"),
                                ("quotes", "doc_type", "TEXT NOT NULL DEFAULT 'quote'"),
                                ("quotes", "source_id", "INTEGER"),
                                ("quotes", "customer_biz_no", "TEXT NOT NULL DEFAULT ''"),
                                ("quotes", "customer_ceo", "TEXT NOT NULL DEFAULT ''"),
                                ("quotes", "customer_address", "TEXT NOT NULL DEFAULT ''"),
                                ("quotes", "customer_fax", "TEXT NOT NULL DEFAULT ''"),
                                ("quotes", "transport", "TEXT NOT NULL DEFAULT ''"),
                                ("quote_items", "cas_no", "TEXT NOT NULL DEFAULT ''"),
                                ("quotes", "ecount_wh", "TEXT NOT NULL DEFAULT ''"),
                                ("quotes", "ecount_old_slips", "TEXT NOT NULL DEFAULT ''"),
                                ("quote_items", "origin", "TEXT NOT NULL DEFAULT ''"),
                                ("mail_items", "translation", "TEXT NOT NULL DEFAULT ''"),
                                ("mail_items", "summary", "TEXT NOT NULL DEFAULT ''"),
                                ("mail_items", "ai_status", "TEXT NOT NULL DEFAULT ''"),
                                ("mail_items", "thread_key", "TEXT NOT NULL DEFAULT ''"),
                                ("mail_items", "msg_ref", "TEXT NOT NULL DEFAULT ''"),
                                ("mail_items", "t_candidates", "TEXT NOT NULL DEFAULT '[]'"),
                                ("mail_items", "t_count", "INTEGER NOT NULL DEFAULT 1"),
                                ("mail_items", "fp", "TEXT NOT NULL DEFAULT ''"),
                                ("mail_items", "topic", "TEXT NOT NULL DEFAULT ''"),
                                ("mail_items", "topic_set", "INTEGER NOT NULL DEFAULT 0"),
                                ("mail_items", "private", "INTEGER NOT NULL DEFAULT 0"),
                                ("mail_items", "rcpt", "TEXT NOT NULL DEFAULT ''"),
                                ("mail_items", "watchers", "TEXT NOT NULL DEFAULT ''"),
                                ("mail_items", "watch_label", "TEXT NOT NULL DEFAULT ''"),
                                ("users", "mail_topics", "TEXT NOT NULL DEFAULT ''"),
                                ("shipments", "hbl_no", "TEXT NOT NULL DEFAULT ''"),
                                ("shipments", "cs_cargo_no", "TEXT NOT NULL DEFAULT ''"),
                                ("shipments", "cs_status", "TEXT NOT NULL DEFAULT ''"),
                                ("shipments", "cs_arrived", "TEXT NOT NULL DEFAULT ''"),
                                ("shipments", "cs_in_at", "TEXT NOT NULL DEFAULT ''"),
                                ("shipments", "cs_shed", "TEXT NOT NULL DEFAULT ''"),
                                ("shipments", "cs_cleared_at", "TEXT NOT NULL DEFAULT ''"),
                                ("shipments", "cs_out_at", "TEXT NOT NULL DEFAULT ''"),
                                ("shipments", "cs_events", "TEXT NOT NULL DEFAULT '[]'"),
                                ("shipments", "cs_checked_at", "TEXT NOT NULL DEFAULT ''"),
                                ("shipments", "cs_error", "TEXT NOT NULL DEFAULT ''"),
                                ("shipments", "src_key", "TEXT NOT NULL DEFAULT ''"),
                                ("shipments", "bl_found_at", "TEXT NOT NULL DEFAULT ''"),
                                ("shipments", "track_no", "TEXT NOT NULL DEFAULT ''"),
                                ("quotes", "imported", "INTEGER NOT NULL DEFAULT 0")) + tuple(
                ("ecount_customers", k, "TEXT NOT NULL DEFAULT ''") for k in CUST_FIELDS if k != "memo") + tuple(
                ("ecount_products", k, "TEXT NOT NULL DEFAULT ''") for k in PROD_TEXT_FIELDS if k not in ("spec", "unit")) + (
                ("ecount_products", "buy_price", "REAL NOT NULL DEFAULT 0"),
                ("ecount_products", "updated_at", "TEXT NOT NULL DEFAULT ''"),
                ("ecount_customers", "updated_at", "TEXT NOT NULL DEFAULT ''"),
                ("ledger", "company", "TEXT NOT NULL DEFAULT ''"),
                ("quote_items", "wh", "TEXT NOT NULL DEFAULT ''"),
                ("quote_items", "lot", "TEXT NOT NULL DEFAULT ''"),
                ("settlements", "doc_kind", "TEXT NOT NULL DEFAULT ''")):
            if col not in {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
        # 성능: 동시 읽기/쓰기(WAL) + 자주 찾는 열 색인
        c.execute("PRAGMA journal_mode = WAL")
        # 메일 보관함 검색 색인 (글자 3개 단위 → '에프앤' 처럼 이름 가운데도 찾음)
        if not c.execute("SELECT 1 FROM sqlite_master WHERE name = 'mail_archive_fts'").fetchone():
            for tok in ("trigram", "unicode61"):
                try:
                    c.execute(f"CREATE VIRTUAL TABLE mail_archive_fts USING fts5(subject, body, people, content='',"
                              f" tokenize='{tok}')")
                    break
                except sqlite3.OperationalError:
                    continue
        # 예전에 비고에 적던 '이카운트에서 가져옴' 표시 → 따로 표시(imported)하고 비고는 비움
        c.execute("UPDATE quotes SET imported = 1, note = '' WHERE note = '이카운트에서 가져옴'")
        # 엑셀로 가져왔는데 건명이 비어 있는 문서 → 품목으로 건명 채우기
        for q in c.execute("SELECT id FROM quotes WHERE title = '' AND imported = 1").fetchall():
            names = [r["name"] for r in c.execute("SELECT name FROM quote_items WHERE quote_id = ? ORDER BY seq", (q["id"],))]
            c.execute("UPDATE quotes SET title = ? WHERE id = ?", (auto_title(names), q["id"]))
        c.executescript("""
            CREATE INDEX IF NOT EXISTS idx_quote_items_quote ON quote_items(quote_id, seq);
            CREATE INDEX IF NOT EXISTS idx_quotes_type_date ON quotes(doc_type, quote_date DESC, id DESC);
            CREATE INDEX IF NOT EXISTS idx_quotes_source ON quotes(source_id);
            CREATE INDEX IF NOT EXISTS idx_quotes_sale_slip ON quotes(ecount_sale_slip);
            CREATE INDEX IF NOT EXISTS idx_quotes_quote_slip ON quotes(ecount_quote_slip);
            CREATE INDEX IF NOT EXISTS idx_task_comments_task ON task_comments(task_id);
            CREATE INDEX IF NOT EXISTS idx_mail_log_task ON mail_log(task_id);
            CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
            CREATE INDEX IF NOT EXISTS idx_mail_items_thread ON mail_items(thread_key, sent_at);
            CREATE INDEX IF NOT EXISTS idx_mail_items_fp ON mail_items(owner_id, fp);
            CREATE INDEX IF NOT EXISTS idx_mail_items_ref ON mail_items(owner_id, msg_ref);
        """)
        if not c.execute("SELECT 1 FROM settings WHERE key = 'secret'").fetchone():
            c.execute("INSERT INTO settings VALUES ('secret', ?)", (secrets.token_hex(32),))
        if not c.execute("SELECT 1 FROM users LIMIT 1").fetchone():
            salt = secrets.token_hex(16)
            pw = os.getenv("TEAMHUB_ADMIN_PASSWORD", "admin1234")
            c.execute(
                "INSERT INTO users (username, name, dept, position, role, pw_hash, salt, created_at)"
                " VALUES ('admin', '관리자', '경영지원', '관리자', 'admin', ?, ?, ?)",
                (hash_pw(pw, salt), salt, now()),
            )


def get_setting(c, key: str, default: str = "") -> str:
    row = c.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(c, key: str, value: str):
    c.execute("INSERT INTO settings VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
              (key, value))


def notify(c, user_id: int, message: str, task_id: Optional[int] = None):
    c.execute(
        "INSERT INTO notifications (user_id, message, task_id, created_at) VALUES (?, ?, ?, ?)",
        (user_id, message, task_id, now()),
    )
    push_async(user_id, {"title": "TeamHub", "body": message, "url": f"/#task={task_id}" if task_id else "/",
                         "tag": f"task-{task_id}" if task_id else "teamhub"})


# ---------------------------------------------------------------- 휴대폰/PC 알림 (Web Push)
def vapid_keys(c) -> dict:
    raw = get_setting(c, "vapid", "")
    if raw:
        return json.loads(raw)
    keys = webpush.generate_vapid()
    set_setting(c, "vapid", json.dumps(keys))
    return keys


def push_send(user_id: int, data: dict) -> list:
    """사용자의 모든 기기로 알림 발송 → [HTTP 상태코드…]. 끝난 구독(404/410)은 지운다."""
    with db() as c:
        vapid = vapid_keys(c)
        subs = [dict(r) for r in c.execute("SELECT * FROM push_subs WHERE user_id = ?", (user_id,))]
    subject = f"mailto:{mailer.MAIL_FROM}" if mailer.MAIL_FROM else mailer.BASE_URL
    results, dead = [], []
    for sub in subs:
        try:
            code = webpush.send(sub, data, vapid, subject)
        except Exception:
            code = 0
        results.append(code)
        if code in (403, 404, 410):
            dead.append(sub["id"])
    if dead:
        with db() as c:
            c.executemany("DELETE FROM push_subs WHERE id = ?", [(i,) for i in dead])
    return results


def push_async(user_id: int, data: dict):
    # 알림 저장(트랜잭션)이 끝난 뒤 보내도록 잠깐 기다렸다가 백그라운드로 발송
    def run():
        time.sleep(0.5)
        try:
            push_send(user_id, data)
        except Exception:
            pass
    threading.Thread(target=run, daemon=True).start()


# ---------------------------------------------------------------- Auth
def current_user(authorization: str = Header(default="")) -> dict:
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        raise HTTPException(401, "로그인이 필요합니다.")
    with db() as c:
        row = c.execute(
            "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id"
            " WHERE s.token = ? AND u.active = 1",
            (token,),
        ).fetchone()
    if not row:
        raise HTTPException(401, "세션이 만료되었습니다. 다시 로그인하세요.")
    return dict(row)


def admin_user(user: dict = Depends(current_user)) -> dict:
    if user["role"] != "admin":
        raise HTTPException(403, "관리자 권한이 필요합니다.")
    return user


def public_user(row) -> dict:
    d = dict(row)
    d.pop("pw_hash", None)
    d.pop("salt", None)
    return d


class LoginIn(BaseModel):
    username: str
    password: str


class PasswordIn(BaseModel):
    current_password: str
    new_password: str


# 로그인 실패 제한: 같은 아이디로 10분 안에 10번 틀리면 10분간 잠금 (비밀번호 무작위 대입 방지)
LOGIN_FAILS: dict = {}
MAX_FAILS, LOCK_SECONDS = 10, 600


@app.post("/api/login")
def login(body: LoginIn):
    key = body.username.strip().lower()
    t = time.time()
    fails = [f for f in LOGIN_FAILS.get(key, []) if t - f < LOCK_SECONDS]
    if len(fails) >= MAX_FAILS:
        raise HTTPException(429, "로그인 실패가 많아 10분간 잠겼습니다. 잠시 후 다시 시도하세요.")
    with db() as c:
        u = c.execute(
            "SELECT * FROM users WHERE username = ? AND active = 1", (body.username.strip(),)
        ).fetchone()
        if not u or hash_pw(body.password, u["salt"]) != u["pw_hash"]:
            LOGIN_FAILS[key] = fails + [t]
            raise HTTPException(401, "아이디 또는 비밀번호가 올바르지 않습니다.")
        LOGIN_FAILS.pop(key, None)
        token = secrets.token_urlsafe(32)
        c.execute("INSERT INTO sessions VALUES (?, ?, ?)", (token, u["id"], now()))
    return {"token": token, "user": public_user(u)}


@app.post("/api/logout")
def logout(authorization: str = Header(default="")):
    token = authorization.removeprefix("Bearer ").strip()
    with db() as c:
        c.execute("DELETE FROM sessions WHERE token = ?", (token,))
    return {"ok": True}


def _app_version() -> str:
    """서버에 올라간 코드 버전 (git 커밋 날짜·번호) — '업데이트 됐나?' 확인용."""
    import subprocess
    vf = BASE_DIR / "VERSION"      # update.sh 가 복사할 때 적어 둠 (/opt/teamhub 에는 .git 이 없음)
    if vf.exists():
        return vf.read_text(encoding="utf-8").strip()
    try:
        return subprocess.run(["git", "-C", str(BASE_DIR), "log", "-1", "--format=%cd · %h", "--date=format:%Y-%m-%d %H:%M"],
                              capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return ""


APP_VERSION = _app_version()


@app.get("/api/me")
def me(user: dict = Depends(current_user)):
    d = public_user(user)
    with db() as c:
        d["can_profit"] = can_see_cost(c, user)
    d["version"] = APP_VERSION
    return d


@app.put("/api/me/password")
def change_password(body: PasswordIn, user: dict = Depends(admin_user)):
    # 아이디/비밀번호 설정은 관리자 전용 (직원은 관리자에게 요청)
    if hash_pw(body.current_password, user["salt"]) != user["pw_hash"]:
        raise HTTPException(400, "현재 비밀번호가 올바르지 않습니다.")
    if len(body.new_password) < 6:
        raise HTTPException(400, "비밀번호는 6자 이상이어야 합니다.")
    salt = secrets.token_hex(16)
    with db() as c:
        c.execute(
            "UPDATE users SET pw_hash = ?, salt = ? WHERE id = ?",
            (hash_pw(body.new_password, salt), salt, user["id"]),
        )
    return {"ok": True}


# ---------------------------------------------------------------- Users
class UserIn(BaseModel):
    username: str
    name: str
    dept: str = ""
    position: str = ""
    email: str = ""
    mail_topics: str = ""
    role: str = "member"
    password: str


class UserUpdate(BaseModel):
    username: Optional[str] = None
    name: Optional[str] = None
    dept: Optional[str] = None
    position: Optional[str] = None
    email: Optional[str] = None
    mail_topics: Optional[str] = None
    role: Optional[str] = None
    active: Optional[bool] = None
    password: Optional[str] = None


def check_username(username: str):
    u = username.strip()
    if not (3 <= len(u) <= 30) or not all(ch.isascii() and (ch.isalnum() or ch in "._-") for ch in u):
        raise HTTPException(400, "아이디는 영문/숫자/._- 3~30자로 입력하세요.")


@app.get("/api/users")
def list_users(user: dict = Depends(current_user)):
    with db() as c:
        rows = c.execute(
            "SELECT * FROM users ORDER BY active DESC, dept, name"
        ).fetchall()
    users = [public_user(r) for r in rows]
    if user["role"] != "admin":
        users = [u for u in users if u["active"]]
    return users


@app.post("/api/users")
def create_user(body: UserIn, _: dict = Depends(admin_user)):
    if body.role not in ("admin", "member"):
        raise HTTPException(400, "잘못된 권한입니다.")
    check_username(body.username)
    if len(body.password) < 6:
        raise HTTPException(400, "비밀번호는 6자 이상이어야 합니다.")
    salt = secrets.token_hex(16)
    with db() as c:
        try:
            cur = c.execute(
                "INSERT INTO users (username, name, dept, position, email, mail_topics, role, pw_hash, salt, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (body.username.strip(), body.name.strip(), body.dept.strip(), body.position.strip(),
                 body.email.strip(), ",".join(t for t in body.mail_topics.split(",") if t in MAIL_TOPICS), body.role,
                 hash_pw(body.password, salt), salt, now()),
            )
        except sqlite3.IntegrityError:
            raise HTTPException(400, "이미 사용 중인 아이디입니다.")
        row = c.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
    return public_user(row)


@app.put("/api/users/{uid}")
def update_user(uid: int, body: UserUpdate, admin: dict = Depends(admin_user)):
    fields, values = [], []
    if body.username is not None:
        check_username(body.username)
        fields.append("username = ?")
        values.append(body.username.strip())
    for key in ("name", "dept", "position", "email"):
        val = getattr(body, key)
        if val is not None:
            fields.append(f"{key} = ?")
            values.append(val.strip())
    if body.mail_topics is not None:
        fields.append("mail_topics = ?")
        values.append(",".join(t for t in body.mail_topics.split(",") if t in MAIL_TOPICS))
    if body.role is not None:
        if body.role not in ("admin", "member"):
            raise HTTPException(400, "잘못된 권한입니다.")
        if uid == admin["id"] and body.role != "admin":
            raise HTTPException(400, "본인의 관리자 권한은 해제할 수 없습니다.")
        fields.append("role = ?")
        values.append(body.role)
    if body.active is not None:
        if uid == admin["id"] and not body.active:
            raise HTTPException(400, "본인 계정은 비활성화할 수 없습니다.")
        fields.append("active = ?")
        values.append(int(body.active))
    if body.password:
        if len(body.password) < 6:
            raise HTTPException(400, "비밀번호는 6자 이상이어야 합니다.")
        salt = secrets.token_hex(16)
        fields += ["pw_hash = ?", "salt = ?"]
        values += [hash_pw(body.password, salt), salt]
    with db() as c:
        if fields:
            try:
                c.execute(f"UPDATE users SET {', '.join(fields)} WHERE id = ?", (*values, uid))
            except sqlite3.IntegrityError:
                raise HTTPException(400, "이미 사용 중인 아이디입니다.")
        if body.active is False or body.password:
            c.execute("DELETE FROM sessions WHERE user_id = ?", (uid,))
        row = c.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    if not row:
        raise HTTPException(404, "직원을 찾을 수 없습니다.")
    return public_user(row)


# ---------------------------------------------------------------- Events
class EventIn(BaseModel):
    title: str
    description: str = ""
    start: str  # "YYYY-MM-DDTHH:MM" 또는 "YYYY-MM-DD"
    end: str
    all_day: bool = False
    color: str = "#3b82f6"
    scope: str = "company"


def visible_event_clause(user: dict):
    return (
        "(e.scope = 'company' OR (e.scope = 'dept' AND e.dept = ?) OR e.created_by = ?)",
        [user["dept"], user["id"]],
    )


def check_event(body: EventIn):
    if not body.title.strip():
        raise HTTPException(400, "제목을 입력하세요.")
    if body.scope not in SCOPES:
        raise HTTPException(400, "잘못된 공개 범위입니다.")
    if body.end < body.start:
        raise HTTPException(400, "종료 시간이 시작 시간보다 빠릅니다.")


@app.get("/api/events")
def list_events(start: str, end: str, user: dict = Depends(current_user)):
    clause, params = visible_event_clause(user)
    with db() as c:
        events = c.execute(
            "SELECT e.*, u.name AS creator_name FROM events e JOIN users u ON u.id = e.created_by"
            f" WHERE {clause} AND e.start <= ? AND e.end >= ? ORDER BY e.start",
            (*params, end + "T23:59", start),
        ).fetchall()
        tasks = c.execute(
            "SELECT t.id, t.title, t.due_date, t.status, t.priority, a.name AS assignee_name"
            " FROM tasks t JOIN users a ON a.id = t.assignee_id"
            " WHERE (t.assignee_id = ? OR t.assigner_id = ?) AND t.due_date BETWEEN ? AND ?",
            (user["id"], user["id"], start, end),
        ).fetchall()
        ships = c.execute(
            "SELECT id, item, supplier, qty, unit, eta, status FROM shipments WHERE eta BETWEEN ? AND ? ORDER BY eta",
            (start, end),
        ).fetchall()
    return {"events": [dict(r) for r in events], "tasks": [dict(r) for r in tasks],
            "shipments": [dict(r) for r in ships]}


@app.post("/api/events")
def create_event(body: EventIn, user: dict = Depends(current_user)):
    check_event(body)
    with db() as c:
        cur = c.execute(
            "INSERT INTO events (title, description, start, end, all_day, color, scope, dept, created_by, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (body.title.strip(), body.description, body.start, body.end, int(body.all_day),
             body.color, body.scope, user["dept"], user["id"], now()),
        )
    return {"id": cur.lastrowid}


def editable_event(c, eid: int, user: dict):
    ev = c.execute("SELECT * FROM events WHERE id = ?", (eid,)).fetchone()
    if not ev:
        raise HTTPException(404, "일정을 찾을 수 없습니다.")
    if ev["created_by"] != user["id"] and user["role"] != "admin":
        raise HTTPException(403, "일정 작성자 또는 관리자만 수정할 수 있습니다.")
    return ev


@app.put("/api/events/{eid}")
def update_event(eid: int, body: EventIn, user: dict = Depends(current_user)):
    check_event(body)
    with db() as c:
        editable_event(c, eid, user)
        c.execute(
            "UPDATE events SET title = ?, description = ?, start = ?, end = ?, all_day = ?,"
            " color = ?, scope = ? WHERE id = ?",
            (body.title.strip(), body.description, body.start, body.end, int(body.all_day),
             body.color, body.scope, eid),
        )
    return {"ok": True}


@app.delete("/api/events/{eid}")
def delete_event(eid: int, user: dict = Depends(current_user)):
    with db() as c:
        editable_event(c, eid, user)
        c.execute("DELETE FROM events WHERE id = ?", (eid,))
    return {"ok": True}


# ---------------------------------------------------------------- Tasks
class TaskIn(BaseModel):
    title: str
    description: str = ""
    assignee_ids: List[int]
    priority: str = "normal"
    due_date: Optional[str] = None


class TaskUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    priority: Optional[str] = None
    status: Optional[str] = None
    due_date: Optional[str] = None


class CommentIn(BaseModel):
    body: str


TASK_SELECT = (
    "SELECT t.*, r.name AS assigner_name, r.dept AS assigner_dept, r.email AS assigner_email,"
    " a.name AS assignee_name, a.dept AS assignee_dept, a.email AS assignee_email,"
    " (SELECT COUNT(*) FROM task_comments tc WHERE tc.task_id = t.id) AS comment_count"
    " FROM tasks t JOIN users r ON r.id = t.assigner_id JOIN users a ON a.id = t.assignee_id"
)


@app.get("/api/tasks")
def list_tasks(box: str = "received", status: Optional[str] = None,
               user: dict = Depends(current_user)):
    where, params = [], []
    if box == "received":
        where.append("t.assignee_id = ?")
        params.append(user["id"])
    elif box == "sent":
        where.append("t.assigner_id = ?")
        params.append(user["id"])
    elif box == "all":
        if user["role"] != "admin":
            raise HTTPException(403, "관리자만 전체 업무를 볼 수 있습니다.")
    else:
        raise HTTPException(400, "잘못된 보관함입니다.")
    if status:
        where.append("t.status = ?")
        params.append(status)
    sql = TASK_SELECT + (" WHERE " + " AND ".join(where) if where else "")
    sql += (" ORDER BY CASE t.status WHEN 'done' THEN 1 ELSE 0 END,"
            " CASE t.priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1 WHEN 'normal' THEN 2 ELSE 3 END,"
            " COALESCE(t.due_date, '9999-12-31'), t.id DESC")
    with db() as c:
        return [dict(r) for r in c.execute(sql, params).fetchall()]


def get_task_row(c, tid: int, user: dict):
    t = c.execute(TASK_SELECT + " WHERE t.id = ?", (tid,)).fetchone()
    if not t:
        raise HTTPException(404, "업무를 찾을 수 없습니다.")
    if user["role"] != "admin" and user["id"] not in (t["assigner_id"], t["assignee_id"]):
        raise HTTPException(403, "이 업무에 접근할 권한이 없습니다.")
    return t


@app.post("/api/tasks")
def create_task(body: TaskIn, user: dict = Depends(current_user)):
    if not body.title.strip():
        raise HTTPException(400, "업무 제목을 입력하세요.")
    if not body.assignee_ids:
        raise HTTPException(400, "담당자를 한 명 이상 선택하세요.")
    if body.priority not in PRIORITIES:
        raise HTTPException(400, "잘못된 우선순위입니다.")
    ids = []
    with db() as c:
        for aid in dict.fromkeys(body.assignee_ids):
            if not c.execute("SELECT 1 FROM users WHERE id = ? AND active = 1", (aid,)).fetchone():
                raise HTTPException(400, f"존재하지 않는 담당자입니다: {aid}")
            ts = now()
            cur = c.execute(
                "INSERT INTO tasks (title, description, assigner_id, assignee_id, priority, due_date,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (body.title.strip(), body.description, user["id"], aid, body.priority,
                 body.due_date or None, ts, ts),
            )
            ids.append(cur.lastrowid)
            if aid != user["id"]:
                notify(c, aid, f"{user['name']}님이 업무를 지시했습니다: {body.title.strip()}", cur.lastrowid)
        secret = get_setting(c, "secret")
        rows = [c.execute(TASK_SELECT + " WHERE t.id = ?", (i,)).fetchone() for i in ids]
    for t in rows:
        if t["assignee_id"] != user["id"]:
            subject, body_html = mailer.assigned_mail(secret, t)
            mailer.send_async(db, t["assignee_email"], subject, body_html, t["id"], "assigned")
    return {"ids": ids}


@app.get("/api/tasks/{tid}")
def get_task(tid: int, user: dict = Depends(current_user)):
    with db() as c:
        t = get_task_row(c, tid, user)
        comments = c.execute(
            "SELECT tc.*, u.name AS user_name FROM task_comments tc JOIN users u ON u.id = tc.user_id"
            " WHERE tc.task_id = ? ORDER BY tc.id",
            (tid,),
        ).fetchall()
        c.execute("UPDATE notifications SET is_read = 1 WHERE task_id = ? AND user_id = ?",
                  (tid, user["id"]))
        mails = c.execute(
            "SELECT kind, recipient, subject, result, error, created_at FROM mail_log"
            " WHERE task_id = ? ORDER BY id DESC LIMIT 20", (tid,),
        ).fetchall()
        quotes = c.execute(
            "SELECT id, quote_no, doc_type, customer_name, grand_total, status FROM quotes WHERE task_id = ? ORDER BY id",
            (tid,),
        ).fetchall()
    return {**dict(t), "comments": [dict(r) for r in comments], "mails": [dict(r) for r in mails],
            "quotes": [dict(r) for r in quotes]}


@app.patch("/api/tasks/{tid}")
def update_task(tid: int, body: TaskUpdate, user: dict = Depends(current_user)):
    with db() as c:
        t = get_task_row(c, tid, user)
        is_owner = user["id"] == t["assigner_id"] or user["role"] == "admin"
        fields, values = [], []
        for key in ("title", "description", "priority", "due_date"):
            val = getattr(body, key)
            if val is None:
                continue
            if not is_owner:
                raise HTTPException(403, "업무 내용은 지시자만 수정할 수 있습니다.")
            if key == "priority" and val not in PRIORITIES:
                raise HTTPException(400, "잘못된 우선순위입니다.")
            fields.append(f"{key} = ?")
            values.append(val or None if key == "due_date" else val)
        if body.status is not None and body.status not in STATUSES:
            raise HTTPException(400, "잘못된 상태입니다.")
        if fields:
            fields.append("updated_at = ?")
            values.append(now())
            c.execute(f"UPDATE tasks SET {', '.join(fields)} WHERE id = ?", (*values, tid))
        mail = None
        if body.status is not None:
            mail = change_status(c, t, user, body.status)
    if mail:
        mailer.send_async(db, *mail)
    return {"ok": True}


def change_status(c, t, actor: dict, status: str, via_mail: bool = False):
    """업무 상태를 바꾸고 상대방에게 알림을 남긴다. 보낼 메일(to, subject, html, task_id, kind)을 반환."""
    if status == t["status"]:
        return None
    c.execute("UPDATE tasks SET status = ?, completed_at = ?, updated_at = ? WHERE id = ?",
              (status, now() if status == "done" else None, now(), t["id"]))
    target_is_assigner = actor["id"] == t["assignee_id"]
    target = t["assigner_id"] if target_is_assigner else t["assignee_id"]
    if target == actor["id"]:
        return None
    how = " (메일에서 처리)" if via_mail else ""
    notify(c, target, f"{actor['name']}님이 '{t['title']}' 업무를"
           f" [{STATUS_LABEL[status]}](으)로 변경했습니다{how}.", t["id"])
    updated = c.execute(TASK_SELECT + " WHERE t.id = ?", (t["id"],)).fetchone()
    subject, body_html = mailer.status_mail(updated, actor["name"], status, via_mail)
    to = t["assigner_email"] if target_is_assigner else t["assignee_email"]
    return (to, subject, body_html, t["id"], f"status:{status}")


@app.delete("/api/tasks/{tid}")
def delete_task(tid: int, user: dict = Depends(current_user)):
    with db() as c:
        t = get_task_row(c, tid, user)
        if user["id"] != t["assigner_id"] and user["role"] != "admin":
            raise HTTPException(403, "지시자 또는 관리자만 삭제할 수 있습니다.")
        c.execute("DELETE FROM tasks WHERE id = ?", (tid,))
    return {"ok": True}


@app.post("/api/tasks/{tid}/comments")
def add_comment(tid: int, body: CommentIn, user: dict = Depends(current_user)):
    if not body.body.strip():
        raise HTTPException(400, "내용을 입력하세요.")
    with db() as c:
        t = get_task_row(c, tid, user)
        c.execute(
            "INSERT INTO task_comments (task_id, user_id, body, created_at) VALUES (?, ?, ?, ?)",
            (tid, user["id"], body.body.strip(), now()),
        )
        for target in {t["assigner_id"], t["assignee_id"]} - {user["id"]}:
            notify(c, target, f"{user['name']}님이 '{t['title']}' 업무에 댓글을 남겼습니다.", tid)
    return {"ok": True}


# ---------------------------------------------------------------- 견적서
QUOTE_STATUSES = ("draft", "sent", "won", "lost")
DOC_TYPES = {"quote": ("Q", "견적서"), "statement": ("T", "거래명세서")}
VAT_MODES = ("separate", "included", "none")  # 부가세 별도 / 포함 / 면세(영세)
COMPANY_KEYS = ("company_name", "ceo", "biz_no", "biz_type", "biz_item", "address", "phone", "fax",
                "email", "stamp", "quote_footer")


class QuoteItemIn(BaseModel):
    prod_cd: str = ""
    cas_no: str = ""
    origin: str = ""
    name: str
    spec: str = ""
    unit: str = ""
    qty: float = 0
    unit_price: float = 0
    note: str = ""


class QuoteIn(BaseModel):
    doc_type: str = "quote"
    source_id: Optional[int] = None
    title: str = ""
    cust_cd: str = ""
    customer_biz_no: str = ""
    customer_ceo: str = ""
    customer_address: str = ""
    customer_fax: str = ""
    transport: str = ""
    customer_name: str
    customer_contact: str = ""
    customer_phone: str = ""
    customer_email: str = ""
    quote_date: str
    valid_until: str = ""
    delivery: str = ""
    payment_terms: str = ""
    vat_mode: str = "separate"
    note: str = ""
    status: str = "draft"
    task_id: Optional[int] = None
    items: List[QuoteItemIn]
    complete_task: bool = False


def calc_line(item: QuoteItemIn, vat_mode: str):
    amount = round(item.qty * item.unit_price)
    if vat_mode == "separate":
        return amount, int(amount * 0.1)          # 세액 원 미만 절사
    if vat_mode == "included":
        supply = round(amount / 1.1)
        return supply, amount - supply
    return amount, 0


def check_quote(body: QuoteIn):
    if not body.customer_name.strip():
        raise HTTPException(400, "거래처명을 입력하세요.")
    if body.vat_mode not in VAT_MODES or body.status not in QUOTE_STATUSES or body.doc_type not in DOC_TYPES:
        raise HTTPException(400, "잘못된 입력입니다.")
    if body.doc_type == "statement" and body.status not in ("draft", "sent", "won"):
        body.status = "sent"
    items = [i for i in body.items if i.name.strip()]
    if not items:
        raise HTTPException(400, "품목을 한 개 이상 입력하세요.")
    return items


def next_quote_no(c, date: str, doc_type: str = "quote") -> str:
    prefix = DOC_TYPES[doc_type][0] + date.replace("-", "")[:8] + "-"
    row = c.execute("SELECT quote_no FROM quotes WHERE quote_no LIKE ? ORDER BY quote_no DESC LIMIT 1",
                    (prefix + "%",)).fetchone()
    n = int(row["quote_no"].rsplit("-", 1)[1]) + 1 if row else 1
    return f"{prefix}{n:03d}"


def save_quote_items(c, qid: int, items, vat_mode: str):
    # 이카운트에서 가져온 창고·통관(로트) 정보는 수정해도 유지 (같은 품명 줄에 이어 붙임)
    keep = {}
    for r in c.execute("SELECT name, wh, lot FROM quote_items WHERE quote_id = ? ORDER BY seq", (qid,)):
        if r["wh"] or r["lot"]:
            keep.setdefault(r["name"].strip(), []).append((r["wh"], r["lot"]))
    c.execute("DELETE FROM quote_items WHERE quote_id = ?", (qid,))
    supply_total = vat_total = 0
    for seq, it in enumerate(items, 1):
        supply, vat = calc_line(it, vat_mode)
        supply_total += supply
        vat_total += vat
        c.execute(
            "INSERT INTO quote_items (quote_id, seq, prod_cd, cas_no, origin, name, spec, unit, qty, unit_price, supply,"
            " vat, note, wh, lot) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (qid, seq, it.prod_cd.strip(), it.cas_no.strip(), it.origin.strip(), it.name.strip(), it.spec.strip(), it.unit.strip(), it.qty, it.unit_price,
             supply, vat, it.note.strip(), *((keep.get(it.name.strip()) or [("", "")]).pop(0))),
        )
    c.execute("UPDATE quotes SET supply_total = ?, vat_total = ?, grand_total = ? WHERE id = ?",
              (supply_total, vat_total, supply_total + vat_total, qid))


def link_task(c, body: QuoteIn, user: dict, qid: int, quote_no: str):
    """견적서를 업무에 연결하고, 요청 시 업무를 완료 처리한다. 보낼 메일을 반환."""
    if not body.task_id:
        return None
    t = get_task_row(c, body.task_id, user)
    c.execute("INSERT INTO task_comments (task_id, user_id, body, created_at) VALUES (?, ?, ?, ?)",
              (t["id"], user["id"], f"{'📄' if body.doc_type == 'statement' else '🧾'} {DOC_TYPES[body.doc_type][1]}"
               f" {quote_no} ({body.customer_name.strip()}) 작성", now()))
    if body.complete_task:
        return change_status(c, t, user, "done")
    return None


def editable_quote(c, qid: int, user: dict):
    q = c.execute("SELECT * FROM quotes WHERE id = ?", (qid,)).fetchone()
    if not q:
        raise HTTPException(404, "문서를 찾을 수 없습니다.")
    if q["created_by"] != user["id"] and user["role"] != "admin":
        raise HTTPException(403, "작성자 또는 관리자만 수정할 수 있습니다.")
    return q


QUOTE_FIELDS = ("title", "cust_cd", "customer_biz_no", "customer_ceo", "customer_address", "customer_fax", "transport",
                "customer_name", "customer_contact", "customer_phone", "customer_email",
                "quote_date", "valid_until", "delivery", "payment_terms", "vat_mode", "note", "status")


@app.get("/api/quotes")
def list_quotes(q: str = "", status: str = "", doc_type: str = "quote", year: str = "", month: str = "",
                date_from: str = "", date_to: str = "", page: int = 1, size: int = 30, user: dict = Depends(current_user)):
    where, params = ["qt.doc_type = ?"], [doc_type]
    if date_from:
        where.append("qt.quote_date >= ?")
        params.append(date_from)
    if date_to:
        where.append("qt.quote_date <= ?")
        params.append(date_to)
    if q:
        where.append("(qt.customer_name LIKE ? OR qt.title LIKE ? OR qt.quote_no LIKE ?"
                     " OR EXISTS (SELECT 1 FROM quote_items qi WHERE qi.quote_id = qt.id AND qi.name LIKE ?))")
        params += [f"%{q}%"] * 4
    if status:
        where.append("qt.status = ?")
        params.append(status)
    if year:
        where.append("substr(qt.quote_date, 1, 4) = ?")
        params.append(year)
        if month:
            where.append("substr(qt.quote_date, 6, 2) = ?")
            params.append(f"{int(month):02d}")
    cond = " WHERE " + " AND ".join(where)
    size = max(10, min(size, 200))
    page = max(1, page)
    with db() as c:
        total, amount, supply = c.execute(f"SELECT COUNT(*), COALESCE(SUM(grand_total), 0), COALESCE(SUM(supply_total), 0)"
                                          f" FROM quotes qt{cond}", params).fetchone()
        years = [r[0] for r in c.execute(
            "SELECT DISTINCT substr(quote_date, 1, 4) FROM quotes WHERE doc_type = ? ORDER BY 1 DESC", (doc_type,))]
        # 1) 이 페이지에 들어갈 문서 id 만 먼저 고르고  2) 그 30건에 대해서만 품목 요약을 계산
        ids = [r[0] for r in c.execute(
            f"SELECT qt.id FROM quotes qt{cond} ORDER BY qt.quote_date DESC, qt.id DESC LIMIT ? OFFSET ?",
            (*params, size, (page - 1) * size))]
        marks = ",".join("?" * len(ids)) or "NULL"
        rows = c.execute(
            "SELECT qt.*, u.name AS creator_name,"
            " (SELECT name FROM quote_items qi WHERE qi.quote_id = qt.id ORDER BY seq LIMIT 1) AS first_item,"
            " s.item_count, s.total_qty, s.qty_unit"
            " FROM quotes qt JOIN users u ON u.id = qt.created_by"
            " LEFT JOIN (SELECT quote_id, COUNT(*) AS item_count, SUM(qty) AS total_qty,"
            "   CASE WHEN COUNT(DISTINCT unit) = 1 THEN MAX(unit) ELSE '' END AS qty_unit"
            f"   FROM quote_items WHERE quote_id IN ({marks}) GROUP BY quote_id) s ON s.quote_id = qt.id"
            f" WHERE qt.id IN ({marks}) ORDER BY qt.quote_date DESC, qt.id DESC",
            (*ids, *ids),
        ).fetchall()
    return {"items": [dict(r) for r in rows], "total": total, "amount": amount, "supply": supply, "page": page, "size": size,
            "pages": max(1, (total + size - 1) // size), "years": years}


REPORT_GROUPS = {"line": "품목별 상세", "date": "일자별", "month": "월별", "year": "연별", "customer": "거래처별",
                 "item": "품목별", "customer_item": "거래처·품목별", "creator": "담당자별"}
REPORT_SPLITS = {"": "기간 나눔 없음", "year": "연도별로 나눠 보기", "month": "월별로 나눠 보기"}
REPORT_MEASURES = {"qty": "수량", "supply": "공급가액", "total": "합계(VAT 포함)"}


@app.get("/api/settings/item-tags")
def get_item_tags(user: dict = Depends(current_user)):
    with db() as c:
        return {"builtin": list(_ITEM_TAG_WORDS), "extra": get_setting(c, "item_tags_extra", "")}


class ItemTagsIn(BaseModel):
    extra: str = ""


@app.put("/api/settings/item-tags")
def put_item_tags(body: ItemTagsIn, _: dict = Depends(admin_user)):
    extra = ", ".join(w.strip() for w in re.split(r"[,\n]", body.extra) if w.strip())
    set_item_tags(extra)
    with db() as c:
        set_setting(c, "item_tags_extra", extra)
    return {"ok": True, "extra": extra}


@app.get("/api/quotes/report")
def quotes_report(doc_type: str = "statement", date_from: str = "", date_to: str = "", customer: str = "", item: str = "",
                  item_mode: str = "exact", status: str = "", group: str = "line", split: str = "",
                  measure: str = "qty", canon_customer: str = "", format: str = "", user: dict = Depends(current_user)):
    """판매현황·견적서현황: 기간·거래처·품목·상태로 걸러 품목 줄을 모으거나(일자·월·거래처·품목·담당자별) 그대로 보여줌.
    format=csv 면 엑셀로 열 수 있는 CSV 로 내려줌."""
    if group not in REPORT_GROUPS:
        group = "line"
    if split not in REPORT_SPLITS or group in ("line", "date", "month", "year"):
        split = ""
    if measure not in REPORT_MEASURES:
        measure = "qty"
    where, params = ["q.doc_type = ?"], [doc_type]
    if date_from:
        where.append("q.quote_date >= ?")
        params.append(date_from)
    if date_to:
        where.append("q.quote_date <= ?")
        params.append(date_to)
    if customer.strip():
        where.append("q.customer_name LIKE ?")
        params.append(f"%{customer.strip()}%")
    if canon_customer.strip():  # 매출분석의 '같은 회사 이름 합치기' 기준 거래처 (합쳐진 이름 전부)
        where.append("canon(q.customer_name) = ?")
        params.append(canon_customer.strip())
    if item.strip():
        where.append("(i.name LIKE ? OR i.spec LIKE ? OR i.prod_cd LIKE ?)")
        params += [f"%{item.strip()}%"] * 3
    if status:
        where.append("q.status = ?")
        params.append(status)
    elif doc_type == "statement":
        where.append("q.status != 'draft'")
    w = " AND ".join(where)
    with db() as c:
        c.create_function("canon", 1, canon_fn(c), deterministic=True)
        lines = [dict(r) for r in c.execute(
            "SELECT q.id AS doc_id, q.quote_date, q.quote_no, q.customer_name, q.status, u.name AS creator,"
            " i.name, i.spec, i.prod_cd, i.unit, i.qty, i.unit_price, i.supply, i.vat"
            " FROM quote_items i JOIN quotes q ON q.id = i.quote_id JOIN users u ON u.id = q.created_by"
            f" WHERE {w} AND i.name != '' ORDER BY q.quote_date, q.id, i.seq", params)]
    if item.strip() and item_mode != "contains":
        # 정확히 그 품목만: 'vanillin' 이 'Ethyl vanillin', 'Vanillin PGA' 까지 잡지 않게
        # (대소문자·띄어쓰기, '(25kg*4)'·'_향' 같은 포장 표시는 무시, 품목코드·규격이 같아도 인정)
        key = _item_key(item)
        lines = [l for l in lines if key in (_item_key(item_base(l["name"])), _item_key(l["name"]),
                                             _item_key(l["prod_cd"]), _item_key(f'{l["name"]} {l["spec"]}'))]
    for l in lines:
        l["total"] = (l["supply"] or 0) + (l["vat"] or 0)
    tot = {"qty": sum(l["qty"] or 0 for l in lines), "supply": sum(l["supply"] or 0 for l in lines),
           "vat": sum(l["vat"] or 0 for l in lines), "total": sum(l["total"] for l in lines),
           "docs": len({l["doc_id"] for l in lines}), "lines": len(lines)}
    shown = {}  # 같은 품목(대소문자·띄어쓰기·포장 표시만 다른 것)은 처음 나온 이름 하나로
    disp = lambda n: shown.setdefault(_item_key(item_base(n)), item_base(n))
    if group == "line":
        rows = lines
        cols = [("quote_date", "일자"), ("quote_no", "번호"), ("customer_name", "거래처"), ("name", "품목"), ("spec", "규격"),
                ("qty", "수량"), ("unit", "단위"), ("unit_price", "단가"), ("supply", "공급가액"), ("vat", "부가세"),
                ("total", "합계"), ("creator", "담당자")]
    else:
        keyf = {"date": lambda l: (l["quote_date"],), "month": lambda l: (l["quote_date"][:7],),
                "year": lambda l: (l["quote_date"][:4],),
                "customer": lambda l: (l["customer_name"],), "item": lambda l: (disp(l["name"]),),
                "customer_item": lambda l: (l["customer_name"], disp(l["name"])),
                "creator": lambda l: (l["creator"],)}[group]
        heads = {"date": ["일자"], "month": ["월"], "year": ["연도"], "customer": ["거래처"], "item": ["품목"],
                 "customer_item": ["거래처", "품목"], "creator": ["담당자"]}[group]
        agg = {}
        for l in lines:
            k = keyf(l)
            a = agg.setdefault(k, {"docs": set(), "qty": 0, "units": set(), "supply": 0, "vat": 0, "total": 0, "last": "",
                                   "dl": {}, "per": {}})
            a["docs"].add(l["doc_id"])
            if split:
                per = l["quote_date"][:4] if split == "year" else l["quote_date"][:7]
                a["per"][per] = a["per"].get(per, 0) + (l[measure] or 0)
            dd = a["dl"].setdefault(l["doc_id"], {"id": l["doc_id"], "date": l["quote_date"], "no": l["quote_no"],
                                                  "customer": l["customer_name"], "status": l["status"], "items": [], "total": 0})
            dd["items"].append(l["name"])
            dd["total"] += l["total"]
            a["qty"] += l["qty"] or 0
            a["units"].add((l["unit"] or "").strip())
            a["supply"] += l["supply"] or 0
            a["vat"] += l["vat"] or 0
            a["total"] += l["total"]
            a["last"] = max(a["last"], l["quote_date"])
        rows = []
        for k, a in agg.items():
            r = {f"k{n}": v for n, v in enumerate(k)}
            units = {u for u in a["units"] if u}
            r.update(docs=len(a["docs"]), qty=a["qty"], unit=units.pop() if len(units) == 1 else "",
                     supply=a["supply"], vat=a["vat"], total=a["total"], last=a["last"],
                     avg_price=(a["supply"] / a["qty"]) if a["qty"] else 0,
                     doc_list=sorted(a["dl"].values(), key=lambda x: (x["date"], x["id"]), reverse=True)[:200])
            for per, v in a["per"].items():
                r["p_" + per] = v
            rows.append(r)
        rows.sort(key=lambda r: tuple(r[f"k{n}"] for n in range(len(heads))) if group in ("date", "month", "year")
                  else (-r[measure], -r["total"]))
        if split:
            # 거래처별 × 연도(또는 월) 표: 칸마다 공급가액/합계/수량
            pers = sorted({k[2:] for r in rows for k in r if k.startswith("p_")})
            for r in rows:
                for p in pers:
                    r.setdefault("p_" + p, 0)
            for p in pers:
                tot["p_" + p] = sum(r["p_" + p] for r in rows)
            plabel = (lambda p: f"{p}년") if split == "year" else (lambda p: f"{p[2:4]}.{p[5:]}")
            cols = [(f"k{n}", h) for n, h in enumerate(heads)] + [("p_" + p, plabel(p)) for p in pers] + [
                (measure, "계"), ("docs", "건수")] + ([("unit", "단위")] if measure == "qty" else []) + [("last", "마지막 거래")]
        else:
            cols = [(f"k{n}", h) for n, h in enumerate(heads)] + [
                ("docs", "건수"), ("qty", "수량"), ("unit", "단위"), ("avg_price", "평균단가"), ("supply", "공급가액"),
                ("vat", "부가세"), ("total", "합계")] + ([("last", "마지막 거래")] if group not in ("date", "month", "year") else [])
    if format == "csv":
        import csv
        import io
        buf = io.StringIO()
        wr = csv.writer(buf)
        wr.writerow([h for _, h in cols])
        for r in rows:
            wr.writerow([r[k] if k == "qty" or (k.startswith("p_") and measure == "qty")
                         else round(r[k]) if isinstance(r[k], float) else r[k] for k, _ in cols])
        wr.writerow(["합계"] + ["" if k not in tot else tot[k] if k in ("qty", "docs") or measure == "qty" and k.startswith("p_")
                               else round(tot[k]) for k, _ in cols[1:]])
        label = ("판매현황" if doc_type == "statement" else "견적서현황") + f"_{REPORT_GROUPS[group]}{'_' + REPORT_SPLITS[split][:3] if split else ''}_{date_from or '처음'}~{date_to or '끝'}.csv"
        return Response(content=("\ufeff" + buf.getvalue()).encode("utf-8"), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": "attachment; filename*=UTF-8''" + urllib.parse.quote(label)})
    with db() as c:
        uniq = {}
        for (n,) in c.execute("SELECT DISTINCT i.name FROM quote_items i JOIN quotes q ON q.id = i.quote_id"
                              " WHERE q.doc_type = ? AND i.name != ''", (doc_type,)):
            k, b = _item_key(item_base(n)), item_base(n)
            if k not in uniq or (uniq[k].isupper() and not b.isupper()):
                uniq[k] = b
        codes = {}
        for r in c.execute("SELECT code, name FROM ecount_products"):  # 등록된 품목도 같이 (코드로도 검색)
            k, b = _item_key(item_base(r["name"])), item_base(r["name"])
            uniq.setdefault(k, b)
            codes.setdefault(k, []).append(r["code"])
        names = sorted(uniq.values(), key=str.lower)
        opts = [{"name": n, "codes": codes.get(_item_key(n), [])[:5]} for n in names]
    return {"item_names": names, "item_opts": opts, "group": group, "groups": REPORT_GROUPS, "split": split, "splits": REPORT_SPLITS,
            "measure": measure, "measures": REPORT_MEASURES, "cols": [{"key": k, "label": h} for k, h in cols],
            "rows": rows[:3000], "total": tot, "truncated": len(rows) > 3000}


@app.get("/api/quotes/suggest")
def quote_suggest(user: dict = Depends(current_user)):
    """이전 견적서의 거래처/품목을 자동완성 후보로 제공."""
    with db() as c:
        customers = c.execute(
            "SELECT customer_name, customer_contact, customer_phone, customer_email,"
            " customer_biz_no, customer_ceo, customer_address, customer_fax FROM quotes"
            " WHERE id IN (SELECT MAX(id) FROM quotes GROUP BY customer_name) ORDER BY customer_name"
        ).fetchall()
        items = c.execute(
            "SELECT name, spec, unit, unit_price, cas_no, origin FROM quote_items"
            " WHERE id IN (SELECT MAX(id) FROM quote_items GROUP BY name, spec) ORDER BY name LIMIT 1000"
        ).fetchall()
    return {"customers": [dict(r) for r in customers], "items": [dict(r) for r in items]}


@app.get("/api/quotes/{qid}")
def get_quote(qid: int, user: dict = Depends(current_user)):
    with db() as c:
        q = c.execute(
            "SELECT qt.*, u.name AS creator_name, u.position AS creator_position, u.email AS creator_email"
            " FROM quotes qt JOIN users u ON u.id = qt.created_by WHERE qt.id = ?",
            (qid,),
        ).fetchone()
        if not q:
            raise HTTPException(404, "문서를 찾을 수 없습니다.")
        items = c.execute("SELECT * FROM quote_items WHERE quote_id = ? ORDER BY seq", (qid,)).fetchall()
        children = c.execute("SELECT id, quote_no, quote_date, grand_total FROM quotes WHERE source_id = ? ORDER BY id",
                             (qid,)).fetchall()
        source = c.execute("SELECT id, quote_no FROM quotes WHERE id = ?", (q["source_id"],)).fetchone() \
            if q["source_id"] else None
    return {**dict(q), "items": [dict(r) for r in items], "statements": [dict(r) for r in children],
            "source": dict(source) if source else None}


@app.post("/api/quotes")
def create_quote(body: QuoteIn, user: dict = Depends(current_user)):
    items = check_quote(body)
    with db() as c:
        if body.task_id:
            get_task_row(c, body.task_id, user)
        source = None
        if body.source_id:
            source = c.execute("SELECT * FROM quotes WHERE id = ?", (body.source_id,)).fetchone()
            if not source:
                raise HTTPException(400, "원본 견적서를 찾을 수 없습니다.")
        quote_no = next_quote_no(c, body.quote_date, body.doc_type)
        ts = now()
        cur = c.execute(
            f"INSERT INTO quotes (quote_no, doc_type, source_id, {', '.join(QUOTE_FIELDS)}, task_id, created_by,"
            f" created_at, updated_at) VALUES (?, ?, ?, {', '.join('?' * len(QUOTE_FIELDS))}, ?, ?, ?, ?)",
            (quote_no, body.doc_type, body.source_id, *[getattr(body, f).strip() for f in QUOTE_FIELDS],
             body.task_id, user["id"], ts, ts),
        )
        qid = cur.lastrowid
        if source and body.doc_type == "statement" and source["status"] in ("draft", "sent"):
            c.execute("UPDATE quotes SET status = 'won', updated_at = ? WHERE id = ?", (ts, source["id"]))
        save_quote_items(c, qid, items, body.vat_mode)
        mail = link_task(c, body, user, qid, quote_no)
    if mail:
        mailer.send_async(db, *mail)
    return {"id": qid, "quote_no": quote_no}


@app.put("/api/quotes/{qid}")
def update_quote(qid: int, body: QuoteIn, user: dict = Depends(current_user)):
    items = check_quote(body)
    with db() as c:
        q = editable_quote(c, qid, user)
        body.doc_type = q["doc_type"]
        if q["doc_type"] == "statement" and body.status not in ("draft", "sent", "won"):
            body.status = "sent"
        c.execute(
            f"UPDATE quotes SET {', '.join(f + ' = ?' for f in QUOTE_FIELDS)}, updated_at = ? WHERE id = ?",
            (*[getattr(body, f).strip() for f in QUOTE_FIELDS], now(), qid),
        )
        save_quote_items(c, qid, items, body.vat_mode)
        mail = None
        if body.complete_task and q["task_id"]:
            t = get_task_row(c, q["task_id"], user)
            mail = change_status(c, t, user, "done")
    if mail:
        mailer.send_async(db, *mail)
    return {"id": qid, "quote_no": q["quote_no"],
            "ecount": {"quotation": q["ecount_quote_slip"], "sale": q["ecount_sale_slip"]}}


@app.patch("/api/quotes/{qid}/status")
def quote_status(qid: int, body: dict, user: dict = Depends(current_user)):
    st = body.get("status")
    if st not in QUOTE_STATUSES:
        raise HTTPException(400, "잘못된 상태입니다.")
    with db() as c:
        if not c.execute("SELECT 1 FROM quotes WHERE id = ?", (qid,)).fetchone():
            raise HTTPException(404, "문서를 찾을 수 없습니다.")
        c.execute("UPDATE quotes SET status = ?, updated_at = ? WHERE id = ?", (st, now(), qid))
    return {"ok": True}


@app.delete("/api/quotes/{qid}")
def delete_quote(qid: int, user: dict = Depends(current_user)):
    with db() as c:
        editable_quote(c, qid, user)
        c.execute("DELETE FROM quotes WHERE id = ?", (qid,))
    return {"ok": True}


@app.get("/api/company")
def get_company(user: dict = Depends(current_user)):
    with db() as c:
        return {k: get_setting(c, "company_" + k) for k in COMPANY_KEYS}


@app.put("/api/company")
def put_company(body: dict, _: dict = Depends(admin_user)):
    stamp = body.get("stamp", "")
    if stamp and (not str(stamp).startswith("data:image/") or len(stamp) > 400_000):
        raise HTTPException(400, "도장 이미지는 400KB 이하의 이미지 파일이어야 합니다.")
    with db() as c:
        for k in COMPANY_KEYS:
            if k in body:
                set_setting(c, "company_" + k, str(body[k] or "").strip())
    return {"ok": True}


# ---------------------------------------------------------------- 이카운트 ERP 연동
ECOUNT_KEYS = ("com_code", "user_id", "api_key", "is_test", "emp_cd", "default_wh", "path_products", "path_quotation",
               "path_quotation_list_key", "path_sale", "path_sale_list_key")


def ecount_cfg(c) -> dict:
    cfg = {k: get_setting(c, "ecount_" + k) for k in ECOUNT_KEYS}
    cfg["is_test"] = cfg["is_test"] or "1"
    return cfg


def ecount_client(c) -> ecount.Client:
    return ecount.get_client(ecount_cfg(c))


def ecount_log(c, quote_id, kind: str, ok: bool, slip_nos: str, message: str, user: dict):
    c.execute("INSERT INTO ecount_log (quote_id, kind, ok, slip_nos, message, user_id, created_at)"
              " VALUES (?, ?, ?, ?, ?, ?, ?)", (quote_id, kind, int(ok), slip_nos, message[:1000], user["id"], now()))


@app.get("/api/ecount/settings")
def ecount_get_settings(_: dict = Depends(admin_user)):
    with db() as c:
        cfg = ecount_cfg(c)
        last_sync = get_setting(c, "ecount_last_sync")
        counts = {t: c.execute(f"SELECT COUNT(*) FROM ecount_{t}").fetchone()[0]
                  for t in ("products", "customers", "warehouses")}
    has_key = bool(cfg.pop("api_key"))
    return {**cfg, "has_key": has_key, "defaults": ecount.DEFAULT_PATHS, "last_sync": last_sync, "counts": counts}


@app.put("/api/ecount/settings")
def ecount_put_settings(body: dict, _: dict = Depends(admin_user)):
    with db() as c:
        for k in ECOUNT_KEYS:
            if k not in body:
                continue
            if k == "api_key" and not str(body[k]).strip():
                continue  # 빈 값이면 기존 키 유지
            set_setting(c, "ecount_" + k, str(body[k] or "").strip())
    return {"ok": True}


@app.post("/api/ecount/test")
def ecount_test(_: dict = Depends(admin_user)):
    with db() as c:
        client = ecount_client(c)
    try:
        client.login(force=True)
    except ecount.EcountError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "zone": client.zone, "mode": "테스트 서버" if client.is_test else "실서비스"}


@app.post("/api/ecount/sync-products")
def ecount_sync_products(user: dict = Depends(admin_user)):
    with db() as c:
        client = ecount_client(c)
    try:
        rows = client.products()
    except ecount.EcountError as e:
        raise HTTPException(400, str(e))
    with db() as c:
        replace_master(c, "products", rows, merge=True)
        set_setting(c, "ecount_last_sync", now())
    return {"ok": True, "count": len(rows)}


# 거래처·품목 기초정보 (이카운트 없이도 TeamHub 안에서 관리)
CUST_FIELDS = ("biz_no", "ceo", "biz_type", "biz_item", "address", "phone", "mobile", "fax", "email", "contact",
               "pay_term", "memo")
PROD_TEXT_FIELDS = ("spec", "unit", "cas_no", "origin", "category", "maker", "memo")
# 엑셀 머리글(띄어쓰기 뺀 것)에 이 말이 들어 있으면 그 칸으로 봄 — 앞에 있는 말이 먼저
CUST_HEADERS = {
    "biz_no": ("사업자등록번호", "사업자번호", "등록번호"), "ceo": ("대표자", "대표"),
    "biz_type": ("업태",), "biz_item": ("종목",), "address": ("주소",),
    "phone": ("전화", "연락처", "tel"), "mobile": ("모바일", "핸드폰", "휴대폰", "휴대전화"),
    "fax": ("팩스", "fax"), "email": ("이메일", "email", "e-mail", "메일"), "contact": ("담당자",),
    "pay_term": ("결제조건", "결제방법", "결제"), "memo": ("비고", "적요", "메모"),
}
PROD_HEADERS = {
    "spec": ("규격",), "unit": ("단위",), "cas_no": ("cas",), "origin": ("원산지", "origin", "제조국"),
    "category": ("품목구분", "품목그룹", "구분", "분류"), "maker": ("제조사", "메이커", "maker", "브랜드"),
    "memo": ("비고", "적요", "메모"),
    "price": ("출고단가", "판매단가", "단가"), "buy_price": ("입고단가", "구매단가", "매입단가"),
}


def _master_cols(kind: str) -> tuple:
    if kind == "products":
        return ("code", "name") + PROD_TEXT_FIELDS + ("price", "buy_price")
    if kind == "customers":
        return ("code", "name") + CUST_FIELDS
    return ("code", "name")


def replace_master(c, kind: str, rows: list, merge: bool = False):
    """merge=False: 목록을 통째로 바꿈 / True: 같은 코드는 새 값이 있는 칸만 덮어쓰고 나머지는 그대로 둠."""
    cols = _master_cols(kind)
    if not merge:
        c.execute(f"DELETE FROM ecount_{kind}")
    for r in rows:
        vals = {k: r.get(k) for k in cols if k in r}
        vals["code"] = r["code"]
        if "price" in cols:
            vals.update({k: float(vals.get(k) or 0) for k in ("price", "buy_price") if k in vals})
        old = c.execute(f"SELECT * FROM ecount_{kind} WHERE code = ?", (r["code"],)).fetchone() if merge else None
        if old:
            vals = {k: v for k, v in vals.items() if v not in ("", None, 0, 0.0) or k == "code"}
            sets = ", ".join(f"{k} = ?" for k in vals if k != "code")
            if sets:
                extra = ", updated_at = ?" if kind != "warehouses" else ""
                c.execute(f"UPDATE ecount_{kind} SET {sets}{extra} WHERE code = ?",
                          [v for k, v in vals.items() if k != "code"] + ([now()] if extra else []) + [r["code"]])
            continue
        for k in cols:
            vals.setdefault(k, 0 if k in ("price", "buy_price") else "")
        if kind != "warehouses":
            vals["updated_at"] = now()
        keys = list(vals)
        c.execute(f"INSERT OR REPLACE INTO ecount_{kind} ({', '.join(keys)}) VALUES ({', '.join('?' * len(keys))})",
                  [vals[k] if vals[k] is not None else "" for k in keys])


def parse_sheet(filename: str, data: bytes) -> list:
    """엑셀(xlsx)/CSV 를 행 목록으로."""
    if filename.lower().endswith(".csv"):
        import csv
        import io
        for enc in ("utf-8-sig", "cp949"):
            try:
                return list(csv.reader(io.StringIO(data.decode(enc))))
            except UnicodeDecodeError:
                continue
        raise HTTPException(400, "CSV 파일 인코딩을 읽을 수 없습니다.")
    try:
        return read_xlsx_values(data)
    except Exception:
        pass
    try:  # 표준 라이브러리 리더가 실패하면 openpyxl 로 한 번 더
        import io
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        return [["" if v is None else str(v).strip() for v in row] for row in wb.active.iter_rows(values_only=True)]
    except Exception:
        raise HTTPException(400, "엑셀 파일을 읽을 수 없습니다. 엑셀에서 열어 '다른 이름으로 저장 → Excel 통합 문서(.xlsx)'"
                                 " 또는 CSV 로 저장해서 올려주세요.")


def xlsx_sheet_names(data: bytes) -> list:
    import io
    import zipfile
    import xml.etree.ElementTree as ET
    m = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    wb = ET.fromstring(zipfile.ZipFile(io.BytesIO(data)).read("xl/workbook.xml"))
    return [sh.get("name") for sh in wb.iter(m + "sheet")]


def read_xlsx_values(data: bytes, sheet=None) -> list:
    """xlsx 시트의 셀 값만 읽는다(sheet: 이름 또는 0부터 순번, 기본 첫 시트). 서식(스타일)은 무시 —
    이카운트 엑셀은 서식 정보가 표준과 달라 openpyxl 이 읽지 못하는 경우가 있다."""
    import io
    import posixpath
    import zipfile
    import xml.etree.ElementTree as ET
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
          "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
          "pr": "http://schemas.openxmlformats.org/package/2006/relationships"}
    z = zipfile.ZipFile(io.BytesIO(data))
    names = set(z.namelist())
    # 첫 번째 시트 파일 찾기
    sheet_path = "xl/worksheets/sheet1.xml"
    try:
        wb = ET.fromstring(z.read("xl/workbook.xml"))
        sheets = wb.findall("m:sheets/m:sheet", ns)
        if isinstance(sheet, int):
            first = sheets[sheet]
        elif sheet:
            first = next(sh for sh in sheets if sh.get("name") == sheet)
        else:
            first = sheets[0]
        rid = first.get(f"{{{ns['r']}}}id")
        rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
        for rel in rels.findall("pr:Relationship", ns):
            if rel.get("Id") == rid:
                target = rel.get("Target")
                sheet_path = target.lstrip("/") if target.startswith("/") else posixpath.normpath("xl/" + target)
    except (StopIteration, IndexError):
        raise
    except Exception:
        pass
    if sheet_path not in names:
        sheet_path = sorted(n for n in names if n.startswith("xl/worksheets/sheet"))[0]
    shared = []
    if "xl/sharedStrings.xml" in names:
        for _, el in ET.iterparse(z.open("xl/sharedStrings.xml")):
            if el.tag == f"{{{ns['m']}}}si":
                shared.append("".join(t.text or "" for t in el.iter(f"{{{ns['m']}}}t")))
                el.clear()

    def col_index(ref: str) -> int:
        n = 0
        for ch in ref:
            if not ch.isalpha():
                break
            n = n * 26 + (ord(ch.upper()) - 64)
        return n - 1

    rows = []
    c_tag, v_tag, row_tag = f"{{{ns['m']}}}c", f"{{{ns['m']}}}v", f"{{{ns['m']}}}row"
    for _, el in ET.iterparse(z.open(sheet_path)):
        if el.tag != row_tag:
            continue
        rnum = int(el.get("r") or len(rows) + 1)
        while len(rows) < rnum - 1:
            rows.append([])
        vals = []
        for c in el.findall(c_tag):
            idx = col_index(c.get("r") or "") if c.get("r") else len(vals)
            t = c.get("t")
            if t == "inlineStr":
                v = "".join(x.text or "" for x in c.iter(f"{{{ns['m']}}}t"))
            else:
                ve = c.find(v_tag)
                v = ve.text if ve is not None and ve.text is not None else ""
                if t == "s" and v != "":
                    v = shared[int(v)]
                elif t in (None, "n") and v != "":
                    try:
                        f = float(v)
                        v = str(int(f)) if f == int(f) else str(f)
                    except ValueError:
                        pass
            while len(vals) < idx:
                vals.append("")
            vals.append(str(v).strip())
        rows.append(vals)
        el.clear()
    return rows


BIZ_NO_RE = re.compile(r"^\d{3}-?\d{2}-?\d{5}$")


def rows_to_master(kind: str, rows: list) -> list:
    """이카운트(또는 다른 프로그램)에서 내려받은 목록의 머리글을 찾아 변환.
    거래처: 코드·이름 + 사업자번호·대표자·업태·종목·주소·전화·팩스·이메일·담당자 등
    품목: 코드·이름 + 규격·단위·출고/입고단가·CAS·원산지 등 — 머리글에 있는 것만 가져옴."""
    main = {"customers": ("거래처명", "상호", "회사명"), "products": ("품목명", "품명", "제품명")}.get(kind, ())
    main_code = {"customers": ("거래처코드",), "products": ("품목코드", "제품코드")}.get(kind, ())
    for hi, header in enumerate(rows[:15]):
        cells = [str(h or "").replace(" ", "").replace("\n", "").lower() for h in header]
        pick = lambda keys: next((i for k in keys for i, h in enumerate(cells) if h.startswith(k.lower())), None)
        code_i = pick(main_code) if main_code else None
        if code_i is None:
            code_i = next((i for i, h in enumerate(cells) if h.endswith("코드")), None)
        name_i = pick(main) if main else None
        if name_i is None:
            name_i = next((i for i, h in enumerate(cells) if h.endswith("명") and "코드" not in h and "대표" not in h), None)
        if code_i is None or name_i is None:
            continue
        used = {code_i, name_i}
        cols = {}
        for key, words in (CUST_HEADERS if kind == "customers" else PROD_HEADERS if kind == "products" else {}).items():
            i = next((i for w in words for i, h in enumerate(cells) if w.lower() in h and i not in used), None)
            if i is not None:
                cols[key] = i
                used.add(i)
        # 주소가 주소1·주소2 로 나뉜 경우 이어 붙임
        addr2 = [i for i, h in enumerate(cells) if h.startswith("주소") and i not in used] if kind == "customers" else []
        out = []
        for r in rows[hi + 1:]:
            get = lambda i: (str(r[i]).strip() if i is not None and i < len(r) and r[i] is not None else "")
            code = get(code_i)
            if not code or code in ("합계", "총계"):
                continue
            item = {"code": code, "name": get(name_i)}
            for key, i in cols.items():
                item[key] = get(i)
            if addr2 and item.get("address") is not None:
                item["address"] = " ".join([item["address"]] + [get(i) for i in addr2 if get(i)]).strip()
            if kind == "customers" and not item.get("biz_no") and BIZ_NO_RE.match(code):
                d = code.replace("-", "")
                item["biz_no"] = f"{d[:3]}-{d[3:5]}-{d[5:]}"
            if kind == "products":
                for k in ("price", "buy_price"):
                    try:
                        item[k] = float((item.get(k) or "0").replace(",", "") or 0)
                    except ValueError:
                        item[k] = 0
            out.append(item)
        return out
    raise HTTPException(400, "머리글에서 '○○코드'와 '○○명' 열을 찾지 못했습니다. 이카운트에서 내려받은 목록 그대로 올려주세요.")


@app.post("/api/ecount/upload/{kind}")
async def ecount_upload(kind: str, file: UploadFile = File(...), replace: int = 0, _: dict = Depends(admin_user)):
    if kind not in ("products", "customers", "warehouses"):
        raise HTTPException(404, "잘못된 종류입니다.")
    data = await file.read()
    if len(data) > 20 * 1024 * 1024:
        raise HTTPException(400, "파일이 너무 큽니다 (20MB 이하).")
    items = rows_to_master(kind, parse_sheet(file.filename or "", data))
    with db() as c:
        before = {r["code"] for r in c.execute(f"SELECT code FROM ecount_{kind}")}
        # 거래처·품목은 기본적으로 합치기 (TeamHub 에서 직접 넣은 것·고친 것 유지), 창고는 통째로 바꿈
        replace_master(c, kind, items, merge=kind != "warehouses" and not replace)
    new = len({i["code"] for i in items} - before)
    fields = sorted({k for i in items for k, v in i.items() if v not in ("", 0, None)} - {"code", "name"})
    return {"ok": True, "count": len(items), "added": new, "updated": len(items) - new, "fields": fields}


class MasterIn(BaseModel):
    code: str = ""
    name: str
    data: dict = {}


def _next_code(c, kind: str) -> str:
    pre = "C" if kind == "customers" else "P"
    n = 0
    for (code,) in c.execute(f"SELECT code FROM ecount_{kind} WHERE code GLOB '{pre}[0-9]*'"):
        if code[1:].isdigit():
            n = max(n, int(code[1:]))
    return f"{pre}{n + 1:05d}"


def _master_kind(kind: str) -> str:
    if kind not in ("customers", "products"):
        raise HTTPException(404, "잘못된 종류입니다.")
    return kind


@app.post("/api/master/{kind}")
def master_save(kind: str, body: MasterIn, old: str = "", user: dict = Depends(current_user)):
    """거래처·품목 직접 등록/수정. old=기존 코드(코드 바꿀 때)."""
    kind = _master_kind(kind)
    name = body.name.strip()
    if not name:
        raise HTTPException(400, "이름을 입력하세요.")
    cols = _master_cols(kind)
    with db() as c:
        code = body.code.strip() or old or _next_code(c, kind)
        if code != old and c.execute(f"SELECT 1 FROM ecount_{kind} WHERE code = ?", (code,)).fetchone():
            raise HTTPException(400, f"코드 {code} 는 이미 있습니다.")
        row = {"code": code, "name": name}
        for k in cols[2:]:
            v = body.data.get(k, "")
            if k in ("price", "buy_price"):
                try:
                    v = float(str(v or 0).replace(",", ""))
                except ValueError:
                    v = 0
            row[k] = v if isinstance(v, float) else str(v or "").strip()
        if old and old != code:
            c.execute(f"DELETE FROM ecount_{kind} WHERE code = ?", (old,))
            if kind == "customers":
                c.execute("UPDATE quotes SET cust_cd = ? WHERE cust_cd = ?", (code, old))
            else:
                c.execute("UPDATE quote_items SET prod_cd = ? WHERE prod_cd = ?", (code, old))
        keys = list(row) + ["updated_at"]
        c.execute(f"INSERT OR REPLACE INTO ecount_{kind} ({', '.join(keys)}) VALUES ({', '.join('?' * len(keys))})",
                  [row[k] for k in row] + [now()])
    return {"ok": True, "code": code}


@app.delete("/api/master/{kind}/{code}")
def master_delete(kind: str, code: str, _: dict = Depends(admin_user)):
    kind = _master_kind(kind)
    with db() as c:
        c.execute(f"DELETE FROM ecount_{kind} WHERE code = ?", (code,))
    return {"ok": True}


@app.post("/api/master/{kind}/from-docs")
def master_from_docs(kind: str, _: dict = Depends(admin_user)):
    """지금까지 만든 견적서·거래명세서에 나온 거래처/품목 중 목록에 없는 것을 새로 등록하고,
    목록에 있는 것은 빈 칸(사업자번호·주소·CAS 등)만 채움."""
    kind = _master_kind(kind)
    added = filled = 0
    with db() as c:
        key = (lambda d: _norm_company(d["name"])) if kind == "customers" else \
            (lambda d: _norm_company(d["name"]) + "|" + _norm_company(d.get("spec", "")))
        have = {}
        for r in c.execute(f"SELECT * FROM ecount_{kind}"):
            have.setdefault(key(dict(r)), dict(r))
        if kind == "customers":
            src = c.execute(
                "SELECT customer_name AS name, cust_cd AS hint, customer_contact AS contact, customer_phone AS phone,"
                " customer_email AS email, customer_biz_no AS biz_no, customer_ceo AS ceo, customer_address AS address,"
                " customer_fax AS fax FROM quotes WHERE id IN (SELECT MAX(id) FROM quotes"
                " WHERE TRIM(customer_name) != '' GROUP BY TRIM(customer_name))").fetchall()
        else:
            src = c.execute(
                "SELECT name, prod_cd AS hint, spec, unit, unit_price AS price, cas_no, origin FROM quote_items"
                " WHERE id IN (SELECT MAX(id) FROM quote_items WHERE TRIM(name) != '' GROUP BY TRIM(name), TRIM(spec))"
            ).fetchall()
        for r in src:
            r = dict(r)
            hint = r.pop("hint") or ""
            r["name"] = r["name"].strip()
            cur = have.get(key(r))
            if not cur and hint:
                row = c.execute(f"SELECT * FROM ecount_{kind} WHERE code = ?", (hint,)).fetchone()
                cur = dict(row) if row else None
            vals = {k: v for k, v in r.items() if k != "name" and v not in ("", None, 0, 0.0)}
            if cur:
                blanks = {k: v for k, v in vals.items() if not cur.get(k)}
                if blanks:
                    replace_master(c, kind, [{"code": cur["code"], **blanks}], merge=True)
                    cur.update(blanks)
                    filled += 1
                continue
            code = hint if hint and not c.execute(f"SELECT 1 FROM ecount_{kind} WHERE code = ?", (hint,)).fetchone() \
                else _next_code(c, kind)
            row = {"code": code, "name": r["name"], **vals}
            replace_master(c, kind, [row], merge=True)
            have[key(r)] = row
            added += 1
    return {"ok": True, "added": added, "filled": filled}


class WarehouseIn(BaseModel):
    code: str
    name: str = ""


@app.put("/api/ecount/warehouses")
def ecount_put_warehouses(body: List[WarehouseIn], _: dict = Depends(admin_user)):
    rows = [{"code": w.code.strip(), "name": w.name.strip()} for w in body if w.code.strip()]
    with db() as c:
        replace_master(c, "warehouses", rows)
    return {"ok": True, "count": len(rows)}


def default_wh(c) -> str:
    """기본 출고 창고: 설정값 > 코드 2 > 이름에 '이알씨' > 첫 창고."""
    whs = [dict(r) for r in c.execute("SELECT code, name FROM ecount_warehouses ORDER BY code")]
    codes = {w["code"] for w in whs}
    v = get_setting(c, "ecount_default_wh")
    if v in codes:
        return v
    for w in whs:
        if w["code"].lstrip("0") == "2":
            return w["code"]
    for w in whs:
        if "이알씨" in w["name"].replace(" ", ""):
            return w["code"]
    return whs[0]["code"] if whs else ""


@app.get("/api/ecount/master")
def ecount_master(user: dict = Depends(current_user)):
    with db() as c:
        cfg = ecount_cfg(c)
        return {
            "enabled": bool(cfg["com_code"] and cfg["user_id"] and cfg["api_key"]),
            "mode": "test" if cfg["is_test"] in ("1", "true") else "live",
            "products": [dict(r) for r in c.execute(f"SELECT {', '.join(_master_cols('products'))} FROM ecount_products ORDER BY name")],
            "customers": [dict(r) for r in c.execute(f"SELECT {', '.join(_master_cols('customers'))} FROM ecount_customers ORDER BY name")],
            "warehouses": [dict(r) for r in c.execute("SELECT code, name FROM ecount_warehouses ORDER BY code")],
            "default_wh": default_wh(c),
        }


class EcountSendIn(BaseModel):
    kind: str  # quotation | sale
    wh_cd: str = ""
    io_date: str = ""
    force: bool = False


@app.post("/api/quotes/{qid}/ecount")
def ecount_send(qid: int, body: EcountSendIn, user: dict = Depends(current_user)):
    if body.kind not in ("quotation", "sale"):
        raise HTTPException(400, "잘못된 전송 종류입니다.")
    label = "견적서" if body.kind == "quotation" else "판매(거래명세서)"
    slip_col = "ecount_quote_slip" if body.kind == "quotation" else "ecount_sale_slip"
    with db() as c:
        q = editable_quote(c, qid, user)
        if q["doc_type"] == "statement" and body.kind != "sale":
            raise HTTPException(400, "거래명세서는 이카운트 판매로만 전송할 수 있습니다.")
        items = c.execute("SELECT * FROM quote_items WHERE quote_id = ? ORDER BY seq", (qid,)).fetchall()
        problems = []
        if not q["cust_cd"]:
            problems.append("이카운트 거래처가 지정되지 않았습니다.")
        missing = [str(i["seq"]) for i in items if not i["prod_cd"]]
        if missing:
            problems.append(f"이카운트 품목이 지정되지 않은 행: {', '.join(missing)}번")
        if body.kind == "sale" and not body.wh_cd:
            problems.append("출고 창고를 선택하세요.")
        if problems:
            raise HTTPException(400, " / ".join(problems) + " (견적서 수정에서 지정하세요)")
        if q[slip_col] and not body.force:
            raise HTTPException(409, f"이미 이카운트에 {label}로 전송되었습니다 (전표 {q[slip_col]}).")
        client = ecount_client(c)
        emp_cd = ecount_cfg(c)["emp_cd"]
    lines = ecount.build_lines(dict(q), [dict(i) for i in items], q["cust_cd"], body.wh_cd,
                               body.io_date or q["quote_date"], emp_cd, body.kind)
    try:
        result = client.save_slip(body.kind, lines)
    except ecount.EcountError as e:
        with db() as c:
            ecount_log(c, qid, body.kind, False, "", str(e), user)
        raise HTTPException(400, f"이카운트 전송 실패: {e}")
    slips = ", ".join(result["slip_nos"])
    delete_task = None
    with db() as c:
        if result["ok"]:
            c.execute(f"UPDATE quotes SET {slip_col} = ?, updated_at = ? WHERE id = ?", (slips or "전송됨", now(), qid))
            if body.kind == "sale" and body.wh_cd:
                c.execute("UPDATE quotes SET ecount_wh = ? WHERE id = ?", (body.wh_cd, qid))
            old = q[slip_col]
            if old:
                # 이카운트 API 로는 수정·삭제가 안 되므로: 새 전표로 다시 등록 + 예전 전표 삭제를 할 일로 남김
                kind_label = "견적서" if body.kind == "quotation" else "판매"
                menu = "영업관리 > 견적서조회" if body.kind == "quotation" else "영업관리 > 판매조회"
                note = f"{kind_label} {old}"
                c.execute("UPDATE quotes SET ecount_old_slips = TRIM(ecount_old_slips || ? || ?, '; ') WHERE id = ?",
                          ("; " if q["ecount_old_slips"] else "", note, qid))
                ts = now()
                cur = c.execute(
                    "INSERT INTO tasks (title, description, assigner_id, assignee_id, priority, due_date, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, 'high', ?, ?, ?)",
                    (f"[이카운트] 예전 {kind_label} 전표 {old} 삭제 ({q['customer_name']})",
                     f"TeamHub {q['quote_no']} ({q['customer_name']}) 수정 후 이카운트에 새 전표 {slips}로 다시 등록했습니다.\n"
                     f"이카운트 {menu} 에서 예전 전표 {old} 를 찾아 삭제해 주세요. 삭제했으면 이 업무를 완료로 바꾸세요.",
                     user["id"], user["id"], datetime.now().strftime("%Y-%m-%d"), ts, ts))
                delete_task = cur.lastrowid
            if body.kind == "sale" and q["doc_type"] == "quote" and q["status"] in ("draft", "sent"):
                c.execute("UPDATE quotes SET status = 'won' WHERE id = ?", (qid,))
        msg = "; ".join(result["messages"]) or ("" if result["ok"] else json.dumps(result["raw"], ensure_ascii=False)[:500])
        if result.get("quota"):
            msg = (msg + " · " if msg else "") + result["quota"]
        ecount_log(c, qid, body.kind, result["ok"], slips, msg, user)
    if not result["ok"]:
        raise HTTPException(400, f"이카운트가 {label} 등록을 거부했습니다: {msg}")
    return {"ok": True, "slip_nos": result["slip_nos"], "mode": "테스트 서버" if client.is_test else "실서비스",
            "replaced": bool(delete_task), "delete_task": delete_task}


# ---------------------------------------------------------------- 이카운트 판매(거래명세서) 엑셀 가져오기
# 이카운트는 판매 조회 API 를 제공하지 않으므로 [판매조회/판매현황] 화면에서 내려받은 엑셀을 올려 가져온다.
SALE_COLS = {
    "slip": ("일자-no", "일자no", "전표번호", "견적번호"),
    "date": ("일자", "판매일", "거래일"),
    "cust_cd": ("거래처코드",),
    "customer": ("거래처명", "거래처"),
    "prod_cd": ("품목코드",),
    "name": ("품목명", "품명"),
    "spec": ("규격",),
    "unit": ("단위",),
    "qty": ("수량",),
    "price": ("단가",),
    "total": ("합계금액", "금액합계", "견적금액", "총금액", "합계", "총액"),
    "supply": ("공급가액", "금액"),
    "vat": ("부가세", "세액", "vat"),
    "note": ("적요", "비고"),
}


def _num(v) -> float:
    try:
        return float(str(v).replace(",", "").strip() or 0)
    except ValueError:
        return 0.0


def _norm_header(h) -> str:
    return re.sub(r"[\s.\-–—‐−_·]", "", str(h or "")).lower()


CUST_WORDS = ("거래처", "판매처", "매출처", "고객")


def _map_sale_cols(cells: list) -> dict:
    """열 이름 일부만 맞아도 인식 (예: 일자-No. / 견적일자 / 수량(kg) / 금액합계)."""
    rules = [
        ("wh", lambda h: "창고" in h),
        ("lot", lambda h: "통관" in h or h.startswith("lot") or "로트" in h),
        ("slip", lambda h: ("일자" in h and "no" in h) or h in ("월/일", "월일") or any(k in h for k in ("전표번호", "견적번호"))),
        ("vendor", lambda h: "구매처" in h),
        ("title", lambda h: "건명" in h or "제목" in h),
        ("transport", lambda h: "운송조건" in h or "transportation" in h),
        ("cas_no", lambda h: h.startswith("cas")),
        ("origin", lambda h: "원산지" in h or h.startswith("origin")),
        ("cust_cd", lambda h: any(k in h for k in CUST_WORDS) and "코드" in h),
        ("customer", lambda h: any(k in h for k in CUST_WORDS) and "코드" not in h),
        ("date", lambda h: "일자" in h or h in ("일", "날짜") or any(k in h for k in ("판매일", "거래일", "견적일", "작성일"))),
        ("prod_cd", lambda h: "품목" in h and "코드" in h),
        ("name", lambda h: ("품목" in h or "품명" in h) and "코드" not in h and "그룹" not in h),
        ("spec", lambda h: "규격" in h),
        ("unit", lambda h: h.startswith("단위")),
        ("qty", lambda h: h.startswith("수량")),
        ("price", lambda h: "단가" in h),
        ("total", lambda h: any(k in h for k in ("합계", "총액", "총금액", "견적금액"))),
        ("supply", lambda h: "공급가액" in h or (h.startswith("금액") and "합계" not in h)),
        ("vat", lambda h: "부가세" in h or "세액" in h or h.startswith("vat")),
        ("note", lambda h: "적요" in h or "비고" in h),
    ]
    col = {}
    for key, ok in rules:
        for i, h in enumerate(cells):
            if h and i not in col.values() and ok(h):
                col[key] = i
                break
    return col


def parse_sales_sheet(rows: list, force_year: Optional[int] = None):
    """머리글을 찾아 열을 매핑하고, 전표(일자-No) 단위로 묶은 목록을 반환."""
    candidates = []
    for hi in range(min(len(rows), 40)):
        candidates.append((hi + 1, [_norm_header(h) for h in rows[hi]]))
        if hi + 1 < len(rows):  # 두 줄로 된 머리글 (예: 금액 / 공급가액·부가세)
            nxt = rows[hi + 1]
            merged = [_norm_header(a) + _norm_header(nxt[i] if i < len(nxt) else "") for i, a in enumerate(rows[hi])]
            candidates.append((hi + 2, merged))
    for start, cells in candidates:
        if not any(any(k in h for k in CUST_WORDS) for h in cells):
            continue
        col = _map_sale_cols(cells)
        if "customer" not in col or ("slip" not in col and "date" not in col) or not (
                {"qty", "supply", "total", "price"} & set(col)):
            continue
        hi = start - 1
        groups, order = {}, []
        # 조회 기간(예: "회사명 : ○○ / 2000/01/01 ~ 2026/10/02")의 마지막 날짜 → 연도 없는 "11/16-1" 의 연도 추정용
        end_date = start_date = None
        for r in rows[:hi + 1]:
            found = re.findall(r"(\d{4})[./-](\d{1,2})[./-](\d{1,2})", " ".join(str(v or "") for v in r))
            if found:
                start_date = tuple(int(x) for x in found[0])
                end_date = tuple(int(x) for x in found[-1])
        # 연도를 확실히 알 수 있으면 고정: 직접 지정 > 조회기간이 한 해 안
        fixed_year = force_year or (end_date[0] if end_date and start_date and start_date[0] == end_date[0] else None)
        parsed = []
        for r in rows[hi + 1:]:
            get = lambda k: (re.sub(r"\s+", " ", str(r[col[k]])).strip()
                             if k in col and col[k] < len(r) and r[col[k]] is not None else "")
            cust = get("customer")
            if not cust or any(w in cust for w in ("합계", "소계", "총계")) or cust.endswith(" 계"):
                continue
            raw = get("slip") or get("date")
            m = re.search(r"(\d{4})[./-](\d{1,2})[./-](\d{1,2})(?:[^\d-]*-\s*(\d+))?", raw)
            if m:
                ymd, no = (int(m.group(1)), int(m.group(2)), int(m.group(3))), m.group(4)
            else:
                m = re.search(r"^(\d{1,2})[./-](\d{1,2})(?:\s*-\s*(\d+))?", raw)
                if not m:
                    continue
                ymd, no = (None, int(m.group(1)), int(m.group(2))), m.group(3)
            name = get("name")
            if not name and not get("prod_cd"):
                continue
            qty, price = _num(get("qty")), _num(get("price"))
            vat = _num(get("vat")) if "vat" in col else None
            if "supply" in col and _num(get("supply")):
                supply = _num(get("supply"))
            elif "total" in col and _num(get("total")):
                # 공급가액 열이 없고 합계(부가세 포함)만 있는 양식
                supply = _num(get("total")) - (vat or 0)
            else:
                supply = round(qty * price)
                if vat is None:
                    vat = int(supply * 0.1)
            note = get("note")
            if get("vendor"):
                note = (note + " / " if note else "") + "구매처: " + get("vendor")
            parsed.append({"ymd": ymd, "no": no, "cust": cust, "cust_cd": get("cust_cd"), "title": get("title"),
                           "transport": get("transport"), "item": {
                "prod_cd": get("prod_cd"), "cas_no": get("cas_no"), "origin": get("origin"), "name": name, "spec": get("spec"), "unit": get("unit"), "qty": qty,
                "price": price, "supply": int(round(supply)), "vat": int(round(vat or 0)), "note": note,
                "wh": get("wh"), "lot": get("lot")}})
        # 연도 없는 날짜: 목록이 날짜순이라고 보고 아래(최근)에서 위로 올라가며 월/일이 커지면 한 해 전으로
        year = end_date[0] if end_date else datetime.now().year
        prev = None
        for p in reversed(parsed):
            y, mo, d = p["ymd"]
            if y is None and fixed_year:
                p["ymd"] = (fixed_year, mo, d)
                continue
            if y is None:
                if prev and (mo, d) > prev:
                    year -= 1
                elif prev is None and end_date and (mo, d) > end_date[1:]:
                    year -= 1
                p["ymd"] = (year, mo, d)
            else:
                year = y
            prev = (p["ymd"][1], p["ymd"][2])
        groups, order = {}, []
        for p in parsed:
            date = "%04d-%02d-%02d" % p["ymd"]
            key = f"{date}|{p['no']}" if p["no"] else f"{date}|{p['cust']}"
            if key not in groups:
                groups[key] = {"date": date, "slip": f"{date.replace('-', '')}-{p['no']}" if p["no"] else "",
                               "customer": p["cust"], "cust_cd": p["cust_cd"], "title": p["title"],
                               "transport": p["transport"], "items": []}
                order.append(key)
            groups[key]["items"].append(p["item"])
        for g in groups.values():
            g["title"] = g["title"] or auto_title([i["name"] for i in g["items"]])
        return [groups[k] for k in order], sorted(col) + (["year_fixed"] if fixed_year else [])
    seen = [" | ".join(str(v).strip() for v in r if str(v or "").strip())[:150] for r in rows[:12]
            if any(str(v or "").strip() for v in r)][:5]
    raise HTTPException(400, "머리글에서 '거래처명'과 '일자(일자-No.)', '수량/금액' 열을 찾지 못했습니다."
                             " 이 메시지를 캡처해서 보내주세요. 파일 앞부분: " + " // ".join(seen))


def auto_title(names: list) -> str:
    """건명이 없을 때 품목으로 만든다: '첫 품목 외 n건'."""
    names = [n for n in names if n]
    if not names:
        return ""
    first = names[0] if len(names[0]) <= 40 else names[0][:40] + "…"
    return first + (f" 외 {len(names) - 1}건" if len(names) > 1 else "")


def insert_import_items(c, qid: int, items: list):
    for seq, it in enumerate(items, 1):
        c.execute(
            "INSERT INTO quote_items (quote_id, seq, prod_cd, cas_no, origin, name, spec, unit, qty, unit_price, supply,"
            " vat, note, wh, lot) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (qid, seq, it["prod_cd"], it.get("cas_no", ""), it.get("origin", ""), it["name"], it["spec"], it["unit"], it["qty"], it["price"],
             it["supply"], it["vat"], it["note"], it.get("wh", ""), it.get("lot", "")),
        )


@app.post("/api/statements/import")
async def import_statements(file: UploadFile = File(...), dry_run: bool = True, user: dict = Depends(admin_user)):
    return await import_docs(file, "statement", dry_run, user)


@app.post("/api/docs/import")
async def import_docs_api(file: UploadFile = File(...), doc_type: str = "statement", dry_run: bool = True,
                          overwrite: bool = False, year: Optional[int] = None, user: dict = Depends(admin_user)):
    if doc_type not in DOC_TYPES:
        raise HTTPException(400, "잘못된 문서 종류입니다.")
    return await import_docs(file, doc_type, dry_run, user, overwrite, year)




@app.delete("/api/docs/imported")
def delete_imported(doc_type: str, _: dict = Depends(admin_user)):
    """엑셀로 가져온 문서를 모두 삭제 — 잘못 가져왔을 때 다시 하기용."""
    if doc_type not in DOC_TYPES:
        raise HTTPException(400, "잘못된 문서 종류입니다.")
    with db() as c:
        n = c.execute("DELETE FROM quotes WHERE doc_type = ? AND imported = 1", (doc_type,)).rowcount
    return {"deleted": n}


async def import_docs(file: UploadFile, doc_type: str, dry_run: bool, user: dict, overwrite: bool = False,
                      year: Optional[int] = None):
    """이카운트 판매조회(거래명세서) / 견적서조회(견적서) 엑셀 가져오기."""
    return import_docs_data(file.filename or "", await file.read(), doc_type, dry_run, user, overwrite, year)


def import_docs_data(filename: str, data: bytes, doc_type: str, dry_run: bool, user: dict, overwrite: bool = False,
                     year: Optional[int] = None):
    slip_col = "ecount_sale_slip" if doc_type == "statement" else "ecount_quote_slip"
    if len(data) > 20 * 1024 * 1024:
        raise HTTPException(400, "파일이 너무 큽니다 (20MB 이하).")
    slips, cols = parse_sales_sheet(parse_sheet(filename, data), year)
    created = skipped = updated = wh_filled = 0
    with db() as c:
        cust_codes = {r["name"]: r["code"] for r in c.execute("SELECT code, name FROM ecount_customers")}
        for g in slips:
            dup = g["slip"] and c.execute(
                f"SELECT id FROM quotes WHERE doc_type = ? AND {slip_col} = ?", (doc_type, g["slip"])).fetchone()
            g["duplicate"] = bool(dup)
            supply_total = sum(i["supply"] for i in g["items"])
            vat_total = sum(i["vat"] for i in g["items"])
            if dup and not overwrite:
                skipped += 1
                if not dry_run and any(i.get("wh") or i.get("lot") for i in g["items"]):
                    # 이미 있는 문서: 내용은 그대로 두고 비어 있는 창고·통관(로트)만 채움 → 회사(이알씨/켐코스) 구분
                    old = [dict(r) for r in c.execute("SELECT id, name, wh, lot FROM quote_items WHERE quote_id = ? ORDER BY seq",
                                                      (dup["id"],))]
                    n = 0
                    for it in g["items"]:
                        o = next((x for x in old if not x.get("used") and x["name"].strip() == it["name"].strip()), None)
                        if not o:
                            continue
                        o["used"] = True
                        wh, lot = o["wh"] or it.get("wh", ""), o["lot"] or it.get("lot", "")
                        if (wh, lot) != (o["wh"], o["lot"]):
                            c.execute("UPDATE quote_items SET wh = ?, lot = ? WHERE id = ?", (wh, lot, o["id"]))
                            n += 1
                    wh_filled += bool(n)
                continue
            if dry_run:
                continue
            ts = now()
            if dup:
                # 덮어쓰기: 같은 전표로 가져왔던 문서의 품목/금액을 새 엑셀 내용으로 교체
                qid = dup["id"]
                c.execute("UPDATE quotes SET customer_name = ?, quote_date = ?, title = ?, supply_total = ?, vat_total = ?,"
                          " grand_total = ?, updated_at = ? WHERE id = ?",
                          (g["customer"], g["date"], g["title"], supply_total, vat_total, supply_total + vat_total,
                           ts, qid))
                c.execute("DELETE FROM quote_items WHERE quote_id = ?", (qid,))
                insert_import_items(c, qid, g["items"])
                updated += 1
                continue
            quote_no = next_quote_no(c, g["date"], doc_type)
            cur = c.execute(
                "INSERT INTO quotes (quote_no, doc_type, title, transport, customer_name, cust_cd, quote_date, vat_mode,"
                f" status, note, supply_total, vat_total, grand_total, {slip_col}, created_by, created_at, updated_at, imported)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 'separate', 'sent', ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                (quote_no, doc_type, g["title"], g.get("transport", ""), g["customer"], g["cust_cd"] or cust_codes.get(g["customer"], ""), g["date"],
                 "", supply_total, vat_total, supply_total + vat_total, g["slip"],
                 user["id"], ts, ts),
            )
            insert_import_items(c, cur.lastrowid, g["items"])
            created += 1
    by_date = sorted(slips, key=lambda g: g["date"])
    pick = by_date if len(by_date) <= 10 else by_date[:4] + [None] + by_date[-5:]
    preview = [None if g is None else {
        "date": g["date"], "slip": g["slip"], "customer": g["customer"], "title": g["title"], "lines": len(g["items"]),
        "total": sum(i["supply"] + i["vat"] for i in g["items"]), "duplicate": g["duplicate"]} for g in pick]
    years = {}
    for g in slips:
        years[g["date"][:4]] = years.get(g["date"][:4], 0) + 1
    period = [by_date[0]["date"], by_date[-1]["date"]] if by_date else []
    vat_assumed = not ({"supply", "total", "vat"} & set(cols))
    return {"slips": len(slips), "lines": sum(len(g["items"]) for g in slips), "created": created,
            "skipped": skipped, "updated": updated, "wh_filled": wh_filled, "vat_assumed": vat_assumed, "years": years, "period": period, "columns": cols, "preview": preview, "dry_run": dry_run}


@app.get("/api/ecount/logs")
def ecount_logs(_: dict = Depends(admin_user)):
    with db() as c:
        rows = c.execute(
            "SELECT l.*, q.quote_no, u.name AS user_name FROM ecount_log l LEFT JOIN quotes q ON q.id = l.quote_id"
            " LEFT JOIN users u ON u.id = l.user_id ORDER BY l.id DESC LIMIT 50"
        ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- 매출(납품) 분석
DEFAULT_EXCLUDE = "켐코스, 이알씨"   # 자사·관계사: 매출분석에서 제외


def _norm_company(n: str) -> str:
    return re.sub(r"\(주\)|㈜|주식회사|\(유\)|유한회사|\s", "", str(n or "")).lower()


def exclude_matcher(c):
    """매출분석 제외 거래처 판별 함수 (설정의 쉼표 구분 목록, 이름 일부 일치)."""
    raw = get_setting(c, "analytics_exclude", DEFAULT_EXCLUDE)
    keys = [_norm_company(k) for k in raw.split(",") if _norm_company(k)]
    return lambda name: any(k in _norm_company(name) for k in keys)


# 같은 회사 다른 이름 합치기 (예: 녹원 / 녹원산업 / (주)녹원)
COMPANY_SUFFIX = r"(산업|상사|무역|화학|코리아|인터내셔널|기업|컴퍼니|corporation|corp|coltd|ltd|inc|co)$"


def _company_key(n: str) -> str:
    """이름 비교용 키: (주)·주식회사·띄어쓰기·기호를 빼고, 끝에 붙는 산업/상사 등도 뺀다.
    '1공장', '2공장' 처럼 공장·지점 표시는 남겨 서로 다른 곳으로 본다."""
    k = re.sub(r"[\s.,\-_·&＆()\[\]]", "", _norm_company(n))
    for _ in range(2):
        k = re.sub(COMPANY_SUFFIX, "", k)
    return k


def alias_map(c) -> dict:
    try:
        return json.loads(get_setting(c, "analytics_alias", "{}")) or {}
    except ValueError:
        return {}


def canon_fn(c):
    m = alias_map(c)
    return lambda n: m.get(n, n)


@app.get("/api/analytics/aliases")
def get_aliases(_: dict = Depends(current_user)):
    with db() as c:
        amap = alias_map(c)
        names = c.execute("SELECT customer_name, COUNT(*), SUM(supply_total) FROM quotes WHERE doc_type = 'statement'"
                          " AND status != 'draft' GROUP BY 1").fetchall()
    groups = {}
    for n, cnt, amt in names:
        groups.setdefault(_company_key(n), []).append({"name": n, "count": cnt, "amount": amt or 0})
    suggestions = []
    for key, g in groups.items():
        if len(g) < 2 or not key:
            continue
        canon = {amap.get(x["name"], x["name"]) for x in g}
        if len(canon) == 1 and all(x["name"] in amap or x["name"] in canon for x in g):
            continue   # 이미 하나로 합쳐짐
        g.sort(key=lambda x: -x["amount"])
        suggestions.append({"names": g, "canonical": g[0]["name"]})
    suggestions.sort(key=lambda s: -sum(x["amount"] for x in s["names"]))
    merged = {}
    for alias, canon in amap.items():
        merged.setdefault(canon, []).append(alias)
    return {"map": amap, "merged": [{"canonical": k, "aliases": sorted(v)} for k, v in sorted(merged.items())],
            "suggestions": suggestions, "all_names": sorted(n for n, _c, _a in names)}


@app.put("/api/analytics/aliases")
def put_aliases(body: dict, _: dict = Depends(admin_user)):
    amap = {str(k).strip(): str(v).strip() for k, v in (body.get("map") or {}).items()
            if str(k).strip() and str(v).strip() and str(k).strip() != str(v).strip()}
    with db() as c:
        set_setting(c, "analytics_alias", json.dumps(amap, ensure_ascii=False))
    return {"ok": True, "count": len(amap)}


@app.get("/api/analytics/exclude")
def get_exclude(_: dict = Depends(current_user)):
    with db() as c:
        return {"value": get_setting(c, "analytics_exclude", DEFAULT_EXCLUDE)}


@app.put("/api/analytics/exclude")
def put_exclude(body: dict, _: dict = Depends(admin_user)):
    with db() as c:
        set_setting(c, "analytics_exclude", str(body.get("value", "")).strip())
    return {"ok": True}


@app.get("/api/analytics/sales")
def sales_analytics(year: int = 0, basis: str = "supply", company: str = "", _: dict = Depends(current_user)):
    """거래명세서(발행·출고완료) 기준 거래처별 월별/연별 납품금액."""
    col = "grand_total" if basis == "total" else "supply_total"
    base = "FROM quotes WHERE doc_type = 'statement' AND status != 'draft' AND NOT excl(customer_name)"
    with db() as c:
        is_ex, canon = exclude_matcher(c), canon_fn(c)
        c.create_function("excl", 1, lambda n: 1 if is_ex(canon(n)) else 0, deterministic=True)
        c.create_function("canon", 1, canon, deterministic=True)
        base += co_filter(c, company)
        years = [int(r[0]) for r in c.execute(f"SELECT DISTINCT substr(quote_date, 1, 4) {base} ORDER BY 1")]
        if not years:
            return {"years": [], "year": None, "monthly": {}, "customers": [], "yearly": {}}
        year = year if year in years else years[-1]
        monthly = {}  # {연도: [1~12월 합계]}
        for y in (year, year - 1):
            arr = [0] * 12
            for m, v in c.execute(f"SELECT CAST(substr(quote_date, 6, 2) AS INT), SUM({col}) {base}"
                                  " AND substr(quote_date, 1, 4) = ? GROUP BY 1", (str(y),)):
                arr[m - 1] = v or 0
            monthly[y] = arr
        # 거래처 × (기준연도 월별, 전년도 월별)
        cust = {}
        for name, y, m, v in c.execute(
                f"SELECT canon(customer_name), CAST(substr(quote_date, 1, 4) AS INT), CAST(substr(quote_date, 6, 2) AS INT),"
                f" SUM({col}) {base} AND substr(quote_date, 1, 4) IN (?, ?) GROUP BY 1, 2, 3", (str(year), str(year - 1))):
            e = cust.setdefault(name, {"name": name, "cur": [0] * 12, "prev": [0] * 12})
            (e["cur"] if y == year else e["prev"])[m - 1] = v or 0
        # 거래처 × 연도 합계
        yearly = {}
        for name, y, v in c.execute(f"SELECT canon(customer_name), CAST(substr(quote_date, 1, 4) AS INT), SUM({col}) {base}"
                                    " GROUP BY 1, 2"):
            yearly.setdefault(name, {})[y] = v or 0
        year_totals = {y: v or 0 for y, v in c.execute(
            f"SELECT CAST(substr(quote_date, 1, 4) AS INT), SUM({col}) {base} GROUP BY 1")}
        # 전년 같은 기간: 그 해 자료가 끝난 날(올해면 오늘까지 중 마지막 거래일)과 같은 날짜까지의 전년 금액
        last = c.execute(f"SELECT MAX(quote_date) {base} AND substr(quote_date, 1, 4) = ?", (str(year),)).fetchone()[0] or ""
        cut = last[5:10] if last and year == years[-1] and last[5:10] < "12-31" else "12-31"
        prev_same = {n: v or 0 for n, v in c.execute(
            f"SELECT canon(customer_name), SUM({col}) {base} AND quote_date BETWEEN ? AND ? GROUP BY 1",
            (f"{year - 1}-01-01", f"{year - 1}-{cut}"))}
    for e in cust.values():
        e["prev_same"] = prev_same.get(e["name"], 0)
    return {"years": years, "year": year, "monthly": monthly, "customers": list(cust.values()),
            "yearly": yearly, "year_totals": year_totals, "cut": cut, "last": last,
            "prev_same": prev_same, "prev_same_total": sum(prev_same.values())}


def co_filter(c, company: str, alias: str = "") -> str:
    """매출분석 회사 필터: 거래명세서 → 이알씨/켐코스 (이카운트 창고명 기준, 창고 정보가 없으면 기본 회사).
    SQL 함수 qco(문서 id) 를 등록하고 WHERE 에 붙일 조건을 돌려줌 (전체면 "")."""
    if company not in COMPANIES:
        return ""
    comp = stmt_company(c)
    m = {r[0]: comp(r[2] or "", r[1] or "") for r in c.execute(
        "SELECT q.id, q.ecount_wh, (SELECT wh FROM quote_items qi WHERE qi.quote_id = q.id AND qi.wh != '' ORDER BY seq LIMIT 1)"
        " FROM quotes q WHERE q.doc_type = 'statement'")}
    c.create_function("qco", 1, lambda i: m.get(i, ""), deterministic=True)
    return f" AND qco({alias + '.' if alias else ''}id) = '{company}'"


def _shift_months(d, months: int):
    """date 를 months 개월 이동 (말일 보정)."""
    import calendar
    y, m = divmod(d.month - 1 + months, 12)
    y, m = d.year + y, m + 1
    return d.replace(year=y, month=m, day=min(d.day, calendar.monthrange(y, m)[1]))


@app.get("/api/analytics/products")
def product_analytics(basis: str = "supply", company: str = "", user: dict = Depends(current_user)):
    """거래명세서(발행·출고완료) 품목 줄 → 제품 × 연도 · 거래처 × 연도 수량·금액.
    제품은 포장 표시('(25kg *4)')·용도 표시('_식')를 빼고 같은 이름끼리 묶는다."""
    with db() as c:
        is_ex, canon = exclude_matcher(c), canon_fn(c)
        rows = c.execute(
            "SELECT q.quote_date, q.customer_name, i.name, i.qty, i.unit, i.supply, i.vat FROM quote_items i"
            " JOIN quotes q ON q.id = i.quote_id WHERE q.doc_type = 'statement' AND q.status != 'draft' AND i.name != ''"
            + co_filter(c, company, "q")).fetchall()
    prods, custs, names, units, years = {}, {}, {}, {}, set()
    for r in rows:
        cust = canon(r["customer_name"])
        if is_ex(cust):
            continue
        y = r["quote_date"][:4]
        if not y.isdigit():
            continue
        years.add(int(y))
        base = item_base(r["name"])
        key = _item_norm(_CODE_RE.sub("", base)) or _item_norm(base)
        if not key:
            continue
        names.setdefault(key, {}).setdefault(base, 0)
        names[key][base] += 1
        u = (r["unit"] or "").strip().lower() or "kg"
        units.setdefault(key, {}).setdefault(u, 0)
        units[key][u] += 1
        amt = (r["supply"] or 0) + ((r["vat"] or 0) if basis == "total" else 0)
        qty = r["qty"] or 0
        for bucket, k1, k2 in ((prods, key, cust), (custs, cust, key)):
            e = bucket.setdefault(k1, {"years": {}, "by": {}, "last": ""})
            yy = e["years"].setdefault(y, {"qty": 0, "amount": 0, "count": 0})
            yy["qty"] += qty
            yy["amount"] += amt
            yy["count"] += 1
            b = e["by"].setdefault(k2, {})
            by = b.setdefault(y, {"qty": 0, "amount": 0, "count": 0})
            by["qty"] += qty
            by["amount"] += amt
            by["count"] += 1
            e["last"] = max(e["last"], r["quote_date"])
    pname = {k: max(v, key=v.get) for k, v in names.items()}
    punit = {k: max(v, key=v.get) for k, v in units.items()}

    def pack(bucket, label, sub_label):
        out = []
        for k, e in bucket.items():
            out.append({"key": k, "name": label(k), "years": e["years"], "last": e["last"],
                        "by": [{"key": k2, "name": sub_label(k2), "years": ys} for k2, ys in e["by"].items()],
                        "unit": punit.get(k, "") if bucket is prods else ""})
        return out
    return {"years": sorted(years), "products": pack(prods, lambda k: pname[k], lambda k: k),
            "customers": pack(custs, lambda k: k, lambda k: pname[k])}


@app.get("/api/analytics/new")
def new_analytics(year: int = 0, basis: str = "supply", company: str = "", user: dict = Depends(current_user)):
    """🆕 그 해 신규: 처음 거래한 거래처 · 처음 판 품목 · 기존 거래처가 처음 산 품목 (거래명세서 발행·출고완료 기준)."""
    with db() as c:
        is_ex, canon = exclude_matcher(c), canon_fn(c)
        rows = c.execute(
            "SELECT q.id, q.quote_date, q.customer_name, i.name, i.qty, i.unit, i.supply, i.vat FROM quote_items i"
            " JOIN quotes q ON q.id = i.quote_id WHERE q.doc_type = 'statement' AND q.status != 'draft' AND i.name != ''"
            + co_filter(c, company, "q") + " ORDER BY q.quote_date, q.id").fetchall()
    years = sorted({int(r["quote_date"][:4]) for r in rows if r["quote_date"][:4].isdigit()})
    if not years:
        return {"years": [], "year": None, "customers": [], "products": [], "pairs": [], "since": ""}
    year = year if year in years else years[-1]
    ys = str(year)
    first_c, first_p, first_cp, names = {}, {}, {}, {}
    cust, prod, pairs = {}, {}, {}
    since = ""
    for r in rows:
        name = canon(r["customer_name"])
        if is_ex(name) or not r["quote_date"][:4].isdigit():
            continue
        d = r["quote_date"]
        since = since or d
        base = item_base(r["name"])
        key = _item_norm(_CODE_RE.sub("", base)) or _item_norm(base)
        if not key:
            continue
        names.setdefault(key, {}).setdefault(base, 0)
        names[key][base] += 1
        first_c.setdefault(name, d)
        first_p.setdefault(key, d)
        first_cp.setdefault((name, key), d)
        if d[:4] != ys:
            continue
        amt = (r["supply"] or 0) + ((r["vat"] or 0) if basis == "total" else 0)
        qty, unit = r["qty"] or 0, (r["unit"] or "").strip() or "kg"
        e = cust.setdefault(name, {"name": name, "first": first_c[name], "amount": 0, "docs": set(), "items": {}})
        e["amount"] += amt
        e["docs"].add(r["id"])
        e["items"][key] = e["items"].get(key, 0) + amt
        p = prod.setdefault(key, {"key": key, "first": first_p[key], "amount": 0, "qty": 0, "unit": unit, "customers": {}})
        p["amount"] += amt
        p["qty"] += qty
        p["customers"][name] = p["customers"].get(name, 0) + qty
        pr = pairs.setdefault((name, key), {"name": name, "key": key, "first": first_cp[(name, key)], "amount": 0, "qty": 0, "unit": unit})
        pr["amount"] += amt
        pr["qty"] += qty
    pname = {k: max(v, key=v.get) for k, v in names.items()}
    new_c = sorted((dict(e, docs=len(e["docs"]), items=[pname[k] for k, _v in sorted(e["items"].items(), key=lambda x: -x[1])])
                    for e in cust.values() if e["first"][:4] == ys), key=lambda e: e["first"])
    new_p = sorted((dict(p, name=pname[p["key"]], customers=[{"name": n, "qty": q} for n, q in sorted(p["customers"].items(), key=lambda x: -x[1])])
                    for p in prod.values() if p["first"][:4] == ys), key=lambda p: p["first"])
    new_pair = sorted((dict(x, item=pname[x["key"]]) for x in pairs.values()
                       if x["first"][:4] == ys and first_c[x["name"]][:4] != ys and first_p[x["key"]][:4] != ys),
                      key=lambda x: -x["amount"])
    return {"years": years, "year": year, "since": since, "customers": new_c, "products": new_p, "pairs": new_pair,
            "total": sum(e["amount"] for e in cust.values())}


@app.get("/api/analytics/decline")
def decline_analytics(months: int = 12, compare: str = "last_year", basis: str = "supply", company: str = "",
                      _: dict = Depends(current_user)):
    """납품이 줄어든 거래처(품목별 감소 포함)와 주문이 끊긴 거래처."""
    col = "grand_total" if basis == "total" else "supply_total"
    item_col = "supply + vat" if basis == "total" else "supply"
    months = max(1, min(months, 24))
    with db() as c:
        c.create_function("canon", 1, canon_fn(c), deterministic=True)
        cf, cfq = co_filter(c, company), co_filter(c, company, "q")
        last = c.execute("SELECT MAX(quote_date) FROM quotes WHERE doc_type = 'statement' AND status != 'draft'" + cf).fetchone()[0]
        if not last:
            return {"ref": None, "rows": [], "dormant": []}
        # 기준일: 오늘 (데이터가 오늘보다 옛날에 끝나면 마지막 거래일)
        ref = min(datetime.now().date(), datetime.strptime(last, "%Y-%m-%d").date())
        cur_from = _shift_months(ref, -months) + timedelta(days=1)
        if compare == "previous":
            cmp_to, cmp_from = cur_from - timedelta(days=1), _shift_months(cur_from, -months)
        else:
            cmp_from, cmp_to = _shift_months(cur_from, -12), _shift_months(ref, -12)
        rng = lambda a, b: (a.strftime("%Y-%m-%d"), b.strftime("%Y-%m-%d"))
        cur_r, cmp_r = rng(cur_from, ref), rng(cmp_from, cmp_to)

        def per_customer(r):
            return {n: v or 0 for n, v in c.execute(
                f"SELECT canon(customer_name), SUM({col}) FROM quotes WHERE doc_type = 'statement' AND status != 'draft'"
                " AND quote_date BETWEEN ? AND ?" + cf + " GROUP BY 1", r)}

        def per_item(r):
            out = {}
            for n, item, unit, qty, amt in c.execute(
                    f"SELECT canon(q.customer_name), qi.name, MAX(qi.unit), SUM(qi.qty), SUM(qi.{item_col})"
                    " FROM quote_items qi JOIN quotes q ON q.id = qi.quote_id"
                    " WHERE q.doc_type = 'statement' AND q.status != 'draft' AND q.quote_date BETWEEN ? AND ?" + cfq +
                    " GROUP BY 1, 2", r):
                out.setdefault(n, {})[item] = (qty or 0, amt or 0, unit or "")
            return out

        is_ex = exclude_matcher(c)
        keep = lambda d: {k: v for k, v in d.items() if not is_ex(k)}
        cur_c, cmp_c = keep(per_customer(cur_r)), keep(per_customer(cmp_r))
        cur_i, cmp_i = keep(per_item(cur_r)), keep(per_item(cmp_r))
        rows = []
        for name, before in cmp_c.items():
            now_amt = cur_c.get(name, 0)
            if before <= 0 or now_amt >= before:
                continue
            items = []
            for item, (bq, ba, unit) in cmp_i.get(name, {}).items():
                nq, na, _u = cur_i.get(name, {}).get(item, (0, 0, unit))
                if na < ba:
                    items.append({"name": item, "unit": unit, "before_qty": bq, "now_qty": nq,
                                  "before_amt": ba, "now_amt": na, "drop": ba - na})
            items.sort(key=lambda x: -x["drop"])
            rows.append({"name": name, "before": before, "now": now_amt, "drop": before - now_amt,
                         "rate": (now_amt - before) / before * 100, "items": items})
        rows.sort(key=lambda r: -r["drop"])

        # 주문 간격 분석: 거래처별 주문 날짜(최근 3년)
        since = _shift_months(ref, -36).strftime("%Y-%m-%d")
        dates = {}
        for n, d in c.execute("SELECT canon(customer_name), quote_date FROM quotes WHERE doc_type = 'statement'"
                              " AND status != 'draft' AND quote_date BETWEEN ? AND ?" + cf + " GROUP BY 1, 2 ORDER BY 2",
                              (since, ref.strftime("%Y-%m-%d"))):
            dates.setdefault(n, []).append(datetime.strptime(d, "%Y-%m-%d").date())
        year_amt = per_customer(rng(_shift_months(ref, -12) + timedelta(days=1), ref))
        prev_year_amt = per_customer(rng(_shift_months(ref, -24) + timedelta(days=1), _shift_months(ref, -12)))
        dormant = []
        for n, ds in dates.items():
            if len(ds) < 4 or is_ex(n):
                continue
            gaps = sorted((b - a).days for a, b in zip(ds, ds[1:]))
            typical = gaps[len(gaps) // 2]  # 중앙값: 가끔 있는 긴 공백에 덜 흔들림
            since_last = (ref - ds[-1]).days
            limit = max(typical * 2.5, typical + 30, 45)
            if since_last >= limit:
                dormant.append({"name": n, "orders": len(ds), "typical_gap": typical, "last": ds[-1].isoformat(),
                                "days": since_last, "ratio": since_last / max(typical, 1),
                                "year_amt": year_amt.get(n, 0), "prev_year_amt": prev_year_amt.get(n, 0)})
        dormant.sort(key=lambda r: (-(r["prev_year_amt"] + r["year_amt"])))
        dormant_names = {r["name"] for r in dormant}

        # 품목별 구매 패턴: 거래처 × 품목의 평소 구매 주기(최근 5년)보다 늦어진 것
        since5 = _shift_months(ref, -60).strftime("%Y-%m-%d")
        hist = {}
        for n, item, d, q, a in c.execute(
                f"SELECT canon(q.customer_name), qi.name, q.quote_date, SUM(qi.qty), SUM(qi.{item_col})"
                " FROM quote_items qi JOIN quotes q ON q.id = qi.quote_id"
                " WHERE q.doc_type = 'statement' AND q.status != 'draft' AND q.quote_date BETWEEN ? AND ?" + cfq +
                " GROUP BY 1, 2, 3 ORDER BY 3", (since5, ref.strftime("%Y-%m-%d"))):
            hist.setdefault((n, item), []).append((datetime.strptime(d, "%Y-%m-%d").date(), q or 0, a or 0))
        units = {(n, i): u for n, i, u in c.execute(
            "SELECT canon(q.customer_name), qi.name, MAX(qi.unit) FROM quote_items qi JOIN quotes q ON q.id = qi.quote_id"
            " WHERE q.doc_type = 'statement' AND q.quote_date >= ? GROUP BY 1, 2", (since5,))}
        overdue = {}
        for (n, item), buys in hist.items():
            if len(buys) < 3 or is_ex(n):
                continue
            gaps = sorted((b[0] - a[0]).days for a, b in zip(buys, buys[1:]) if (b[0] - a[0]).days > 3)
            if len(gaps) < 2:
                continue
            g = gaps[len(gaps) // 2]                     # 평소 주기 (중앙값)
            last_d = buys[-1][0]
            since_last = (ref - last_d).days
            grace = min(max(g * 0.5, 30), 60)            # 여유: 주기의 절반 (30~60일)
            if since_last <= g + grace:
                continue
            if since_last > max(g * 3, g + 180):        # 너무 오래 전에 끊긴 품목은 제외 (최근에 늦어진 것만)
                continue
            span_years = max((buys[-1][0] - buys[0][0]).days / 365, 1)
            yearly = sum(b[2] for b in buys) / span_years   # 이 품목 연평균 금액
            qtys = sorted(b[1] for b in buys)
            overdue.setdefault(n, []).append({
                "item": item, "unit": units.get((n, item), ""), "cycle": g, "times": len(buys),
                "last": last_d.isoformat(), "days": since_last, "late": since_last - g,
                "usual_qty": qtys[len(qtys) // 2], "yearly_amt": yearly,
                "month": last_d.month if g >= 300 else None})
        patterns = [{"name": n, "items": sorted(v, key=lambda x: -x["yearly_amt"]),
                     "value": sum(x["yearly_amt"] for x in v), "stopped": n in dormant_names}
                    for n, v in overdue.items()]
        patterns.sort(key=lambda r: -r["value"])
    return {"ref": ref.isoformat(), "cur": cur_r, "cmp": cmp_r, "rows": rows, "dormant": dormant, "patterns": patterns,
            "cur_total": sum(cur_c.values()), "cmp_total": sum(cmp_c.values())}


# ---------------------------------------------------------------- 재고(나스 엑셀) · 원가 · 이익
INV_H1 = {"location": ("위치",), "loc_detail": ("위치상세",), "info": ("상세정보",), "kind": ("유형",),
          "order_note": ("발주시기",), "bat_no": ("batno",), "item": ("품목",), "lot_no": ("재고번호",),
          "import_qty": ("수입수량", "수량"), "packing": ("packing",), "origin": ("origin",), "mfg_date": ("제조일자",),
          "transport": ("운송수단",), "cost_fx": ("원가(외화)",), "customs_date": ("통관날짜", "통관일자"),
          "stock_qty": ("재고량",), "stock_amt": ("재고금액",), "cas": ("cas", "casno")}
INV_H2 = {"fema": ("fema",), "expiry": ("소비기한", "유통기한"), "cost_krw": ("원가(원화)",), "rate": ("기준환율", "환율")}
INV_TEXT = ("location", "loc_detail", "info", "kind", "order_note", "bat_no", "item", "lot_no", "packing", "origin",
            "mfg_date", "transport", "customs_date", "cas", "fema", "expiry")


def _inv_h(v) -> str:
    return re.sub(r"[\s.\-_]", "", str(v or "")).lower()


def _numn(v):
    """숫자로 읽을 수 없으면 None (빈칸·글자)."""
    s = str(v or "").replace(",", "").strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def inv_date(v) -> str:
    """250106 / 2025.01.06 / 2025-01-06 / 250312(250430) / 엑셀 날짜숫자 → 2025-01-06. 못 읽으면 ''."""
    s = str(v or "").strip()
    m = re.match(r"^(\d{4})[.\-/](\d{1,2})[.\-/](\d{1,2})", s)
    if m:
        y, mo, d = int(m[1]), int(m[2]), int(m[3])
    else:
        m = re.match(r"^(\d{2})[.\-/]?(\d{2})[.\-/]?(\d{2})(?!\d)", s)
        if m:
            y, mo, d = 2000 + int(m[1]), int(m[2]), int(m[3])
        elif re.match(r"^\d{5}(\.0+)?$", s):     # 엑셀 날짜 일련번호
            dt = datetime(1899, 12, 30) + timedelta(days=int(float(s)))
            y, mo, d = dt.year, dt.month, dt.day
        else:
            return ""
    try:
        return datetime(y, mo, d).strftime("%Y-%m-%d")
    except ValueError:
        return ""


def parse_inventory_sheet(name: str, rows: list) -> list:
    """재고 시트: 머리글 2줄(1줄: 품목·재고번호·출고일/거래처…, 2줄: Fema·원가(원화)·출고량/납품가…),
    로트 하나가 2줄(윗줄: 품목·수량·통관·출고일·거래처 /아랫줄: 원가(원화)·환율·출고량·납품가)."""
    hi = next((i for i, r in enumerate(rows[:10]) if "품목" in [_inv_h(x) for x in r]
               and "출고일" in [_inv_h(x) for x in r]), None)
    if hi is None:
        return []
    h1 = [_inv_h(x) for x in rows[hi]]
    h2 = [_inv_h(x) for x in (rows[hi + 1] if hi + 1 < len(rows) else [])]

    def find(hdr, keys):
        for k in keys:   # 정확히 일치 우선
            if k in hdr:
                return hdr.index(k)
        return next((i for i, h in enumerate(hdr) if h and any(h.startswith(k) for k in keys)), None)

    col1 = {f: find(h1, ks) for f, ks in INV_H1.items()}
    if col1["import_qty"] == col1["stock_qty"]:
        col1["import_qty"] = find(h1, ("수입수량",))
    col2 = {f: find(h2, ks) for f, ks in INV_H2.items()}
    if col1["cas"] is None and h2 and h2[0].startswith("fema"):
        col1["cas"] = 0      # CAS 머리글이 비어 있는 경우(Fema 윗칸)
    pairs = [j for j, h in enumerate(h1) if h == "출고일"]
    item_c = col1["item"]
    g = lambda r, j: (r[j] if j is not None and j < len(r) else "")
    lots = []
    i = hi + 2
    while i < len(rows):
        a = rows[i]
        b = rows[i + 1] if i + 1 < len(rows) else []
        item = str(g(a, item_c)).strip()
        if not item or g(b, item_c):
            i += 1
            continue
        nums = [_numn(g(a, col1[k])) for k in ("import_qty", "stock_qty", "cost_fx")] + [_numn(g(b, col2["cost_krw"]))]
        if all(n is None for n in nums):
            i += 1     # 구분 줄(예: Flavour natural)·색 설명 줄
            continue
        lot = {"sheet": name, "row_no": i + 1, "item": item}
        for f in INV_TEXT:
            src = (b, col2) if f in col2 else (a, col1)
            lot[f] = str(g(src[0], src[1].get(f))).strip()
        for f in ("expiry", "mfg_date", "customs_date"):
            lot[f] = inv_date(lot[f]) or lot[f]
        lot["location"] = (lot["location"] + " " + lot.pop("loc_detail")).strip()
        for f in ("import_qty", "cost_fx", "stock_qty", "stock_amt"):
            lot[f] = _numn(g(a, col1[f]))
        lot["cost_krw"] = _numn(g(b, col2["cost_krw"]))
        lot["rate"] = _numn(g(b, col2["rate"]))
        lot["cost_est"] = 0
        if not lot["cost_krw"] and lot["cost_fx"] and lot["rate"]:
            lot["cost_krw"], lot["cost_est"] = round(lot["cost_fx"] * lot["rate"], 2), 1
        ships = []
        for j in pairs:
            d = inv_date(g(a, j))
            if not d:
                continue
            qty, pr = _numn(g(b, j)), g(b, j + 1)
            price = _numn(pr)
            ships.append({"ship_date": d, "customer": str(g(a, j + 1)).strip(), "qty": qty or 0,
                          "price": price, "note": "" if price is not None else str(pr).strip()})
        lot["ships"] = ships
        lots.append(lot)
        i += 2
    return lots


def parse_inventory(data: bytes) -> list:
    lots = []
    for name in xlsx_sheet_names(data):
        try:
            lots += parse_inventory_sheet(name, read_xlsx_values(data, name))
        except Exception:
            continue
    # 원가(원화)가 아직 없는 로트(막 통관된 것 등): 같은 품목의 가장 최근 원가를 참고값으로
    latest = {}
    for l in sorted(lots, key=lambda l: l["customs_date"]):
        if l["cost_krw"] and not l["cost_est"]:
            latest[l["item"].lower()] = l["cost_krw"]
    for l in lots:
        if not l["cost_krw"] and latest.get(l["item"].lower()):
            l["cost_krw"], l["cost_est"] = latest[l["item"].lower()], 2
    return lots


INV_COLS = ("sheet", "row_no", "item", "cas", "fema", "kind", "location", "info", "order_note", "lot_no", "bat_no",
            "packing", "origin", "mfg_date", "expiry", "transport", "customs_date", "import_qty", "cost_fx", "rate",
            "cost_krw", "cost_est", "stock_qty", "stock_amt")


def file_date(filename: str) -> str:
    """파일 이름의 날짜(재고 기준일): '재고 2026.10.01.xlsx', '재고_20261001', '261001' → 2026-10-01."""
    stem = re.sub(r"\.\w+$", "", filename or "")
    for pat in (r"(20\d{2})[.\-_ ]?(\d{1,2})[.\-_ ]?(\d{1,2})(?!\d)", r"(?<!\d)(\d{2})(\d{2})(\d{2})(?!\d)"):
        for m in re.finditer(pat, stem):
            y = int(m[1]) + (2000 if len(m[1]) == 2 else 0)
            try:
                return datetime(y, int(m[2]), int(m[3])).strftime("%Y-%m-%d")
            except ValueError:
                continue
    return ""


def save_inventory(c, lots: list, filename: str, by: str) -> dict:
    c.execute("DELETE FROM inv_ships")
    c.execute("DELETE FROM inv_lots")
    n_ship = 0
    for l in lots:
        cur = c.execute(f"INSERT INTO inv_lots ({', '.join(INV_COLS)}) VALUES ({', '.join('?' * len(INV_COLS))})",
                        [l.get(k) for k in INV_COLS])
        c.executemany("INSERT INTO inv_ships (lot_id, ship_date, customer, qty, price, note) VALUES (?, ?, ?, ?, ?, ?)",
                      [(cur.lastrowid, s["ship_date"], s["customer"], s["qty"], s["price"], s["note"]) for s in l["ships"]])
        n_ship += len(l["ships"])
    meta = {"filename": filename, "file_date": file_date(filename), "uploaded_at": now(), "by": by,
            "lots": len(lots), "ships": n_ship}
    set_setting(c, "inv_meta", json.dumps(meta, ensure_ascii=False))
    return meta


def inv_meta(c) -> dict:
    try:
        return json.loads(get_setting(c, "inv_meta", "{}")) or {}
    except ValueError:
        return {}


def can_see_cost(c, user: dict) -> bool:
    return user["role"] == "admin" or get_setting(c, "profit_public", "0") == "1"


def upload_user(authorization: str = Header(default=""), x_upload_key: str = Header(default="")) -> dict:
    """관리자 로그인 또는 사무실 PC 자동 업로드용 키(X-Upload-Key)."""
    if x_upload_key:
        with db() as c:
            key = get_setting(c, "inv_upload_key", "")
        if key and secrets.compare_digest(key, x_upload_key.strip()):
            return {"name": "자동 업로드", "role": "auto"}
        raise HTTPException(403, "업로드 키가 맞지 않습니다.")
    return admin_user(current_user(authorization))


@app.post("/api/inventory/upload")
async def inventory_upload(file: UploadFile = File(...), dry_run: bool = False, user: dict = Depends(upload_user),
                           x_file_name: str = Header(default="")):
    data = await file.read()
    filename = urllib.parse.unquote(x_file_name) if x_file_name else (file.filename or "")
    if not filename.lower().endswith((".xlsx", ".xlsm")):
        raise HTTPException(400, "xlsx 엑셀 파일만 올릴 수 있습니다.")
    try:
        lots = parse_inventory(data)
    except Exception as e:
        raise HTTPException(400, f"엑셀을 읽지 못했습니다: {e}")
    if not lots:
        raise HTTPException(400, "재고 시트(품목·출고일 머리글)를 찾지 못했습니다.")
    if dry_run:
        return {"lots": len(lots), "ships": sum(len(l["ships"]) for l in lots), "sheets": sorted({l["sheet"] for l in lots})}
    with db() as c:
        cur = inv_meta(c)
        new_d, cur_d = file_date(filename), cur.get("file_date", "")
        if user["role"] == "auto" and new_d and cur_d and new_d < cur_d:
            # 자동 업로드가 더 예전 날짜 파일을 올리려 하면 덮어쓰지 않음 (직접 올리기는 허용)
            return {**cur, "skipped": f"이미 {cur_d} 재고가 올라가 있어 {filename} 은(는) 건너뜀"}
        return save_inventory(c, lots, filename, user["name"])


@app.get("/api/inventory/settings")
def inventory_settings(_: dict = Depends(admin_user)):
    with db() as c:
        return inv_settings(c)


@app.put("/api/inventory/settings")
def inventory_put_settings(body: dict, _: dict = Depends(admin_user)):
    with db() as c:
        if body.get("new_key"):
            set_setting(c, "inv_upload_key", secrets.token_urlsafe(24))
        if "profit_public" in body:
            set_setting(c, "profit_public", "1" if body["profit_public"] else "0")
        for k in ("inv_dir", "ledger_dir", "inbound_dir", "bank_dir", "cost_dir", "settle_dir", "imp_tpl_dir", "imp_doc_dir", "sales_path", "deliv_dir"):
            if k in body:
                set_setting(c, k, str(body[k] or "").strip())
        return inv_settings(c)


def inv_settings(c) -> dict:
    return {"upload_key": get_setting(c, "inv_upload_key", ""), "profit_public": get_setting(c, "profit_public", "0") == "1",
            "inv_dir": get_setting(c, "inv_dir", "Z:\\VOL1\\공유문서\\창고관리"), "ledger_dir": get_setting(c, "ledger_dir", ""),
            "inbound_dir": get_setting(c, "inbound_dir", "Z:\\VOL1\\공유문서"), "bank_dir": get_setting(c, "bank_dir", ""),
            "cost_dir": get_setting(c, "cost_dir", "Z:\\VOL1\\공유문서\\이알씨\\주식회사 이알씨\\원가계산_이알씨"),
            "settle_dir": get_setting(c, "settle_dir", "Z:\\VOL1\\공유문서\\★매출.수입관리대장\\통관 청구서 및 정산서"),
            "imp_tpl_dir": get_setting(c, "imp_tpl_dir", "Z:\\VOL1\\공유문서\\★매출.수입관리대장"),
            "imp_doc_dir": get_setting(c, "imp_doc_dir", "Z:\\VOL1\\업무용 파일\\aaa이알씨통관서류aaa\\주 이알씨 통관서류"),
            "sales_path": get_setting(c, "sales_path", ""),
            "deliv_dir": get_setting(c, "deliv_dir", "\\\\192.168.219.2\\VOL1\\업무용 파일\\aaa납품서류aaa")}


# ---- 📑 소비기한 임박 로트의 서류 갱신 (식향/향장) — 재고 엑셀은 올릴 때마다 바뀌므로 재고번호 기준으로 따로 보관
LOT_DOC_DIR = Path(os.getenv("TEAMHUB_LOT_DOC_DIR", str(Path(DB_PATH).parent / "lot_docs")))
LOT_DOC_KINDS = ("식향", "향장", "공통")


def lot_key(l: dict) -> str:
    """로트 구분: 재고번호, 없으면 품목|Bat|통관일."""
    no = str(l.get("lot_no") or "").strip()
    return no.lower() if no else f"{str(l.get('item') or '').strip().lower()}|{l.get('bat_no') or ''}|{l.get('customs_date') or ''}"


@app.post("/api/inventory/docs")
async def lot_doc_add(lot_key_: str = Form(..., alias="lot_key"), item: str = Form(""), lot_no: str = Form(""),
                      kind: str = Form(...), doc_date: str = Form(""), new_expiry: str = Form(""), note: str = Form(""),
                      file: Optional[UploadFile] = File(None), user: dict = Depends(current_user)):
    if kind not in LOT_DOC_KINDS:
        raise HTTPException(400, "서류 구분(식향/향장/공통)을 골라 주세요.")
    for d in (doc_date, new_expiry):
        if d and not re.match(r"^\d{4}-\d{2}-\d{2}$", d):
            raise HTTPException(400, "날짜는 YYYY-MM-DD 로 넣어 주세요.")
    data, fname = b"", ""
    if file is not None and file.filename:
        data = await file.read()
        if len(data) > 20 * 1024 * 1024:
            raise HTTPException(400, "파일이 너무 큽니다 (20MB 이하).")
        fname = file.filename.split("/")[-1].split("\\")[-1]
    with db() as c:
        did = c.execute("INSERT INTO lot_docs (lot_key, item, lot_no, kind, doc_date, new_expiry, note, filename, created_by, created_at)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (lot_key_.strip().lower(), item.strip(), lot_no.strip(), kind, doc_date or datetime.now().strftime("%Y-%m-%d"),
                         new_expiry, note.strip(), fname, user["id"], now())).lastrowid
    if data:
        LOT_DOC_DIR.mkdir(parents=True, exist_ok=True)
        (LOT_DOC_DIR / str(did)).write_bytes(data)
    return {"ok": True, "id": did}


@app.delete("/api/inventory/docs/{did}")
def lot_doc_delete(did: int, user: dict = Depends(current_user)):
    with db() as c:
        r = c.execute("SELECT created_by FROM lot_docs WHERE id = ?", (did,)).fetchone()
        if not r:
            raise HTTPException(404, "서류 기록이 없습니다.")
        if user["role"] != "admin" and r["created_by"] != user["id"]:
            raise HTTPException(403, "등록한 사람이나 관리자만 지울 수 있습니다.")
        c.execute("DELETE FROM lot_docs WHERE id = ?", (did,))
    (LOT_DOC_DIR / str(did)).unlink(missing_ok=True)
    return {"ok": True}


@app.get("/api/inventory/docs/{did}/file")
def lot_doc_file(did: int, user: dict = Depends(current_user)):
    with db() as c:
        r = c.execute("SELECT filename FROM lot_docs WHERE id = ?", (did,)).fetchone()
    f = LOT_DOC_DIR / str(did)
    if not r or not f.exists():
        raise HTTPException(404, "파일이 없습니다.")
    import mimetypes
    return Response(content=f.read_bytes(), media_type=mimetypes.guess_type(r["filename"])[0] or "application/octet-stream",
                    headers={"Content-Disposition": "inline; filename*=UTF-8''" + urllib.parse.quote(r["filename"])})


@app.get("/api/inventory")
def inventory_list(user: dict = Depends(current_user)):
    """로트 목록(품목별로 화면에서 묶음). 원가는 볼 수 있는 사람에게만."""
    with db() as c:
        cost = can_see_cost(c, user)
        lots = [dict(r) for r in c.execute("SELECT * FROM inv_lots ORDER BY item COLLATE NOCASE, customs_date")]
        last = {r[0]: (r[1], r[2]) for r in c.execute(
            "SELECT lot_id, MAX(ship_date), COUNT(*) FROM inv_ships GROUP BY lot_id")}
        meta = inv_meta(c)
        docs = {}
        for r in c.execute("SELECT d.*, u.name AS by_name FROM lot_docs d LEFT JOIN users u ON u.id = d.created_by"
                           " ORDER BY d.doc_date DESC, d.id DESC"):
            docs.setdefault(r["lot_key"], []).append(dict(r))
    for l in lots:
        l["last_ship"], l["ship_count"] = last.get(l["id"], ("", 0))
        l["key"] = lot_key(l)
        l["docs"] = docs.get(l["key"], [])
        if not cost:
            for k in ("cost_fx", "rate", "cost_krw", "cost_est", "stock_amt"):
                l.pop(k, None)
    return {"lots": lots, "meta": meta, "can_cost": cost, "today": datetime.now().strftime("%Y-%m-%d")}


# ---- 📈 판매 예상: 작년·올해 판매량으로 올해 남은 출고를 예상하고, 재고 + 입고예정과 비교해 부족한 품목 표시
_CODE_RE = re.compile(r"\b(?:[a-z]{1,3})?\d{5,}\b", re.I)    # 끝에 붙는 제품코드: 937450, F13841, JC163890


def _item_norm(name: str) -> str:
    return re.sub(r"[^0-9a-z가-힣]", "", str(name or "").lower())


def _item_tokens(name: str) -> frozenset:
    s = _CODE_RE.sub(" ", str(name or "").lower())
    return frozenset(t for t in re.split(r"[^0-9a-z가-힣]+", s) if t)


class ItemMatcher:
    """다른 곳(매입매출장·입고예정)의 품명 → 재고 엑셀 품목. 이름 그대로 → 코드 뺀 이름 → 단어 묶음 → 단어가 거의 같은 것
    → 관리자가 직접 연결한 것 순서."""

    def __init__(self, items, links: dict):
        self.items = list(items)
        self.links = links
        self.by_norm, self.by_code, self.by_tok = {}, {}, {}
        for it in self.items:
            self.by_norm.setdefault(_item_norm(it), it)
            self.by_code.setdefault(_item_norm(_CODE_RE.sub("", it)), it)
            self.by_tok.setdefault(_item_tokens(it), it)
        self.cache = {}

    def __call__(self, name: str):
        if name in self.cache:
            return self.cache[name]
        hit = self.links.get(name)
        if hit is not None:
            hit = hit if hit in self.items else None       # 연결 해제("")면 None
        else:
            hit = self.by_norm.get(_item_norm(name)) or self.by_code.get(_item_norm(_CODE_RE.sub("", name))) \
                or self.by_tok.get(_item_tokens(name))
            if not hit:
                # 한쪽 단어가 다른 쪽에 다 들어 있으면 같은 품목으로 봄 (예: 'Heliotropine' ↔ 'Heliotropine(Piperonal)')
                # 여러 개가 걸리면 가장 많이 겹치는 것, 그래도 애매하면 연결 안 함
                toks = _item_tokens(name)
                cands = []
                for t, it in self.by_tok.items():
                    if not t or not toks:
                        continue
                    small = t if len(t) <= len(toks) else toks
                    j = len(t & toks) / len(t | toks)
                    if (t <= toks or toks <= t) and sum(map(len, small)) >= 6:
                        cands.append((j, it))
                    elif j >= 0.75:
                        cands.append((j, it))
                cands.sort(reverse=True)
                if cands and (len(cands) == 1 or cands[0][0] > cands[1][0]):
                    hit = cands[0][1]
        self.cache[name] = hit
        return hit


def item_links(c) -> dict:
    try:
        return json.loads(get_setting(c, "item_links", "{}")) or {}
    except ValueError:
        return {}


@app.get("/api/inventory/forecast")
def inventory_forecast(user: dict = Depends(current_user)):
    today = date.today()
    y, ly = today.year, today.year - 1
    md = today.strftime("%m-%d")
    frac = max((today - date(y, 1, 1)).days + 1, 1) / ((date(y, 12, 31) - date(y, 1, 1)).days + 1)
    with db() as c:
        lots = [dict(r) for r in c.execute("SELECT item, kind, location, stock_qty, expiry, customs_date FROM inv_lots")]
        inv_items = sorted({l["item"] for l in lots})
        links = item_links(c)
        match = ItemMatcher(inv_items, links)
        # 수입 중(입고예정·인바운딩)인 것 — 재고 엑셀에 없는 품목도 새 줄로 넣는다
        ships = [dict(r) for r in c.execute(
            "SELECT id, item, qty, unit, eta, status, supplier, customer, cs_in_at, cs_arrived, cs_cleared_at, note"
            " FROM shipments WHERE status != 'arrived' ORDER BY eta")]
        new_names = {}
        for sh in ships:
            if not match(sh["item"]):
                base = item_base(clean_prnm(sh["item"]))
                k = _item_norm(_CODE_RE.sub("", base)) or _item_norm(base)
                if k:
                    new_names.setdefault(k, base)
        items = sorted(set(inv_items) | set(new_names.values()))
        match = ItemMatcher(items, links)
        # 판매량 = 매입매출장(있는 연도) 과 재고 엑셀 출고 기록 중 큰 쪽 (재고 엑셀은 다 쓴 로트가 지워져 예전 연도가 적게 나옴)
        src = {"ledger": {}, "inv": {}}
        unmatched = {}
        # 매입매출장은 재고에서 나간 줄(매입처에 '(재고)' 표시)만 — 나머지는 수입해서 바로 넘긴 건이라 재고와 무관
        is_ex_led = exclude_matcher(c)
        for r in c.execute("SELECT item, item_base, date, qty, customer FROM ledger WHERE year IN (?, ?)"
                           " AND supplier LIKE '%재고%'", (y, ly)):
            if is_ex_led(r["customer"]):
                continue                         # 켐코스↔이알씨 관계사 넘김은 판매가 아님 (두 회사 일계장을 같이 쓰므로)
            it = match(r["item_base"])
            if not it:
                if match.links.get(r["item_base"]) == "":
                    continue                     # '재고 품목 아님'으로 정한 품명
                u = unmatched.setdefault(r["item_base"], {"name": r["item_base"], "qty": 0, "count": 0})
                u["qty"] += r["qty"] or 0
                u["count"] += 1
                continue
            _fc_add(src["ledger"], it, r["date"], r["qty"] or 0, y, md)
        for r in c.execute("SELECT l.item, s.ship_date, s.qty FROM inv_ships s JOIN inv_lots l ON l.id = s.lot_id"
                           " WHERE s.ship_date >= ?", (f"{ly}-01-01",)):
            _fc_add(src["inv"], r["item"], r["ship_date"], r["qty"] or 0, y, md)
        # 통관이 끝나 재고 엑셀에 이미 들어간 건(같은 품목 로트의 통관일이 그 이후)은 두 번 세지 않음
        lot_customs = {}
        for l in lots:
            d0 = str(l.get("customs_date") or "")[:10]
            lot_customs[l["item"]] = max(lot_customs.get(l["item"], ""), d0)
        incoming = {}
        for sh in ships:
            it = match(sh["item"])
            if not it:
                continue
            cl = (sh["cs_cleared_at"] or "")[:10]
            if cl and lot_customs.get(it, "") >= cl:
                continue
            q = _kg_qty(sh["qty"] or 0, sh["unit"])
            e = incoming.setdefault(it, {"qty": 0, "eta": "", "list": []})
            if q is not None:
                e["qty"] += q
                e["eta"] = min(e["eta"] or sh["eta"], sh["eta"]) if sh["eta"] else e["eta"]
            stage = ("통관" if cl else "반입" if sh["cs_in_at"] else "입항" if sh["cs_arrived"] or sh["status"] == "customs"
                     else "선적" if sh["status"] == "shipped" else "발주")
            e["list"].append({"id": sh["id"], "name": sh["item"], "qty": sh["qty"] or 0, "unit": sh["unit"] or "kg",
                              "eta": sh["eta"] or "", "stage": stage, "supplier": sh["supplier"] or "",
                              "client": sh["customer"] or "", "guessed": "추정" in (sh["note"] or "")})
        checked = json.loads(get_setting(c, f"forecast_checked:{y}", "{}") or "{}")
    stock = {}
    for l in lots:
        if (l["stock_qty"] or 0) > 0.001 and not re.search(r"폐기|불용", f"{l['kind']} {l['location']}"):
            stock[l["item"]] = stock.get(l["item"], 0) + l["stock_qty"]
    rows = []
    inv_set = set(inv_items)
    for it in items:
        a, b = src["ledger"].get(it, {}), src["inv"].get(it, {})
        pick = lambda k: max(a.get(k, 0), b.get(k, 0))
        last, last_same, ytd = pick("last"), pick("last_same"), pick("ytd")
        inc_e = incoming.get(it, {})
        if not (last or ytd):
            continue                     # 판매 기록이 없는 품목은 예상할 게 없음
        if last and last_same:
            growth = min(ytd / last_same, 2.0)        # 올해가 작년 같은 기간보다 빠르면 최대 2배까지
            fc, basis = last * growth, f"작년 × 올해 증감 {growth:.0%}"
        elif last:
            fc, basis = last, "작년 판매량"
        else:
            fc, basis = (ytd / frac if frac >= 0.15 else ytd), "올해 추세"
        fc = max(fc, ytd)
        remain = max(fc - ytd, 0)
        st, inc = stock.get(it, 0), inc_e.get("qty", 0)
        lst = inc_e.get("list", [])
        short = remain - st - inc
        # 재고로 모자라는데 인바운딩·입고예정에 이미 있으면 '부족(발주 필요)'이 아니라 '입고 예정'
        level = "ok" if remain - st <= 0.001 else "incoming" if lst else "short"
        monthly = fc / 12
        # 지금 재고가 언제 바닥날지 (남은 기간 동안 고르게 나간다고 보고) → 입고 예정일보다 빠르면 표시
        left_days = (date(y, 12, 31) - today).days + 1
        daily = remain / left_days if left_days > 0 else 0
        runout = (today + timedelta(days=int(st / daily))).isoformat() if daily > 0 and st / daily < left_days else ""
        eta = inc_e.get("eta", "")
        first = next((x for x in lst if x["eta"] == eta), None)
        rows.append({"item": it, "last": last, "ytd": ytd, "forecast": fc, "remain": remain, "stock": st,
                     "incoming": inc, "incoming_eta": eta, "incoming_guess": bool(first and first["guessed"]),
                     "incoming_list": lst, "runout": runout, "late": bool(runout and eta and eta > runout),
                     "short": max(short, 0), "short_after": max(short, 0) if lst else 0,
                     "cover_months": (st / monthly) if monthly else None, "level": level, "basis": basis,
                     "checked": checked.get(it)})
    order = {"short": 0, "incoming": 1, "ok": 2}
    rows.sort(key=lambda r: (order[r["level"]], -(r["short"] or 0) if r["level"] == "short" else r["incoming_eta"] or "9",
                             -(r["remain"] or 0)))
    return {"year": y, "elapsed": frac, "rows": rows, "items": inv_items,
            "unmatched": sorted(unmatched.values(), key=lambda u: -u["qty"])[:40]}


def _kg_qty(qty: float, unit: str):
    """입고예정 수량 → kg (모르는 단위면 None)"""
    u = re.sub(r"[^a-z]", "", str(unit or "").lower())
    if u in ("", "kg", "kgs", "kilo", "kilos", "kilogram", "kilograms", "l", "lt", "ltr"):
        return qty
    if u in ("g", "gr", "gram", "grams"):
        return qty / 1000
    if u in ("mt", "t", "ton", "tons", "tonne"):
        return qty * 1000
    return None


def _fc_add(bucket: dict, item: str, d: str, qty: float, y: int, md: str):
    e = bucket.setdefault(item, {"last": 0, "last_same": 0, "ytd": 0})
    if d[:4] == str(y):
        e["ytd"] += qty
    elif d[:4] == str(y - 1):
        e["last"] += qty
        if d[5:10] <= md:
            e["last_same"] += qty


@app.put("/api/inventory/forecast/check")
def forecast_check(body: dict, user: dict = Depends(current_user)):
    """품목 옆 '확인' 체크 (올해 기준으로 저장)."""
    item = str(body.get("item", ""))
    y = date.today().year
    with db() as c:
        checked = json.loads(get_setting(c, f"forecast_checked:{y}", "{}") or "{}")
        if body.get("checked"):
            checked[item] = {"by": user["name"], "at": now()[:16], "memo": str(body.get("memo", ""))[:100]}
        else:
            checked.pop(item, None)
        set_setting(c, f"forecast_checked:{y}", json.dumps(checked, ensure_ascii=False))
    return {"ok": True}


@app.put("/api/inventory/item-links")
def put_item_links(body: dict, _: dict = Depends(admin_user)):
    """판매 품명 → 재고 품목 직접 연결 ({"name", "item"} — item 이 "" 이면 '재고 품목 아님')"""
    name = str(body.get("name", "")).strip()
    if not name:
        raise HTTPException(400, "품명이 없습니다.")
    with db() as c:
        links = item_links(c)
        if body.get("remove"):
            links.pop(name, None)
        else:
            links[name] = str(body.get("item", ""))
        set_setting(c, "item_links", json.dumps(links, ensure_ascii=False))
    return {"ok": True}


@app.get("/api/inventory/lot/{lid}")
def inventory_lot(lid: int, user: dict = Depends(current_user)):
    with db() as c:
        lot = c.execute("SELECT * FROM inv_lots WHERE id = ?", (lid,)).fetchone()
        if not lot:
            raise HTTPException(404, "로트를 찾을 수 없습니다.")
        cost = can_see_cost(c, user)
        ships = [dict(r) for r in c.execute("SELECT ship_date, customer, qty FROM inv_ships"
                                            " WHERE lot_id = ? ORDER BY ship_date DESC", (lid,))]
    lot = dict(lot)
    if not cost:
        for k in ("cost_fx", "rate", "cost_krw", "cost_est", "stock_amt"):
            lot.pop(k, None)
    return {"lot": lot, "ships": ships, "can_cost": cost}


def inv_customer_fn(c):
    """재고 엑셀의 거래처 이름 → 거래명세서에서 쓰는 이름으로 맞춤.
    '한불화농 (반품)' → 한불화농, '서울향료1공장' / '서울향료㈜ 2공장' → 거래명세서의 같은 회사 이름."""
    canon = canon_fn(c)
    known = {}
    for n, cnt in c.execute("SELECT customer_name, COUNT(*) FROM quotes WHERE doc_type = 'statement'"
                            " GROUP BY 1 ORDER BY 2"):
        known[_company_key(n)] = n      # 가장 많이 쓴 이름이 마지막에 남음
    seen = {}

    def fn(name: str) -> str:
        n = re.sub(r"\(?\s*(반품|교환|반품교환)\s*\)?\s*$", "", str(name or "")).strip()
        key = _company_key(n)
        if not key:
            return n
        return canon(known.get(key) or seen.setdefault(key, n))
    return fn


# ---------------------------------------------------------------- 매입매출장 (일계장 엑셀) → 이익
LEDGER_COLS = {"month": ("월",), "day": ("일",), "item": ("품목",), "qty": ("수량",), "customer": ("매출처",),
               "supplier": ("매입처",), "sale_price": ("매출단가",), "buy_price": ("매입단가",), "origin": ("origin",),
               "sales": ("총매출액", "매출액"), "purchase": ("총매입액", "매입액"), "profit": ("총손익", "손익"),
               "note": ("비고",)}


def read_xls_sheets(data: bytes) -> dict:
    """.xls(옛 엑셀) → {시트이름: 행 목록}. 숫자는 문자열로 (read_xlsx_values 와 같은 모양)."""
    import xlrd
    book = xlrd.open_workbook(file_contents=data)
    out = {}
    for sh in book.sheets():
        rows = []
        for r in range(sh.nrows):
            vals = []
            for v in sh.row_values(r):
                if isinstance(v, float):
                    v = str(int(v)) if v == int(v) else repr(v)
                vals.append(str(v).strip())
            rows.append(vals)
        out[sh.name] = rows
    return out


def _item_key(s: str) -> str:
    return re.sub(r"[\s\-_.,·]", "", str(s or "")).lower()


# 품목 이름 앞뒤에 붙는 메모성 표시: '9월', '선납', '미납분', '차액', '식향', '14.97*4', '01/07' 등
_ITEM_TAG_WORDS = (
    "선납", "미납", "소분", "외화", "원화", "차액", "선지급", "선급", "미지급", "선입금", "미입금", "선결제", "잔금", "잔액",
    "정산", "계약금", "추가청구", "재청구", "환불", "반품", "교환", "할인", "운임", "운송비", "택배비", "샘플비",
    "유상견본", "무상견본", "견본", "완제품", "정기발주", "정기납품목", "정기납품", "정기납", "식향용", "식향", "향장용", "향장",
    "산업용", "산업", "일반", "담배", "식", "향", "패킹", "포장", "드럼", "백",
    "packing", "package", "packed", "pack", "drums", "drum", "bags", "bag", "pails", "pail", "dr", "ea", "kg", "LYS",
)
_SEP = r"[\s_\-:/.,·+]"
_TAG_RES = ()


def set_item_tags(extra: str = ""):
    """품목 이름에서 뗄 메모 단어 정규식을 만듦. extra = 관리자가 더 넣은 단어(쉼표·줄바꿈 구분).
    한글 단어는 영문 이름에 바로 붙어 있어도(미납Vanillin) 떼고, 한글끼리 붙은 건(사과향·식물성) 안 뗌.
    영문 단어는 뒤에서만, 숫자는 띄어쓰기 등으로 떨어져 있을 때만 뗌 (Vitamin B12 의 12 는 그대로)."""
    global _TAG_RES
    words = list(_ITEM_TAG_WORDS) + [w.strip() for w in re.split(r"[,\n]", extra or "") if w.strip()]
    words = sorted({w.replace(" ", "") for w in words}, key=len, reverse=True)
    pat = lambda ws: "|".join(r"\s*".join(re.escape(ch) for ch in w) for w in ws) or "(?!)"
    ko = rf"(?:\d{{1,2}}\s*월\s*분?|\d{{1,2}}\s*차|(?:{pat([w for w in words if not w[0].isascii()])})\s*(?:분|건)?)"
    en = rf"(?:{pat([w for w in words if w[0].isascii()])})\b"
    num = (r"(?:\d{1,2}\s*/\s*\d{1,2}(?:\s*/\s*\d{2,4})?"          # 01/07 같은 날짜
           r"|\d+(?:\.\d+)?\s*[x×*]\s*\d+(?:\.\d+)?"              # 14.97*4
           r"|\d+\.\d+|0\d)(?![\d.])")                            # 14.97, 02·03
    anyt = f"(?:{ko}|{en}|{num})"
    _TAG_RES = (
        re.compile(rf"[\(\[\{{<【]\s*{anyt}(?:{_SEP}*{anyt})*\s*[\)\]\}}>】]", re.I),
        # 앞쪽은 한글 표시·숫자만 (영문 단어는 'Drum cleaner' 처럼 진짜 이름일 수 있어 뒤쪽에서만 뗌)
        re.compile(rf"^\s*(?:{ko}(?={_SEP}|[A-Za-z(\[]|$)|{num}(?={_SEP}|[(\[]|$)){_SEP}*", re.I),
        re.compile(rf"(?:{_SEP}+|(?<=[A-Za-z0-9)\]]))(?:{ko})\s*$|{_SEP}+(?:{en}|{num})\s*$", re.I),
    )
    if "item_base" in globals():
        item_base.cache_clear()


set_item_tags()


def item_strip_tags(name: str) -> str:
    bracket_re, head_re, tail_re = _TAG_RES
    n = str(name or "")
    for _ in range(8):
        m = bracket_re.sub(" ", n).strip()
        m = head_re.sub("", m)
        m = tail_re.sub("", m).strip()
        if m == n or not m:
            break
        n = m
    return re.sub(r"\s{2,}", " ", n).strip()


_PACK_UNIT = r"(?:kgs?|g|l|lt|ltr|ml|ea|lbs?|mt|tons?|kilos?)"
_PACK_CNT = r"(?:ea|pcs?|bags?|drums?|dr|boxe?s?|cans?|btls?|bottles?|pails?|ctns?|cartons?|개|포|통|드럼|박스|병|캔)"
_PACK_BODY = (r"(?:(?<![A-Za-z])in\s+)?(?:"
              rf"\d+(?:\.\d+)?\s*{_PACK_UNIT}\.?(?:\s*[x×*]\s*\d+(?:\.\d+)?\s*{_PACK_CNT}?)?(?:\s*/\s*{_PACK_CNT})?"  # 25kg, 25kg*4, 25kg/drum
              rf"|\d+(?:\.\d+)?\s*{_PACK_CNT}?\s*[x×*]\s*\d+(?:\.\d+)?\s*{_PACK_UNIT}"  # 4x25kg, 4 drums x 200kg
              rf"|(?<![A-Za-z]){_PACK_UNIT}\s*[x×*]\s*\d*(?:\.\d+)?"  # kg*4, kg * (숫자 빠진 것)
              rf"|\d+(?:\.\d+)?\s*{_PACK_CNT})")  # 40bags, 4드럼
_PACK_RE = re.compile(rf"[\s,/_-]*[\(\[]?\s*{_PACK_BODY}\s*[\)\]]?\s*$", re.I)
_PACK_HEAD_RE = re.compile(rf"^\s*[\(\[]?\s*{_PACK_BODY}\s*[\)\]]?[\s,/_-]+", re.I)


@functools.lru_cache(maxsize=20000)
def item_base(name: str) -> str:
    """'Heliotropine(Piperonal) (25kg *4)_향' → 'Heliotropine(Piperonal)',
    'Vanillin 25kg x 4' · '9월 Vanillin 4X25KG' · '[선납] Vanillin(14.97*4) 식향' → 'Vanillin' (포장·메모 표시 제거)."""
    orig = str(name or "").strip()
    n = re.sub(r"_.*$", "", item_strip_tags(orig)) or orig
    n = re.sub(r"\s*\(\s*[\d.]+\s*(kg|g|l|ml|ea)\b[^)]*\).*$", "", n, flags=re.I)
    for _ in range(6):  # '25kg x 4 bags 식향 2drums' 처럼 여러 개 붙은 것도 차례로 뗌
        before = n
        m = _PACK_RE.search(n)
        if m and m.start() > 0:
            n = n[:m.start()]
        h = _PACK_HEAD_RE.sub("", n)
        if h.strip():
            n = h
        n = re.sub(r"(?:\s+[x×*]|[,/\-*×])+\s*$", "", n).strip()
        n = item_strip_tags(n) or n
        if n == before:
            break
    return n.strip() or orig


def parse_ledger_rows(rows: list):
    """머리글(월·일·품목·매출처·매입처·총매출액·총매입액…) 아래 거래 줄만 읽는다. 월 합계 줄은 건너뜀."""
    hi = next((i for i, r in enumerate(rows[:15]) if {"매출처", "매입처"} <= {_inv_h(x) for x in r}), None)
    if hi is None:
        return None, []
    hdr = [_inv_h(x) for x in rows[hi]]
    col = {}
    for f, keys in LEDGER_COLS.items():
        col[f] = next((i for k in keys for i, h in enumerate(hdr) if h == k or (len(k) > 1 and h.startswith(k))), None)
    if col["sales"] is None or col["purchase"] is None:
        return None, []
    title = " ".join(" ".join(r) for r in rows[:hi])
    m = re.search(r"(20\d{2})\s*년", title)
    year = int(m[1]) if m else None
    # 회사: 제목 '2026년도 주식회사 이알씨 매입매출장' → 이알씨 (켐코스·이알씨 일계장을 따로 보관)
    cm = re.search(r"(?:주식회사|\(주\)|㈜)\s*([^\s(]+?)\s*매입", title)
    company = cm[1].strip() if cm else ""
    g = lambda r, f: (r[col[f]] if col[f] is not None and col[f] < len(r) else "")
    out = []
    for i, r in enumerate(rows[hi + 1:], hi + 2):
        mo, dd = _numn(g(r, "month")), _numn(g(r, "day"))
        item = str(g(r, "item")).strip()
        if not mo or not dd or not item or not (1 <= mo <= 12 and 1 <= dd <= 31):
            continue
        sales, purchase = _numn(g(r, "sales")) or 0, _numn(g(r, "purchase")) or 0
        profit = _numn(g(r, "profit"))
        out.append({"month": int(mo), "day": int(dd), "item": item, "item_base": item_base(item),
                    "qty": _numn(g(r, "qty")) or 0, "customer": str(g(r, "customer")).strip(),
                    "supplier": str(g(r, "supplier")).strip(), "sale_price": _numn(g(r, "sale_price")),
                    "buy_price": _numn(g(r, "buy_price")), "origin": str(g(r, "origin")).strip(),
                    "sales": sales, "purchase": purchase,
                    "profit": profit if profit is not None else sales - purchase,
                    "note": str(g(r, "note")).strip(), "src_row": i, "company": company})
    return year, out


def parse_ledger(filename: str, data: bytes):
    """일계장 파일에서 '매입매출장' 시트(없으면 머리글이 맞는 시트)를 찾는다."""
    if data[:4] == b"\xd0\xcf\x11\xe0":
        sheets = read_xls_sheets(data)
    else:
        sheets = {n: read_xlsx_values(data, n) for n in xlsx_sheet_names(data)}
    names = sorted(sheets, key=lambda n: (_inv_h(n) != "매입매출장",))
    for n in names:
        year, rows = parse_ledger_rows(sheets[n])
        if rows:
            return n, year, rows
    return None, None, []


LEDGER_FIELDS = ("year", "month", "day", "date", "item", "item_base", "qty", "customer", "supplier", "sale_price",
                 "buy_price", "origin", "sales", "purchase", "profit", "note", "src_row", "company")


def ledger_meta(c) -> dict:
    try:
        return json.loads(get_setting(c, "ledger_meta", "{}")) or {}
    except ValueError:
        return {}


@app.post("/api/ledger/upload")
async def ledger_upload(file: UploadFile = File(...), dry_run: bool = False, year: int = 0,
                        user: dict = Depends(upload_user), x_file_name: str = Header(default="")):
    data = await file.read()
    filename = urllib.parse.unquote(x_file_name) if x_file_name else (file.filename or "")
    if not filename.lower().endswith((".xls", ".xlsx", ".xlsm")):
        raise HTTPException(400, "엑셀 파일(xls, xlsx)만 올릴 수 있습니다.")
    try:
        sheet, y, rows = parse_ledger(filename, data)
    except Exception as e:
        raise HTTPException(400, f"엑셀을 읽지 못했습니다: {e}")
    if not rows:
        raise HTTPException(400, "매입매출장 시트(월·일·품목·매출처·매입처·총매출액·총매입액 머리글)를 찾지 못했습니다.")
    y = year or y or int((file_date(filename) or "0")[:4]) or None
    if not y:
        raise HTTPException(400, "연도를 알 수 없습니다. 연도를 골라 다시 올려 주세요.")
    company = rows[0].get("company", "")
    summary = {"sheet": sheet, "year": y, "rows": len(rows), "sales": sum(r["sales"] for r in rows), "company": company,
               "profit": sum(r["profit"] for r in rows), "last": max(f"{r['month']:02d}-{r['day']:02d}" for r in rows)}
    if dry_run:
        return summary
    with db() as c:
        meta = ledger_meta(c)
        key = f"{y}|{company}"
        cur = meta.get(key) or ({} if company else meta.get(str(y), {}))
        fd = file_date(filename)
        if fd and cur.get("file_date") and fd < cur["file_date"]:   # 더 옛날 파일은 건너뜀 (여러 개 한꺼번에 올려도 최신만 남게)
            return {**summary, "skipped": f"{company or ''} {cur['file_date']} 파일이 이미 있어 건너뜀 (더 옛날 파일)".strip()}
        # 회사별로 바꿈 (이알씨 파일을 올려도 켐코스 줄은 그대로). 회사 구분 전에 올린 줄은 이번에 지움.
        c.execute("DELETE FROM ledger WHERE year = ? AND (company = ? OR company = '')", (y, company))
        c.executemany(f"INSERT INTO ledger ({', '.join(LEDGER_FIELDS)}) VALUES ({', '.join('?' * len(LEDGER_FIELDS))})",
                      [[{**r, "year": y, "date": f"{y}-{r['month']:02d}-{r['day']:02d}"}.get(f) for f in LEDGER_FIELDS]
                       for r in rows])
        if company and data[:4] == b"\xd0\xcf\x11\xe0":   # 회사별 일계장 양식(틀)으로 보관 → 📒 일계장 만들기에 그대로 씀
            LEDGER_TPL_DIR.mkdir(parents=True, exist_ok=True)
            (LEDGER_TPL_DIR / f"{company}.xls").write_bytes(data)
        meta[str(y)] = meta[key] = {"filename": filename, "file_date": fd, "uploaded_at": now(), "by": user["name"],
                                    "rows": len(rows), "last": summary["last"], "company": company}
        set_setting(c, "ledger_meta", json.dumps(meta, ensure_ascii=False))
    return summary


@app.get("/api/ledger/check")
def ledger_check(year: int = 0, month: int = 0, customer: str = "", user: dict = Depends(current_user)):
    """일계장(매입매출장) 매출 ↔ TeamHub 거래명세서(공급가액) 대조. 월별 → 거래처별 → (month·customer 주면) 줄 단위."""
    with db() as c:
        if not can_see_cost(c, user):
            raise HTTPException(403, "이익 분석은 관리자만 볼 수 있습니다.")
        is_ex, canon = exclude_matcher(c), inv_customer_fn(c)
        years = [r[0] for r in c.execute("SELECT DISTINCT year FROM ledger ORDER BY year")]
        if not years:
            return {"years": []}
        year = year if year in years else years[-1]
        led = [dict(r) for r in c.execute("SELECT * FROM ledger WHERE year = ? ORDER BY date, src_row", (year,))]
        st = [dict(r) for r in c.execute(
            "SELECT q.id, q.quote_no, q.quote_date, q.customer_name, qi.name, qi.qty, qi.supply FROM quote_items qi"
            " JOIN quotes q ON q.id = qi.quote_id WHERE q.doc_type = 'statement' AND q.status != 'draft'"
            " AND q.quote_date BETWEEN ? AND ? ORDER BY q.quote_date, q.id, qi.seq", (f"{year}-01-01", f"{year}-12-31"))]
        meta = ledger_meta(c)
    key = lambda n: _norm_company(canon(n) or n)
    companies = sorted({r["company"] for r in led})
    months = []
    for m in range(1, 13):
        lm = [r for r in led if r["month"] == m]
        sm = [r for r in st if int(r["quote_date"][5:7]) == m]
        if not lm and not sm:
            continue
        row = {"month": m, "ledger": sum(r["sales"] for r in lm), "statements": sum(r["supply"] or 0 for r in sm),
               "by_company": {co: sum(r["sales"] for r in lm if r["company"] == co) for co in companies},
               "ledger_ex": sum(r["sales"] for r in lm if is_ex(canon(r["customer"]) or r["customer"])),
               "statements_ex": sum(r["supply"] or 0 for r in sm if is_ex(canon(r["customer_name"]) or r["customer_name"]))}
        # 거래처별 차이
        agg = {}
        for r in lm:
            a = agg.setdefault(key(r["customer"]), {"name": canon(r["customer"]) or r["customer"], "ledger": 0, "statements": 0,
                                                    "ledger_lines": 0, "st_lines": 0})
            a["ledger"] += r["sales"]
            a["ledger_lines"] += 1
        for r in sm:
            a = agg.setdefault(key(r["customer_name"]), {"name": r["customer_name"], "ledger": 0, "statements": 0,
                                                        "ledger_lines": 0, "st_lines": 0})
            a["statements"] += r["supply"] or 0
            a["st_lines"] += 1
        diffs = [{**a, "diff": a["ledger"] - a["statements"], "excluded": is_ex(a["name"])} for a in agg.values()
                 if abs(a["ledger"] - a["statements"]) >= 1000]
        diffs.sort(key=lambda a: -abs(a["diff"]))
        row["diffs"] = diffs
        months.append(row)
    out = {"years": years, "year": year, "companies": companies, "months": months, "meta": meta,
           "legacy": any(not r["company"] for r in led)}
    if month and customer:
        k = _norm_company(customer)
        out["lines"] = {
            "ledger": [{"date": r["date"], "item": r["item"], "qty": r["qty"], "sales": r["sales"], "company": r["company"],
                        "customer": r["customer"]} for r in led if r["month"] == month and key(r["customer"]) == k],
            "statements": [{"id": r["id"], "no": r["quote_no"], "date": r["quote_date"], "item": r["name"], "qty": r["qty"],
                            "sales": r["supply"] or 0, "customer": r["customer_name"]}
                           for r in st if int(r["quote_date"][5:7]) == month and key(r["customer_name"]) == k]}
    return out


# ---- 🧮 수입 통관 원가 계산서 → 품목별 kg당 원가 (일계장 매입단가 채우기·체크)
def _xls_rows(filename: str, data: bytes) -> list:
    if data[:4] == b"\xd0\xcf\x11\xe0":
        sheets = read_xls_sheets(data)
        name = next((n for n in sheets if "원가" in n), next(iter(sheets)))
        return sheets[name]
    names = xlsx_sheet_names(data)
    return read_xlsx_values(data, next((n for n in names if "원가" in n), names[0]))


_COST_FN_SUP = [re.compile(r"\(\s*([^()\-]+?)\s*-\s*[가-힣 ]{0,8}(?:sea|air|fedex|fed ex|dhl|ups|courier|ems|tnt|truck|rail|특송|항공|해상)[^()]*\)", re.I),
                re.compile(r"^원가계산_(.+?)-(?:Sea|Air|Courier|Fedex|UPS|DHL)-", re.I)]


def cost_file_supplier(filename: str) -> str:
    """원가계산서 파일 이름의 공급사: '원가계산서(Kunshan Sainty-Sea)-2025.10.23 …' → 'Kunshan Sainty'.
    본문의 '귀사에 납품한 ○○社' 는 옛 원가계산서를 복사해 만들면서 안 고친 경우가 있어 파일 이름을 먼저 씀."""
    base = (filename or "").replace("\\", "/").split("/")[-1]
    for rx in _COST_FN_SUP:
        m = rx.search(base)
        if m and m[1].strip():
            return m[1].strip()
    return ""


def cost_file_date(filename: str) -> str:
    """파일 이름의 날짜 '…-2026.08.07 …' / '…-2026-08-07…' → '2026-08-07' (없거나 틀리면 '')."""
    base = (filename or "").replace("\\", "/").split("/")[-1]
    for m in re.finditer(r"(20\d{2})[.\-](\d{1,2})[.\-](\d{1,2})", base):
        d = f"{m[1]}-{int(m[2]):02d}-{int(m[3]):02d}"
        if _valid_date(d):
            return d
    return ""


def parse_cost_sheet(filename: str, data: bytes) -> dict:
    """원가계산서: 회사(맨 위), 공급사('귀사에 납품한 ○○社'), 송금일·환율, 통관일, 품목별 수량·단가·수입단가(단가+통관금액 원/kg)."""
    rows = [[str(v or "").strip() for v in r] for r in _xls_rows(filename, data)]
    text = lambda r: " ".join(x for x in r if x)
    out = {"company": "", "supplier": "", "doc_no": "", "remit_date": "", "customs_date": "", "rate": None, "invoice": "",
           "items": []}
    num = lambda v: _numn(v)
    for r in rows[:5]:
        m = re.search(r"(?:주식회사|\(주\)|㈜)\s*([가-힣A-Za-z]+)", text(r))
        if m and not out["company"]:
            out["company"] = m[1]
    for i, r in enumerate(rows):
        t = text(r)
        if not out["doc_no"] and "문서번호" in t:
            out["doc_no"] = t.split(":", 1)[-1].strip()
        m = re.search(r"납품한\s*(.+?)\s*社", t)
        if m and not out["supplier"]:
            out["supplier"] = m[1].strip()
        d = re.search(r"(20\d{2})\s*년\s*(\d{1,2})\s*월\s*(\d{1,2})\s*일", t)
        if d and "송금" in t and not out["remit_date"]:
            out["remit_date"] = f"{d[1]}-{int(d[2]):02d}-{int(d[3]):02d}"
            out["rate"] = next((num(v) for v in r[1:] if num(v) and 100 < num(v) < 3000), None)
        if d and "통관" in t and not out["customs_date"]:
            out["customs_date"] = f"{d[1]}-{int(d[2]):02d}-{int(d[3]):02d}"
        m = re.search(r"INVOICE\s*NO\.?\s*:?\s*(\S+)", t, re.I)
        if m and not out["invoice"]:
            out["invoice"] = m[1]
    # 첫 표(송금): 품목 | 수량 | 단가(외화/kg)… | 단가(원/kg) — 통화가 둘이면(USD·CHF) 같은 줄 오른쪽에 표가 하나 더 있음
    def blocks(start_word):
        """'품목' 머리글이 있는 표 → [(머리글[], 몸통 줄[])] — 같은 머리글 줄에 '품목' 칸이 여러 개면 칸마다 따로(오른쪽으로 이어진 표)."""
        for i, r in enumerate(rows):
            if not (r and r[0].replace(" ", "") == "품목"):
                continue
            if not any(start_word in x.replace(" ", "") for x in rows[i] + rows[min(i + 2, len(rows) - 1)]):
                continue
            starts = [c for c, x in enumerate(r) if x.replace(" ", "") == "품목"]
            out_b = []
            for k, c0 in enumerate(starts):
                c1 = starts[k + 1] if k + 1 < len(starts) else 60
                sub = lambda rr: (rr + [""] * 60)[c0:c1]
                hdr = [" ".join(x) for x in zip(*[sub(rows[q]) for q in range(i, min(i + 2, len(rows)))])]
                body = []
                for r2 in rows[i + 1:]:
                    s2 = sub(r2)
                    if s2[0].replace(" ", "") in ("합계", "계"):
                        break
                    if s2[0] and num(s2[1]):
                        body.append(s2)
                out_b.append((hdr, body))
            return out_b
        return []
    b1s = blocks("단가")
    b2s = blocks("수입단가")
    h2, b2 = b2s[0] if b2s else (None, [])
    landed_col = next((k for k, h in enumerate(h2 or []) if "수입단가" in h.replace(" ", "")), None)
    fx_cur = None
    price = {}      # 품목(소문자) → (외화 단가, 원화 단가, 수량, 이름)
    for h1, b1 in b1s:
        krw_col = next((k for k, h in enumerate(h1) if "원/kg" in h.replace(" ", "").lower() and "단가" in h), None)
        fx_col = next((k for k, h in enumerate(h1) if re.search(r"(usd|eur|gbp|jpy|cny|chf)\S*/kg", h.replace(" ", "").lower())
                       and any(k < len(r) and num(r[k]) for r in b1)), None)
        if fx_col is not None and fx_cur is None:
            fx_cur = re.search(r"(usd|eur|gbp|jpy|cny|chf)", h1[fx_col].lower())[1]
        for r in b1:
            nm = r[0].strip()
            price.setdefault(nm.lower(), (num(r[fx_col]) if fx_col is not None and fx_col < len(r) else None,
                                          num(r[krw_col]) if krw_col is not None and krw_col < len(r) else None,
                                          num(r[1]) or 0, nm))
    if b2 and landed_col is not None:
        # 통관 표에는 품목이 다 있음 (송금 표가 통화별로 나뉘어도) → 이 표의 품목을 기준으로
        for r in b2:
            nm = r[0].strip()
            fx, krw, q, _ = price.get(nm.lower(), (None, None, 0, nm))
            out["items"].append({"item": nm, "qty": num(r[1]) or q or 0, "unit_fx": fx, "unit_krw": krw,
                                 "landed": num(r[landed_col]) if landed_col < len(r) else None})
    else:
        for fx, krw, q, nm in price.values():
            out["items"].append({"item": nm, "qty": q, "unit_fx": fx, "unit_krw": krw, "landed": None})
    h1, fx_col = ((b1s[0][0], 0) if b1s else ([""], None))
    if fx_cur:
        h1, fx_col = [f"({fx_cur}/kg)"], 0     # 아래 엔화(100엔 기준) 확인용
    for it in out["items"]:
        if not it["landed"]:
            it["landed"] = it["unit_krw"]
    # 엔화 원가계산서는 환율이 100엔 기준(예: 903.43)이라 원화 단가 칸이 100배(예: 14,762,047)로 계산돼 있고
    # 실제 단가는 아래 표의 '÷100' 칸(147,729)에 있음 → 외화 칸이 JPY 이고 원화 ≈ 외화 × 환율(100엔 기준)이면 100으로 나눔
    jpy = fx_col is not None and "jpy" in (h1[fx_col] or "").replace(" ", "").lower()
    rate = out["rate"] or 0
    for it in out["items"]:
        fx, krw = it["unit_fx"], it["unit_krw"]
        if jpy and fx and krw and rate > 100 and abs(krw - fx * rate) < abs(krw - fx * rate / 100):
            it["unit_krw"] = round(krw / 100)
            if it["landed"]:
                it["landed"] = round(it["landed"] / 100)
            out["jpy100"] = True
    return out


@app.middleware("http")
async def _slow_log(request, call_next):
    t0 = time.time()
    resp = await call_next(request)
    dt = time.time() - t0
    if dt > 1.0:
        print(f"[slow] {dt:.1f}s {request.method} {request.url.path}", flush=True)
    return resp


@app.post("/api/costs/upload")
async def costs_upload(file: UploadFile = File(...), user: dict = Depends(upload_user), x_file_name: str = Header(default="")):
    data = await file.read()
    filename = urllib.parse.unquote(x_file_name) if x_file_name else (file.filename or "")
    if not filename.lower().endswith((".xls", ".xlsx", ".xlsm")):
        raise HTTPException(400, "엑셀 파일(xls, xlsx)만 올릴 수 있습니다.")
    def bad(msg):
        with db() as c:   # 원가계산서가 아닌 엑셀은 기억해 두고 다시 받지 않음
            lst = json.loads(get_setting(c, "cost_bad_files", "{}") or "{}")
            lst[filename] = msg
            set_setting(c, "cost_bad_files", json.dumps(dict(list(lst.items())[-3000:]), ensure_ascii=False))
        raise HTTPException(400, msg)
    try:
        cs = parse_cost_sheet(filename, data)
    except Exception as e:
        bad(f"{filename}: 읽지 못했습니다 ({e})")
    items = [i for i in cs["items"] if i["landed"]]
    if not items:
        bad(f"{filename}: 원가계산서 표(품목·수량·수입단가)를 찾지 못했습니다.")
    cs["supplier"] = cost_file_supplier(filename) or cs["supplier"]   # 파일 이름의 공급사가 먼저
    if not _valid_date(cs["customs_date"]):   # '2021년 00월 00일' 처럼 안 채운 통관일 → 파일 이름의 날짜
        cs["customs_date"] = cost_file_date(filename)
    if cs["company"] and data[:4] == b"\xd0\xcf\x11\xe0":    # 회사별 원가계산서 양식(틀)으로 보관 — 가장 최근 통관 건
        LEDGER_TPL_DIR.mkdir(parents=True, exist_ok=True)
        tp, meta_p = LEDGER_TPL_DIR / f"cost_{cs['company']}.xls", LEDGER_TPL_DIR / f"cost_{cs['company']}.date"
        if not meta_p.exists() or meta_p.read_text() <= (cs["customs_date"] or ""):
            tp.write_bytes(data)
            meta_p.write_text(cs["customs_date"] or "")
    with db() as c:
        c.execute("DELETE FROM cost_sheets WHERE filename = ?", (filename,))
        for it in items:
            c.execute("INSERT INTO cost_sheets (filename, company, supplier, doc_no, remit_date, customs_date, rate, invoice,"
                      " item, qty, unit_fx, unit_krw, landed, uploaded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                      (filename, cs["company"], cs["supplier"], cs["doc_no"], cs["remit_date"], cs["customs_date"], cs["rate"],
                       cs["invoice"], it["item"], it["qty"], it["unit_fx"], it["unit_krw"], it["landed"], now()))
    return {"ok": True, "filename": filename, "company": cs["company"], "supplier": cs["supplier"],
            "customs_date": cs["customs_date"], "items": [{"item": i["item"], "qty": i["qty"], "landed": i["landed"]} for i in items]}


# ---- ✏ 원가계산서 만들기: 송금(외화 단가 × 송금환율) + 통관(관세·통관수수료·인지대) → 품목별 수입단가(원/kg)
import math

COST_FEES = ("송금수수료", "송금전신료", "T.H.C", "CFS Charge", "Document Fee", "B.A.F", "C.A.F", "Container Cleaning", "C.R.C", "E.B.S",
             "E.R.S", "Low Sulfur Surcharge", "PSS", "Wharfage", "Handling Charge", "Drayage", "Freight Charge", "창고료", "운송료",
             "취급수수료", "통관수수료")
COST_PREFIX = {"이알씨": "ERC", "켐코스": "CKS"}


class CostItemIn(BaseModel):
    item: str
    qty: float
    unit_fx: float = 0
    duty: float = 0
    stamp_food: float = 0
    stamp_chem: float = 0


class CostFeeIn(BaseModel):
    name: str
    amount: float = 0
    amount_fx: float = 0     # 외화로 낸 비용(보험료·항공운임 등) — 있으면 원화 = 외화 × 송금환율


class CostIn(BaseModel):
    company: str = "이알씨"
    supplier: str
    mode: str = "Sea"
    invoice: str = ""
    currency: str = "USD"
    remit_date: str
    remit_rate: float
    remit_note: str = ""
    customs_date: str
    customs_rate: float = 0
    sender: str = ""
    items: List[CostItemIn]
    fees: List[CostFeeIn] = []


def cost_compute(b: CostIn) -> dict:
    """원가계산서 계산 — 받은 원가계산서와 같은 방식 (모두 원 단위 올림):
    단가(원/kg) = 외화 단가 × 송금환율 / 통관수수료는 수량(kg) 비율로 나눔 /
    통관금액(원/kg) = (관세 + 나눈 통관수수료 + 인지대) ÷ 수량 / 수입단가 = 단가(원/kg) + 통관금액."""
    items = [i for i in b.items if i.item.strip() and i.qty > 0]
    if not items:
        raise HTTPException(400, "품목과 수량을 입력하세요.")
    if not b.remit_rate:
        raise HTTPException(400, "송금 환율을 입력하세요.")
    up = lambda v: math.ceil(round(v, 6))
    # 외화 비용(보험료·항공운임 등)은 송금환율로 원화 — 원가가 회사 원가계산서와 맞게
    b = b.model_copy(update={"fees": [f.model_copy(update={"amount": up(f.amount_fx * b.remit_rate)}) if f.amount_fx else f
                                      for f in b.fees]})
    fee_total = sum(f.amount for f in b.fees)
    tq = sum(i.qty for i in items)
    rows = []
    for i in items:
        krw = up(i.unit_fx * b.remit_rate)
        share = up(fee_total * i.qty / tq) if fee_total else 0
        per = up((i.duty + share + i.stamp_food + i.stamp_chem) / i.qty)
        rows.append({"item": i.item.strip(), "qty": i.qty, "unit_fx": i.unit_fx, "unit_krw": krw,
                     "amount_fx": round(i.qty * i.unit_fx, 2), "amount_krw": round(i.qty * krw), "duty": i.duty,
                     "fee": share, "stamp_food": i.stamp_food, "stamp_chem": i.stamp_chem, "per_kg": per,
                     "landed": krw + per, "supply": round(i.qty * (krw + per))})
    total = sum(r["supply"] for r in rows)
    d = b.customs_date.replace("-", "")
    return {"rows": rows, "fees": [{"name": ai_mail.fee_name(f.name), "amount": f.amount, "amount_fx": f.amount_fx} for f in b.fees if f.amount],
            "fee_total": fee_total, "qty": tq, "amount_fx": sum(r["amount_fx"] for r in rows),
            "amount_krw": sum(r["amount_krw"] for r in rows), "duty": sum(r["duty"] for r in rows),
            "total": total, "total_vat": round(total * 1.1),
            "doc_no": f"{COST_PREFIX.get(b.company, 'ERC')}-{d[2:4]}-{d[4:8]}/01",
            "filename": f"원가계산_{b.supplier.strip()}-{b.mode}-{b.customs_date.replace('-', '.')}_{rows[0]['item']}"
                        f"{' 외' if len(rows) > 1 else ''}_{int(tq) if tq == int(tq) else tq}kg.xlsx"}


def _kdate(d: str) -> str:
    return f"{d[:4]}년 {d[5:7]}월 {d[8:10]}일"


def cost_workbook(b: CostIn, r: dict):
    """원가계산서 엑셀. 그 회사의 원가계산서를 올린 적이 있으면 그 파일의 모양(글꼴·테두리·병합·열 너비)을 그대로 씀."""
    import openpyxl
    from copy import copy
    tpl = LEDGER_TPL_DIR / f"cost_{b.company}.xls"
    cur = b.currency.upper()
    if tpl.exists():
        wb = xls_to_openpyxl(tpl.read_bytes(), first_only=True, max_cols=12)   # 양식은 첫 시트 9칸만 씀
        src = wb.worksheets[0]
    else:
        wb, src = openpyxl.Workbook(), None
    ws = wb.create_sheet("원가계산_new", 0)
    out_row = [0]
    if src is not None:
        for k, dim in src.column_dimensions.items():
            ws.column_dimensions[k].width = dim.width
        vals = lambda rr: [str(src.cell(row=rr, column=c).value or "") for c in range(1, 10)]
        find = lambda pred, start=1: next((rr for rr in range(start, src.max_row + 1) if pred(vals(rr))), None)
        merges = [m for m in src.merged_cells.ranges]

    def put(proto, values, height=None):
        """proto 행(양식)의 서식·병합을 복사하고 values 로 채움 (values 에 없는 칸은 양식 글자 그대로 — 머리글 등)."""
        out_row[0] += 1
        rr = out_row[0]
        for c in range(1, 10):
            cell = ws.cell(row=rr, column=c)
            if src is not None and proto:
                sc = src.cell(row=proto, column=c)
                cell.font, cell.fill, cell.border, cell.alignment, cell.number_format = (
                    copy(sc.font), copy(sc.fill), copy(sc.border), copy(sc.alignment), sc.number_format)
                cell.value = sc.value if c - 1 not in values else None
            if c - 1 in values:
                cell.value = values[c - 1]
        if src is not None and proto:
            for m in merges:
                if m.min_row == proto and m.max_row == proto:
                    ws.merge_cells(start_row=rr, end_row=rr, start_column=m.min_col, end_column=m.max_col)
            h = src.row_dimensions[proto].height
            if h:
                ws.row_dimensions[rr].height = h
        return rr
    P = lambda *a, **k: (find(*a, **k) if src is not None else None)
    t1 = P(lambda v: "송금" in v[0])
    h1 = P(lambda v: v[0].replace(" ", "") == "품목", t1 or 1)
    i1 = (h1 + 2) if h1 else None
    s1 = P(lambda v: v[0].replace(" ", "") == "합계", h1 or 1)
    t2 = P(lambda v: "통관" in v[0] and "환율" in v[0], s1 or 1)
    h2 = P(lambda v: v[0].replace(" ", "") == "품목", t2 or 1)
    i2 = (h2 + 3) if h2 else None
    s2 = P(lambda v: v[0].replace(" ", "") == "합계", h2 or 1)
    f0 = P(lambda v: "통관수수료내역" in v[0].replace(" ", ""), s2 or 1)
    s3 = P(lambda v: v[0].replace(" ", "") == "합계", f0 or 1)
    h4 = P(lambda v: v[0].replace(" ", "") == "품목", s3 or 1)
    i4 = (h4 + 2) if h4 else None
    s4 = P(lambda v: v[0].replace(" ", "") == "합계", h4 or 1)
    z1 = P(lambda v: "납품총금액" in v[0].replace(" ", ""), s4 or 1)
    z2 = P(lambda v: "부가세" in v[0], z1 or 1)
    # 머리 (회사·주소·문서번호·제목 …) — 양식 그대로, 문서번호·운송·공급사만 바꿈
    head_end = (t1 - 1) if t1 else 0
    for rr in range(1, head_end + 1):
        v = vals(rr)
        rep = {}
        if "문서번호" in v[0]:
            rep[0] = re.sub(r":.*$", f": {r['doc_no']}", v[0])
        if "납품한" in v[0]:
            rep[0] = re.sub(r"납품한\s*.+?社", f"납품한 {b.supplier.strip()}社", v[0])
        if "발" in v[0] and "신" in v[0] and b.sender:
            rep[0] = re.sub(r":.*$", f": 주식회사 {b.company} / {b.sender}", v[0])
        if v[8].lower().startswith("by "):
            rep[8] = f"by {b.mode}"
        put(rr, rep)
    if src is None:
        for t in (f"주식회사{b.company}", "", "", f"문서번호   : {r['doc_no']}", "수        신 :", f"발        신 : 주식회사 {b.company}",
                  "제        목 : 수입 통관 원가 계산서", "1.  그 동안 폐사에 보내주신 협조에 감사 드리며 귀사의 일익번창 하심을 기원합니다.",
                  f"2.  귀사에 납품한 {b.supplier}社 제품의 통관내역 및 계산서를 아래와 같이 보내드립니다.", "-  아         래  -"):
            put(None, {0: t, 8: f"by {b.mode}" if t.startswith("주식회사") else None})
    # 송금
    put(t1, {0: f"{_kdate(b.remit_date)} 송금일 기준환율 :", 7: b.remit_rate, 8: b.remit_note or None})
    put(h1, {} if h1 else {0: "품목", 1: "수량", 2: "단가", 3: "단가", 6: "금액", 7: "금액"})
    put(h1 + 1 if h1 else None, {2: f"({cur}/Kg)", 6: f"({cur})"} if h1 else
        {1: "(Kg)", 2: f"({cur}/Kg)", 3: "(원/Kg)", 6: f"({cur})", 7: "(원)"})
    if h1:   # INVOICE 번호는 양식에서 머리글 첫 줄 끝에 있음
        ws.cell(row=out_row[0] - 1, column=9).value = f"INVOICE NO.: {b.invoice}" if b.invoice else None
        ws.cell(row=out_row[0], column=9).value = None
    for x in r["rows"]:
        put(i1, {0: x["item"], 1: x["qty"], 2: x["unit_fx"], 3: x["unit_krw"], 4: None, 5: None, 6: x["amount_fx"],
                 7: x["amount_krw"], 8: None})
    put(s1, {0: "합계", 1: r["qty"], 2: None, 3: None, 6: r["amount_fx"], 7: r["amount_krw"], 8: None})
    # 통관
    put(t2, {0: f"{_kdate(b.customs_date)} 통관일 기준환율 :", 7: b.customs_rate or None, 8: None})
    if h2:
        put(h2, {})
        put(h2 + 1, {2: r["duty"]})
        put(h2 + 2, {})
    else:
        put(None, {0: "품목", 1: "수량", 2: "관세", 3: "통관", 4: "식품검역인지대", 5: "화학물질인지대", 6: "통관금액", 7: "수입단가"})
        put(None, {1: "(Kg)", 2: "(원)", 3: "수수료", 6: "(원/Kg)", 7: "(단가+통관금액(원/Kg)"})
    for x in r["rows"]:
        put(i2, {0: x["item"], 1: x["qty"], 2: x["duty"], 3: x["fee"], 4: x["stamp_food"] or None, 5: x["stamp_chem"] or None,
                 6: x["per_kg"], 7: x["landed"], 8: None})
    put(s2, {0: "합계", 1: r["qty"], 2: r["duty"], 3: sum(x["fee"] for x in r["rows"]), 4: None, 5: None, 6: None, 7: None, 8: None})
    out_row[0] += 1
    # 통관수수료 내역
    put(f0, {} if f0 else {0: "*통관수수료내역*", 3: "금액(원)"})
    for f in r["fees"]:
        put((f0 + 1) if f0 else None, {0: f["name"], 1: None, 2: None, 3: f["amount"]})
    put(s3, {0: "합계", 3: r["fee_total"]})
    out_row[0] += 1
    # 납품
    if h4:
        put(h4, {})
        put(h4 + 1, {})
    else:
        put(None, {0: "품목", 1: "수량", 2: "납품단가(원/Kg)", 6: "공급가액"})
        put(None, {1: "(Kg)", 6: "(원)"})
    for x in r["rows"]:
        put(i4, {0: x["item"], 1: x["qty"], 2: x["landed"], 3: x["landed"], 6: x["supply"]})
    put(s4, {0: "합계", 1: r["qty"], 6: r["total"]})
    out_row[0] += 1
    put(z1, {0: "납품 총금액", 3: r["total"]})
    put(z2, {0: "부가세 포함 금액", 3: r["total_vat"]})
    for sh in [x for x in wb.worksheets if x is not ws]:
        wb.remove(sh)
    ws.title = "원가계산"
    return wb


def cost_save(c, body: "CostIn", r: dict, settle_id: int = 0, status: str = "done"):
    """계산한 원가계산서를 저장 → 원가 체크·일계장 매입단가에 쓰임. 정산서에서 만든 것이면 그 정산서를 처리됨으로."""
    if settle_id:   # 같은 정산서로 전에 만든 것(자동 작성 등)은 지움
        old = c.execute("SELECT cost_filename FROM settlements WHERE id = ?", (settle_id,)).fetchone()
        if old and old["cost_filename"]:
            c.execute("DELETE FROM cost_sheets WHERE filename = ?", (old["cost_filename"],))
    c.execute("DELETE FROM cost_sheets WHERE filename = ?", (r["filename"],))
    for x in r["rows"]:
        c.execute("INSERT INTO cost_sheets (filename, company, supplier, doc_no, remit_date, customs_date, rate, invoice,"
                  " item, qty, unit_fx, unit_krw, landed, uploaded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (r["filename"], body.company, body.supplier.strip(), r["doc_no"], body.remit_date, body.customs_date,
                   body.remit_rate, body.invoice, x["item"], x["qty"], x["unit_fx"], x["unit_krw"], x["landed"], now()))
    if settle_id:
        c.execute("UPDATE settlements SET status = ?, cost_filename = ? WHERE id = ?", (status, r["filename"], settle_id))


# 만든 원가계산서를 사무실 원가계산 폴더로: 사무실 PC 자동 업로드 프로그램이 1시간마다 받아 감 (클라우드 서버는 Z: 드라이브에 못 씀)
COST_OUT_DIR = Path(os.getenv("TEAMHUB_COST_OUT_DIR", str(Path(DB_PATH).parent / "cost_out")))


def _outbox(c) -> list:
    try:
        return json.loads(get_setting(c, "cost_outbox", "[]")) or []
    except ValueError:
        return []


def cost_outbox_add(c, company: str, name: str, data: bytes, dest: str = "cost", base_sha: str = ""):
    """사무실 PC 가 받아 갈 파일. dest: cost(원가계산 폴더) / import(수입관리대장 폴더)."""
    COST_OUT_DIR.mkdir(parents=True, exist_ok=True)
    box = [x for x in _outbox(c) if not (x["name"] == name and not x.get("done"))]
    oid = secrets.token_hex(6)
    (COST_OUT_DIR / f"{oid}.xlsx").write_bytes(data)
    box.append({"id": oid, "company": company, "name": name, "created": now(), "done": "", "dest": dest, "base_sha": base_sha})
    set_setting(c, "cost_outbox", json.dumps(box[-300:], ensure_ascii=False))


@app.get("/api/costs/outbox")
def cost_outbox_list(all: bool = False, user: dict = Depends(upload_user)):
    """폴더로 보낼 원가계산서 (이름은 한글이 깨지지 않게 URL 인코딩도 같이)."""
    with db() as c:
        box = _outbox(c)
    items = box if all else [x for x in box if not x.get("done")]
    return [{**x, "name_enc": urllib.parse.quote(x["name"])} for x in items]


@app.get("/api/costs/outbox/{oid}")
def cost_outbox_file(oid: str, user: dict = Depends(upload_user)):
    f = COST_OUT_DIR / f"{re.sub(r'[^0-9a-f]', '', oid)}.xlsx"
    if not f.exists():
        raise HTTPException(404, "파일이 없습니다.")
    return Response(content=f.read_bytes(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.post("/api/costs/outbox/{oid}/done")
def cost_outbox_done(oid: str, user: dict = Depends(upload_user)):
    with db() as c:
        box = _outbox(c)
        for x in box:
            if x["id"] == oid:
                x["done"] = now()
        set_setting(c, "cost_outbox", json.dumps(box, ensure_ascii=False))
    return {"ok": True}


@app.post("/api/costs/make")
def costs_make(body: CostIn, download: bool = False, save: bool = False, to_folder: bool = False, settle_id: int = 0,
               user: dict = Depends(current_user)):
    """원가계산서 계산(미리보기) / 엑셀 받기 / 저장(원가 체크·일계장 매입단가에 반영)."""
    import io
    with db() as c:
        if not can_see_cost(c, user):
            raise HTTPException(403, "이익 분석은 관리자만 볼 수 있습니다.")
    r = cost_compute(body)
    if save:
        with db() as c:
            cost_save(c, body, r, settle_id)
        r["saved"] = True
    t0 = time.time()
    if download:
        buf = io.BytesIO()
        cost_workbook(body, r).save(buf)
        if to_folder:
            with db() as c:
                cost_outbox_add(c, body.company, r["filename"], buf.getvalue())
            r["queued"] = True
    elif to_folder:   # 저장만 누를 때: 엑셀(양식 변환이 느림)은 뒤에서 만들어 폴더로 보낼 목록에 넣음 — 창은 바로 닫힘
        def bg(body=body, r=dict(r)):
            try:
                b2 = io.BytesIO()
                cost_workbook(body, r).save(b2)
                with db() as c:
                    cost_outbox_add(c, body.company, r["filename"], b2.getvalue())
            except Exception as e:
                print(f"[cost] 폴더용 엑셀 못 만듦 {r.get('filename')}: {e}", flush=True)
        threading.Thread(target=bg, daemon=True).start()
        r["queued"] = True
    if save:
        print(f"[cost] 저장 {r['filename']} 엑셀 {time.time() - t0:.1f}s", flush=True)
    if download:
        return Response(content=buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": "attachment; filename*=UTF-8''" + urllib.parse.quote(r["filename"])})
    r["fee_names"] = COST_FEES
    return r


@app.post("/api/costs/extract")
async def costs_extract(files: List[UploadFile] = File(...), user: dict = Depends(current_user)):
    """📎 정산서·청구서·수입신고필증 PDF(스캔본도) → 원가계산서 입력값 (AI 키 필요)."""
    import base64
    with db() as c:
        if not can_see_cost(c, user):
            raise HTTPException(403, "이익 분석은 관리자만 볼 수 있습니다.")
    if not ai_mail.enabled():
        raise HTTPException(400, "AI 키가 없어 PDF를 읽을 수 없습니다. 서버 /etc/teamhub.env 에 TEAMHUB_ANTHROPIC_API_KEY 를 넣고 재시작하세요.")
    blocks, total = [], 0
    for f in files:
        data = await f.read()
        total += len(data)
        name = (f.filename or "").lower()
        if total > 30 * 1024 * 1024:
            raise HTTPException(400, "파일이 너무 큽니다 (모두 합쳐 30MB 이하).")
        if name.endswith(".pdf"):
            blocks.append({"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                                         "data": base64.b64encode(data).decode()}})
        elif name.endswith((".jpg", ".jpeg", ".png")):
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": "image/png" if name.endswith(".png") else "image/jpeg",
                                                      "data": base64.b64encode(data).decode()}})
        elif name.endswith((".xls", ".xlsx")):
            blocks.append({"type": "text", "text": f"[첨부 {f.filename}]\n" + "\n".join(
                "\t".join(str(v) for v in r) for r in (read_xls_sheets(data).popitem()[1] if name.endswith(".xls") else parse_sheet(f.filename, data)))[:40000]})
    if not blocks:
        raise HTTPException(400, "PDF·사진·엑셀 파일을 올려 주세요.")
    try:
        r = await asyncio.to_thread(ai_mail.extract_costs, blocks)
    except Exception as e:
        raise HTTPException(400, f"서류를 읽지 못했습니다: {e}")
    return r


# ---- 📑 통관 정산서·청구서 PDF (사무실 '통관 청구서 및 정산서' 폴더) → 원가계산서가 아직 없는 건 찾기
SETTLE_DIR = Path(os.getenv("TEAMHUB_SETTLE_DIR", str(Path(DB_PATH).parent / "settlements")))


def _settle_meta(filename: str) -> tuple:
    """'260901_Sunlong_정산서.pdf' → ('2026-09-01', 'Sunlong')."""
    stem = re.sub(r"\.\w+$", "", filename.split("/")[-1])
    m = re.match(r"^\D*(\d{2})(\d{2})(\d{2})(?!\d)[\s_\-.]*([^_\-\s(]+)?", stem)
    if m and 1 <= int(m[2]) <= 12:
        return f"20{m[1]}-{m[2]}-{m[3]}", (m[4] or "").strip()
    # '정산-이알씨-Sunlong 11-16' · '청구서-켐코스-LYS 3-5' (연도 없음 → 올해, 앞날이면 작년)
    m = re.match(r"^(?:정산서?|청구서?)[\s_\-]+(?:이알씨|켐코스|ERC|CKS)?[\s_\-]*(.+?)[\s_\-]+(\d{1,2})[-.](\d{1,2})(?!\d)", stem, re.I)
    if m and 1 <= int(m[2]) <= 12 and 1 <= int(m[3]) <= 31:
        t = date.today()
        try:
            d = date(t.year, int(m[2]), int(m[3]))
        except ValueError:
            d = None
        if d:
            if d > t + timedelta(days=7):
                d = d.replace(year=t.year - 1)
            return d.isoformat(), m[1].strip()
    d = file_date(filename)
    return d or "", ""


@app.post("/api/settlements/upload")
async def settlements_upload(file: UploadFile = File(...), user: dict = Depends(upload_user), x_file_name: str = Header(default="")):
    data = await file.read()
    # PC 가 폴더 안 위치까지(예: 'ERC_정산서/250325_Vidara 청구서.pdf') 보냄 — 폴더가 달라 이름이 같은 파일도 따로
    filename = (urllib.parse.unquote(x_file_name) if x_file_name else (file.filename or "")).replace("\\", "/").strip("/")
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(400, "PDF 파일만 올릴 수 있습니다.")
    if len(data) > 30 * 1024 * 1024:
        raise HTTPException(400, "파일이 너무 큽니다 (30MB 이하).")
    d, sup = _settle_meta(filename)
    SETTLE_DIR.mkdir(parents=True, exist_ok=True)
    with db() as c:
        row = c.execute("SELECT id, size FROM settlements WHERE filename = ?", (filename,)).fetchone()
        base = filename.split("/")[-1]
        if not row and base != filename:   # 예전엔 이름만 저장 → 같은 크기면 같은 파일: 이름만 위치 붙은 것으로 바꿈
            old = c.execute("SELECT id, size FROM settlements WHERE filename = ? AND size = ?", (base, len(data))).fetchone()
            if old:
                c.execute("UPDATE settlements SET filename = ? WHERE id = ?", (filename, old["id"]))
                return {"ok": True, "skipped": "이미 있음", "id": old["id"]}
        if row and row["size"] == len(data):
            return {"ok": True, "skipped": "이미 있음", "id": row["id"]}
        if row:
            c.execute("UPDATE settlements SET size = ?, doc_date = ?, supplier = ?, extract = '', error = '',"
                      " status = CASE status WHEN 'done' THEN 'done' ELSE 'new' END WHERE id = ?", (len(data), d, sup, row["id"]))
            sid = row["id"]
        else:
            sid = c.execute("INSERT INTO settlements (filename, doc_date, supplier, size, uploaded_at) VALUES (?, ?, ?, ?, ?)",
                            (filename, d, sup, len(data), now())).lastrowid
    (SETTLE_DIR / f"{sid}.pdf").write_bytes(data)
    kind = await asyncio.to_thread(settle_pdf_kind, data)     # PDF 제목: 정산서 / 청구서
    with db() as c:
        c.execute("UPDATE settlements SET doc_kind = ? WHERE id = ?", (kind, sid))
    settle_auto_soon()
    return {"ok": True, "id": sid, "date": d, "supplier": sup}


def _item_key(x: str) -> str:
    import unicodedata   # NFD 한글(맥·NAS)은 '가-힣' 에 안 걸려 글자가 다 빠짐 → NFC 로
    return re.sub(r"[^a-z0-9가-힣]", "", unicodedata.normalize("NFC", x or "").lower())


def _item_same(a: str, b: str) -> bool:
    """품목 이름이 같은 것인지 (대소문자·띄어쓰기·괄호 무시, 한쪽이 다른 쪽을 품거나 거의 같으면)."""
    import difflib
    ka, kb = _item_key(a), _item_key(b)
    if ka and ka == kb:
        return True
    if len(ka) < 3 or len(kb) < 3:
        return False
    if ka == kb or (min(len(ka), len(kb)) >= 5 and (ka in kb or kb in ka)):
        return True
    # 'Decanoic acid (Capric acid)' ↔ 'Capric acid' : 괄호 안·밖 따로도
    pa = [_item_key(t) for t in re.split(r"[()/,]", a) if len(_item_key(t)) >= 5]
    pb = [_item_key(t) for t in re.split(r"[()/,]", b) if len(_item_key(t)) >= 5]
    if any(x == y or x in y or y in x for x in pa for y in pb):
        return True
    return difflib.SequenceMatcher(None, ka, kb).ratio() >= 0.85


def _settle_match(c) -> list:
    """정산서마다 같은 건의 원가계산서가 있는지 — 공급사·통관일(±10일)에 더해, 정산서에서 읽은 품목이 있으면 품목 이름도 맞아야 함
    (같은 공급사에서 비슷한 날 여러 품목이 나눠 들어온 건을 서로 헷갈리지 않게)."""
    import bisect
    sheets, items = {}, {}
    for r in c.execute("SELECT filename, supplier, customs_date, item FROM cost_sheets"):
        x = dict(r)
        items.setdefault(x["filename"], []).append(x["item"] or "")
        if x["filename"] not in sheets:
            sheets[x["filename"]] = {k: x[k] for k in ("filename", "supplier", "customs_date")}
    near = []          # (통관일 ordinal, 공급사 글자, 원가계산서) — 날짜는 한 번만 읽어 둠
    for x in sheets.values():
        try:
            od = datetime.strptime(x["customs_date"], "%Y-%m-%d").toordinal()
        except (TypeError, ValueError):
            continue
        near.append((od, re.sub(r"[^a-z가-힣]", "", (x["supplier"] or "").lower()), x))
    near.sort(key=lambda t: t[0])
    keys = [t[0] for t in near]
    rows = [dict(s) for s in c.execute("SELECT id, filename, doc_date, supplier, status, cost_filename, error, extract, doc_kind"
                                         " FROM settlements ORDER BY doc_date DESC, id DESC")]
    for s in rows:
        ex = s.pop("extract") or ""
        s["has_extract"] = 1 if ex else 0
        try:
            exd = json.loads(ex) if ex else {}
        except ValueError:
            exd = {}
        s["_items"] = [i.get("item") or "" for i in (exd.get("items") or [])] if isinstance(exd, dict) else []
        s["kind"] = settle_kind(s["filename"], s.pop("doc_kind"), exd if isinstance(exd, dict) else None)
    auto_files = {s["cost_filename"] for s in rows if s["status"] == "auto" and s["cost_filename"]}
    taken = {s["cost_filename"] for s in rows if s["status"] != "auto" and s["cost_filename"]}   # 이미 다른 정산서와 짝지은 원가계산서

    def find(s, skip=(), day=None, its=None, sup_name=None, tol=10, need_items=True):
        """같은 건 원가계산서. day/its/sup_name 을 주면 그것으로 (자동 작성본의 통관일·품목 — 정산서 파일 날짜보다 정확)."""
        if day is None:
            if not s["doc_date"]:
                return None
            try:
                day = datetime.strptime(s["doc_date"], "%Y-%m-%d").toordinal()
            except ValueError:
                return None
        its = s["_items"] if its is None else its
        sup_name = sup_name or s["supplier"]
        sup = re.sub(r"[^a-z가-힣]", "", (sup_name or "").lower())[:4]
        best = None
        for od, xs, x in near[bisect.bisect_left(keys, day - tol):bisect.bisect_right(keys, day + tol)]:
            if x["filename"] in skip:
                continue
            if sup and sup not in xs and not _sup_same(sup_name, x["supplier"]) and not _sup_same(s["supplier"], x["supplier"]):
                continue
            hit = sum(1 for a in its if any(_item_same(a, b) for b in items.get(x["filename"], []))) if its else 0
            if its and need_items and not hit:   # 품목을 알면 품목이 하나라도 맞아야 같은 건
                continue
            score = (hit, -abs(od - day))
            if not best or score > best[0]:
                best = (score, x, hit)
        if not best:
            return None
        return {**best[1], "_hit": best[2]} if not need_items else best[1]
    out = []
    for s in rows:
        hit = sheets.get(s["cost_filename"]) if s["cost_filename"] else None
        if not hit:
            hit = find(s, taken)
        if s["status"] == "auto":   # 자동 작성 뒤에 회사 원가계산서(원가계산 폴더)가 올라왔는지
            own = sheets.get(s["cost_filename"]) or {}
            try:
                day = datetime.strptime(own.get("customs_date") or "", "%Y-%m-%d").toordinal()
            except ValueError:
                day = None
            kw = dict(day=day, its=items.get(s["cost_filename"]) or s["_items"], sup_name=own.get("supplier")) if day else {}
            skip = auto_files | taken
            s["real"] = find(s, skip, **kw) or (find(s, skip, its=kw["its"]) if kw else None)   # 정산서 날짜로도 (품목은 맞아야)
            if s["real"]:
                taken.add(s["real"]["filename"])
            else:   # 왜 못 맞췄는지 보이게: 같은 공급사 ±30일의 가장 가까운 회사 원가계산서 (품목은 안 따짐)
                cand = find(s, skip, tol=30, need_items=False, **kw)
                if cand:
                    s["near"] = {"filename": cand["filename"], "customs_date": cand["customs_date"],
                                 "items": items.get(cand["filename"], [])[:4], "item_hit": cand["_hit"],
                                 "own_date": own.get("customs_date"), "own_items": (items.get(s["cost_filename"]) or [])[:4]}
        s["cost"] = hit
        out.append(s)
    _settle_pair_bills(out)
    for s in out:
        s.pop("_items", None)
    return out


def settle_kind(filename: str, doc_kind: str = "", extract: dict = None) -> str:
    """'bill'(청구서: 관세사 통관 예상경비 — 미리 받는 돈) / 'settle'(정산서: 실제 쓴 돈 — 원가계산서는 이걸로).
    PDF 에 적힌 제목(올릴 때 글자를 읽어 둠, 스캔본은 AI 가 읽은 doc_type)으로, 둘 다 없으면 파일 이름으로."""
    if doc_kind in ("bill", "settle"):
        return doc_kind
    dt = ((extract or {}).get("doc_type") or "").replace(" ", "")
    if "정산" in dt:
        return "settle"
    if "청구" in dt:
        return "bill"
    base = (filename or "").replace("\\", "/").split("/")[-1]
    if "정산" in base:
        return "settle"
    if "청구" in base:
        return "bill"
    return "settle"


def settle_pdf_kind(data: bytes) -> str:
    """PDF 글자에서 제목: '정 산 서'·'청 구 서' (띄어 쓴 것도). 글자가 없으면(스캔본) '?'."""
    import pypdfium2 as pdfium
    try:
        pdf = pdfium.PdfDocument(data)
        try:
            txt = "".join(pdf[i].get_textpage().get_text_range() for i in range(min(2, len(pdf))))
        finally:
            pdf.close()
    except Exception:
        return "?"
    t = re.sub(r"\s+", "", txt)
    if len(t) < 3:
        return "?"
    hits = [(t.find(w), k) for w, k in (("정산서", "settle"), ("정산내역", "settle"), ("청구서", "bill"), ("예상경비", "bill"))
            if t.find(w) >= 0]
    return min(hits)[1] if hits else "?"      # 가장 먼저 나온 것 = 제목


def _settle_pair_bills(rows: list):
    """청구서마다 같은 건의 정산서(같은 공급사·±20일, 품목을 알면 품목도)가 있으면 bill_of = 그 정산서 id."""
    sets = [r for r in rows if r["kind"] == "settle"]
    for r in rows:
        r["bill_of"] = None
        if r["kind"] != "bill" or not r["doc_date"]:
            continue
        try:
            bd = datetime.strptime(r["doc_date"], "%Y-%m-%d")
        except ValueError:
            continue
        best = None
        for t in sets:
            if not t["doc_date"] or not _sup_same(r["supplier"], t["supplier"]):
                continue
            try:
                gap = abs((datetime.strptime(t["doc_date"], "%Y-%m-%d") - bd).days)
            except ValueError:
                continue
            if gap > 20:
                continue
            if r.get("_items") and t.get("_items") and not any(_item_same(a, b) for a in r["_items"] for b in t["_items"]):
                continue
            if not best or gap < best[0]:
                best = (gap, t["id"])
        if best:
            r["bill_of"] = best[1]


def settle_drop_bills(c, rows: list) -> int:
    """청구서는 원가계산서를 만들지 않음: 청구서로 자동 작성해 둔 원가계산서는 지우고 청구서는 'bill'(보관만)로.
    같은 건 정산서가 있으면 그 정산서로 다시 만듦."""
    n = 0
    for r in rows:
        if r["kind"] == "settle" and r["status"] == "bill":   # 예전에 파일 이름만 보고 청구서로 뺐는데 PDF 제목은 정산서
            c.execute("UPDATE settlements SET status = CASE extract WHEN '' THEN 'new' ELSE 'read' END WHERE id = ?", (r["id"],))
            r["status"] = "read" if r["has_extract"] else "new"
            n += 1
        if r["kind"] == "bill" and r["status"] in ("new", "read", "auto"):
            if r["status"] == "auto" and r["cost_filename"]:
                c.execute("DELETE FROM cost_sheets WHERE filename = ?", (r["cost_filename"],))
            c.execute("UPDATE settlements SET status = 'bill', cost_filename = CASE status WHEN 'auto' THEN '' ELSE cost_filename END"
                      " WHERE id = ?", (r["id"],))
            r["status"] = "bill"
            n += 1
    return n


def settle_use_real(c, rows: list) -> int:
    """자동 작성한 원가계산서와 같은 건의 회사 원가계산서가 올라왔으면 → 자동 것은 지우고 회사 것을 씀 (확인 필요 목록에서 빠짐)."""
    n = 0
    for s in rows:
        if s["status"] == "auto" and s.get("real"):
            if s["cost_filename"]:
                c.execute("DELETE FROM cost_sheets WHERE filename = ?", (s["cost_filename"],))
            c.execute("UPDATE settlements SET status = 'done', cost_filename = ? WHERE id = ?", (s["real"]["filename"], s["id"]))
            s["status"], s["cost_filename"], s["cost"] = "done", s["real"]["filename"], s["real"]
            n += 1
    return n


SETTLE_LOCK = threading.Lock()


def settle_auto_on(c) -> bool:
    return get_setting(c, "settle_auto", "1") == "1"


def _ai_file_block(name: str, data: bytes):
    import base64
    low = name.lower()
    if low.endswith(".pdf"):
        return {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": base64.b64encode(data).decode()}}
    if low.endswith((".jpg", ".jpeg", ".png")):
        return {"type": "image", "source": {"type": "base64", "media_type": "image/png" if low.endswith(".png") else "image/jpeg",
                                           "data": base64.b64encode(data).decode()}}
    return None


def settle_invoice_files(supplier: str, doc_date: str) -> list:
    """정산서와 같은 공급사·날짜(±20일)의 통관서류 건 폴더에 있는 공급사 인보이스 — 운임(Freight)이 인보이스에만 있는 경우가 있어 같이 읽음."""
    if not supplier or not doc_date:
        return []
    try:
        sd = datetime.strptime(doc_date, "%Y-%m-%d")
    except ValueError:
        return []
    best = None
    with db() as c:
        cases = case_folders(c)
    for cs in cases:
        if not (_sup_same(supplier, cs["supplier"]) or _sup_same(supplier, cs["folder"])):
            continue
        try:
            gap = abs((datetime.strptime(cs["date"], "%Y-%m-%d") - sd).days)
        except ValueError:
            continue
        if gap > 20:
            continue
        inv = [x for x in cs["files"] if re.search(r"invoice|인보이스|(?<![a-z])c\.?i(?![a-z])", x["name"].lower())
               and not re.search(r"proforma|p\.?i(?![a-z])|견적", x["name"].lower())]
        if inv and (not best or gap < best[0]):
            best = (gap, inv)
    if not best:
        return []
    out, size = [], 0
    for n, b in _imp_doc_files([x["id"] for x in best[1][:3]], tag=False):
        if size + len(b) > 12 * 1024 * 1024:
            break
        size += len(b)
        out.append((n, b))
    return out


def _settle_extract(sid: int) -> dict:
    """정산서 PDF → AI 결과 (저장해 둔 게 있으면 그것)."""
    import base64
    with db() as c:
        s = c.execute("SELECT * FROM settlements WHERE id = ?", (sid,)).fetchone()
    if s["extract"]:
        return json.loads(s["extract"])
    f = SETTLE_DIR / f"{sid}.pdf"
    if not f.exists():
        raise RuntimeError("PDF 파일이 서버에 없습니다.")
    blocks = [{"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                              "data": base64.b64encode(f.read_bytes()).decode()}}]
    inv = settle_invoice_files(s["supplier"], s["doc_date"])
    blocks += [_ai_file_block(n, b) for n, b in inv]
    r = ai_mail.extract_costs([b for b in blocks if b])
    if inv:
        r["notes"] = (r.get("notes") or "") + f" (같이 읽은 인보이스: {', '.join(n for n, _ in inv)})"
    if not r.get("supplier") and s["supplier"]:
        r["supplier"] = s["supplier"]
    with db() as c:
        c.execute("UPDATE settlements SET extract = ?, error = '', status = CASE status WHEN 'new' THEN 'read' ELSE status END"
                  " WHERE id = ?", (json.dumps(r, ensure_ascii=False), sid))
    return r


# ---- 💸 송금 정보: 통관서류 폴더의 건별 폴더 이름 '261130 (2-Pendadecanone 5kg, 서울 1공) 26.11.30 하나B 833.48'
#      → 송금일 26.11.30 · 은행 하나B · 환율 833.48 (엔화는 100엔 기준 → 원가계산서엔 1엔 기준으로)
_REMIT_RE = re.compile(r"(?<!\d)(\d{2})\.(\d{1,2})\.(\d{1,2})\s*([가-힣A-Za-z]{1,8})?\s*([\d,]+(?:\.\d+)?)(?![\d.])")


def remit_parse(folder: str) -> list:
    """폴더 이름 → [{date, bank, rate}] (송금이 두 번이면 둘 다)."""
    out = []
    tail = re.sub(r"\([^)]*\)", " ", folder)          # 괄호 안 품목·수량은 빼고
    for m in _REMIT_RE.finditer(tail):
        try:
            d = date(2000 + int(m[1]), int(m[2]), int(m[3]))
            rate = float(m[5].replace(",", ""))
        except ValueError:
            continue
        if rate < 1:
            continue
        out.append({"date": d.isoformat(), "bank": (m[4] or "").strip(), "rate": rate})
    return out


_REMIT_CACHE = {"key": None, "val": []}


def remit_folders(c) -> list:
    """올라온 통관서류 위치(공급사/건 폴더/파일)에서 송금 정보가 적힌 건 폴더들. 통관서류가 바뀔 때만 다시 계산 (몇천 개라 매번 읽으면 느림)."""
    key = tuple(c.execute("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM imp_docs").fetchone())
    if _REMIT_CACHE["key"] == key:
        return _REMIT_CACHE["val"]
    out = _remit_folders(c)
    _REMIT_CACHE.update(key=key, val=out)
    return out


def _remit_folders(c) -> list:
    seen, out = set(), []
    for (fn,) in c.execute("SELECT filename FROM imp_docs"):
        parts = str(fn).replace("\\", "/").split("/")
        for i in range(len(parts) - 1):          # 파일 이름 말고 폴더들
            key = "/".join(parts[:i + 1])
            if key in seen:
                continue
            seen.add(key)
            rs = remit_parse(parts[i])
            if rs:
                sup = next((p for p in parts[:i] if not re.match(r"^\d{4}$|^\d{1,2}월$", p)), parts[0] if i else "")
                inner = re.search(r"\(([^)]*)\)", parts[i])
                out.append({"path": key, "folder": parts[i], "supplier": sup, "items": inner[1] if inner else "", "remits": rs})
    return out


def remit_find(c, supplier: str, customs_date: str, items: list, currency: str = "") -> Optional[dict]:
    """원가계산서(공급사·통관일·품목) → 그 건의 송금 정보. 품목 이름이 폴더 괄호 안에 있으면 더 확실."""
    try:
        cd = datetime.strptime(customs_date, "%Y-%m-%d") if customs_date else None
    except ValueError:
        cd = None
    best = None
    words = [re.sub(r"[^a-z0-9가-힣]", "", (i or "").lower()) for i in items]
    for f in remit_folders(c):
        if supplier and not (_sup_same(supplier, f["supplier"]) or _sup_same(supplier, f["folder"])):
            continue
        r = f["remits"][-1]
        rd = datetime.strptime(r["date"], "%Y-%m-%d")
        if cd and not (-200 <= (cd - rd).days <= 120):     # 송금은 보통 통관 전(선송금)이나 조금 뒤(후송금)
            continue
        inside = re.sub(r"[^a-z0-9가-힣]", "", f["items"].lower())
        segs = [re.sub(r"[^a-z0-9가-힣]", "", x.lower()) for x in re.split(r"[,+]", f["items"])]

        def has(w):   # 폴더에 적은 품목 이름에 오타가 있어도 (Pendadecanone ≈ Pentadecanone)
            import difflib
            return w in inside or any(len(g) >= 4 and (g in w or difflib.SequenceMatcher(None, w, g[:len(w) + 4]).ratio() >= 0.8) for g in segs)
        hit = sum(1 for w in words if len(w) >= 4 and has(w))
        score = hit * 10 - (abs((cd - rd).days) / 30 if cd else 0)
        if not supplier and not hit:
            continue
        if not best or score > best[0]:
            best = (score, f, hit)
    if not best:
        return None
    f, r = best[1], best[1]["remits"][-1]
    cur = (currency or "").upper()
    rate = round(r["rate"] / 100, 4) if cur == "JPY" else r["rate"]   # 엔화만 100엔 기준 → 1엔 기준 (달러·유로·프랑은 그대로)
    return {"remit_date": r["date"], "remit_rate": rate, "rate_raw": r["rate"], "bank": r["bank"], "folder": f["folder"],
            "supplier": f["supplier"], "item_hit": best[2], "all": f["remits"]}


@app.get("/api/costs/remit")
def costs_remit(supplier: str = "", customs_date: str = "", items: str = "", currency: str = "", user: dict = Depends(current_user)):
    """원가계산서 창: 통관서류 폴더 이름에 적힌 송금일·환율 찾기."""
    with db() as c:
        if not can_see_cost(c, user):
            raise HTTPException(403, "이익 분석은 관리자만 볼 수 있습니다.")
        r = remit_find(c, supplier, customs_date, [x for x in items.split("|") if x.strip()], currency)
    return r or {}


COST_MODES = {"sea": "Sea", "air": "Air", "courier": "Courier", "fedex": "Fedex", "ups": "UPS", "dhl": "DHL"}
_COURIER = re.compile(r"fed\s*ex|\bups\b|\bdhl\b|특송|courier|\bems\b|\btnt\b", re.I)


def courier_name(text: str) -> str:
    """'…(Kamer-UPS)…', 'FedEx 청구서' → 'UPS' / 'Fedex' / 'DHL' / 'Courier' (특송이 아니면 '')."""
    t = text or ""
    if re.search(r"fed\s*ex", t, re.I):
        return "Fedex"
    if re.search(r"\bups\b", t, re.I):
        return "UPS"
    if re.search(r"\bdhl\b", t, re.I):
        return "DHL"
    return "Courier" if _COURIER.search(t) else ""


def settle_body(r: dict) -> "CostIn":
    """AI 결과 → 원가계산서 입력 (송금일·환율이 없으면 통관일·신고환율로 — '확인 필요')."""
    imp = (r.get("importer") or "").replace(" ", "")
    if r.get("supplier") and r.get("customs_date"):   # 통관서류 폴더 이름에 적힌 송금일·환율이 있으면 그것
        try:
            with db() as c:
                rm = remit_find(c, r["supplier"], r["customs_date"], [i.get("item") or "" for i in r.get("items") or []], r.get("currency") or "")
            if rm:
                r = {**r, "remit_date": rm["remit_date"], "remit_rate": rm["remit_rate"]}
        except Exception:
            pass
    return CostIn(company="켐코스" if "켐코스" in imp else "이알씨", supplier=r.get("supplier") or "?",
                  mode=COST_MODES.get(str(r.get("mode") or "").lower().replace(" ", ""), "Sea"), invoice=r.get("invoice") or "",
                  currency=r.get("currency") or "USD", remit_date=r.get("remit_date") or r.get("customs_date") or "",
                  remit_rate=r.get("remit_rate") or r.get("customs_rate") or 0, customs_date=r.get("customs_date") or "",
                  customs_rate=r.get("customs_rate") or 0,
                  items=[CostItemIn(**{k: i.get(k) or (0 if k != "item" else "") for k in ("item", "qty", "unit_fx", "duty",
                                                                                        "stamp_food", "stamp_chem")})
                         for i in r.get("items") or [] if i.get("item") and i.get("qty")],
                  fees=[CostFeeIn(name=f["name"], amount=f.get("amount") or 0, amount_fx=f.get("amount_fx") or 0)
                        for f in with_remit_fee(fees_fx_guess(r.get("fees") or [], r.get("customs_rate") or 0)) if f.get("name")])


FX_FEE_RE = re.compile(r"보험|insur|freight|운임|항공|air\s*f|a/f|o/f|ocean", re.I)   # 외화로 내는 비용 (국내 '운송료'는 아님)


def fees_fx_guess(fees: list, rate: float) -> list:
    """예전에 원화로만 읽어 둔 외화 비용(보험료·운임) → 외화 금액을 되살림 (원화 ÷ 신고환율 — AI 가 그 환율로 바꿨으므로).
    그러면 원가계산서에서 송금환율로 다시 계산됨."""
    if not rate:
        return fees
    return [{**f, "amount_fx": round((f.get("amount") or 0) / rate, 2)}
            if not f.get("amount_fx") and f.get("amount") and FX_FEE_RE.search(f.get("name") or "") else f for f in fees]


REMIT_FEE = 8000   # 송금전신료 — 은행에서 내는 돈이라 정산서에 없음. 회사 원가계산서는 늘 8,000원을 넣음


def with_remit_fee(fees: list) -> list:
    """정산서에서 읽은 통관수수료에 송금전신료가 없으면 8,000원을 더함 (송금수수료와는 다른 항목)."""
    fees = [{**f, "name": ai_mail.fee_name(f.get("name") or "")} for f in fees]
    if any(re.search(r"전\s*신", f.get("name") or "") and (f.get("amount") or f.get("amount_fx") or 0) for f in fees):
        return fees      # 송금수수료는 다른 항목 — 전신료만 봄
    return [x for x in fees if not re.search(r"전\s*신", x.get("name") or "")] + [{"name": "송금전신료", "amount": REMIT_FEE}]


def settle_auto_run():
    """🤖 원가계산서가 없는 정산서(최근 400일)를 AI 로 읽어 원가계산서를 자동으로 만들어 둠 — 송금환율은 '확인 필요'."""
    if not ai_mail.enabled() or not SETTLE_LOCK.acquire(blocking=False):
        return
    made = []
    try:
        with db() as c:
            if not settle_auto_on(c):
                return
            since = (datetime.now() - timedelta(days=400)).strftime("%Y-%m-%d")
            todo = [x for x in _settle_match(c) if not x["cost"] and x["status"] in ("new", "read") and x["kind"] == "settle"
                    and (x["doc_date"] or "9") >= since and not x["error"]]
        for x in todo[:30]:
            try:
                with AI_LOCK:
                    r = _settle_extract(x["id"])
                if settle_kind(x["filename"], "", r) == "bill" and "청구" in (r.get("doc_type") or ""):   # 스캔본: AI 가 읽은 제목이 청구서
                    with db() as c:
                        c.execute("UPDATE settlements SET status = 'bill', doc_kind = 'bill' WHERE id = ?", (x["id"],))
                    continue
                body = settle_body(r)
                res = cost_compute(body)
                with db() as c:
                    cost_save(c, body, res, x["id"], status="auto")
                made.append(f"{body.supplier} {body.customs_date[5:]}")
            except Exception as e:
                with db() as c:
                    c.execute("UPDATE settlements SET error = ? WHERE id = ?", (str(e)[:300], x["id"]))
        if made:
            with db() as c:
                for u in c.execute("SELECT id FROM users WHERE role = 'admin' AND active = 1"):
                    notify(c, u["id"], f"🧮 원가계산서 자동 작성 {len(made)}건: {', '.join(made[:4])}{' 외' if len(made) > 4 else ''}"
                                       " — 송금환율 확인 필요 (이익분석 → 원가계산서)")
    finally:
        SETTLE_LOCK.release()


def cost_date_fix():
    """한 번: 통관일이 '2021-00-00' 처럼 잘못 읽힌 원가계산서 → 파일 이름의 날짜 (없으면 빈칸)."""
    try:
        with db() as c:
            if get_setting(c, "cost_date_fix_v", "") == "1":
                return
            n = 0
            for fn, cd in c.execute("SELECT DISTINCT filename, customs_date FROM cost_sheets").fetchall():
                if cd and not _valid_date(cd):
                    c.execute("UPDATE cost_sheets SET customs_date = ? WHERE filename = ?", (cost_file_date(fn), fn))
                    n += 1
            set_setting(c, "cost_date_fix_v", "1")
        print(f"[cost] 통관일이 잘못 읽힌 원가계산서 {n}개를 파일 이름 날짜로 바로잡음", flush=True)
    except Exception as e:
        print(f"[cost] 통관일 바로잡기 실패: {e}", flush=True)


COST_PARSE_V = "3"   # 원가계산서 읽는 방법을 고칠 때마다 올림 (3: 엔화 100엔 기준, 통화별로 나뉜 송금 표, 통관일 오류)


def cost_parse_mark():
    with db() as c:
        if get_setting(c, "cost_parse_v", "") != COST_PARSE_V:
            set_setting(c, "cost_parse_v", COST_PARSE_V)
            set_setting(c, "cost_parse_since", now())
            print(f"[cost] 원가계산서 읽는 방법이 바뀜(v{COST_PARSE_V}) — 다음 PC 업로드·폴더 올리기 때 모두 한 번 다시 읽음", flush=True)


def cost_bad_reset():
    try:
        with db() as c:
            if get_setting(c, "cost_bad_reset_v", "") == "1":
                return
            n = len(json.loads(get_setting(c, "cost_bad_files", "{}") or "{}"))
            set_setting(c, "cost_bad_files", "{}")
            set_setting(c, "cost_bad_reset_v", "1")
        print(f"[cost] 전에 못 읽은 원가계산서 {n}개를 다음 폴더 올리기 때 다시 읽게 함", flush=True)
    except Exception as e:
        print(f"[cost] 못 읽은 목록 비우기 실패: {e}", flush=True)


def cost_supplier_fix():
    try:
        with db() as c:
            if get_setting(c, "cost_sup_fix_v", "") == "2":   # 2: '(NHU-인천항sea)' 도
                return
            n = 0
            for fn, sup in c.execute("SELECT DISTINCT filename, supplier FROM cost_sheets").fetchall():
                fs = cost_file_supplier(fn)
                if fs and fs != sup:
                    c.execute("UPDATE cost_sheets SET supplier = ? WHERE filename = ?", (fs, fn))
                    n += 1
            set_setting(c, "cost_sup_fix_v", "2")
        print(f"[cost] 원가계산서 공급사를 파일 이름으로 바로잡음: {n}개", flush=True)
    except Exception as e:
        print(f"[cost] 공급사 바로잡기 실패: {e}", flush=True)


def settle_kind_fill():
    """한 번: 예전에 올린 정산서·청구서 PDF 의 제목을 읽어 doc_kind 채움 → 청구서로 만든 자동 원가계산서는 목록 볼 때 정리됨."""
    time.sleep(8)
    try:
        with db() as c:
            ids = [r[0] for r in c.execute("SELECT id FROM settlements WHERE doc_kind = ''")]
        for sid in ids:
            f = SETTLE_DIR / f"{sid}.pdf"
            k = settle_pdf_kind(f.read_bytes()) if f.exists() else "?"
            with db() as c:
                c.execute("UPDATE settlements SET doc_kind = ? WHERE id = ?", (k, sid))
            time.sleep(0.02)
        if ids:
            with db() as c:
                n = {k: v for k, v in c.execute("SELECT doc_kind, COUNT(*) FROM settlements GROUP BY doc_kind")}
            print(f"[cost] 정산서·청구서 제목 읽음 {len(ids)}개: {n}", flush=True)
    except Exception as e:
        print(f"[cost] 정산서·청구서 제목 읽기 실패: {e}", flush=True)


def settle_auto_refee():
    """한 번만: 송금전신료 없이 자동 작성된(아직 확인 전) 원가계산서를 8,000원 넣어 다시 계산."""
    time.sleep(5)
    try:
        with db() as c:
            if get_setting(c, "settle_refee_v", "") == "1":
                return
            rows = c.execute("SELECT id, extract FROM settlements WHERE status = 'auto' AND extract != ''").fetchall()
        n = 0
        for x in rows:
            try:
                body = settle_body(json.loads(x["extract"]))
                res = cost_compute(body)
                with db() as c:
                    cost_save(c, body, res, x["id"], status="auto")
                n += 1
            except Exception as e:
                print(f"[cost] 송금전신료 다시 계산 못함 정산서 {x['id']}: {e}", flush=True)
        with db() as c:
            set_setting(c, "settle_refee_v", "1")
        print(f"[cost] 자동 작성 원가계산서 {n}건에 송금전신료 반영", flush=True)
    except Exception as e:
        print(f"[cost] 송금전신료 반영 실패: {e}", flush=True)


def settle_auto_soon():
    threading.Thread(target=lambda: (time.sleep(3), settle_auto_run()), daemon=True).start()


@app.get("/api/costs/known")
def costs_known(user: dict = Depends(upload_user)):
    """이미 올라온(또는 원가계산서가 아니라 못 읽은) 원가계산서 파일 이름 — 사무실 PC 가 새 파일만 올리게."""
    with db() as c:
        # 읽는 방법을 고친 뒤(COST_PARSE_V)에 올라온 것만 '이미 있음' → 그 전 것은 PC 업로드·폴더 올리기 때 한 번 다시 읽음
        since = get_setting(c, "cost_parse_since", "")
        names = {r[0] for r in c.execute("SELECT filename FROM cost_sheets GROUP BY filename HAVING MAX(uploaded_at) >= ?", (since,))}
        names |= set(json.loads(get_setting(c, "cost_bad_files", "{}") or "{}"))
    return [urllib.parse.quote(n) for n in names]


@app.get("/api/settlements/known")
def settlements_known(user: dict = Depends(upload_user)):
    """이미 올라온 정산서 파일 이름 (사무실 PC 가 새 파일만 올리게)."""
    with db() as c:
        return [urllib.parse.quote(r[0]) for r in c.execute("SELECT filename FROM settlements")]


@app.post("/api/settlements/auto")
def settlements_auto(body: dict, user: dict = Depends(admin_user)):
    """자동 작성 켜기/끄기, run=true 면 지금 바로 찾기."""
    with db() as c:
        if "on" in body:
            set_setting(c, "settle_auto", "1" if body["on"] else "0")
    if body.get("run"):
        settle_auto_soon()
    return {"ok": True}


@app.get("/api/settlements")
def settlements_list(user: dict = Depends(current_user)):
    with db() as c:
        if not can_see_cost(c, user):
            raise HTTPException(403, "이익 분석은 관리자만 볼 수 있습니다.")
        rows = _settle_match(c)
        if settle_drop_bills(c, rows):    # 청구서로 만든 원가계산서를 지웠으면 정산서 쪽 짝을 다시 봄
            rows = _settle_match(c)
            settle_auto_soon()
        replaced = settle_use_real(c, rows)
        auto_on = settle_auto_on(c)
    todo = [r for r in rows if not r["cost"] and r["status"] not in ("done", "skip", "auto", "bill") and r["kind"] != "bill"]
    auto = [r for r in rows if r["status"] == "auto"]
    return {"todo": todo, "auto": auto, "total": len(rows), "matched": sum(1 for r in rows if r["cost"] and r["status"] != "auto" and r["kind"] != "bill"),
            "skipped": sum(1 for r in rows if r["status"] == "skip"), "ai": ai_mail.enabled(), "auto_on": auto_on,
            "running": SETTLE_LOCK.locked(), "replaced": replaced, "bills": sum(1 for r in rows if r["kind"] == "bill")}


@app.post("/api/settlements/{sid}/read")
async def settlements_read(sid: int, user: dict = Depends(current_user)):
    """🤖 정산서 PDF 를 AI 로 읽어 원가계산서 입력값 (한 번 읽으면 저장해 둠)."""
    import base64
    with db() as c:
        if not can_see_cost(c, user):
            raise HTTPException(403, "이익 분석은 관리자만 볼 수 있습니다.")
        s = c.execute("SELECT * FROM settlements WHERE id = ?", (sid,)).fetchone()
    if not s:
        raise HTTPException(404, "정산서가 없습니다.")
    if s["extract"]:
        return {**json.loads(s["extract"]), "settle_id": sid}
    if not ai_mail.enabled():
        raise HTTPException(400, "AI 키가 없어 PDF를 읽을 수 없습니다. 서버 /etc/teamhub.env 에 TEAMHUB_ANTHROPIC_API_KEY 를 넣고 재시작하세요.")
    f = SETTLE_DIR / f"{sid}.pdf"
    if not f.exists():
        raise HTTPException(404, "PDF 파일이 서버에 없습니다. 다시 올려 주세요.")
    blocks = [{"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                             "data": base64.b64encode(f.read_bytes()).decode()}}]
    inv = await asyncio.to_thread(settle_invoice_files, s["supplier"], s["doc_date"])   # 운임이 인보이스에만 있을 때
    blocks += [b for b in (_ai_file_block(n, d) for n, d in inv) if b]
    try:
        r = await asyncio.to_thread(ai_mail.extract_costs, blocks)
    except Exception as e:
        with db() as c:
            c.execute("UPDATE settlements SET error = ? WHERE id = ?", (str(e)[:300], sid))
        raise HTTPException(400, f"정산서를 읽지 못했습니다: {e}")
    if inv:
        r["notes"] = (r.get("notes") or "") + f" (같이 읽은 인보이스: {', '.join(n for n, _ in inv)})"
    if not r.get("supplier") and s["supplier"]:
        r["supplier"] = s["supplier"]
    with db() as c:
        c.execute("UPDATE settlements SET extract = ?, error = '', status = CASE status WHEN 'new' THEN 'read' ELSE status END"
                  " WHERE id = ?", (json.dumps(r, ensure_ascii=False), sid))
    return {**r, "settle_id": sid}


@app.post("/api/settlements/{sid}/reread")
async def settlements_reread(sid: int, user: dict = Depends(current_user)):
    """🔄 정산서(+같은 건 인보이스)를 AI 로 다시 읽음 — 자동 작성된(확인 전) 원가계산서면 다시 계산해 저장."""
    with db() as c:
        if not can_see_cost(c, user):
            raise HTTPException(403, "이익 분석은 관리자만 볼 수 있습니다.")
        s = c.execute("SELECT status FROM settlements WHERE id = ?", (sid,)).fetchone()
        if not s:
            raise HTTPException(404, "정산서가 없습니다.")
        c.execute("UPDATE settlements SET extract = '' WHERE id = ?", (sid,))
    if not ai_mail.enabled():
        raise HTTPException(400, "AI 키가 없어 PDF를 읽을 수 없습니다.")
    try:
        def run():
            with AI_LOCK:
                return _settle_extract(sid)
        r = await asyncio.to_thread(run)
    except Exception as e:
        raise HTTPException(400, f"정산서를 읽지 못했습니다: {e}")
    if s["status"] == "auto":
        body = settle_body(r)
        with db() as c:
            cost_save(c, body, cost_compute(body), sid, status="auto")
    return {**r, "settle_id": sid}


@app.post("/api/settlements/{sid}/skip")
def settlements_skip(sid: int, body: dict, user: dict = Depends(current_user)):
    """원가계산서가 필요 없는 정산서(샘플·반송 등) 표시 / 되돌리기."""
    with db() as c:
        if not can_see_cost(c, user):
            raise HTTPException(403, "이익 분석은 관리자만 볼 수 있습니다.")
        c.execute("UPDATE settlements SET status = ? WHERE id = ?", ("skip" if body.get("skip", True) else "new", sid))
    return {"ok": True}


@app.get("/api/settlements/{sid}/pdf")
def settlements_pdf(sid: int, user: dict = Depends(current_user)):
    f = SETTLE_DIR / f"{sid}.pdf"
    if not f.exists():
        raise HTTPException(404, "PDF 파일이 없습니다.")
    return Response(content=f.read_bytes(), media_type="application/pdf")


# ---- 📒 수입관리대장: 회사 엑셀(월별 시트)에 TeamHub 정보로 빈 줄 채우기
#   통관일·B/L ← 입고예정(UNI-PASS) / 세관·공급가액·부가세·외화 ← 정산서 PDF(AI) / 송금일·환율 ← 확인한 원가계산서
IMPORT_TPL = Path(os.getenv("TEAMHUB_LEDGER_TPL_DIR", str(Path(DB_PATH).parent / "ledger_tpl"))) / "import_ledger.xlsx"
COURIER_ABBR = {"FedEx": "FDX", "UPS": "UPS", "DHL": "DHL", "TNT": "TNT", "EMS": "EMS", "SF Express": "SF", "Aramex": "ARAMEX"}


def _d(v: str):
    try:
        return datetime.strptime(str(v or "")[:10], "%Y-%m-%d")
    except ValueError:
        return None


def _inv_key(v) -> str:
    """인보이스 번호 비교용 (엑셀은 숫자로 바뀌어 있기도: 0000130101 → 130101)."""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return re.sub(r"[^0-9a-z]", "", str(v or "").lower()).lstrip("0")


def _sup_key(v) -> str:
    return re.sub(r"[^a-z가-힣]", "", str(v or "").lower())[:4]


_SUP_STOP = set("""co ltd inc corp corporation company limited chemical chemicals chem industrial industries industry trading trade
essence essences essential perfumery perfumes perfume flavor flavors flavour flavours fragrance fragrances aroma aromas aromatic
international intl group technology technologies tech bio biotech biotechnology sa ag gmbh srl spa sas bv llc import export science
sciences new material materials fine products product the and of natural naturals oils oil""".split())
_SUP_PLACES = set("""nanjing zhengzhou shandong fuzhou beijing shanghai jiangsu zhejiang jiaxing guangzhou shenzhen hangzhou tianjin
qingdao xiamen wuhan anhui hubei hebei henan fujian guangdong jiangxi hunan sichuan chengdu suzhou wuxi ningbo yantai weifang dalian
changzhou taizhou jinan xian kunshan hong kong china japan korea india france spain germany usa switzerland italy uk""".split())


def _sup_core(v) -> str:
    """비교용 거래처 핵심 이름: 'Nanjing Crecle Co., Ltd' → 'crecle', 'J&H CHEMICAL' → 'jh'."""
    toks = re.findall(r"[a-z가-힣]+", str(v or "").lower().replace("&", "").replace("'", ""))
    core = [t for t in toks if t not in _SUP_STOP and t not in _SUP_PLACES]
    return "".join(core or toks)


@functools.lru_cache(maxsize=300000)
def _sup_same(a, b) -> bool:
    """같은 거래처인지 (Crecle = Nanjing Crecle, Jhchem = Jhechem = J&H CHEMICAL, Fuzhou Farwell = Farwell)."""
    import difflib
    if not a or not b:
        return False
    import unicodedata
    a, b = unicodedata.normalize("NFC", str(a)), unicodedata.normalize("NFC", str(b))
    la, lb = re.sub(r"[^a-z가-힣]", "", str(a).lower()), re.sub(r"[^a-z가-힣]", "", str(b).lower())
    ca, cb = _sup_core(a), _sup_core(b)
    for x, y in ((la, lb), (ca, cb), (ca, lb), (la, cb)):
        if len(x) >= 2 and len(y) >= 2 and (x == y or (min(len(x), len(y)) >= 4 and (x in y or y in x))):
            return True
    return min(len(ca), len(cb)) >= 4 and difflib.SequenceMatcher(None, ca, cb).ratio() >= 0.8


def _sup_display(v: str) -> str:
    """새 줄 거래처 이름: 앞에 붙은 지명은 뺌 ('Shanghai Rosatti' → 'Rosatti')."""
    parts = str(v or "").split()
    while len(parts) > 1 and parts[0].lower().strip(",.") in _SUP_PLACES:
        parts = parts[1:]
    return " ".join(parts)


_DNO_RE = re.compile(r"\d{5}-?\d{2}-?\d{6}[A-Z]")


def _imp_months(a: str, b: str) -> list:
    """'2026-08' ~ '2026-09' → 그 사이 달들 (최대 12개월)."""
    ok = lambda m: m if re.match(r"^\d{4}-\d{2}$", m or "") else ""
    a, b = ok(a) or datetime.now().strftime("%Y-%m"), ok(b)
    b = b or a
    if b < a:
        a, b = b, a
    out, y, m = [], int(a[:4]), int(a[5:])
    while f"{y}-{m:02d}" <= b and len(out) < 12:
        out.append(f"{y}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _cost_groups(c) -> dict:
    """원가계산서 파일별 요약. 자동 작성(송금환율 확인 전)이 아닌 것은 송금일·환율 확정으로 봄."""
    auto = {r[0] for r in c.execute("SELECT cost_filename FROM settlements WHERE status = 'auto' AND cost_filename != ''")}
    out = {}
    for r in c.execute("SELECT filename, MAX(company) AS company, MAX(supplier) AS supplier, MAX(remit_date) AS remit_date,"
                       " MAX(customs_date) AS customs_date, MAX(rate) AS rate, MAX(invoice) AS invoice,"
                       " SUM(qty * COALESCE(unit_fx, 0)) AS fx FROM cost_sheets GROUP BY filename"):
        out[r["filename"]] = {**dict(r), "confirmed": r["filename"] not in auto}
    return out


def _imp_rate(rate, currency: str = ""):
    """엔화는 대장에 100엔 기준 환율로 적음 (원가계산서는 1엔 기준)."""
    if not rate:
        return None
    return round(rate * 100, 2) if (currency or "").upper() == "JPY" or rate < 50 else rate


def import_ledger_rows(c, ym: str) -> list:
    """그 달(통관 신고일 기준) 수입이 끝난 건 — 수입신고필증 내용이 있는 정산서·서류 PDF 로만 새 줄을 만들고,
    원가계산서·송금증·인보이스는 이미 있는 줄의 빈 칸만 채움 (new_ok). 인바운딩·입고예정은 쓰지 않음. 켐코스 수입 건은 뺌."""
    out, seen, used = [], set(), set()
    nb = lambda x: mailin.norm_bl(x or "")
    costs = _cost_groups(c)
    for s in _settle_match(c):
        if s["status"] == "skip":
            continue
        x = c.execute("SELECT extract FROM settlements WHERE id = ?", (s["id"],)).fetchone()["extract"]
        r = json.loads(x) if x else {}
        cost = costs.get((s["cost"] or {}).get("filename") or "")
        if not r and not cost:
            continue
        cd = r.get("decl_date") or r.get("customs_date") or (cost or {}).get("customs_date") or ""
        if cd[:7] != ym:
            continue
        if cost:
            used.add(cost["filename"])
        if "켐코스" in (r.get("importer") or "").replace(" ", "") or (cost or {}).get("company") == "켐코스":
            continue
        ok = cost and cost["confirmed"] and cost["remit_date"]
        remit = cost["remit_date"] if ok else ""
        fx = r.get("pay_amount_fx") or sum((i.get("qty") or 0) * (i.get("unit_fx") or 0) for i in r.get("items") or []) \
            or (cost or {}).get("fx")
        courier = r.get("mode") == "Courier"
        out.append({"src": "정산서" if r else "원가계산서", "supplier": r.get("supplier") or (cost or {}).get("supplier") or s["supplier"],
                    "bl": (r.get("bl_no") or "").strip(), "invoice": r.get("invoice") or (cost or {}).get("invoice") or "",
                    "invoice_date": r.get("invoice_date") or "", "fx": round(fx, 2) if fx else None, "currency": r.get("currency") or "",
                    "remit_date": remit, "rate": _imp_rate(cost["rate"], r.get("currency")) if ok else None,
                    "kind": ("사전" if remit <= cd else "사후") if remit else "", "decl_date": cd,
                    "office": r.get("customs_office") or "", "tax_base": r.get("tax_base") or None, "vat": r.get("import_vat") or None,
                    "settle": "" if courier else "O", "new_ok": bool(r.get("decl_date") or r.get("tax_base")),
                    "decl_no": r.get("decl_no") or "",
                    "jpy": (r.get("currency") or "").upper() == "JPY" or bool(cost and cost["rate"] and cost["rate"] < 50)})
        if r.get("bl_no"):
            seen.add(nb(r["bl_no"]))
    dup = set()
    for f, cost in costs.items():   # 정산서 없이 원가계산서만 있는 건 (통관일이 있으니 수입 끝난 건)
        if f in used or (cost["customs_date"] or "")[:7] != ym or cost["company"] == "켐코스":
            continue
        cost["invoice"] = (cost["invoice"] or "").strip(" ,.;/") if re.search(r"[0-9A-Za-z]", cost["invoice"] or "") else ""
        k = (_sup_core(cost["supplier"]), cost["customs_date"], _inv_key(cost["invoice"]), round(cost["fx"] or 0, 2))
        if k in dup:   # 같은 원가계산서가 다른 이름으로 또 있는 경우
            continue
        dup.add(k)
        ok = cost["confirmed"] and cost["remit_date"]
        cd = cost["customs_date"]
        out.append({"src": "원가계산서", "supplier": cost["supplier"], "bl": "", "invoice": cost["invoice"] or "", "invoice_date": "",
                    "fx": round(cost["fx"], 2) if cost["fx"] else None, "currency": "", "remit_date": cost["remit_date"] if ok else "",
                    "rate": _imp_rate(cost["rate"]) if ok else None,
                    "kind": ("사전" if cost["remit_date"] <= cd else "사후") if ok else "", "decl_date": cd, "office": "",
                    "tax_base": None, "vat": None, "settle": "", "new_ok": bool(cd), "jpy": bool(cost["rate"] and cost["rate"] < 50)})
    for i, x in enumerate(out):
        x["seq"] = i
    for x in list(out):
        nos = [n.strip() for n in re.split(r"\s*[,;/]\s*", x["invoice"] or "") if _inv_key(n)]
        if len(nos) > 1 and not x.get("cont"):
            x["invoice"], x["fx_total"] = nos[0], True   # 인보이스별 금액을 모르면 첫 줄 외화는 합계
            for n in nos[1:]:
                out.append(_imp_cont(x, {"no": n, "date": "", "fx": None, "remit_date": "", "rate": None},
                                     {"currency": x.get("currency"), "remit_generic": True}, x.get("jpy")))
    impdoc_merge(c, ym, out)
    # 이어지는 줄(같은 필증의 두 번째 인보이스)은 첫 줄 바로 아래에
    out.sort(key=lambda x: (x["decl_date"], (x.get("grp") or x["supplier"] or "").lower(), x.get("seq", 0)))
    return out


def _imp_sheet(wb, ym: str):
    """그 달 시트 (없으면 앞 달 시트를 복사해 입력 칸을 비움)."""
    name = f"{int(ym[5:7]):02d}월"
    if name not in wb.sheetnames:
        months = [n for n in wb.sheetnames if re.match(r"^\d{2}월$", n)]
        prev = sorted([n for n in months if n < name]) or months
        if not prev:
            raise HTTPException(400, "양식에 'MM월' 시트가 없습니다.")
        ws = wb.copy_worksheet(wb[prev[-1]])
        ws.title = name
        wb.move_sheet(ws, offset=wb.sheetnames.index(prev[-1]) - wb.sheetnames.index(name) + 1)
        hdr = next(r for r in range(1, 15) if str(ws.cell(row=r, column=1).value or "").strip() == "NO")
        for r in range(hdr + 1, ws.max_row + 1):
            if str(ws.cell(row=r, column=1).value or "").strip() == "Total":
                break
            for col in (2, 3, 4, 5, 6, 7, 8, 10, 11, 12, 13, 14, 15, 17, 19):
                ws.cell(row=r, column=col).value = None
        ws.cell(row=1, column=1).value = re.sub(r"\d{4}년\s*\d{1,2}월", f"{ym[:4]}년 {ym[5:7]}월", str(ws.cell(row=1, column=1).value or "")) \
            or f"{ym[:4]}년 {ym[5:7]}월 수입관리대장"
    return wb[name]


def _imp_bounds(ws) -> tuple:
    hdr = next((r for r in range(1, 15) if str(ws.cell(row=r, column=1).value or "").strip() == "NO"), 3)
    total = next((r for r in range(hdr + 1, ws.max_row + 1) if str(ws.cell(row=r, column=1).value or "").strip() == "Total"),
                 ws.max_row + 1)
    return hdr, total


def _fmt_cur(fmt: str) -> str:
    """엑셀 숫자 서식 안의 통화 (예: '[$CHF] #,##0.00' → CHF, '"$"#,##0' → USD)."""
    f = re.sub(r"\[\$-[0-9A-Fa-f]+\]", "", str(fmt or ""))   # [$-412] 같은 지역 표시는 통화 아님
    m = re.search(r"\[\$([A-Z]{3})", f) or re.search(r"\b(USD|EUR|CHF|JPY|GBP|CNY|SGD|AUD|CAD|HKD)\b", f)
    if m:
        return m.group(1)
    for sym, c in (("€", "EUR"), ("£", "GBP"), ("¥", "JPY"), ("$", "USD")):
        if sym in f:
            return c
    return ""


def import_ledger_fill(data: bytes, by_month: dict) -> tuple:
    """양식 엑셀의 그 달 시트들에 채움. 이미 있는 줄(어느 달 시트든 B/L·인보이스 번호·거래처+통관일이 같은 줄)은 빈 칸만 채우고,
    없으면 그 달 시트 빈 줄에 새로 씀. 수식 칸·직접 적은 값은 그대로."""
    import io
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data))
    for ym in by_month:
        _imp_sheet(wb, ym)
    nb = lambda x: mailin.norm_bl(str(x or "")) if x not in (None, "") else ""
    by_bl, by_inv, by_sd, by_fx, fx_at = {}, {}, [], [], {}
    num = lambda v: float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
    by_dno, by_tax, names, info = {}, [], [], {}
    for n in wb.sheetnames:
        if not re.match(r"^\d{2}월$", n):
            continue
        ws = wb[n]
        hdr, total = _imp_bounds(ws)
        sup, d = "", None
        for r in range(hdr + 1, total):
            v = lambda k: ws.cell(row=r, column=k).value
            if v(5):   # 이어지는 줄(분할 인보이스)은 위 줄 거래처·통관일
                sup, d = str(v(5)), None
                names.append(sup)
            d = v(10) if isinstance(v(10), datetime) else d
            if nb(v(11)):
                by_bl.setdefault(nb(v(11)), (ws, r))
            for k in range(1, 20):   # 수입신고번호를 B/L 칸 등 어디에 적었어도
                for m in _DNO_RE.findall(str(v(k) or "")):
                    by_dno.setdefault(m.replace("-", ""), (ws, r))
            for k in _invs(v(4)) | ({_inv_key(v(4))} if _inv_key(v(4)) else set()):   # 한 칸에 인보이스 여러 개도
                by_inv.setdefault(k, (ws, r))
            if v(5) and d:
                by_sd.append((sup, d, ws, r))
            if sup and num(v(7)):   # 거래처 + 외화 금액 (이어지는 줄은 위 줄 거래처)
                by_fx.append((sup, num(v(7)), d, ws, r))
            if num(v(14)) or num(v(15)):   # 공급가액·부가세 (원 단위까지 같으면 같은 건)
                by_tax.append((round(num(v(14)) or 0), round(num(v(15)) or 0), d, ws, r))
            fx_at[(ws.title, r)] = num(v(7))
            k11 = str(v(11) or "")
            info[(ws.title, r)] = {"sup": str(v(5) or ""), "d": d, "fx": num(v(7)), "bl": "" if _DNO_RE.search(k11) else nb(k11),
                                   "dnos": {m.replace("-", "") for k in range(1, 20) for m in _DNO_RE.findall(str(v(k) or ""))},
                                   "tb": round(num(v(14)) or 0), "tv": round(num(v(15)) or 0),
                                   "invs": _invs(v(4)) | ({_inv_key(v(4))} if _inv_key(v(4)) else set())}
    # 외화 칸 서식: 양식 빈 줄에 남아 있는 다른 통화 서식(예: CHF) 대신 그 건의 통화로.
    # 이미 적어 둔 줄에서 통화별 서식을 배워서 같은 모양으로 씀 (없으면 [$USD] #,##0.00 처럼)
    cur_fmt = {}
    for n in wb.sheetnames:
        if re.match(r"^\d{2}월$", n):
            for row in wb[n].iter_rows(min_col=7, max_col=7):
                cell = row[0]
                if num(cell.value):
                    m = _fmt_cur(cell.number_format)
                    if m:
                        cur_fmt.setdefault(m, cell.number_format)

    def set_fx_fmt(cell, cur):
        cur = (cur or "").upper().strip()
        cur = {"US$": "USD", "$": "USD", "€": "EUR", "¥": "JPY", "£": "GBP", "RMB": "CNY"}.get(cur, cur)
        if cur in ("", "KRW"):   # 통화를 모르면 통화 표시 없이 숫자만
            cell.number_format = "#,##0.00" if _fmt_cur(cell.number_format) else cell.number_format
        else:
            cell.number_format = cur_fmt.get(cur) or f'[${cur}] #,##0.00'

    res, used = {}, set()
    for ym, rows in by_month.items():
        ws = _imp_sheet(wb, ym)
        hdr, total = _imp_bounds(ws)
        free = [r for r in range(hdr + 1, total) if not any(ws.cell(row=r, column=k).value for k in (2, 3, 4, 5, 7, 10, 11))]
        added = filled = 0
        no_room = []
        for x in rows:
            d, sname = _d(x["decl_date"]), (x.get("grp") or x["supplier"] or "")
            tb, tv = round(x["tax_base"] or 0), round(x["vat"] or 0)
            dno = (x.get("decl_no") or "").replace("-", "")
            xbl = nb(x["bl"]) if x["bl"] and not _DNO_RE.fullmatch(x["bl"]) else ""
            xinv = _invs(x["invoice"]) | ({_inv_key(x["invoice"])} if _inv_key(x["invoice"]) else set())
            fx_eq = lambda a_, b_: abs(a_ - b_) <= max(1, max(a_, b_) * 0.005)

            def differs(key):
                """이미 적은 줄과 다른 건이라는 근거 — 둘 다 값이 있는데 다르면 다른 수입 건."""
                i = info.get(key) or {}
                return ((sname and i.get("sup") and not _sup_same(i["sup"], sname))
                        or (xbl and i.get("bl") and xbl != i["bl"])
                        or (dno and i.get("dnos") and dno not in i["dnos"])
                        or (tb > 10000 and i.get("tb", 0) > 10000 and abs(tb - i["tb"]) > 1)
                        or (tv > 1000 and i.get("tv", 0) > 1000 and abs(tv - i["tv"]) > 1)
                        or (xinv and i.get("invs") and not (xinv & i["invs"]))
                        or (x["fx"] and i.get("fx") and not fx_eq(x["fx"], i["fx"]))
                        or (d and i.get("d") and abs((i["d"] - d).days) > 60))

            ok = lambda w, r: (w.title, r) not in used and not differs((w.title, r))
            hit, why = None, ""
            if xbl and by_bl.get(xbl):
                hit, why = by_bl[xbl], "B/L 같음"
            if not hit and dno and by_dno.get(dno):
                hit, why = by_dno[dno], "신고번호 같음"
            if not hit and x["bl"] and _DNO_RE.fullmatch(x["bl"]) and by_dno.get(x["bl"].replace("-", "")):
                hit, why = by_dno[x["bl"].replace("-", "")], "신고번호 같음"
            for k in xinv if not hit else ():
                h = by_inv.get(k)
                if h and ok(*h):
                    hit, why = h, "인보이스 번호 같음"
                    break
            if not hit and (tb > 10000 or tv > 1000):   # 공급가액이나 부가세가 원 단위까지 같고 통관일이 가까우면 같은 건
                hit = next(((w, r) for b_, v_, dd, w, r in by_tax if ((tb > 10000 and b_ == tb) or (tv > 1000 and v_ == tv))
                            and (not d or not dd or abs((dd - d).days) <= 15) and ok(w, r)), None)
                why = "공급가액·부가세 같음" if hit else ""
            if not hit and sname and x["fx"]:   # 같은 거래처 · 같은 외화 금액 · 통관일 15일 안
                hit = next(((w, r) for s_, f, dd, w, r in by_fx if _sup_same(s_, sname) and fx_eq(f, x["fx"])
                            and (not d or not dd or abs((dd - d).days) <= 15) and ok(w, r)), None)
                why = "거래처·외화 같음" if hit else ""
            if not hit and sname and not x.get("cont"):   # 같은 거래처 · 통관일 ±7일 (다른 건이라는 근거가 없을 때만)
                hit = next(((w, r) for s_, dd, w, r in by_sd if _sup_same(s_, sname) and d and abs((dd - d).days) <= 7 and ok(w, r)), None)
                why = "거래처·통관일 가까움" if hit else ""
            near = None
            if not hit and sname and d:   # 새로 넣지만 같은 거래처 줄이 가까이 있으면 확인하라고 표시
                near = next((dd for s_, dd, w, r in by_sd if _sup_same(s_, sname) and abs((dd - d).days) <= 20), None)
            if not hit and x["supplier"]:   # 새 줄의 거래처 이름은 대장에 쓰던 이름으로 (Nanjing Crecle → Crecle)
                x["supplier"] = next((nm for nm in names if _sup_same(nm, x["supplier"])), None) or _sup_display(x["supplier"])
            vals = {2: x["kind"] or None, 3: _d(x["invoice_date"]), 4: x["invoice"] or None, 5: x["supplier"] or None,
                    6: _d(x["remit_date"]), 7: x["fx"] or None, 8: x["rate"], 10: _d(x["decl_date"]), 11: x["bl"] or None,
                    12: _d(x.get("tax_date") or x["decl_date"]) if x["tax_base"] else None, 13: x["office"] or None, 14: x["tax_base"], 15: x["vat"],
                    19: x["settle"] or None}
            if hit:
                w, r = hit
                used.add((w.title, r))
                n = 0
                for col, v in vals.items():
                    if col == 2 and not x["remit_date"]:
                        continue
                    if v not in (None, "") and w.cell(row=r, column=col).value in (None, ""):
                        w.cell(row=r, column=col).value = v
                        n += 1
                        if col == 7:
                            set_fx_fmt(w.cell(row=r, column=7), x.get("currency"))
                        if col == 8 and x["jpy"] and str(w.cell(row=r, column=9).value or "").replace("SUM(G%d)" % r, "G%d" % r) == f"=G{r}*H{r}":
                            w.cell(row=r, column=9).value = f"=G{r}*H{r}/100"   # 엔화는 100엔 기준 환율
                filled += bool(n)
                x["status"] = ("채움" if n else "그대로") + f" ({w.title} {r}행 · {why})"
                continue
            if not x.get("new_ok", True):   # 필증이 아직 없는 건 (송금·인보이스·원가계산서만) → 새 줄은 만들지 않음
                x["status"] = "필증 없음 — 안 넣음"
                continue
            if not free:
                no_room.append(x["bl"] or x["invoice"] or x["supplier"])
                x["status"] = "자리 없음"
                continue
            r = free.pop(0)
            used.add((ws.title, r))
            for col, v in vals.items():
                if v not in (None, ""):
                    ws.cell(row=r, column=col).value = v
            if x["fx"]:
                set_fx_fmt(ws.cell(row=r, column=7), x.get("currency") or ("JPY" if x["jpy"] else ""))
            if x["jpy"]:   # 엔화는 100엔 기준 환율
                ws.cell(row=r, column=9).value = f"=G{r}*H{r}/100"
            added += 1
            x["status"] = "새로" + (" (통관 전 사전 송금)" if not x["decl_date"] else "") \
                + (f" — 같은 거래처 {near.month}/{near.day} 줄 있음, 확인" if near else "")
        res[ym] = {"added": added, "filled": filled, "no_room": no_room, "sheet": ws.title}
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue(), res


# ---- 📎 수입 서류 PDF (인보이스 · 송금증 · 수입신고필증 · 수입세금계산서 · 정산서) → AI 로 읽어 수입관리대장 줄로
IMP_DOC_DIR = Path(os.getenv("TEAMHUB_IMP_DOC_DIR", str(Path(DB_PATH).parent / "imp_docs")))
IMPDOC_LOCK = threading.Lock()
IMPDOC_KIND = {"invoice": "인보이스", "remittance": "송금증", "import_declaration": "수입신고필증", "tax_invoice": "수입세금계산서",
               "settlement": "정산서", "other": "기타"}


def impdoc_read_run():
    """아직 안 읽은 서류를 AI 로 읽어 둠."""
    import base64
    import mimetypes
    if not IMPDOC_LOCK.acquire(blocking=False):
        return
    try:
        while True:
            with db() as c:
                d = c.execute("SELECT id, filename FROM imp_docs WHERE status = 'new' ORDER BY id LIMIT 1").fetchone()
            if not d:
                break
            if not impdoc_needs_ai(d["filename"]):        # 이미 올라온 사진·오래된 건도 AI 안 씀
                with db() as c:
                    c.execute("UPDATE imp_docs SET status = 'skip' WHERE id = ?", (d["id"],))
                continue
            f = IMP_DOC_DIR / str(d["id"])
            try:
                mt = (mimetypes.guess_type(d["filename"].lower())[0] or "application/pdf") if f.exists() else ""
                if not mt:
                    raise RuntimeError("서버에 파일이 없습니다 (다시 올려 주세요)")
                raw = f.read_bytes()
                if mt == "application/pdf":
                    raw = pdf_for_ai(raw)
                if len(raw) > 22 * 1024 * 1024:
                    raise RuntimeError("file too large for AI")
                data = base64.b64encode(raw).decode()
                block = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": data}} \
                    if mt == "application/pdf" else {"type": "image", "source": {"type": "base64", "media_type": mt, "data": data}}
                for attempt in range(4):   # AI 사용량 한도·서버 바쁨·시간 초과는 기다렸다 다시
                    try:
                        with AI_LOCK:   # 폴더 이름(거래처·B/L 등)도 힌트로
                            r = ai_mail.extract_import_doc([block, {"type": "text", "text": f"파일 위치: {d['filename']}"}])
                        break
                    except Exception as e:
                        if attempt == 3 or not re.search(r"rate_limit|overloaded|Error code: (429|5\d\d)|timeout|timed out|connection", str(e), re.I):
                            raise
                        time.sleep(20 * (attempt + 1))
                with db() as c:
                    c.execute("UPDATE imp_docs SET status = 'read', extract = ?, error = '' WHERE id = ?",
                              (json.dumps(r, ensure_ascii=False), d["id"]))
            except Exception as e:
                with db() as c:
                    c.execute("UPDATE imp_docs SET status = 'error', error = ? WHERE id = ?", (str(e)[:300], d["id"]))
    finally:
        IMPDOC_LOCK.release()


def pdf_for_ai(raw: bytes, max_pages: int = 20) -> bytes:
    """AI 가 못 읽는 PDF 손보기: 암호(열람 암호 없음) 풀기, 깨진 구조 다시 쓰기, 너무 길면 앞 20쪽만."""
    import io
    try:
        from pypdf import PdfReader, PdfWriter
        rd = PdfReader(io.BytesIO(raw), strict=False)
        enc = rd.is_encrypted
        if enc:
            rd.decrypt("")
        if not enc and len(rd.pages) <= max_pages and len(raw) <= 15 * 1024 * 1024:
            return raw
        w = PdfWriter()
        for pg in rd.pages[:max_pages]:
            w.add_page(pg)
        buf = io.BytesIO()
        w.write(buf)
        return buf.getvalue()
    except Exception:
        return raw


IMPDOC_ERR = ((r"credit balance|billing", "AI 크레딧 부족 — Anthropic 결제 확인"),
              (r"authentication_error|invalid x-api-key|Error code: 401", "AI 키가 맞지 않음"),
              (r"rate_limit|Error code: 429", "AI 사용량 한도 — 잠시 뒤 다시 읽기"),
              (r"overloaded|Error code: 5\d\d", "AI 서버가 바쁨 — 잠시 뒤 다시 읽기"),
              (r"too large|request_too_large|Error code: 413", "파일이 너무 큼"), (r"maximum of \d+ (pdf )?pages|\bpages?\b.*(limit|exceed)", "쪽수가 너무 많음"),
              (r"password|encrypt", "암호가 걸린 PDF"), (r"could not process|invalid pdf|pdf", "PDF가 손상됐거나 스캔 형식이 이상함"),
              (r"image", "사진 형식을 읽을 수 없음"), (r"timeout|timed out|connection", "AI 연결 시간 초과 — 다시 읽기"),
              (r"서버에 파일이 없", "서버에 파일 없음 — 다시 올리기"), (r"refus|거절", "AI가 이 서류 처리를 거절함"))


def impdoc_err_text(e: str) -> str:
    return next((t for pat, t in IMPDOC_ERR if re.search(pat, e or "", re.I)), "읽기 실패")


def _invs(v) -> set:
    return {k for k in (_inv_key(x) for x in re.split(r"[,/;\s]+", str(v or ""))) if len(k) >= 3}


def impdoc_records(c) -> list:
    """읽은 서류들을 수입 건 단위로 묶음 — B/L · 인보이스 번호 · 신고번호가 같으면 한 건, 송금증은 인보이스 번호나 거래처+외화 금액으로."""
    nb = lambda x: mailin.norm_bl(x or "") if x else ""
    docs = []
    for d in c.execute("SELECT id, filename, extract FROM imp_docs WHERE status = 'read'"):
        r = json.loads(d["extract"] or "{}")
        if "켐코스" in (r.get("importer") or "").replace(" ", ""):
            continue
        docs.append((d["id"], d["filename"], r))
    order = {"import_declaration": 0, "tax_invoice": 1, "settlement": 2, "invoice": 3, "remittance": 4, "other": 5}
    docs.sort(key=lambda x: order.get(x[2].get("doc_type"), 9))
    recs = []
    for did, fname, r in docs:
        bl, invs, dno = nb(r.get("bl_no")), _invs(r.get("invoice_no")), (r.get("decl_no") or "").replace("-", "")
        fx = r.get("amount_fx") or 0
        hit = next((x for x in recs if (bl and bl in x["bls"]) or (invs & x["invs"]) or (dno and dno == x["dno"])), None)
        if not hit and r.get("doc_type") == "remittance" and fx:
            hit = next((x for x in recs if _sup_same(x["supplier"], r.get("supplier")) and x["fx"]
                        and abs(x["fx"] - fx) <= max(1, x["fx"] * 0.01) and not x["remit_date"]), None)
        if not hit:
            hit = {"bls": set(), "invs": set(), "dno": "", "supplier": "", "bl": "", "invoice": "", "invoice_date": "", "fx": None,
                   "currency": "", "remit_date": "", "rate": None, "decl_date": "", "office": "", "tax_base": None, "vat": None,
                   "tax_date": "", "docs": [], "settle": False, "inv_list": {}}
            recs.append(hit)
        if bl:
            hit["bls"].add(bl)
        hit["invs"] |= invs
        hit["dno"] = hit["dno"] or dno
        put = lambda k, v: hit.__setitem__(k, hit[k] or v or hit[k])
        put("supplier", r.get("supplier"))
        put("bl", (r.get("bl_no") or "").strip())
        put("invoice", r.get("invoice_no"))
        put("invoice_date", r.get("invoice_date"))
        put("currency", r.get("currency"))
        if r.get("doc_type") in ("invoice", "import_declaration", "remittance"):
            put("fx", fx)
        if r.get("doc_type") == "remittance":
            put("remit_date", r.get("remit_date"))
            put("rate", r.get("remit_rate"))
        put("decl_date", r.get("decl_date"))
        put("office", r.get("customs_office"))
        put("tax_base", r.get("tax_base"))
        put("vat", r.get("import_vat"))
        put("tax_date", r.get("tax_date"))
        hit["settle"] = hit["settle"] or r.get("doc_type") == "settlement"
        # 인보이스별: 번호·날짜·외화·송금 (필증 하나에 인보이스가 여러 개인 건을 인보이스마다 한 줄로 적기 위해)
        nos = [x.strip() for x in re.split(r"[,;/]+", str(r.get("invoice_no") or "")) if _inv_key(x)]
        for no in nos:
            e = hit["inv_list"].setdefault(_inv_key(no), {"no": no, "date": "", "fx": None, "remit_date": "", "rate": None})
            if r.get("doc_type") == "invoice":
                e["date"] = e["date"] or r.get("invoice_date") or ""
                if len(nos) == 1:
                    e["fx"] = e["fx"] or fx or None
        if r.get("doc_type") == "remittance" and not nos:   # 인보이스 번호 없는 송금증 → 그 건 전체
            hit["remit_generic"] = True
        for no in nos:
            e = hit["inv_list"][_inv_key(no)]
            if r.get("doc_type") == "remittance" and len(nos) == 1:
                e["remit_date"] = e["remit_date"] or r.get("remit_date") or ""
                e["rate"] = e["rate"] or r.get("remit_rate") or None
        hit["docs"].append({"id": did, "kind": IMPDOC_KIND.get(r.get("doc_type"), "기타"), "file": fname})
    return recs


def _imp_cont(main: dict, e: dict, r: dict, jpy: bool) -> dict:
    """같은 필증의 두 번째 이후 인보이스 줄: 인보이스 날짜·번호·외화·송금·통관일만 (거래처·B/L·세관·금액은 첫 줄에만 — 대장 양식대로)."""
    cd = main["decl_date"]
    generic = r.get("remit_generic")   # 인보이스를 안 적은 송금증만 모든 인보이스 줄에
    remit = e["remit_date"] or (main.get("remit_date") if generic else "") or ""
    return {"src": main["src"], "supplier": "", "grp": main["supplier"], "seq": main.get("seq", 0) + 0.5, "cont": True,
            "bl": "", "invoice": e["no"], "invoice_date": e["date"], "fx": e["fx"], "currency": r.get("currency") or "",
            "remit_date": remit, "rate": _imp_rate(e["rate"], r.get("currency")) or (main.get("rate") if generic else None),
            "kind": ("사전" if remit <= cd else "사후") if remit and cd else "", "decl_date": cd, "office": "", "tax_base": None,
            "vat": None, "tax_date": "", "settle": "", "jpy": jpy, "new_ok": main.get("new_ok", True)}


def impdoc_merge(c, ym: str, out: list):
    """그 달(신고일, 없으면 송금일·인보이스 날짜) 서류 건을 정산서·원가계산서 줄에 합치거나 새 줄로."""
    nb = lambda x: mailin.norm_bl(x or "") if x else ""
    for r in impdoc_records(c):
        month = (r["decl_date"] or r["tax_date"] or r["remit_date"] or r["invoice_date"] or "")[:7]
        hit = next((x for x in out if (x["bl"] and nb(x["bl"]) in r["bls"]) or (_invs(x["invoice"]) & r["invs"])), None)
        if not hit and r["decl_date"]:
            d = _d(r["decl_date"])
            def other(x):   # 둘 다 값이 있는데 다르면 다른 수입 건 (같은 거래처 · 같은 주에 두 건 들어온 경우)
                return ((x["bl"] and r["bl"] and nb(x["bl"]) not in r["bls"])
                        or (x.get("decl_no") and r["dno"] and x["decl_no"].replace("-", "") != r["dno"])
                        or (x["fx"] and r["fx"] and abs(x["fx"] - r["fx"]) > max(1, max(x["fx"], r["fx"]) * 0.005))
                        or (x["tax_base"] and r["tax_base"] and abs(x["tax_base"] - r["tax_base"]) > 1))
            hit = next((x for x in out if _sup_same(x["supplier"], r["supplier"]) and _d(x["decl_date"])
                        and abs((_d(x["decl_date"]) - d).days) <= 3 and not other(x)), None)
        if not hit and month != ym:
            continue
        rate = _imp_rate(r["rate"], r["currency"])
        jpy = (r["currency"] or "").upper() == "JPY" or bool(r["rate"] and r["rate"] < 50)
        files = ", ".join(f"{x['kind']}" for x in r["docs"])
        if hit:
            for k, v in (("supplier", r["supplier"]), ("bl", r["bl"]), ("invoice", r["invoice"]), ("invoice_date", r["invoice_date"]),
                         ("fx", r["fx"]), ("remit_date", r["remit_date"]), ("rate", rate), ("decl_date", r["decl_date"]),
                         ("office", r["office"]), ("tax_base", r["tax_base"]), ("vat", r["vat"]), ("tax_date", r["tax_date"])):
                if v and not hit.get(k):
                    hit[k] = v
            hit["jpy"] = hit.get("jpy") or jpy
            hit["new_ok"] = hit.get("new_ok") or bool(r["decl_date"] or r["tax_base"])
            hit["decl_no"] = hit.get("decl_no") or r["dno"]
            if hit["remit_date"] and hit["decl_date"] and not hit["kind"]:
                hit["kind"] = "사전" if hit["remit_date"] <= hit["decl_date"] else "사후"
            hit["src"] += " + PDF(" + files + ")"
            mine = _invs(hit["invoice"]) | ({_inv_key(hit["invoice"])} if _inv_key(hit["invoice"]) else set())
            for e in r["inv_list"].values() if len(r["inv_list"]) > 1 else []:
                k = _inv_key(e["no"])
                if k in mine:   # 첫 줄 인보이스: 인보이스별 금액을 알면 합계 대신 그 금액
                    if e["fx"] and hit.get("fx_total"):
                        hit["fx"], hit["fx_total"] = e["fx"], False
                    hit["invoice_date"] = hit["invoice_date"] or e["date"]
                    continue
                ex = next((y for y in out if y.get("cont") and _inv_key(y["invoice"]) == k
                           and _sup_same(y.get("grp"), hit["supplier"])), None)
                if ex:
                    for f_, v_ in (("fx", e["fx"]), ("invoice_date", e["date"]), ("remit_date", e["remit_date"]),
                                   ("rate", _imp_rate(e["rate"], r["currency"]))):
                        if v_ and not ex.get(f_):
                            ex[f_] = v_
                else:
                    out.append(_imp_cont(hit, e, r, jpy))
            continue
        cd = r["decl_date"]
        invl = list(r["inv_list"].values())
        first = invl[0] if len(invl) > 1 else None
        if first:   # 첫 줄은 첫 인보이스 몫
            r = {**r, "invoice": first["no"], "invoice_date": first["date"] or r["invoice_date"], "fx": first["fx"],
                 "remit_date": first["remit_date"] or r["remit_date"]}
            rate = _imp_rate(first["rate"], r["currency"]) or rate
        out.append({"src": "PDF(" + files + ")", "seq": len(out), "decl_no": r["dno"], "supplier": r["supplier"], "bl": r["bl"], "invoice": r["invoice"],
                    "invoice_date": r["invoice_date"], "fx": r["fx"] or None, "currency": r["currency"], "remit_date": r["remit_date"],
                    "rate": rate, "kind": (("사전" if r["remit_date"] <= cd else "사후") if cd else "사전") if r["remit_date"] else "",
                    "decl_date": cd, "office": r["office"], "tax_base": r["tax_base"] or None, "vat": r["vat"] or None,
                    "tax_date": r["tax_date"], "settle": "O" if r["settle"] else "", "jpy": jpy,
                    # 필증이 있거나, 송금증이 있으면 (통관 전 사전 송금 — 송금한 달 시트에) 새 줄
                    "new_ok": bool(r["decl_date"] or r["tax_base"] or r["remit_date"])})
        main = out[-1]
        for e in invl[1:] if first else []:   # 둘째 인보이스부터: 필증 줄 바로 아래에 차례로
            out.append(_imp_cont(main, e, r, jpy))


@app.post("/api/import-ledger/docs")
async def impdoc_upload(files: List[UploadFile] = File(...), user: dict = Depends(admin_user)):
    """서류 PDF·사진 여러 개 → 저장하고 AI 로 차례로 읽음 (같은 이름·크기는 건너뜀)."""
    if not ai_mail.enabled():
        raise HTTPException(400, "AI 키가 없어 PDF를 읽을 수 없습니다.")
    added = skipped = 0
    for f in files:
        data = await f.read()
        for name, body in impdoc_unzip(f.filename or "", data):
            if impdoc_save(name, body, user["name"]):
                added += 1
            else:
                skipped += 1
    threading.Thread(target=impdoc_read_run, daemon=True).start()
    return {"ok": True, "added": added, "skipped": skipped}


def impdoc_unzip(name: str, data: bytes) -> list:
    """ZIP 이면 안의 PDF·사진을 (zip이름/폴더/파일, 내용) 로 꺼냄 (폴더 안의 ZIP 까지 한 번 더). 아니면 그대로."""
    import io
    import zipfile
    if not name.lower().endswith(".zip"):
        return [(name, data)]
    out, total = [], 0
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return []
    for info in z.infolist():
        if info.is_dir() or info.file_size > 30 * 1024 * 1024:
            continue
        inner = info.filename
        if not info.flag_bits & 0x800:   # 윈도우에서 만든 ZIP 은 한글 이름이 CP949
            try:
                inner = info.filename.encode("cp437").decode("cp949")
            except (UnicodeEncodeError, UnicodeDecodeError):
                pass
        if "__MACOSX" in inner or inner.rsplit("/", 1)[-1].startswith("."):
            continue
        total += info.file_size
        if total > 500 * 1024 * 1024:   # 너무 큰 묶음은 여기까지
            break
        full = name[:-4] + "/" + inner
        if inner.lower().endswith(".zip") and name.count("/") < 3:
            out += impdoc_unzip(full, z.read(info))
        elif inner.lower().endswith((".pdf", ".jpg", ".jpeg", ".png")):
            out.append((full, z.read(info)))
    return out


def impdoc_needs_ai(name: str) -> bool:
    """AI 로 읽을 서류인지: 사진(입고사진·카톡 사진)과 통관한 지 60일 넘은 건 폴더(밀린 파일 한꺼번에 올릴 때)는 보관만.
    → 서류·라벨 · 원가에서 파일로는 그대로 쓰고, AI 비용·시간은 안 씀."""
    parts = name.replace("\\", "/").split("/")
    low = parts[-1].lower()
    if any("사진" in x for x in parts) or low.startswith("kakaotalk") or (low.endswith((".jpg", ".jpeg", ".png")) and not re.search(r"필증|확인증|invoice|인보이스|송금|b/?l", low, re.I)):
        return False
    for x in parts[:-1]:
        m = re.match(r"(\d{2})(\d{2})(\d{2})\b", x)
        if m:
            try:
                return (datetime.now() - datetime(2000 + int(m[1]), int(m[2]), int(m[3]))).days <= 60
            except ValueError:
                return True       # 261299 처럼 '출고 전' 임시 번호 → 진행 중인 건
    return True


def impdoc_save(name: str, data: bytes, by: str) -> bool:
    """서류 하나 저장 (형식이 안 맞거나 같은 이름·크기가 이미 있으면 False)."""
    name = name.replace("\\", "/").strip("/")[-300:]   # 사무실 PC 는 '2026/10월/Lluch/수입신고필증.pdf' 처럼 폴더 안 경로로 보냄
    if not name.lower().endswith((".pdf", ".jpg", ".jpeg", ".png")) or not data or len(data) > 30 * 1024 * 1024:
        return False
    IMP_DOC_DIR.mkdir(parents=True, exist_ok=True)
    with db() as c:
        if c.execute("SELECT 1 FROM imp_docs WHERE filename = ? AND size = ?", (name, len(data))).fetchone():
            return False
        did = c.execute("INSERT INTO imp_docs (filename, size, status, uploaded_by, uploaded_at) VALUES (?, ?, ?, ?, ?)",
                        (name, len(data), "new" if impdoc_needs_ai(name) else "skip", by, now())).lastrowid
    (IMP_DOC_DIR / str(did)).write_bytes(data)
    return True


@app.post("/api/import-ledger/docs/upload")
async def impdoc_upload_one(file: UploadFile = File(...), user: dict = Depends(upload_user), x_file_name: str = Header(default="")):
    """사무실 PC 자동 업로드: 통관서류 폴더(필증·인보이스·송금증)의 새 파일."""
    name = urllib.parse.unquote(x_file_name) if x_file_name else (file.filename or "")
    ok = False
    for n, body in impdoc_unzip(name, await file.read()):   # ZIP 이면 안의 PDF 들
        ok = impdoc_save(n, body, user["name"]) or ok
    if ok and ai_mail.enabled():
        threading.Thread(target=impdoc_read_run, daemon=True).start()
    if ok:
        threading.Thread(target=doc_index_bg, daemon=True).start()   # 서류·라벨에서 바로 찾게 필증·확인증 목록도
    return {"ok": True, "skipped": "" if ok else "이미 있음 또는 PDF·사진 아님"}


@app.get("/api/import-ledger/docs/known")
def impdoc_known(user: dict = Depends(upload_user)):
    """이미 올라온 서류 파일 이름 (사무실 PC 가 새 파일만 올리게)."""
    with db() as c:
        return [urllib.parse.quote(r[0]) for r in c.execute("SELECT filename FROM imp_docs")]


@app.get("/api/import-ledger/docs")
def impdoc_list(user: dict = Depends(current_user)):
    with db() as c:
        if not can_see_cost(c, user):
            raise HTTPException(403, "이익 분석은 관리자만 볼 수 있습니다.")
        rows = [dict(r) for r in c.execute("SELECT id, filename, status, extract, error, uploaded_by, uploaded_at FROM imp_docs"
                                           " ORDER BY id DESC LIMIT 300")]
    for r in rows:
        x = json.loads(r.pop("extract") or "{}")
        r["why"] = impdoc_err_text(r["error"]) if r["status"] == "error" else ""
        r.update(kind=IMPDOC_KIND.get(x.get("doc_type"), ""), supplier=x.get("supplier") or "", bl=x.get("bl_no") or "",
                 invoice=x.get("invoice_no") or "", date=x.get("decl_date") or x.get("remit_date") or x.get("invoice_date") or "",
                 notes=x.get("notes") or "")
    return {"docs": rows, "reading": IMPDOC_LOCK.locked()}


@app.post("/api/import-ledger/docs/retry")
def impdoc_retry(user: dict = Depends(admin_user)):
    """못 읽은 서류를 다시 읽기."""
    if not ai_mail.enabled():
        raise HTTPException(400, "AI 키가 없어 PDF를 읽을 수 없습니다.")
    with db() as c:
        n = c.execute("UPDATE imp_docs SET status = 'new', error = '' WHERE status = 'error'").rowcount
    threading.Thread(target=impdoc_read_run, daemon=True).start()
    return {"ok": True, "count": n}


@app.get("/api/import-ledger/docs/{did}/file")
def impdoc_file(did: int, _: dict = Depends(current_user)):
    """통관서류 파일 하나 보기 (서류·라벨에서 폴더 안 필증·COA 그림 확인용)."""
    import mimetypes
    with db() as c:
        r = c.execute("SELECT filename FROM imp_docs WHERE id = ?", (did,)).fetchone()
    f = IMP_DOC_DIR / str(did)
    if not r or not f.exists():
        raise HTTPException(404, "파일이 없습니다.")
    nm = r["filename"].split("/")[-1]
    return Response(content=f.read_bytes(), media_type=mimetypes.guess_type(nm)[0] or "application/octet-stream",
                    headers={"Content-Disposition": "inline; filename*=UTF-8''" + urllib.parse.quote(nm)})


@app.delete("/api/import-ledger/docs/{did}")
def impdoc_delete(did: int, user: dict = Depends(admin_user)):
    with db() as c:
        c.execute("DELETE FROM imp_docs WHERE id = ?", (did,))
    (IMP_DOC_DIR / str(did)).unlink(missing_ok=True)
    return {"ok": True}


# ---- 📒 수입관리대장 매일 자동 채우기 → 사무실 PC 가 ★매출.수입관리대장 폴더에 '…_팀허브채움.xlsx' 로 저장 (원본은 안 건드림)
IMP_AUTO_DEFAULT = {"on": True, "time": "07:50", "months": 3, "mode": "overwrite"}   # overwrite: 원본에 바로 (백업 남김) / copy: …_팀허브채움.xlsx


def imp_auto_cfg(c) -> dict:
    try:
        return {**IMP_AUTO_DEFAULT, **(json.loads(get_setting(c, "imp_auto", "{}")) or {})}
    except ValueError:
        return dict(IMP_AUTO_DEFAULT)


def imp_auto_run(by: str = "자동") -> dict:
    """이번 달 포함 최근 N달을 양식에 채워 받은편지함에 넣음."""
    if not IMPORT_TPL.exists():
        return {"ok": False, "message": "수입관리대장 양식이 아직 없습니다."}
    with db() as c:
        cfg = imp_auto_cfg(c)
        now_ = datetime.now()
        n = max(1, min(int(cfg.get("months") or 3), 12))
        y, m = now_.year, now_.month
        months = []
        for _ in range(n):
            months.insert(0, f"{y}-{m:02d}")
            y, m = (y - 1, 12) if m == 1 else (y, m - 1)
        by_month = {ym: import_ledger_rows(c, ym) for ym in months}
        meta = json.loads(get_setting(c, "import_tpl_meta", "{}") or "{}")
    out, res = import_ledger_fill(IMPORT_TPL.read_bytes(), by_month)
    orig = re.sub(r"[\\/]", "_", meta.get("filename") or "수입관리대장.xlsx")
    overwrite = cfg.get("mode", "overwrite") == "overwrite" and orig.lower().endswith(".xlsx")
    name = orig if overwrite else orig.rsplit(".", 1)[0] + "_팀허브채움.xlsx"
    added = sum(r["added"] for r in res.values())
    filled = sum(r["filled"] for r in res.values())
    if overwrite and not added and not filled:   # 더할 게 없으면 원본을 건드리지 않음
        info = {"at": now(), "by": by, "file": name, "months": months, "added": 0, "filled": 0, "skipped": "더할 내용 없음"}
        with db() as c:
            set_setting(c, "imp_auto_last", json.dumps(info, ensure_ascii=False))
        return {"ok": True, **info}
    with db() as c:
        # 원본에 덮어쓸 때는 사무실 PC 가 '지금 폴더의 원본 = 서버가 채운 원본'인지 확인하고, 백업을 남긴 뒤 저장
        cost_outbox_add(c, "이알씨", name, out, dest="import", base_sha=meta.get("sha", "") if overwrite else "")
        info = {"at": now(), "by": by, "file": name, "months": months, "added": added, "filled": filled}
        set_setting(c, "imp_auto_last", json.dumps(info, ensure_ascii=False))
    return {"ok": True, **info}


def imp_auto_loop():
    while True:
        time.sleep(60)
        try:
            with db() as c:
                cfg = imp_auto_cfg(c)
                last = get_setting(c, "imp_auto_day", "")
            today = datetime.now().strftime("%Y-%m-%d")
            if cfg.get("on") and last != today and datetime.now().strftime("%H:%M") >= (cfg.get("time") or "07:50"):
                with db() as c:
                    set_setting(c, "imp_auto_day", today)
                if not IMPDOC_LOCK.locked():
                    imp_auto_run("자동")
                    sales_auto_run("자동")   # 매출관리대장도 같은 시각에
                else:   # AI 가 서류를 읽는 중이면 다 읽고 나서
                    with db() as c:
                        set_setting(c, "imp_auto_day", "")
        except Exception:
            pass


@app.get("/api/import-ledger/auto")
def imp_auto_get(user: dict = Depends(admin_user)):
    with db() as c:
        return {"cfg": imp_auto_cfg(c), "last": json.loads(get_setting(c, "imp_auto_last", "{}") or "{}")}


@app.put("/api/import-ledger/auto")
def imp_auto_put(body: dict, user: dict = Depends(admin_user)):
    with db() as c:
        cfg = imp_auto_cfg(c)
        if "on" in body:
            cfg["on"] = bool(body["on"])
        if re.match(r"^\d{2}:\d{2}$", str(body.get("time") or "")):
            cfg["time"] = body["time"]
        if body.get("months"):
            cfg["months"] = max(1, min(int(body["months"]), 12))
        if body.get("mode") in ("overwrite", "copy"):
            cfg["mode"] = body["mode"]
        set_setting(c, "imp_auto", json.dumps(cfg))
        return {"cfg": cfg}


@app.post("/api/import-ledger/auto/run")
def imp_auto_now(user: dict = Depends(admin_user)):
    r = imp_auto_run(user["name"])
    if not r["ok"]:
        raise HTTPException(400, r["message"])
    return r


IMP_READ = {"left": 0, "done": 0, "error": ""}
IMP_READ_LOCK = threading.Lock()


def _imp_unread(c, months: list) -> list:
    """그 기간 정산서 중 아직 AI로 안 읽었거나, 세관·공급가액 칸이 생기기 전에 읽은 것."""
    lo = (datetime.strptime(months[0] + "-01", "%Y-%m-%d") - timedelta(days=20)).strftime("%Y-%m-%d")
    hi = (datetime.strptime(months[-1] + "-28", "%Y-%m-%d") + timedelta(days=25)).strftime("%Y-%m-%d")
    out = []
    for s in c.execute("SELECT id, doc_date, extract FROM settlements WHERE status != 'skip' AND doc_date BETWEEN ? AND ?", (lo, hi)):
        r = json.loads(s["extract"]) if s["extract"] else None
        if r and "tax_base" in r:
            continue
        if r and (r.get("decl_date") or r.get("customs_date") or "")[:7] not in months:
            continue
        out.append(s["id"])
    return out


def imp_read_run(ids: list):
    """정산서를 AI로 (다시) 읽어 둠 — 원가계산서·상태는 그대로, 읽은 내용만 바꿈."""
    import base64
    if not IMP_READ_LOCK.acquire(blocking=False):
        return
    try:
        IMP_READ.update(left=len(ids), done=0, error="")
        for sid in ids:
            f = SETTLE_DIR / f"{sid}.pdf"
            try:
                if f.exists():
                    with AI_LOCK:
                        r = ai_mail.extract_costs([{"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                                                                  "data": base64.b64encode(f.read_bytes()).decode()}}])
                    with db() as c:
                        s = c.execute("SELECT supplier FROM settlements WHERE id = ?", (sid,)).fetchone()
                        if not r.get("supplier") and s and s["supplier"]:
                            r["supplier"] = s["supplier"]
                        c.execute("UPDATE settlements SET extract = ?, error = '', status = CASE status WHEN 'new' THEN 'read' ELSE status END"
                                  " WHERE id = ?", (json.dumps(r, ensure_ascii=False), sid))
                IMP_READ["done"] += 1
            except Exception as e:
                IMP_READ["error"] = str(e)[:200]
            IMP_READ["left"] -= 1
    finally:
        IMP_READ["left"] = 0
        IMP_READ_LOCK.release()


@app.post("/api/import-ledger/template")
async def import_ledger_template(file: UploadFile = File(...), user: dict = Depends(upload_user),
                                 x_file_name: str = Header(default="")):
    """수입관리대장 엑셀(양식) — 관리자가 올리거나 사무실 PC 자동 업로드가 ★매출.수입관리대장 폴더의 최신 파일을 올림."""
    data = await file.read()
    name = urllib.parse.unquote(x_file_name) if x_file_name else (file.filename or "")
    if not name.lower().endswith((".xlsx", ".xlsm")):
        raise HTTPException(400, "수입관리대장 엑셀(.xlsx)을 올려 주세요.")
    IMPORT_TPL.parent.mkdir(parents=True, exist_ok=True)
    IMPORT_TPL.write_bytes(data)
    with db() as c:
        import hashlib
        set_setting(c, "import_tpl_meta", json.dumps({"filename": name.replace("\\", "/").split("/")[-1], "uploaded_at": now(),
                                                      "by": user["name"], "sha": hashlib.sha256(data).hexdigest()}, ensure_ascii=False))
    return {"ok": True}


@app.post("/api/import-ledger/read")
def import_ledger_read(body: dict, user: dict = Depends(admin_user)):
    """🤖 그 기간 정산서를 AI로 읽기 (안 읽은 것·예전에 읽어 세관·공급가액이 없는 것)."""
    if not ai_mail.enabled():
        raise HTTPException(400, "AI 키가 없어 PDF를 읽을 수 없습니다.")
    if IMP_READ_LOCK.locked():
        return {"ok": True, "running": True}
    with db() as c:
        ids = _imp_unread(c, _imp_months(body.get("from", ""), body.get("to", "")))
    threading.Thread(target=imp_read_run, args=(ids,), daemon=True).start()
    return {"ok": True, "count": len(ids)}


@app.get("/api/import-ledger")
def import_ledger(month: str = "", month_to: str = "", download: bool = False, user: dict = Depends(current_user)):
    """그 기간(달마다 그 달 시트) 수입관리대장에 들어갈 줄 미리보기 / 채운 엑셀 받기."""
    months = _imp_months(month, month_to)
    with db() as c:
        if not can_see_cost(c, user):
            raise HTTPException(403, "이익 분석은 관리자만 볼 수 있습니다.")
        by_month = {ym: import_ledger_rows(c, ym) for ym in months}
        meta = json.loads(get_setting(c, "import_tpl_meta", "{}") or "{}")
        unread = len(_imp_unread(c, months))
    if not download:
        res = {"months": months, "by_month": by_month, "template": IMPORT_TPL.exists(), "meta": meta, "unread": unread,
               "reading": IMP_READ_LOCK.locked(), "read": dict(IMP_READ), "ai": ai_mail.enabled()}
        if IMPORT_TPL.exists():
            _, res["result"] = import_ledger_fill(IMPORT_TPL.read_bytes(), by_month)
        return res
    if not IMPORT_TPL.exists():
        raise HTTPException(400, "수입관리대장 엑셀(양식)을 먼저 올려 주세요.")
    out, _ = import_ledger_fill(IMPORT_TPL.read_bytes(), by_month)
    tag = months[0] if len(months) == 1 else f"{months[0]}~{months[-1][5:]}"
    name = (meta.get("filename") or "수입관리대장.xlsx").rsplit(".", 1)[0] + f"_{tag}.xlsx"
    return Response(content=out, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": "attachment; filename*=UTF-8''" + urllib.parse.quote(name)})


@app.get("/api/costs/defaults")
def costs_defaults(company: str = "이알씨", user: dict = Depends(current_user)):
    """원가계산서 작성 기본값: 통관수수료 항목(그 회사 최근 원가계산서 양식에서), 최근 통관된 입고예정."""
    names = list(COST_FEES)
    tpl = LEDGER_TPL_DIR / f"cost_{company}.xls"
    if tpl.exists():
        try:
            rows = [[str(v or "").strip() for v in r] for r in _xls_rows("x.xls", tpl.read_bytes())]
            i = next(k for k, r in enumerate(rows) if "통관수수료내역" in r[0].replace(" ", ""))
            got = []
            for r in rows[i + 1:]:
                if r[0].replace(" ", "") in ("합계", "계") or not r[0]:
                    break
                got.append(r[0])
            names = got or names
        except Exception:
            pass
    with db() as c:
        ships = [dict(r) for r in c.execute(
            "SELECT id, item, qty, unit, supplier, bl_no, cs_cleared_at, eta FROM shipments"
            " WHERE COALESCE(NULLIF(cs_cleared_at, ''), eta) >= date('now', '-90 day') ORDER BY COALESCE(NULLIF(cs_cleared_at, ''), eta) DESC LIMIT 60")]
    return {"fees": [ai_mail.fee_name(n) for n in names], "shipments": ships, "template": tpl.exists()}


def cost_made_here(filename: str) -> bool:
    """TeamHub 에서 만든 원가계산서(자동 작성·저장) — 이름이 '원가계산_공급사-Sea-…'. 회사가 만든 건 '원가계산서(공급사-Sea)-…'."""
    return (filename or "").replace("\\", "/").split("/")[-1].startswith("원가계산_")


def cost_rows_preferred(rows: list) -> list:
    """같은 건(같은 공급사·통관일 ±10일·같은 품목)에 원가계산 폴더에서 올린 회사 원가계산서가 있으면
    TeamHub 에서 만든 줄은 빼고 회사 것을 씀."""
    import bisect
    def od(x):
        try:
            return datetime.strptime(x["customs_date"], "%Y-%m-%d").toordinal()
        except (TypeError, ValueError):
            return None
    up = sorted(((od(x), x) for x in rows if not cost_made_here(x["filename"]) and od(x) is not None), key=lambda t: t[0])
    keys = [t[0] for t in up]
    out = []
    for x in rows:
        if cost_made_here(x["filename"]):
            d = od(x)
            if d is not None and any(_sup_same(x["supplier"], y["supplier"]) and _item_same(x["item"], y["item"])
                                     for _, y in up[bisect.bisect_left(keys, d - 10):bisect.bisect_right(keys, d + 10)]):
                continue
        out.append(x)
    return out


def cost_index(c) -> dict:
    """품목 → [원가계산서 줄] (통관일 순). 회사 원가계산서가 있는 건은 TeamHub 에서 만든 줄을 뺌."""
    idx = {}
    rows = [dict(r) for r in c.execute("SELECT * FROM cost_sheets ORDER BY customs_date, id")]
    for r in cost_rows_preferred(rows):
        idx.setdefault(_item_key(item_base(r["item"])), []).append(r)
    global _SUP_ALIAS
    _SUP_ALIAS = cost_sup_alias(c)
    for src, v in cost_alias(c).items():     # 🔗 일계장 품목 이름 → 원가계산서 품목 (사람이 연결해 둔 것)
        rows_t = _alias_rows(idx, _alias_target(v))
        if rows_t:
            have = {id(x) for x in idx.get(src, [])}
            idx[src] = sorted(idx.get(src, []) + [x for x in rows_t if id(x) not in have],
                              key=lambda x: (x["customs_date"] or "", x["id"]))
    return idx


def _alias_target(v) -> str:
    return v.get("target", "") if isinstance(v, dict) else str(v or "")


def _alias_rows(idx: dict, target: str) -> list:
    """연결한 원가계산서 품목 이름 → 원가계산서 줄들. 글자가 정확히 같지 않아도
    ('MAYOL' → 'MAYOL 957230'·'957230 MAYOL', 'Ambrox DL' → 'AMBROX DL 909120') 찾음."""
    if not target:
        return []
    rows = idx.get(_item_key(item_base(target)))
    if rows:
        return list(rows)
    tk = _item_key(_CODE_TOKEN.sub(" ", item_base(target)))
    hit, seen = [], set()
    for k, rs in idx.items():
        for x in rs:
            if id(x) in seen:    # 연결로 생긴 이름에도 같은 줄이 들어 있음
                continue
            xk = _item_key(_CODE_TOKEN.sub(" ", item_base(x["item"])))
            if xk and (xk == tk or (len(tk) >= 5 and _item_same(x["item"], target))):
                seen.add(id(x))
                hit.append(x)
    return hit


_SUP_ALIAS = {}   # 일계장 매입처 단어(소문자) → 원가계산서 공급사 (예: 'zjc' → 'Zhejiang Jiacheng') — cost_index 때 읽음


def _sup_alias_words(words: list) -> list:
    return [_SUP_ALIAS.get(w.lower(), w) for w in words]


def cost_sup_alias(c) -> dict:
    try:
        return json.loads(get_setting(c, "cost_sup_alias", "{}") or "{}")
    except ValueError:
        return {}


@app.post("/api/costs/sup-alias")
def costs_sup_alias(body: dict, user: dict = Depends(admin_user)):
    """🏢 일계장 매입처의 공급사 이름(예: ZJC) = 원가계산서 공급사(예: Zhejiang Jiacheng) — 같은 회사. supplier 가 비면 해제."""
    w, sup = (body.get("word") or "").strip(), (body.get("supplier") or "").strip()
    if not w:
        raise HTTPException(400, "매입처 이름이 없습니다.")
    with db() as c:
        al = cost_sup_alias(c)
        if sup:
            al[w.lower()] = sup
        else:
            al.pop(w.lower(), None)
        set_setting(c, "cost_sup_alias", json.dumps(al, ensure_ascii=False))
    return {"ok": True}


def cost_alias(c) -> dict:
    try:
        return json.loads(get_setting(c, "cost_alias", "{}") or "{}")
    except ValueError:
        return {}


def cost_ignore(c) -> dict:
    try:
        return json.loads(get_setting(c, "cost_ignore", "{}") or "{}")
    except ValueError:
        return {}


def _nfc_key(t) -> str:
    """'가온 내자' / 맥·NAS 에서 온 NFD 한글 → 같은 글자로 (소문자, 띄어쓰기 없음)."""
    import unicodedata
    return re.sub(r"\s+", "", unicodedata.normalize("NFC", str(t or ""))).lower()


DOMESTIC_SUPPLIERS = ["내자", "휴켐", "가온", "오에스씨", "동보", "푸디언트", "제이더스", "이지켐"]   # 국내 매입처 — 수입 원가계산서 없음


def cost_skip_sup(c) -> list:
    """일계장 매입처에 이 말이 있으면 원가 대조 안 함 (국내 매입 등)."""
    try:
        words = json.loads(get_setting(c, "cost_skip_sup", json.dumps(DOMESTIC_SUPPLIERS, ensure_ascii=False)) or "[]")
    except ValueError:
        words = list(DOMESTIC_SUPPLIERS)
    if get_setting(c, "cost_skip_sup_v", "") != "2":   # 한 번: 전에 저장해 둔 목록에 국내 매입처를 더함
        words = list(dict.fromkeys(words + DOMESTIC_SUPPLIERS))
        set_setting(c, "cost_skip_sup", json.dumps(words, ensure_ascii=False))
        set_setting(c, "cost_skip_sup_v", "2")
    return words


@app.put("/api/costs/skip-sup")
def costs_skip_sup(body: dict, user: dict = Depends(admin_user)):
    words = [w.strip() for w in re.split(r"[,\n]", body.get("words") or "") if w.strip()]
    with db() as c:
        set_setting(c, "cost_skip_sup", json.dumps(list(dict.fromkeys(words))[:50], ensure_ascii=False))
    return {"ok": True, "words": words}


def cost_line_links(c) -> dict:
    try:
        return json.loads(get_setting(c, "cost_line_link", "{}") or "{}")
    except ValueError:
        return {}


def _line_key(date: str, item: str, supplier: str) -> str:
    return f"{date}|{_item_key(item_base(item))}|{(supplier or '').strip()}"


@app.post("/api/costs/line-link")
def costs_line_link(body: dict, user: dict = Depends(admin_user)):
    """📄 일계장 줄(들) → 이 원가계산서 줄로 붙임 (통관일이 달라 자동으로 못 붙인 것). filename 이 비면 해제."""
    fn, it = (body.get("filename") or "").strip(), (body.get("sheet_item") or "").strip()
    with db() as c:
        links = cost_line_links(c)
        for l in body.get("lines") or []:
            k = _line_key(l.get("date") or "", l.get("item") or "", l.get("supplier") or "")
            if fn:
                links[k] = {"filename": fn, "item": it}
            else:
                links.pop(k, None)
        set_setting(c, "cost_line_link", json.dumps(dict(list(links.items())[-5000:]), ensure_ascii=False))
    return {"ok": True}


def _miss_cat(reason: str) -> str:
    if reason.startswith("공급사가 다름"):
        return "sup"
    if "날짜가 맞는지" in reason or "판매일과 멀어" in reason:
        return "date"         # 같은 품목 원가계산서는 있는데 날짜가 안 맞음
    if "팀허브에 없음" in reason:
        return "nosheet"      # 그 통관 건 원가계산서가 안 올라옴
    if "이 품목이 없음" in reason or "같은 품목 원가계산서 없음" in reason:
        return "name"         # 원가계산서는 있는데 품목 이름이 다름 / 이 품목 원가계산서가 아예 없음
    return "date"             # 날짜가 멀어 못 붙임


@app.post("/api/costs/alias")
def costs_alias(body: dict, user: dict = Depends(admin_user)):
    """🔗 일계장 품목 → 원가계산서 품목 연결 (target 이 비면 연결 해제)."""
    item, target = (body.get("item") or "").strip(), (body.get("target") or "").strip()
    key = (body.get("key") or "").strip()
    if not item and not key:
        raise HTTPException(400, "품목이 없습니다.")
    if target and (re.search(r"\.xlsx?\b|원가계산", target, re.I) or len(target) > 120):
        raise HTTPException(400, "원가계산서 파일 이름이 아니라, 원가계산서 안에 적힌 품목 이름을 넣어 주세요 (예: MAYOL 957230).")
    with db() as c:
        if target:
            idx = cost_index(c)
            found = _alias_rows(idx, target)
            if not found:
                raise HTTPException(400, f"원가계산서에 '{target}' 와(과) 같거나 비슷한 품목이 없습니다. 목록에서 골라 주세요.")
        al = cost_alias(c)
        k = key or _item_key(item_base(item))
        if target:
            al[k] = {"target": target, "item": item or (al.get(k, {}).get("item", "") if isinstance(al.get(k), dict) else "")}
        else:
            al.pop(k, None)
        set_setting(c, "cost_alias", json.dumps(al, ensure_ascii=False))
    return {"ok": True, "found": len(found) if target else 0}


@app.get("/api/costs/item-names")
def costs_item_names(user: dict = Depends(current_user)):
    """연결할 때 고를 원가계산서 품목 이름들 (회사 원가계산서 것 먼저)."""
    with db() as c:
        if not can_see_cost(c, user):
            raise HTTPException(403, "이익 분석은 관리자만 볼 수 있습니다.")
        rows = c.execute("SELECT item, MAX(customs_date) d, SUM(substr(filename, 1, 5) != '원가계산_') n_co"
                         " FROM cost_sheets WHERE item != '' GROUP BY item ORDER BY n_co > 0 DESC, d DESC").fetchall()
    return [r[0] for r in rows]


@app.post("/api/costs/ignore")
def costs_ignore(body: dict, user: dict = Depends(admin_user)):
    """🚫 원가 대조 안 함 (국내 매입·샘플 등 원가계산서가 없는 품목) / on=false 면 되돌림."""
    item = (body.get("item") or "").strip()
    if not item:
        raise HTTPException(400, "품목이 없습니다.")
    with db() as c:
        ig = cost_ignore(c)
        k = _item_key(item_base(item))
        if body.get("on", True):
            ig[k] = item
        else:
            ig.pop(k, None)
        set_setting(c, "cost_ignore", json.dumps(ig, ensure_ascii=False))
    return {"ok": True}


_CODE_TOKEN = re.compile(r"\b[A-Za-z]{0,3}\d{5,}\b")


_CC = {"idx": None, "cands": {}, "bydate": None}


def _cc(idx: dict) -> dict:
    """원가계산서 찾기 캐시 (일계장 한 번 만들 때 같은 idx 로 수천 줄을 찾으므로)."""
    if _CC["idx"] is not idx:
        bydate = {}
        for rows in idx.values():
            for x in rows:
                bydate.setdefault(x["customs_date"] or "", []).append(x)
        _CC.update(idx=idx, cands={}, bydate=bydate)
    return _CC


def _cost_cands(idx: dict, item: str) -> list:
    key = _item_key(item_base(item))
    cache = _cc(idx)["cands"]
    if key not in cache:
        cache[key] = _cost_cands_raw(idx, item)
    return cache[key]


def _cost_cands_raw(idx: dict, item: str) -> list:
    """판매 품목 → 원가계산서 후보 줄. 이름이 정확히 같으면 그것, 아니면 제품코드(F16408)가 같거나,
    한쪽 이름이 다른 쪽에 들어 있거나(Vanillin ⊂ Vanillin 99%), 아주 비슷한 이름."""
    import difflib
    key = _item_key(item_base(item))
    if idx.get(key):
        return idx[key]
    if _CODE_TOKEN.search(item or ""):
        k3 = _item_key(_CODE_TOKEN.sub(" ", item_base(item)))
        if len(k3) >= 4 and idx.get(k3):      # 원가계산서엔 코드 없이 적힌 같은 품목
            return idx[k3]
    if not _CODE_TOKEN.search(item or ""):
        # 원가계산서에는 제품코드가 붙어 있는 경우 ('MAYOL 957230', '957230 MAYOL') — 판매 품목에 코드가 없으면 코드를 떼고 비교
        cc = _cc(idx)
        if "nocode" not in cc:
            nc = {}
            for k0, rows0 in idx.items():
                for x0 in rows0:
                    k2 = _item_key(_CODE_TOKEN.sub(" ", item_base(x0["item"])))
                    if k2 and k2 != k0 and len(k2) >= 3:
                        nc.setdefault(k2, []).append(x0)
            cc["nocode"] = nc
        if cc["nocode"].get(key):
            return sorted(cc["nocode"][key], key=lambda x: (x["customs_date"] or "", x["id"]))
    if len(key) < 4:
        return []
    codes = {m.lower() for m in _CODE_TOKEN.findall(item or "")}
    hits = []
    for k, rows in idx.items():
        if codes and any(cd in k for cd in codes):
            hits += rows
        elif min(len(k), len(key)) >= 6 and (k in key or key in k):
            hits += rows
    if not hits:
        near = [k for k in idx if k[:1] == key[:1] and abs(len(k) - len(key)) <= max(2, len(key) // 8)]
        best = difflib.get_close_matches(key, near, n=1, cutoff=0.88)
        if best:
            hits = idx[best[0]]
    return sorted(hits, key=lambda x: (x["customs_date"] or "", x["id"]))


COST_DATE_TOL = 2      # 매입처·통관일자 칸 날짜와 원가계산서 통관일이 이만큼(일) 안이면 같은 건
COST_DATE_TOL_SUP = 7  # 공급사 이름까지 맞으면 이만큼 (일계장엔 입고일, 원가계산서엔 통관일을 적어 며칠 차이 나는 경우)


def _cost_by_sale(idx: dict, item: str, sale_date: str, hint: str) -> Optional[dict]:
    """이름이 원가계산서와 달라도: 매입처 칸의 공급사가 맞는 원가계산서 중 판매일 전 180일 ~ 뒤 45일에 통관된 것에서
    이름이 꽤 비슷한 품목(0.7 이상 또는 3글자 넘는 단어가 겹침) — 가장 최근 통관 건. '추정'."""
    import difflib
    words = [w for w in re.sub(r"\(.*?\)|재고|제품|서류|내자|ERC|이알씨|켐코스|OEM|[-_/]|\d+", " ", hint or "", flags=re.I).split() if len(w) >= 2]
    words = _sup_alias_words(words)
    if not words or not sale_date:
        return None
    memo = _cc(idx).setdefault("by_sale", {})
    mk = (_item_key(item_base(item)), sale_date, tuple(words))
    if mk not in memo:
        memo[mk] = _cost_by_sale_raw(idx, item, sale_date, words)
    return memo[mk]


def _cost_by_sale_raw(idx: dict, item: str, sale_date: str, words: list) -> Optional[dict]:
    import difflib
    rmemo = _cc(idx).setdefault("ratio", {})
    try:
        sd = datetime.strptime(sale_date, "%Y-%m-%d")
    except ValueError:
        return None
    lo, hi = (sd - timedelta(days=180)).strftime("%Y-%m-%d"), (sd + timedelta(days=45)).strftime("%Y-%m-%d")
    key = _item_key(item_base(item))
    common = {"acid", "extract", "natural", "alcohol", "ester", "ethyl", "methyl", "oil", "oils", "base", "flavor", "flavour",
              "powder", "liquid", "solution", "food", "grade", "pure", "synthetic", "absolute", "resinoid", "acetate", "aldehyde"}
    toks = {t for t in re.findall(r"[a-z가-힣]{4,}", item_base(item).lower()) if t not in common}
    core = lambda n: _item_key(" ".join(t for t in re.findall(r"[a-z0-9가-힣]+", item_base(n).lower()) if t not in common))
    key = core(item) or key      # 'acid' 같은 흔한 말은 빼고 비교 (capric acid ≠ lauric acid)
    best = None
    cc = _cc(idx)
    if "bysup" not in cc:   # 공급사 → [(통관일, 줄)] — 공급사 이름 비교는 공급사마다 한 번만
        bysup = {}
        for d0, rows0 in cc["bydate"].items():
            for x0 in rows0:
                bysup.setdefault(x0["supplier"] or "", []).append((d0 or "", x0))
        cc["bysup"] = bysup
    for sup, rows in cc["bysup"].items():
        if not any(_sup_same(w, sup) or w[:4].lower() in sup.lower() for w in words):
            continue
        for d, x in rows:
            if not (lo <= d <= hi):
                continue
            rk = (key, x["item"])
            r = rmemo.get(rk)
            if r is None:   # 같은 두 이름 비교는 한 번만
                r = difflib.SequenceMatcher(None, key, core(x["item"]) or _item_key(item_base(x["item"]))).ratio()
                if toks & {t for t in re.findall(r"[a-z가-힣]{4,}", item_base(x["item"]).lower()) if t not in common}:
                    r = max(r, 0.75)
                rmemo[rk] = r
            if r >= 0.7:
                score = (round(r, 1), d if d <= sale_date else "")   # 비슷한 정도, 그다음 판매 전 가장 최근 통관
                if not best or score > best[0]:
                    best = (score, x)
    return {**best[1], "exact": False, "name_guess": True} if best else None


@functools.lru_cache(maxsize=20000)
def _valid_date(d) -> bool:
    """'2026-08-07' 처럼 실제 있는 날짜인지 ('2021-00-00' 같은 잘못 읽힌 통관일은 False)."""
    try:
        datetime.strptime(d or "", "%Y-%m-%d")
        return True
    except (TypeError, ValueError):
        return False


def cost_lookup(idx: dict, item: str, sale_date: str, hint: str = "") -> Optional[dict]:
    """판매 줄 → 원가계산서 줄. hint(이카운트 통관일자 'Hocheng 260102' / 일계장 매입처 'LYS 260915')에 날짜가 있으면
    그 날짜 ±COST_DATE_TOL일 안의 원가계산서만 (없으면 못 붙임 — 다른 통관 건에 잘못 붙지 않게).
    날짜가 없으면 공급사가 맞는 것 중 판매일 전 1년 안(선납 판매는 판매일 뒤 45일까지)에 통관된 가장 가까운 것."""
    cand = _cost_cands(idx, item)
    if not cand:
        return _cost_by_hint(idx, item, hint) or _cost_by_sale(idx, item, sale_date, hint)
    word = re.sub(r"\(.*?\)|재고|제품|서류|내자|ERC|이알씨|켐코스|OEM|[-_/]|\d+", " ", hint or "", flags=re.I).split()
    words = [w for w in word if len(w) >= 2]
    words = _sup_alias_words(words)
    match = lambda x: any(_sup_same(w, x["supplier"] or "") or w[:4].lower() in (x["supplier"] or "").lower() for w in words)
    guess = bool(words) and not any(match(x) for x in cand)   # 통관일자 칸 글자가 어느 공급사와도 안 맞음 → 공급사 무시하고 찾되 표시
    sup_ok = (lambda x: True) if (not words or guess) else match
    tag = {"sup_guess": True} if guess else {}
    m = re.search(r"(?<!\d)(\d{2})(\d{2})(\d{2})(?!\d)", hint or "")
    if m:
        try:
            cd = datetime(2000 + int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            cd = None
        if cd:
            near = sorted((abs((datetime.strptime(x["customs_date"], "%Y-%m-%d") - cd).days), i, x)
                          for i, x in enumerate(cand) if _valid_date(x["customs_date"]) and sup_ok(x))
            if near and near[0][0] <= (COST_DATE_TOL_SUP if words else COST_DATE_TOL):
                return {**near[0][2], **tag, "exact": near[0][0] == 0 and not guess, "gap": near[0][0]}
            # 매입처 칸 날짜와 맞는 통관 건이 없음 → 판매일 근처 통관 건 (추정). 공급사 이름이 원가계산서와 달라도(guess) 같은 품목이면
            tag = {**tag, "date_guess": True}
    if not sale_date:
        pool = [x for x in cand if sup_ok(x)]
        return {**pool[-1], **tag, "exact": False} if pool else None
    sd = datetime.strptime(sale_date, "%Y-%m-%d")
    lo = (sd - timedelta(days=366)).strftime("%Y-%m-%d")
    before = [x for x in cand if lo <= (x["customs_date"] or "0") <= sale_date and sup_ok(x)]
    if before:
        return {**before[-1], **tag, "exact": False}
    hi = (sd + timedelta(days=45)).strftime("%Y-%m-%d")   # 선납(통관 전에 판매)
    after = [x for x in cand if sale_date < (x["customs_date"] or "") <= hi and sup_ok(x)]
    return {**after[0], **tag, "exact": False, "presale": True} if after else None


def _cost_by_hint(idx: dict, item: str, hint: str) -> Optional[dict]:
    """품목 이름이 원가계산서와 꽤 달라도, 통관일자 칸('Lluch 260917')의 공급사·날짜가 맞는 원가계산서 안에서
    이름이 가장 비슷한 품목 (단어가 겹치거나 비슷한 정도 0.55 이상). 날짜는 ±COST_DATE_TOL일."""
    import difflib
    m = re.search(r"(?<!\d)(\d{2})(\d{2})(\d{2})(?!\d)", hint or "")
    words = [w for w in re.sub(r"\(.*?\)|재고|제품|서류|내자|ERC|이알씨|켐코스|OEM|[-_/]|\d+", " ", hint or "", flags=re.I).split() if len(w) >= 2]
    words = _sup_alias_words(words)
    if not m or not words:
        return None
    try:
        cd = datetime(2000 + int(m[1]), int(m[2]), int(m[3]))
    except ValueError:
        return None
    key = _item_key(item_base(item))
    toks = {t for t in re.findall(r"[a-z가-힣]{3,}", item_base(item).lower())}
    best = None
    bydate = _cc(idx)["bydate"]
    near = [x for k in range(-COST_DATE_TOL_SUP, COST_DATE_TOL_SUP + 1) for x in bydate.get((cd + timedelta(days=k)).strftime("%Y-%m-%d"), [])]
    for x in near:
        if not any(_sup_same(w, x["supplier"] or "") or w[:4].lower() in (x["supplier"] or "").lower() for w in words):
            continue
        r = difflib.SequenceMatcher(None, key, _item_key(item_base(x["item"]))).ratio()
        if toks & {t for t in re.findall(r"[a-z가-힣]{3,}", item_base(x["item"]).lower())}:
            r = max(r, 0.7)
        if r >= 0.55 and (not best or r > best[0]):
            best = (r, x)
    return {**best[1], "exact": False} if best else None


def cost_miss_reason(idx: dict, item: str, sale_date: str, hint: str = "") -> str:
    """원가계산서를 못 붙인 이유 (일계장 비고용)."""
    cand = _cost_cands(idx, item)
    if not cand:
        m = re.search(r"(?<!\d)(\d{2})(\d{2})(\d{2})(?!\d)", hint or "")
        if m:
            d = f"20{m[1]}-{m[2]}-{m[3]}"
            same = sorted({x["item"] for x in _cc(idx)["bydate"].get(d, [])})
            if same:
                return f"{d} 통관 원가계산서에 이 품목이 없음 (그 원가계산서 품목: {', '.join(same[:4])})"
            return f"{d} 통관 원가계산서가 팀허브에 없음 — 원가계산 폴더에 있으면 PC 자동 업로드로 올라옴"
        return "같은 품목 원가계산서 없음"
    m = re.search(r"(?<!\d)(\d{2})(\d{2})(\d{2})(?!\d)", hint or "")
    if m:
        d = f"20{m[1]}-{m[2]}-{m[3]}"
        try:
            cd = datetime.strptime(d, "%Y-%m-%d")
            dated = [x for x in cand if _valid_date(x["customs_date"])]
            if dated:
                x = min(dated, key=lambda x: abs((datetime.strptime(x["customs_date"], "%Y-%m-%d") - cd).days))
                hw = [w for w in re.sub(r"\(.*?\)|재고|제품|서류|내자|ERC|이알씨|켐코스|OEM|[-_/]|\d+", " ", hint or "", flags=re.I).split() if len(w) >= 2]
                if hw and abs((datetime.strptime(x["customs_date"], "%Y-%m-%d") - cd).days) <= COST_DATE_TOL_SUP:
                    return (f"공급사가 다름: 매입처 '{hw[0]}' ↔ 원가계산서 '{x['supplier']}' {x['customs_date']} 통관 "
                            f"— 같은 회사면 🏢 같은 회사로 연결")
                return (f"{d} ±{COST_DATE_TOL_SUP}일 통관 원가계산서에 이 품목이 없음 "
                        f"(가장 가까운 {x['supplier']} {x['customs_date']} — 날짜가 맞는지 확인)")
        except ValueError:
            pass
    last = cand[-1]
    return f"원가계산서 통관일이 판매일과 멀어 못 붙임 (가장 가까운 {last['supplier']} {last['customs_date']})"


@app.get("/api/costs/why")
def costs_why(item: str, date: str = "", supplier: str = "", user: dict = Depends(current_user)):
    """🔍 일계장 한 줄을 원가계산서에서 어떻게 찾는지 단계별로 (못 찾은 이유 확인용)."""
    with db() as c:
        if not can_see_cost(c, user):
            raise HTTPException(403, "이익 분석은 관리자만 볼 수 있습니다.")
        idx = cost_index(c)
        key = _item_key(item_base(item))
        allrows = [dict(r) for r in c.execute("SELECT filename, supplier, customs_date, item, landed, uploaded_at FROM cost_sheets")]
        kept = {(x["filename"], x["item"]) for rows in idx.values() for x in rows}
        lk = cost_line_links(c).get(_line_key(date, item, supplier))
    steps = []
    steps.append(f"① 품목 이름: '{item}' → 찾는 이름 '{item_base(item)}'")
    same = [x for x in allrows if _item_key(item_base(x["item"])) == key or _item_same(x["item"], item)]
    if same:
        same.sort(key=lambda x: x["customs_date"] or "")
        steps.append(f"   이름이 같은/비슷한 원가계산서 줄 {len(same)}개:")
        for x in same[-12:]:
            tag = "" if (x["filename"], x["item"]) in kept else "  ← 같은 건 회사 원가계산서가 있어 이건 안 씀"
            steps.append(f"   · {x['customs_date']} {x['supplier']} · {x['item']} · {x['landed']:,.0f}원 · {x['filename']}{tag}")
    else:
        steps.append("   이름이 같은/비슷한 원가계산서 줄이 하나도 없음 → 🔗 연결로 원가계산서 품목을 지정해야 함")
    words = [w for w in re.sub(r"\(.*?\)|재고|제품|서류|내자|ERC|이알씨|켐코스|OEM|[-_/]|\d+", " ", supplier or "", flags=re.I).split() if len(w) >= 2]
    aw = _sup_alias_words(words)
    m = re.search(r"(?<!\d)(\d{2})(\d{2})(\d{2})(?!\d)", supplier or "")
    steps.append(f"② 일계장 매입처 칸: '{supplier}' → 공급사 {aw or '(없음)'}{' (🏢 연결: ' + ', '.join(words) + ')' if aw != words else ''}"
                 f" · 통관일 {('20' + m[1] + '-' + m[2] + '-' + m[3]) if m else '(없음 → 판매일 ' + date + ' 전 1년 안에서 찾음)'}")
    if same and aw:
        ok_sup = [x for x in same if any(_sup_same(w, x["supplier"] or "") or w[:4].lower() in (x["supplier"] or "").lower() for w in aw)]
        steps.append(f"   그 중 공급사가 맞는 것 {len(ok_sup)}개" + ("" if ok_sup else
                     f" → 원가계산서 공급사 이름({', '.join(sorted({x['supplier'] for x in same})[:4])})과 달라서 못 붙임. 같은 회사면 🏢 연결"))
    if lk:
        steps.append(f"③ 📄 이 줄에 직접 붙여 둔 원가계산서: {lk['filename']} · {lk['item']}")
    hit = cost_lookup(idx, item, date, supplier)
    if hit:
        steps.append(f"④ 결과: 찾음 — {hit['customs_date']} {hit['supplier']} · {hit['item']} · {hit['landed']:,.0f}원 ({hit['filename']})"
                     f"{' · 추정' if not hit.get('exact') else ''}")
    else:
        steps.append("④ 결과: 못 찾음 — " + cost_miss_reason(idx, item, date, supplier))
    return {"steps": steps}


@app.get("/api/costs/check")
def costs_check(year: int = 0, tol: float = 1.0, user: dict = Depends(current_user)):
    """일계장 매입단가 ↔ 원가계산서 수입단가 대조: 다른 줄 / 원가계산서를 못 찾은 줄."""
    with db() as c:
        if not can_see_cost(c, user):
            raise HTTPException(403, "이익 분석은 관리자만 볼 수 있습니다.")
        idx = cost_index(c)
        n_sheets = c.execute("SELECT COUNT(DISTINCT filename), MAX(customs_date), MIN(customs_date) FROM cost_sheets").fetchone()
        years = [r[0] for r in c.execute("SELECT DISTINCT year FROM ledger ORDER BY year")]
        year = year if year in years else (years[-1] if years else datetime.now().year)
        led = [dict(r) for r in c.execute("SELECT * FROM ledger WHERE year = ? ORDER BY date, src_row", (year,))]
        ignore = cost_ignore(c)
        skip_sup = cost_skip_sup(c)
        skip_keys = [_nfc_key(w) for w in skip_sup]
        links = cost_line_links(c)
        # 이카운트 판매(거래명세서)에 적힌 통관일자 — 일계장 매입처 칸에 날짜가 없을 때 씀. (날짜, 거래처, 품목) → 통관일자 칸
        ec_lot, ec_n, ec_has = {}, 0, 0
        for q in c.execute("SELECT q.quote_date, q.customer_name, i.name, i.lot FROM quote_items i JOIN quotes q ON q.id = i.quote_id"
                           " WHERE substr(q.quote_date, 1, 4) = ?", (str(year),)):
            ec_n += 1
            if re.search(r"\d{6}", q["lot"] or ""):
                ec_has += 1
                ec_lot.setdefault((q["quote_date"][:10], _norm_company(q["customer_name"]), _item_key(item_base(q["name"]))), q["lot"])
        sheet_rows = {}
        for r in c.execute("SELECT * FROM cost_sheets"):
            sheet_rows.setdefault(r["filename"], []).append(dict(r))
        names = sorted({r[0] for r in c.execute("SELECT DISTINCT item FROM cost_sheets") if r[0]})
    diff, missing, ok, n_ignored, n_domestic = [], [], 0, 0, 0
    skip = lambda r: not r["buy_price"] or not r["supplier"] or any(w in r["supplier"] for w in ("켐코스", "이알씨")) \
        and not re.search(r"\d{6}", r["supplier"])
    for r in led:
        if skip(r):
            continue
        if any(w and w in _nfc_key(r["supplier"]) for w in skip_keys):   # 띄어쓰기·한글 조합 방식(NFD) 차이는 무시
            n_domestic += 1       # 매입처에 '내자' 같은 말 — 국내 매입은 원가계산서가 아니라 매입 거래명세서
            continue
        if _item_key(item_base(r["item"])) in ignore:
            n_ignored += 1
            continue
        hit = None
        r["ec_lot"] = ""
        if not re.search(r"(?<!\d)\d{6}(?!\d)", r["supplier"] or ""):
            el = ec_lot.get((r["date"], _norm_company(r["customer"]), _item_key(item_base(r["item"]))))
            if el:   # 일계장 매입처에 통관일이 없으면 이카운트 통관일자로
                r["ec_lot"] = el
                r = {**r, "supplier": f"{r['supplier']} {el}".strip()}
        lk = links.get(_line_key(r["date"], r["item"], r["supplier"]))
        if lk:   # 사람이 이 줄에 붙여 둔 원가계산서
            rows_l = sheet_rows.get(lk["filename"]) or []
            hit = next((x for x in rows_l if x["item"] == lk["item"]), None) or next((x for x in rows_l if _item_same(x["item"], r["item"])), None)
            if hit:
                hit = {**hit, "exact": True, "manual": True}
        if not hit:
            hit = cost_lookup(idx, r["item"], r["date"], r["supplier"])
        if not hit:
            why = cost_miss_reason(idx, r["item"], r["date"], r["supplier"])
            missing.append({"date": r["date"], "company": r["company"], "item": r["item"], "customer": r["customer"],
                            "supplier": r["supplier"], "buy_price": r["buy_price"], "qty": r["qty"], "reason": why, "cat": _miss_cat(why),
                            "ec_lot": r["ec_lot"]})
            continue
        pct = (r["buy_price"] - hit["landed"]) / hit["landed"] * 100 if hit["landed"] else 0
        if abs(pct) >= tol:
            diff.append({"date": r["date"], "company": r["company"], "item": r["item"], "customer": r["customer"],
                         "supplier": r["supplier"], "qty": r["qty"], "buy_price": r["buy_price"], "landed": hit["landed"],
                         "pct": pct, "amount": (r["buy_price"] - hit["landed"]) * (r["qty"] or 0),
                         "sheet": hit["filename"], "customs_date": hit["customs_date"], "exact": hit["exact"],
                         "cost_supplier": hit["supplier"], "guess": "date" if hit.get("date_guess") else "name" if hit.get("name_guess") else "",
                         "sup_guess": bool(hit.get("sup_guess"))})
        else:
            ok += 1
    diff.sort(key=lambda x: -abs(x["amount"]))
    # 못 찾은 줄 → 품목별로 묶음 (같은 품목이 여러 번 팔린 것은 한 줄) + 연결할 원가계산서 품목 후보
    import difflib
    groups = {}
    for x in missing:
        g = groups.setdefault(_item_key(item_base(x["item"])), {"item": x["item"], "n": 0, "amount": 0, "cats": {}, "reason": x["reason"],
                                                               "suppliers": [], "first": x["date"], "last": x["date"]})
        g["n"] += 1
        g["amount"] += (x["buy_price"] or 0) * (x["qty"] or 0)
        m = re.search(r"(?<!\d)(\d{2})(\d{2})(\d{2})(?!\d)", x["supplier"] or "")   # 일계장 매입처 칸의 통관일 (예: LYS 260915)
        if len(g.setdefault("lines", [])) < 60:
            g["lines"].append({"date": x["date"], "company": x["company"], "customer": x["customer"], "supplier": x["supplier"],
                               "ec_lot": x.get("ec_lot", ""),
                               "customs": f"20{m[1]}-{m[2]}-{m[3]}" if m else "", "qty": x["qty"], "buy_price": x["buy_price"],
                               "reason": x["reason"]})
        g["cats"][x["cat"]] = g["cats"].get(x["cat"], 0) + 1
        if x["supplier"] and x["supplier"] not in g["suppliers"] and len(g["suppliers"]) < 4:
            g["suppliers"].append(x["supplier"])
        g["first"], g["last"] = min(g["first"], x["date"]), max(g["last"], x["date"])
    low = {n.lower(): n for n in names}
    top = {k for k, _ in sorted(groups.items(), key=lambda kv: -kv[1]["amount"])[:150]}   # 후보 이름 찾기는 느려서 금액 큰 품목만
    for k, g in groups.items():
        g["cat"] = max(g["cats"], key=g["cats"].get)
        same = re.findall(r"그 원가계산서 품목: ([^)]*)", g["reason"])
        sug = [t.strip() for t in same[0].split(",")] if same else []
        if k in top:
            sug += [low[m] for m in difflib.get_close_matches(item_base(g["item"]).lower(), list(low), n=6, cutoff=0.5)]
        g["suggest"] = list(dict.fromkeys(x for x in sug if x))[:6]
        # 📄 붙일 원가계산서 후보: 같은 품목(연결 포함) 원가계산서, 없으면 매입처 칸 통관일 ±15일의 원가계산서 — 날짜 가까운 순
        ref = (g["lines"][0]["customs"] if g.get("lines") and g["lines"][0]["customs"] else g["first"])
        try:
            rd = datetime.strptime(ref, "%Y-%m-%d")
        except ValueError:
            rd = None
        pool = list(_cost_cands(idx, g["item"]))
        if not pool and rd:
            pool = [x for k2 in range(-15, 16) for x in _cc(idx)["bydate"].get((rd + timedelta(days=k2)).strftime("%Y-%m-%d"), [])]
        def gap(x):
            try:
                return abs((datetime.strptime(x["customs_date"], "%Y-%m-%d") - rd).days) if rd else 0
            except (TypeError, ValueError):
                return 9999
        seen_s, sheets_out = set(), []
        for x in sorted(pool, key=gap):
            key2 = (x["filename"], x["item"])
            if key2 in seen_s:
                continue
            seen_s.add(key2)
            sheets_out.append({"filename": x["filename"], "item": x["item"], "customs_date": x["customs_date"], "supplier": x["supplier"],
                               "landed": x["landed"], "gap": gap(x)})
            if len(sheets_out) >= 8:
                break
        g["sheets"] = sheets_out
        mm = re.match(r"공급사가 다름: 매입처 '([^']+)' ↔ 원가계산서 '([^']+)'", g["reason"])
        g["sup_pair"] = [mm[1], mm[2]] if mm else None
    grouped = sorted(groups.values(), key=lambda g: -g["amount"])
    cats = {}
    for x in missing:
        cats[x["cat"]] = cats.get(x["cat"], 0) + 1
    return {"year": year, "years": years, "sheets": n_sheets[0], "first": n_sheets[2], "last": n_sheets[1],
            "items": len(idx), "ok": ok, "diff": diff[:500], "missing": missing[:500], "n_diff": len(diff),
            "n_missing": len(missing), "tol": tol, "groups": grouped[:400], "cats": cats, "n_ignored": n_ignored,
            "ignored": list(ignore.values()), "aliases": cost_alias_list(idx), "skip_sup": skip_sup, "n_domestic": n_domestic,
            "ec_lines": ec_n, "ec_has_lot": ec_has}


def cost_alias_list(idx: dict = None) -> list:
    with db() as c:
        al = cost_alias(c)
    out = []
    for k, v in al.items():
        t = _alias_target(v)
        out.append({"key": k, "item": (v.get("item") if isinstance(v, dict) else "") or k, "target": t,
                    "found": len(_alias_rows(idx, t)) if idx is not None else None})
    return out


# ---- 📒 거래명세서로 일계장(매출액 · 매출품목 · 매입매출장) 만들기
COMPANIES = ("이알씨", "켐코스")
LEDGER_TPL_DIR = Path(os.getenv("TEAMHUB_LEDGER_TPL_DIR", str(Path(DB_PATH).parent / "ledger_tpl")))


def xls_to_openpyxl(data: bytes, first_only: bool = False, max_cols: int = 0):
    """.xls(옛 엑셀) → openpyxl 통합문서: 값 + 글꼴·배경색·테두리·정렬·숫자 형식·열 너비·행 높이·병합·틀 고정까지 복사."""
    import xlrd
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    bk = xlrd.open_workbook(file_contents=data, formatting_info=True, on_demand=first_only)
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    def rgb(idx):
        c = bk.colour_map.get(idx)
        return "%02X%02X%02X" % c if c else None
    cache = {}

    def style(xi):
        if xi in cache:
            return cache[xi]
        xf = bk.xf_list[xi]
        f = bk.font_list[xf.font_index]
        fc = rgb(f.colour_index)
        font = Font(name=f.name, size=f.height / 20, bold=bool(f.bold), italic=bool(f.italic),
                    underline="single" if f.underline_type else None, color=fc and "FF" + fc)
        bg = rgb(xf.background.pattern_colour_index) if xf.background.fill_pattern else None
        fill = PatternFill("solid", fgColor="FF" + bg) if bg else PatternFill()
        lines = {1: "thin", 2: "medium", 3: "dashed", 4: "dotted", 5: "thick", 6: "double", 7: "hair"}
        b = xf.border
        side = lambda ln, ci: Side(style=lines.get(ln), color=(rgb(ci) and "FF" + rgb(ci))) if ln else Side()
        border = Border(left=side(b.left_line_style, b.left_colour_index), right=side(b.right_line_style, b.right_colour_index),
                        top=side(b.top_line_style, b.top_colour_index), bottom=side(b.bottom_line_style, b.bottom_colour_index))
        a = xf.alignment
        align = Alignment(horizontal={1: "left", 2: "center", 3: "right", 4: "fill", 5: "justify", 6: "centerContinuous"}.get(a.hor_align),
                          vertical={0: "top", 1: "center", 2: "bottom", 3: "justify"}.get(a.vert_align), wrap_text=bool(a.text_wrapped))
        fmt = (bk.format_map[xf.format_key].format_str if xf.format_key in bk.format_map else "") or "General"
        cache[xi] = (font, fill, border, align, fmt)
        return cache[xi]
    for sh in ([bk.sheet_by_index(0)] if first_only else bk.sheets()):   # first_only: 첫 시트만 (원가계산서 양식 — 빠르게)
        ws = wb.create_sheet(sh.name)
        for r in range(sh.nrows):
            for c in range(min(sh.ncols, max_cols) if max_cols else sh.ncols):
                cell = ws.cell(row=r + 1, column=c + 1)
                ct, v = sh.cell_type(r, c), sh.cell_value(r, c)
                if ct in (xlrd.XL_CELL_NUMBER, xlrd.XL_CELL_DATE):
                    cell.value = int(v) if float(v).is_integer() and abs(v) < 1e15 else v
                elif ct == xlrd.XL_CELL_TEXT and v != "":
                    cell.value = v
                elif ct == xlrd.XL_CELL_BOOLEAN:
                    cell.value = bool(v)
                font, fill, border, align, fmt = style(sh.cell_xf_index(r, c))
                cell.font, cell.fill, cell.border, cell.alignment, cell.number_format = font, fill, border, align, fmt
        for c, ci in sh.colinfo_map.items():
            ws.column_dimensions[get_column_letter(c + 1)].width = ci.width / 256
            if ci.hidden:
                ws.column_dimensions[get_column_letter(c + 1)].hidden = True
        for r, ri in sh.rowinfo_map.items():
            if ri.height and not ri.height_mismatch is None:
                ws.row_dimensions[r + 1].height = ri.height / 20
        for r1, r2, c1, c2 in sh.merged_cells:
            ws.merge_cells(start_row=r1 + 1, end_row=r2, start_column=c1 + 1, end_column=c2)
        if sh.horz_split_pos or sh.vert_split_pos:
            ws.freeze_panes = ws.cell(row=sh.horz_split_pos + 1, column=sh.vert_split_pos + 1)
    return wb


def _copy_style(src, dst):
    dst.font, dst.fill, dst.border, dst.alignment, dst.number_format = (
        src.font.copy(), src.fill.copy(), src.border.copy(), src.alignment.copy(), src.number_format)


def stmt_company(c) -> callable:
    """거래명세서 줄 → 회사. 이카운트 창고명(이알씨창고/켐코스 창고) 또는 출고 창고 코드, 없으면 기본 회사."""
    whs = {r["code"]: r["name"] for r in c.execute("SELECT code, name FROM ecount_warehouses")}
    default = get_setting(c, "ledger_default_company", "이알씨")

    def f(item_wh: str, quote_wh: str) -> str:
        name = item_wh or whs.get(quote_wh, "")
        for co in COMPANIES:
            if co in name.replace(" ", ""):
                return co
        return default
    return f


def ledger_build(c, upto: str, company: str) -> dict:
    """1월 1일 ~ upto 거래명세서(작성중 제외) → 일계장 줄. 매입쪽은 이미 올라온 일계장 → 재고 로트 → 같은 품목 최근 매입 순으로 채움."""
    year = int(upto[:4])
    comp = stmt_company(c)
    canon = inv_customer_fn(c)
    ckey = lambda n: _norm_company(canon(n) or n)
    ikey = lambda n: _item_key(item_base(n))
    other = [x for x in COMPANIES if x != company][0]
    st = [dict(r) for r in c.execute(
        "SELECT q.id, q.quote_date, q.customer_name, q.ecount_wh, qi.seq, qi.name, qi.spec, qi.qty, qi.unit, qi.unit_price,"
        " qi.supply, qi.vat, qi.wh, qi.lot, qi.origin FROM quote_items qi JOIN quotes q ON q.id = qi.quote_id"
        " WHERE q.doc_type = 'statement' AND q.status != 'draft' AND q.quote_date BETWEEN ? AND ? AND qi.name != ''"
        " ORDER BY q.quote_date, q.id, qi.seq", (f"{year}-01-01", upto))]
    no_wh = sum(1 for r in st if not r["wh"] and not r["ecount_wh"])
    st = [r for r in st if comp(r["wh"], r["ecount_wh"]) == company]
    # 1) 이미 올라온 일계장의 같은 줄 (날짜·거래처·품목·수량) → 매입처·매입단가 그대로
    old, loose, loose_m, blank, by_amt = {}, {}, {}, {}, {}
    hist = {}
    mine = []          # 올린 일계장의 올해 줄 — 거래명세서와 안 맞는 줄(직접 적은 줄)은 그대로 남김
    for r in c.execute("SELECT * FROM ledger WHERE company IN (?, '') ORDER BY date, src_row", (company,)):
        r = dict(r)
        if r["date"][:4] == str(year) and r["date"] <= upto:
            mine.append(r)
        if not (r["buy_price"] or r["purchase"]):
            # 매입단가가 빈 줄(전에 팀허브가 만든 '매입단가 확인 필요' 줄)은 베끼지 않고 원가계산서 등에서 다시 찾음
            blank.setdefault((r["date"], ckey(r["customer"]), ikey(r["item"])), []).append(r)
            continue
        if "매입단가 확인 필요" in (r["note"] or ""):   # 매입단가를 직접 채웠으면 옛 표시는 지움
            r["note"] = re.sub(r"\s*/?\s*매입단가 확인 필요.*$", "", r["note"]).strip()
        by_amt.setdefault((r["date"], ckey(r["customer"]), round(r["qty"] or 0, 2), round(r["sales"] or 0)), []).append(r)
        old.setdefault((r["date"], ckey(r["customer"]), ikey(r["item"]), round(r["qty"] or 0, 2)), []).append(r)
        loose.setdefault((r["date"], ckey(r["customer"]), ikey(r["item"])), []).append(r)
        loose_m.setdefault((r["date"][:7], ckey(r["customer"])), []).append(r)
        if r["buy_price"]:
            hist[ikey(r["item"])] = r            # 같은 품목 가장 최근 매입
    cidx = cost_index(c)
    lots = {}
    for r in c.execute("SELECT item, origin, customs_date, cost_krw FROM inv_lots WHERE cost_krw > 0"):
        lots.setdefault(ikey(r["item"]), []).append(dict(r))
    out = []
    for r in st:
        k = (r["quote_date"], ckey(r["customer_name"]), ikey(r["name"]), round(r["qty"] or 0, 2))
        sales, vat, qty = float(r["supply"] or 0), float(r["vat"] or 0), float(r["qty"] or 0)
        row = {"date": r["quote_date"], "item": r["name"] + (f" ({r['spec']})" if r["spec"] and r["spec"] not in r["name"] else ""),
               "qty": qty, "customer": r["customer_name"], "sale_price": r["unit_price"], "sales": sales, "vat": vat,
               "supplier": "", "buy_price": None, "origin": "", "note": "", "src": ""}
        lk = k[:3]
        for o in blank.get(lk, []):          # 같은 줄의 빈 옛 줄은 '쓴 것'으로 (아래에서 다시 붙지 않게)
            if not o.get("_used"):
                o["_used"] = True
                break
        pool = [o for o in loose.get(lk, []) if not o.get("_used")]
        amt = [o for o in by_amt.get((k[0], k[1], k[3], round(sales)), []) if not o.get("_used")]
        if old.get(k) and any(not o.get("_used") for o in old[k]):
            o = next(o for o in old[k] if not o.get("_used"))
            o["_used"] = True
            row.update(supplier=o["supplier"], buy_price=o["buy_price"], origin=o["origin"], note=o["note"], src="ledger",
                       purchase=o["purchase"])
        elif pool and abs(sum(o["qty"] or 0 for o in pool) - qty) < 0.01:
            # 일계장에서는 한 줄을 로트별로 나눠 적은 경우 (예: 100kg → 60kg + 40kg) → 합쳐서 매입
            for o in pool:
                o["_used"] = True
            pur = sum(o["purchase"] or 0 for o in pool)
            row.update(supplier=" / ".join(dict.fromkeys(o["supplier"] for o in pool if o["supplier"])),
                       buy_price=round(pur / qty) if qty else None, origin=pool[0]["origin"],
                       note=" / ".join(dict.fromkeys(o["note"] for o in pool if o["note"])), src="ledger", purchase=pur)
        elif amt and not pool:
            o = amt[0]                           # 품목 이름만 다르게 적은 줄 (같은 날·거래처·수량·매출액) → 그 줄 그대로
            o["_used"] = True
            row.update(supplier=o["supplier"], buy_price=o["buy_price"], origin=o["origin"], note=o["note"], src="ledger",
                       purchase=o["purchase"])
        elif pool:
            o = pool[0]                          # 같은 날·거래처·품목인데 수량이 다름 → 그 줄의 매입단가로
            o["_used"] = True
            row.update(supplier=o["supplier"], buy_price=o["buy_price"], origin=o["origin"], src="ledger",
                       note=(o["note"] + " / " if o["note"] else "") + "수량 다름 — 확인")
        elif (mp := [o for o in loose_m.get((k[0][:7], k[1]), []) if not o.get("_used")]) and \
                abs(sum(o["sales"] for o in mp) - sales) <= max(1000, abs(sales) * 0.005):
            # 이카운트에는 한 달치를 한 줄로(예: 관계사 '○○ 외'), 일계장에는 품목별로 적은 경우 → 그 달 그 거래처 줄을 합쳐서
            for o in mp:
                o["_used"] = True
            pur = sum(o["purchase"] or 0 for o in mp)
            row.update(supplier="(일계장 품목별 합계)", buy_price=round(pur / qty) if qty else None, src="ledger",
                       purchase=pur, note=f"일계장 {len(mp)}줄 합계")
        elif (ch := cost_lookup(cidx, r["name"], r["quote_date"], r["lot"])) and not (
                other in ckey(r["customer_name"]) or _norm_company(other) in _norm_company(r["customer_name"])):
            row.update(supplier=f"{ch['supplier']} {ch['customs_date'][2:].replace('-', '')}".strip(), buy_price=ch["landed"],
                       src="cost", note=f"원가계산서 {ch['customs_date']}" + (" (선납 — 통관 뒤 판매분)" if ch.get("presale") else "")
                       + ("" if ch.get("exact") or _item_key(item_base(ch["item"])) == _item_key(item_base(r["name"]))
                          else f" · 품목 '{ch['item']}'")
                       + (" · 공급사 다름 확인" if ch.get("sup_guess") else ""))
        elif other in ckey(r["customer_name"]) or _norm_company(other) in _norm_company(r["customer_name"]):
            # 관계사(켐코스↔이알씨) 넘김은 원가로 넘기므로 매입 = 매출 (이익 0) — 이카운트는 한 달치를 묶어 적어 줄이 안 맞음
            row.update(supplier=f"{other} 이전분", buy_price=r["unit_price"], purchase=sales, src="internal",
                       note="관계사 넘김 — 매입=매출로 봄")
        else:
            lot = (r["lot"] or "").strip()
            tok = re.sub(r"(제품|서류|내자|ERC|이알씨|켐코스)", " ", lot).split()
            m = re.search(r"(\d{6})", lot)
            cd = f"20{m[1][:2]}-{m[1][2:4]}-{m[1][4:]}" if m else ""
            cand = lots.get(ikey(r["name"]), [])
            hit = next((x for x in cand if cd and x["customs_date"] == cd), None) or \
                next((x for x in cand if tok and tok[0].lower() in (x["origin"] or "").lower()), None)
            h = hist.get(ikey(r["name"]))
            if hit:
                row.update(supplier=(tok[0] if tok else hit["origin"]) + "(재고)", buy_price=hit["cost_krw"], src="lot")
            elif h:
                row.update(supplier=h["supplier"], buy_price=h["buy_price"], origin=h["origin"], src="recent")
            else:
                row.update(supplier=tok[0] if tok else "", src="none",
                           note="매입단가 확인 필요 — " + cost_miss_reason(cidx, r["name"], r["quote_date"], r["lot"]))
            if lot and not row["note"]:
                row["note"] = lot
        if "purchase" not in row:
            row["purchase"] = round((row["buy_price"] or 0) * qty)
        # 매입단가를 못 찾은 줄은 매입 0으로 두면 매출 전부가 이익이 되므로 이익에서 뺌 (0)
        row["profit"] = 0 if row["src"] == "none" else row["sales"] - row["purchase"]
        row["internal"] = other in ckey(row["customer"]) or _norm_company(other) in _norm_company(row["customer"])
        out.append(row)
    # 올린 일계장에서 거래명세서와 짝이 안 맞은 줄 = 직접 적은 줄 → 그대로 남김 (팀허브가 만든 빈 '매입단가 확인 필요' 줄은 뺌)
    for o in mine:
        if o.get("_used") or (not (o["buy_price"] or o["purchase"]) and "매입단가 확인 필요" in (o["note"] or "")):
            continue
        sales = float(o["sales"] or 0)
        out.append({"date": o["date"], "item": o["item"], "qty": float(o["qty"] or 0), "customer": o["customer"],
                    "sale_price": o["sale_price"], "sales": sales, "vat": round(sales * 0.1), "supplier": o["supplier"],
                    "buy_price": o["buy_price"], "origin": o["origin"], "purchase": float(o["purchase"] or 0),
                    "profit": float(o["profit"] if o["profit"] is not None else sales - float(o["purchase"] or 0)),
                    "note": o["note"], "src": "user",
                    "internal": other in ckey(o["customer"]) or _norm_company(other) in _norm_company(o["customer"])})
    out.sort(key=lambda x: x["date"])       # 같은 날 안에서는 거래명세서 줄 다음에 직접 적은 줄
    return {"rows": out, "other": other, "year": year, "no_wh": no_wh}


# 일계장 '매출액' 시트 일자별 칸: 주말·공휴일(근로자의날 포함)은 연한 노란색 — 회사 일계장 양식과 같은 표시
KR_HOLIDAYS = {
    2025: "01-01 01-27 01-28 01-29 01-30 03-01 03-03 05-01 05-05 05-06 06-03 06-06 08-15 10-03 10-05 10-06 10-07 10-08 10-09 12-25",
    2026: "01-01 02-16 02-17 02-18 03-01 03-02 05-01 05-05 05-24 05-25 06-03 06-06 08-15 08-17 09-24 09-25 09-26 10-03 10-05 10-09 12-25",
    2027: "01-01 02-06 02-07 02-08 02-09 03-01 05-01 05-05 05-13 06-06 08-15 08-16 09-14 09-15 09-16 10-03 10-04 10-09 10-11 12-25",
}


def is_day_off(y: int, m: int, d: int) -> bool:
    try:
        wd = datetime(y, m, d).weekday()
    except ValueError:
        return False
    return wd >= 5 or f"{m:02d}-{d:02d}" in KR_HOLIDAYS.get(y, "").split()


def _rewrite_rows(ws, first: int, values: list, mark=None):
    """first 행부터 values 를 쓰되, 원래 첫 데이터 행의 서식을 모든 새 행에 입히고, 데이터 뒤에 있던 행(합계·색칠된 빈 행)은 그 아래로 옮김.
    mark(i) 가 참인 행은 노란색."""
    from openpyxl.styles import PatternFill
    maxc = ws.max_column
    isnum = lambda v: isinstance(v, (int, float))
    last = first
    for r in range(first, ws.max_row + 1):
        if isnum(ws.cell(row=r, column=1).value):
            last = r
    proto = [ws.cell(row=first, column=c) for c in range(1, maxc + 1)]
    proto_st = [(x.font.copy(), x.fill.copy(), x.border.copy(), x.alignment.copy(), x.number_format) for x in proto]
    tail = []
    for r in range(last + 1, ws.max_row + 1):
        tail.append([(ws.cell(row=r, column=c).value, (ws.cell(row=r, column=c).font.copy(), ws.cell(row=r, column=c).fill.copy(),
                      ws.cell(row=r, column=c).border.copy(), ws.cell(row=r, column=c).alignment.copy(),
                      ws.cell(row=r, column=c).number_format)) for c in range(1, maxc + 1)])
    tail_h = [ws.row_dimensions[r].height for r in range(last + 1, ws.max_row + 1)]
    ws.delete_rows(first, ws.max_row - first + 1)
    yellow = PatternFill("solid", fgColor="FFFFF2CC")
    for i, vals in enumerate(values):
        r = first + i
        for c in range(1, maxc + 1):
            cell = ws.cell(row=r, column=c)
            cell.font, cell.fill, cell.border, cell.alignment, cell.number_format = proto_st[c - 1]
            v = vals[c - 1] if c - 1 < len(vals) else None
            if isinstance(v, tuple):     # (수식, 미리 계산한 값)
                cell.value = v[0]
                ws.parent.__dict__.setdefault("_th_cache", {})[(ws.title, cell.coordinate)] = v[1]
            else:
                cell.value = v
            if mark and mark(i):
                cell.fill = yellow
    r0 = first + len(values)
    for k, row in enumerate(tail):
        for c, (v, st) in enumerate(row, 1):
            cell = ws.cell(row=r0 + k, column=c)
            cell.value = v
            cell.font, cell.fill, cell.border, cell.alignment, cell.number_format = st
        if tail_h[k]:
            ws.row_dimensions[r0 + k].height = tail_h[k]
    return r0, len(tail)


LM = "'매입매출장'"


def _put(ws, row: int, col: int, v):
    """칸에 값 또는 (수식, 값) 을 씀."""
    cell = ws.cell(row=row, column=col)
    if isinstance(v, tuple):
        cell.value = v[0]
        ws.parent.__dict__.setdefault("_th_cache", {})[(ws.title, cell.coordinate)] = v[1]
    else:
        cell.value = v
    return cell


def _lm_row(x: dict, r: int) -> list:
    """매입매출장 한 줄 (r = 엑셀 행 번호). 매출액·세액·매입액·세액·손익은 수식 — 매입단가를 직접 적으면 바로 다시 계산됨."""
    q, sp, bp = x["qty"] or 0, x["sale_price"], x["buy_price"]
    sales, vat, pur = round(x["sales"]), round(x["vat"]), round(x["purchase"])
    if bp is not None and q and abs(round(q * bp) - pur) > 1:
        bp = pur / q                     # 일계장 여러 줄 합계 등으로 매입액이 단가×수량과 다르면 단가를 맞춰 둠
    J = (f"=ROUND(D{r}*G{r},0)", sales) if sp is not None and abs(round(q * sp) - sales) <= 1 else sales
    K = (f"=ROUND(J{r}*0.1,0)", vat) if abs(round(sales * 0.1) - vat) <= 1 else vat
    L = (f"=ROUND(D{r}*H{r},0)", pur) if (bp is None and not pur) or (bp is not None and abs(round(q * bp) - pur) <= 1) else pur
    M = (f"=ROUND(L{r}*0.1,0)", round(pur * 0.1))
    N = (f'=IF(H{r}="",0,J{r}-L{r})' if x["src"] == "none" else f"=J{r}-L{r}", round(x["profit"]) if x["src"] == "none" else sales - pur)
    return [int(x["date"][5:7]), int(x["date"][8:]), x["item"], x["qty"], x["customer"], x["supplier"], sp, bp, x["origin"],
            J, K, L, M, N, None, x["note"]]


def _ms_row(x: dict, r: int, mon: int, no: int, lr: int) -> list:
    """매출품목 한 줄: 매입단가·매입액은 매입매출장 같은 줄을 따라감 (lr = 매입매출장 행, 0 이면 이 시트 안에서 계산)."""
    q, sp = x["qty"] or 0, x["sale_price"]
    sales, pur = round(x["sales"]), round(x["purchase"])
    G = (f"=ROUND(E{r}*F{r},0)", sales) if sp is not None and abs(round(q * sp) - sales) <= 1 else sales
    if lr:
        H = (f'=IF({LM}!H{lr}="","",{LM}!H{lr})', x["buy_price"] if x["buy_price"] is not None else "")
        I = (f"={LM}!L{lr}", pur)
    else:
        H, I = x["buy_price"], (f"=ROUND(E{r}*H{r},0)", pur)
    return [mon, int(x["date"][8:]), no, x["item"], x["qty"], sp, G, H, I, x["customer"], x["supplier"], x["note"]]


def _sum_fx(col: str, a: int, b: int, value):
    return (f"=SUM({col}{a}:{col}{b})", value) if b >= a else value


def wb_bytes(wb) -> bytes:
    """openpyxl 로 저장하면서 수식 칸에 미리 계산한 값도 넣음 (팀허브가 다시 읽거나 미리보기에서도 숫자가 보이게)."""
    import io
    import zipfile
    from xml.sax.saxutils import escape
    buf = io.BytesIO()
    wb.save(buf)
    cache = wb.__dict__.get("_th_cache") or {}
    if not cache:
        return buf.getvalue()
    titles = {f"xl/worksheets/sheet{i + 1}.xml": ws.title for i, ws in enumerate(wb.worksheets)}
    zin = zipfile.ZipFile(io.BytesIO(buf.getvalue()))
    out = io.BytesIO()
    pat = re.compile(r'<c r="([A-Z]+\d+)"([^>]*)><f>(.*?)</f>(?:<v\s*/>|<v></v>)</c>', re.S)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            t = titles.get(info.filename)
            if t:
                def fill(m, t=t):
                    v = cache.get((t, m[1]))
                    if v is None:
                        return m[0]
                    if isinstance(v, str):
                        return f'<c r="{m[1]}"{m[2]} t="str"><f>{m[3]}</f><v>{escape(v)}</v></c>'
                    return f'<c r="{m[1]}"{m[2]}><f>{m[3]}</f><v>{v:g}</v></c>' if isinstance(v, float) else \
                        f'<c r="{m[1]}"{m[2]}><f>{m[3]}</f><v>{v}</v></c>'
                data = pat.sub(fill, data.decode("utf-8")).encode("utf-8")
            zout.writestr(info, data)
    return out.getvalue()


def _ms_formulas(rows: list, other: str, a: int, b: int):
    """매출액 시트용: 매입매출장 범위(a~b행)로 월·일 합계를 구하는 수식 만들기. 거래처 이름으로 관계사·서울향료를 가릴 수 있을 때만 수식."""
    rng = lambda c: f"{LM}!${c}${a}:${c}${b}"
    seoul_ok = all(("서울향료" in (x["customer"] or "").replace(" ", "")) == ("서울향료" in (x["customer"] or "")) for x in rows)
    int_ok = all(x["internal"] == (other in (x["customer"] or "")) for x in rows)
    return rng, seoul_ok, int_ok


def ledger_fill_template(wb, b: dict, prev: list, company: str, date: str):
    """보관한 일계장 양식에 거래명세서로 만든 숫자를 채움 (매출액 · 매출품목 · 매입매출장)."""
    rows, other, y = b["rows"], b["other"], b["year"]
    mon = int(date[5:7])
    seoul = lambda n: "서울향료" in (n or "").replace(" ", "")
    lm_first = None
    if "매입매출장" in wb.sheetnames:
        w_lm = wb["매입매출장"]
        lm_first = next((r for r in range(2, 10) if isinstance(w_lm.cell(row=r, column=1).value, (int, float))), 3)
    lm_last = (lm_first or 0) + len(rows) - 1
    use_fx = bool(lm_first and rows)
    rng, seoul_ok, int_ok = _ms_formulas(rows, other, lm_first or 0, lm_last)
    if "매출액" in wb.sheetnames:
        ws = wb["매출액"]
        hdr = next((r for r in range(1, 15) if str(ws.cell(row=r, column=1).value or "").strip() == "월"), 3)
        tot = [0] * 7
        for m in range(1, 13):
            cur = [x for x in rows if int(x["date"][5:7]) == m]
            pv = [x for x in prev if x["month"] == m]
            vals = [sum(x["sales"] for x in cur), sum(x["sales"] for x in cur if x["internal"]),
                    sum(x["sales"] for x in cur if seoul(x["customer"])), sum(x["profit"] for x in cur),
                    sum(x["sales"] for x in pv), sum(x["sales"] for x in pv if other in (x["customer"] or "")),
                    sum(x["sales"] for x in pv if seoul(x["customer"]))]
            tot = [a + v for a, v in zip(tot, vals)]
            cells = [round(v) for v in vals]
            if use_fx:   # 올해 4칸은 매입매출장에서 수식으로 (매입단가를 고치면 이익도 바뀜)
                cells[0] = (f"SUMIF({rng('A')},{m},{rng('J')})", cells[0])
                if int_ok:
                    cells[1] = (f'SUMIFS({rng("J")},{rng("A")},{m},{rng("E")},"*{other}*")', cells[1])
                if seoul_ok:
                    cells[2] = (f'SUMIFS({rng("J")},{rng("A")},{m},{rng("E")},"*서울향료*")', cells[2])
                cells[3] = (f"SUMIF({rng('A')},{m},{rng('N')})", cells[3])
                cells = [("=" + v[0], v[1]) if isinstance(v, tuple) else v for v in cells]
            for k, v in enumerate(cells[:4] if not prev else cells):   # 작년 일계장을 안 올렸으면 양식에 있던 작년 숫자 그대로
                _put(ws, hdr + m, 2 + k, v)
        from openpyxl.utils import get_column_letter as _gl
        for k, v in enumerate(tot):
            _put(ws, hdr + 13, 2 + k, _sum_fx(_gl(2 + k), hdr + 1, hdr + 12, round(v)))
        from openpyxl.comments import Comment
        for m in range(1, 14):   # 이익 칸: 매입단가 확인 필요 줄이 있으면 메모로 알림
            miss = [x for x in rows if x["src"] == "none" and (m == 13 or int(x["date"][5:7]) == m)]
            cell = ws.cell(row=hdr + m, column=5)
            cell.comment = Comment(f"매입단가 확인 필요 {len(miss)}건 (매출 {round(sum(x['sales'] for x in miss)):,}원)은 "
                                   "이익에서 뺐습니다. 매입단가를 채우면 다시 만들어 주세요.", "팀허브") if miss else None
        for c in range(1, 15):   # 작성일
            if str(ws.cell(row=hdr - 1, column=c).value or "").replace(" ", "").startswith("작성일"):
                ws.cell(row=hdr - 1, column=c + 1, value=datetime.strptime(date, "%Y-%m-%d"))
                for k in range(c + 2, c + 7):
                    if isinstance(ws.cell(row=hdr - 1, column=k).value, (int, float)):
                        ws.cell(row=hdr - 1, column=k).value = None   # 뜻을 모르는 옛 숫자는 지움
        dcol = next((c for c in range(8, 16) if str(ws.cell(row=hdr, column=c).value or "").replace(" ", "") == "월/일"), None)
        if dcol:
            end = next((r for r in range(hdr + 1, hdr + 60) if str(ws.cell(row=r, column=dcol).value or "").strip() == "총"), None)
            if end:
                import calendar
                days = {}
                for x in rows:
                    if int(x["date"][5:7]) == mon:
                        d = days.setdefault(int(x["date"][8:]), [0, 0])
                        d[0] += x["sales"]
                        d[1] += x["sales"] if seoul(x["customer"]) else 0
                nd = calendar.monthrange(y, mon)[1]
                from openpyxl.styles import PatternFill
                off_fill = PatternFill("solid", fgColor="FFFFFFCC")   # 양식의 연한 노란색
                for i, r in enumerate(range(hdr + 1, end)):
                    day = i + 1
                    if day <= nd:
                        v = days.get(day, [0, 0])
                        ws.cell(row=r, column=dcol, value=f"{mon}/{day:02d}")
                        _put(ws, r, dcol + 1, (f"=SUMIFS({rng('J')},{rng('A')},{mon},{rng('B')},{day})", round(v[0])) if use_fx else round(v[0]))
                        _put(ws, r, dcol + 2, (f'=SUMIFS({rng("J")},{rng("A")},{mon},{rng("B")},{day},{rng("E")},"*서울향료*")', round(v[1]))
                             if use_fx and seoul_ok else round(v[1]))
                        # 양식에 남아 있던 다른 달의 주말 색을 지우고, 이 달 주말·공휴일만 다시 칠함
                        for k in range(3):
                            ws.cell(row=r, column=dcol + k).fill = off_fill if is_day_off(y, mon, day) else PatternFill(fill_type=None)
                    else:
                        for k in range(3):
                            ws.cell(row=r, column=dcol + k).value = None
                from openpyxl.utils import get_column_letter as _gl
                for k in (1, 2):
                    _put(ws, end, dcol + k, _sum_fx(_gl(dcol + k), hdr + 1, end - 1, round(sum(v[k - 1] for v in days.values()))))
    if "매출품목" in wb.sheetnames:
        ws = wb["매출품목"]
        first = next((r for r in range(2, 10) if isinstance(ws.cell(row=r, column=1).value, (int, float))), 3)
        pos = {id(x): i for i, x in enumerate(rows)}
        cur = [x for x in rows if int(x["date"][5:7]) == mon]
        _rewrite_rows(ws, first, [_ms_row(x, first + i, mon, i + 1, (lm_first + pos[id(x)]) if lm_first else 0)
                                  for i, x in enumerate(cur)], mark=lambda i: cur[i]["src"] == "none")
    if "매입매출장" in wb.sheetnames:
        ws = wb["매입매출장"]
        first = next((r for r in range(2, 10) if isinstance(ws.cell(row=r, column=1).value, (int, float))), 3)
        r0, nt = _rewrite_rows(ws, first, [_lm_row(x, first + i) for i, x in enumerate(rows)],
                               mark=lambda i: rows[i]["src"] == "none")
        sums = {4: sum(x["qty"] for x in rows), 10: sum(x["sales"] for x in rows), 11: sum(x["vat"] for x in rows),
                12: sum(x["purchase"] for x in rows), 13: sum(x["purchase"] for x in rows) * 0.1,
                14: sum(x["profit"] for x in rows)}
        for k in range(nt):   # 데이터 아래 합계 줄이 있으면 새 합계로
            if any(isinstance(ws.cell(row=r0 + k, column=c).value, (int, float)) for c in sums):
                from openpyxl.utils import get_column_letter as _gl
                for c, v in sums.items():
                    _put(ws, r0 + k, c, _sum_fx(_gl(c), first, r0 - 1, round(v, 2)))
                break
    return wb


@app.get("/api/ledger/make")
def ledger_make(date: str = "", company: str = "이알씨", preview: bool = False, user: dict = Depends(current_user)):
    """거래명세서로 그날 기준 일계장 엑셀(xlsx) — 매출액 · 매출품목 · 매입매출장 시트."""
    import io
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    date = date if re.match(r"^\d{4}-\d{2}-\d{2}$", date or "") else datetime.now().strftime("%Y-%m-%d")
    if company not in COMPANIES:
        raise HTTPException(400, "회사를 고르세요.")
    with db() as c:
        if not can_see_cost(c, user):
            raise HTTPException(403, "이익 분석은 관리자만 볼 수 있습니다.")
        b = ledger_build(c, date, company)
        prev = [dict(r) for r in c.execute("SELECT * FROM ledger WHERE year = ? AND company IN (?, '')",
                                           (b["year"] - 1, company))]
    rows, other, y = b["rows"], b["other"], b["year"]
    mon = int(date[5:7])
    seoul = lambda n: "서울향료" in (n or "").replace(" ", "")
    tpl = LEDGER_TPL_DIR / f"{company}.xls"
    stat = {"template": tpl.exists(), "rows": len(rows), "sales": sum(r["sales"] for r in rows),
            "ledger": sum(r["src"] == "ledger" for r in rows), "lot": sum(r["src"] == "lot" for r in rows),
            "recent": sum(r["src"] == "recent" for r in rows), "none": sum(r["src"] == "none" for r in rows), "none_sales": sum(r["sales"] for r in rows if r["src"] == "none"),
            "internal": sum(r["src"] == "internal" for r in rows), "no_wh": b["no_wh"], "user": sum(r["src"] == "user" for r in rows),
            "cost": sum(r["src"] == "cost" for r in rows),
            "purchase": sum(r["purchase"] for r in rows), "profit": sum(r["profit"] for r in rows),
            "company": company, "date": date}
    if preview:
        return stat
    name = f"일계장_{company}_{date.replace('-', '.')}.xlsx"
    if tpl.exists():
        wb = ledger_fill_template(xls_to_openpyxl(tpl.read_bytes()), b, prev, company, date)
        return Response(content=wb_bytes(wb), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": "attachment; filename*=UTF-8''" + urllib.parse.quote(name)})
    wb = openpyxl.Workbook()
    bold, yellow = Font(bold=True), PatternFill("solid", fgColor="FFF2CC")
    # 매출액
    ws = wb.active
    ws.title = "매출액"
    ws.append(["매출 집계표"])
    ws.append([f"회사명 : 주식회사 {company}", "", "(부가세별도)", "", "", "", "작성일 :", date])
    ws.append(["월", f"{y}년 매출", f"{y}년 {other}", f"{y}년 서울", f"{y}년 이익", f"{y - 1}년 매출", f"{y - 1}년 {other}",
               f"{y - 1}년 서울", "", "월/일", "일 순매출액", "서울 1,2공장"])
    days = {}
    for r in rows:
        if int(r["date"][5:7]) == mon:
            d = days.setdefault(r["date"], [0, 0])
            d[0] += r["sales"]
            d[1] += r["sales"] if seoul(r["customer"]) else 0
    import calendar
    last_day = calendar.monthrange(y, mon)[1]
    tot = [0] * 7
    lf, ll = 3, 2 + len(rows)          # 매입매출장 데이터 행 (제목·머리글 2줄 아래)
    use_fx = bool(rows)
    rng, seoul_ok, int_ok = _ms_formulas(rows, other, lf, ll)
    for m in range(1, 13):
        cur = [x for x in rows if int(x["date"][5:7]) == m]
        pv = [x for x in prev if x["month"] == m]
        vals = [sum(x["sales"] for x in cur), sum(x["sales"] for x in cur if x["internal"]),
                sum(x["sales"] for x in cur if seoul(x["customer"])), sum(x["profit"] for x in cur),
                sum(x["sales"] for x in pv), sum(x["sales"] for x in pv if other in (x["customer"] or "")),
                sum(x["sales"] for x in pv if seoul(x["customer"]))]
        tot = [a + b2 for a, b2 in zip(tot, vals)]
        r = 3 + m
        ws.cell(row=r, column=1, value=m)
        cells = [round(v) for v in vals]
        if use_fx:
            cells[0] = (f"=SUMIF({rng('A')},{m},{rng('J')})", cells[0])
            if int_ok:
                cells[1] = (f'=SUMIFS({rng("J")},{rng("A")},{m},{rng("E")},"*{other}*")', cells[1])
            if seoul_ok:
                cells[2] = (f'=SUMIFS({rng("J")},{rng("A")},{m},{rng("E")},"*서울향료*")', cells[2])
            cells[3] = (f"=SUMIF({rng('A')},{m},{rng('N')})", cells[3])
        for k, v in enumerate(cells):
            _put(ws, r, 2 + k, v)
    ws.cell(row=16, column=1, value="합계")
    from openpyxl.utils import get_column_letter as _gl
    for k, v in enumerate(tot):
        _put(ws, 16, 2 + k, _sum_fx(_gl(2 + k), 4, 15, round(v)))
    for dnum in range(1, last_day + 1):  # 월/일 표는 그달 말일까지 오른쪽에
        dd = f"{y}-{mon:02d}-{dnum:02d}"
        v = days.get(dd, [0, 0])
        ws.cell(row=3 + dnum, column=10, value=f"{mon}/{dnum:02d}")
        _put(ws, 3 + dnum, 11, (f"=SUMIFS({rng('J')},{rng('A')},{mon},{rng('B')},{dnum})", round(v[0])) if use_fx else round(v[0]))
        _put(ws, 3 + dnum, 12, (f'=SUMIFS({rng("J")},{rng("A")},{mon},{rng("B")},{dnum},{rng("E")},"*서울향료*")', round(v[1]))
             if use_fx and seoul_ok else round(v[1]))
    ws.cell(row=4 + last_day, column=10, value="총")
    _put(ws, 4 + last_day, 11, _sum_fx("K", 4, 3 + last_day, round(sum(v[0] for v in days.values()))))
    _put(ws, 4 + last_day, 12, _sum_fx("L", 4, 3 + last_day, round(sum(v[1] for v in days.values()))))
    # 매출품목 (이번 달)
    w2 = wb.create_sheet("매출품목")
    w2.append(["월", "일", "NO", "품          목", "수량(kg)", "매출 단가(\\)", "총매출액(\\)", "매입단가(\\)", "총매입액(\\)", "납품처",
               "Origin", "비고"])
    n = 0
    for i, r in enumerate(rows):
        if int(r["date"][5:7]) == mon:
            n += 1
            for c, v in enumerate(_ms_row(r, 1 + n, mon, n, lf + i), 1):
                _put(w2, 1 + n, c, v)
    # 매입매출장 (1월부터)
    w3 = wb.create_sheet("매입매출장")
    w3.append([f"{y}년도 주식회사 {company} 매입매출장 (TeamHub 거래명세서로 작성, {date} 기준)"])
    w3.append(["월", "일", "품     목", "수량(Kg)", "매 출 처", "매입처", "매출단가", "매입단가", "Origin", "총 매 출 액", "세액",
               "총 매 입 액", "세액", "손익", f"{other} 매입 원가", "비고"])
    for i, r in enumerate(rows):
        for c, v in enumerate(_lm_row(r, lf + i), 1):
            cell = _put(w3, lf + i, c, v)
            if r["src"] == "none":
                cell.fill = yellow
    tr = lf + len(rows)
    for c, v in {4: sum(r["qty"] for r in rows), 10: round(sum(r["sales"] for r in rows)), 11: round(sum(r["vat"] for r in rows)),
                 12: round(sum(r["purchase"] for r in rows)), 13: round(sum(r["purchase"] for r in rows) * 0.1),
                 14: round(sum(r["profit"] for r in rows))}.items():
        _put(w3, tr, c, _sum_fx(_gl(c), lf, tr - 1, v))
    for w in (ws, w2, w3):
        for row in w.iter_rows():
            for cell in row:
                if isinstance(cell.value, float) or isinstance(cell.value, int):
                    cell.number_format = "#,##0" if not (isinstance(cell.value, float) and cell.value % 1) else "#,##0.##"
                elif isinstance(cell.value, str) and cell.value.startswith("="):
                    cell.number_format = "#,##0"
        for cell in w[2 if w is ws else 1]:
            cell.font = bold
    ws.column_dimensions["A"].width = 6
    w3.column_dimensions["C"].width = 42
    w3.column_dimensions["E"].width = 18
    w3.column_dimensions["F"].width = 22
    w2.column_dimensions["D"].width = 42
    return Response(content=wb_bytes(wb), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": "attachment; filename*=UTF-8''" + urllib.parse.quote(name)})


@app.get("/api/inventory/profit")
def inventory_profit(year: int = 0, low: float = 10, include_ex: bool = False, user: dict = Depends(current_user)):
    """매입매출장 기준 이익: 줄마다 총매출액 − 총매입액(= 총손익)."""
    with db() as c:
        if not can_see_cost(c, user):
            raise HTTPException(403, "이익 분석은 관리자만 볼 수 있습니다.")
        is_ex, canon = exclude_matcher(c), inv_customer_fn(c)
        rows = c.execute("SELECT * FROM ledger ORDER BY date, src_row").fetchall()
        meta = ledger_meta(c)
    years = sorted({r["year"] for r in rows})
    if not years:
        return {"years": [], "year": None, "meta": meta}
    year = year if year in years else years[-1]
    monthly = {y: {"rev": [0] * 12, "cost": [0] * 12, "profit": [0] * 12} for y in (year, year - 1)}
    yearly, cust, items, sups, low_rows = {}, {}, {}, {}, []
    stats = {"lines": 0, "excluded": 0, "excluded_sales": 0, "excluded_profit": 0}
    for r in rows:
        y, m = r["year"], r["month"]
        name = canon(r["customer"]) or "(매출처 없음)"
        if is_ex(name) and not include_ex:
            if y == year:
                stats["excluded"] += 1
                stats["excluded_sales"] += r["sales"]
                stats["excluded_profit"] += r["profit"]
            continue
        rev, cost, profit = r["sales"], r["purchase"], r["profit"]
        yy = yearly.setdefault(y, {"rev": 0, "cost": 0, "profit": 0})
        yy["rev"] += rev
        yy["cost"] += cost
        yy["profit"] += profit
        if y in monthly:
            mm = monthly[y]
            mm["rev"][m - 1] += rev
            mm["cost"][m - 1] += cost
            mm["profit"][m - 1] += profit
        if y != year:
            continue
        stats["lines"] += 1
        sup = re.sub(r"\(재고\)$", "", r["supplier"]).strip() or "(매입처 없음)"
        for key, bucket in ((name, cust), (r["item_base"], items), (sup, sups)):
            e = bucket.setdefault(key, {"name": key, "rev": 0, "cost": 0, "profit": 0, "qty": 0, "count": 0})
            e["rev"] += rev
            e["cost"] += cost
            e["profit"] += profit
            e["qty"] += r["qty"]
            e["count"] += 1
        margin = profit / rev * 100 if rev else 0
        if rev > 0 and margin < low:
            low_rows.append({"date": r["date"], "customer": name, "item": r["item"], "supplier": r["supplier"],
                             "qty": r["qty"], "price": r["sale_price"], "unit_cost": r["buy_price"],
                             "profit": profit, "margin": margin, "note": r["note"]})
    low_rows.sort(key=lambda x: (x["margin"], x["profit"]))
    by_profit = lambda dct: sorted(dct.values(), key=lambda e: -e["profit"])
    return {"years": years, "year": year, "monthly": monthly, "yearly": yearly, "customers": by_profit(cust),
            "items": by_profit(items), "suppliers": by_profit(sups), "low": low_rows[:300], "low_threshold": low,
            "stats": stats, "meta": meta, "include_ex": include_ex}


# ---------------------------------------------------------------- 입고 예정
SHIP_STATUSES = ("ordered", "shipped", "customs", "arrived")


class ShipmentIn(BaseModel):
    item: str
    spec: str = ""
    supplier: str = ""
    customer: str = ""
    qty: float = 0
    unit: str = ""
    eta: str
    status: str = "ordered"
    bl_no: str = ""
    hbl_no: str = ""
    warehouse: str = ""
    note: str = ""


SHIP_FIELDS = ("item", "spec", "supplier", "customer", "qty", "unit", "eta", "status", "bl_no", "hbl_no", "warehouse",
               "note")


def check_shipment(b: ShipmentIn):
    if not b.item.strip():
        raise HTTPException(400, "품목을 입력하세요.")
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", b.eta or ""):
        raise HTTPException(400, "예상 입고일을 입력하세요.")
    if b.status not in SHIP_STATUSES:
        raise HTTPException(400, "잘못된 상태입니다.")


def ship_values(b: ShipmentIn):
    return [getattr(b, f).strip() if isinstance(getattr(b, f), str) else getattr(b, f) for f in SHIP_FIELDS]


COURIER_STALE_DAYS = 20


def stale_courier(a: str = "") -> str:
    """메일로 등록된 특송인데 20일이 지나도 UNI-PASS 에 안 나온 것 = 출발하지 않은 것으로 봄 (목록·홈에서 숨김)"""
    cutoff = (datetime.now() - timedelta(days=COURIER_STALE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    return f"({a}note LIKE '[특송]%' AND {a}cs_cargo_no = '' AND {a}created_at < '{cutoff}')"


@app.get("/api/shipments")
def list_shipments(view: str = "open", q: str = "", user: dict = Depends(current_user)):
    where, params = [], []
    if view == "open":
        where.append("s.status != 'arrived' AND s.cs_cleared_at = ''"   # 통관(수입신고 수리) 끝난 건은 따로
                     f" AND NOT {stale_courier('s.')}")
    elif view == "stale":
        where.append(f"s.status != 'arrived' AND {stale_courier('s.')}")
    elif view == "cleared":
        where.append("s.status != 'arrived' AND s.cs_cleared_at != ''")
    elif view == "arrived":
        where.append("s.status = 'arrived'")
    if q:
        where.append("(s.item LIKE ? OR s.supplier LIKE ? OR s.customer LIKE ? OR s.bl_no LIKE ? OR s.hbl_no LIKE ?)")
        params += [f"%{q}%"] * 5
    order = "s.eta DESC, s.id DESC" if view in ("arrived", "cleared") else "s.eta, s.id"
    if view == "open":
        # 진행중: ① UNI-PASS 에서 B/L 이 확인된 화물(B/L 나온 순) ② 그 밖(반입 → 입항·통관 중 → 선적 → 발주, 예정일 순)
        #        ③ 맨 아래: UNI-PASS 에서 아직 안 나온 특송 화물
        order = ("CASE WHEN s.cs_cargo_no != '' THEN 0 WHEN s.note LIKE '[특송]%' THEN 2 ELSE 1 END,"
                 " CASE WHEN s.cs_cargo_no != '' THEN s.bl_found_at ELSE '' END,"
                 " CASE WHEN s.cs_in_at != '' THEN 0 WHEN s.cs_arrived != '' OR s.status = 'customs' THEN 1"
                 " WHEN s.status = 'shipped' THEN 2 ELSE 3 END,"
                 " CASE WHEN s.cs_in_at != '' THEN s.cs_in_at ELSE s.eta END, s.id")
    with db() as c:
        rows = c.execute(
            "SELECT s.*, u.name AS creator_name FROM shipments s JOIN users u ON u.id = s.created_by"
            + (" WHERE " + " AND ".join(where) if where else "") + f" ORDER BY {order} LIMIT 300", params).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/shipments")
def create_shipment(body: ShipmentIn, user: dict = Depends(current_user)):
    check_shipment(body)
    ts = now()
    with db() as c:
        cur = c.execute(
            f"INSERT INTO shipments ({', '.join(SHIP_FIELDS)}, arrived_at, created_by, created_at, updated_at)"
            f" VALUES ({', '.join('?' * len(SHIP_FIELDS))}, ?, ?, ?, ?)",
            (*ship_values(body), ts if body.status == "arrived" else None, user["id"], ts, ts))
    if body.bl_no.strip() or body.hbl_no.strip():
        unipass_soon(cur.lastrowid)
    return {"id": cur.lastrowid}


def unipass_soon(sid: int):
    """B/L 이 새로 들어오거나 바뀌면 바로 한 번 조회 (인증키가 있을 때만, 백그라운드)."""
    def run():
        time.sleep(1)
        try:
            with db() as c:
                if not get_setting(c, "unipass_key", ""):
                    return
            refresh_unipass(sid, quiet=True)
        except Exception as e:  # noqa: BLE001
            print("[TeamHub] unipass error:", e)
    threading.Thread(target=run, daemon=True).start()


@app.post("/api/shipments/{sid}/cleared")
def shipment_cleared(sid: int, body: dict, user: dict = Depends(current_user)):
    """직접 통관완료 표시/취소 — 통관완료면 진행중·홈 목록에서 빠지고 '통관완료' 탭에 보인다."""
    with db() as c:
        if not c.execute("SELECT 1 FROM shipments WHERE id = ?", (sid,)).fetchone():
            raise HTTPException(404, "입고 예정을 찾을 수 없습니다.")
        c.execute("UPDATE shipments SET cs_cleared_at = ?, updated_at = ? WHERE id = ?",
                  (now()[:16] if body.get("cleared") else "", now(), sid))
    return {"ok": True}


@app.put("/api/shipments/{sid}")
def update_shipment(sid: int, body: ShipmentIn, user: dict = Depends(current_user)):
    check_shipment(body)
    with db() as c:
        old = c.execute("SELECT * FROM shipments WHERE id = ?", (sid,)).fetchone()
        if not old:
            raise HTTPException(404, "입고 예정을 찾을 수 없습니다.")
        arrived_at = old["arrived_at"] if body.status == "arrived" else None
        if body.status == "arrived" and not arrived_at:
            arrived_at = now()
        c.execute(f"UPDATE shipments SET {', '.join(f + ' = ?' for f in SHIP_FIELDS)}, arrived_at = ?, updated_at = ?"
                  " WHERE id = ?", (*ship_values(body), arrived_at, now(), sid))
        bl_changed = (old["bl_no"], old["hbl_no"]) != (body.bl_no.strip(), body.hbl_no.strip())
        if bl_changed:           # B/L 이 바뀌면 예전 조회 결과는 지운다
            c.execute("UPDATE shipments SET cs_cargo_no = '', cs_status = '', cs_arrived = '', cs_in_at = '', cs_shed = '',"
                      " cs_cleared_at = '', cs_out_at = '', cs_events = '[]', cs_checked_at = '', cs_error = '' WHERE id = ?",
                      (sid,))
    if bl_changed and (body.bl_no.strip() or body.hbl_no.strip()):
        unipass_soon(sid)
    return {"ok": True}


@app.patch("/api/shipments/{sid}/status")
def shipment_status(sid: int, body: dict, user: dict = Depends(current_user)):
    st = body.get("status")
    if st not in SHIP_STATUSES:
        raise HTTPException(400, "잘못된 상태입니다.")
    with db() as c:
        c.execute("UPDATE shipments SET status = ?, arrived_at = ?, updated_at = ? WHERE id = ?",
                  (st, now() if st == "arrived" else None, now(), sid))
    return {"ok": True}


# ---- 📋 인바운딩(수입 예정) 엑셀 → 입고예정 자동 등록·갱신
INB_COLS = {"done": ("",), "order": ("order", "soorpo"), "client": ("client",), "ref": ("ref",), "supplier": ("supplier",),
            "product": ("product", "goods"), "cas": ("cas",), "qty": ("qty",), "desp": ("desp", "despinv", "despetd"),
            "etd": ("etd",), "eta": ("eta",), "clear": ("clear",), "recd": ("recd",), "pymt": ("pymt",),
            "danger": ("danger",)}
MONTHS_EN = {m: i + 1 for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov",
                                              "dec"))}


def inb_date(v) -> str:
    """엑셀 날짜숫자(46297) / 2026-07-08 / '→ 2026-07-08' / 250312 → 'YYYY-MM-DD'. 날짜가 아니면 ''."""
    s = str(v or "").strip().lstrip("→").strip()
    if re.match(r"^\d{5}(\.\d+)?$", s):
        n = float(s)
        if 30000 < n < 60000:
            return (datetime(1899, 12, 30) + timedelta(days=int(n))).strftime("%Y-%m-%d")
        return ""
    return inv_date(s)


def parse_inbound(data: bytes) -> list:
    """'Inbounding' 시트(없으면 머리글이 맞는 첫 시트): 머리글 Order·Client·Supplier·Product·Qty·ETD·ETA·Recd…"""
    names = xlsx_sheet_names(data)
    names = sorted(names, key=lambda n: ("inbound" not in n.lower(),))
    for name in names:
        rows = read_xlsx_values(data, name)
        hi = next((i for i, r in enumerate(rows[:10]) if {"supplier", "product", "eta"} <= {_inv_h(x) for x in r}), None)
        if hi is None:
            continue
        hdr = [_inv_h(x) for x in rows[hi]]
        col = {}
        for f, keys in INB_COLS.items():
            if f == "done":
                col[f] = 0
                continue
            col[f] = next((i for i, h in enumerate(hdr) if h in keys), None)
        if col["ref"] is not None:          # 'Ref.' 이 두 번 있음: 앞은 구분(Offer/월), 뒤는 비고
            refs = [i for i, h in enumerate(hdr) if h == "ref"]
            col["ref"], col["memo"] = refs[0], (refs[1] if len(refs) > 1 else None)
        g = lambda r, f: (str(r[col[f]]).strip() if col.get(f) is not None and col[f] < len(r) else "")
        out = []
        for i, r in enumerate(rows[hi + 1:], hi + 2):
            product, supplier = g(r, "product"), g(r, "supplier")
            if not product:
                continue
            order = g(r, "order")
            order_d = inb_date(order) or (order[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", order) else "")
            out.append({"row": i, "done": g(r, "done").upper() == "O", "order": order, "order_date": order_d,
                        "client": g(r, "client"), "ref": g(r, "ref"), "supplier": supplier, "product": product,
                        "cas": g(r, "cas"), "qty": _numn(g(r, "qty")) or 0, "desp_raw": g(r, "desp"),
                        "desp": inb_date(g(r, "desp")), "etd": inb_date(g(r, "etd")), "eta": inb_date(g(r, "eta")),
                        "eta_raw": g(r, "eta"), "clear": inb_date(g(r, "clear")), "clear_raw": g(r, "clear"),
                        "recd": inb_date(g(r, "recd")), "pymt": g(r, "pymt"), "memo": g(r, "memo"),
                        "danger": g(r, "danger")})
        return out
    return []


def _inb_key(r: dict) -> str:
    return f"{r['order']}|{_item_norm(r['supplier'])}|{_item_norm(r['product'])}"


def _inb_eta(r: dict):
    """예상 입고일: ETA → ETD+? (ETD 그대로) → 출고일 → 'Oct' 같은 월 표시(그 달 15일) → 주문일+30일. (날짜, 추정 여부)"""
    for k in ("eta", "etd", "desp"):
        if r[k]:
            return r[k], k != "eta"
    m = MONTHS_EN.get((r["ref"] or "")[:3].lower())
    base = date.fromisoformat(r["order_date"]) if r["order_date"] else date.today()
    if m:
        y = base.year + (1 if m < base.month - 1 else 0)
        return date(y, m, 15).isoformat(), True
    return (base + timedelta(days=30)).isoformat(), True


def sync_inbound(c, rows: list, by_id: int) -> dict:
    """진행 중인 줄(맨 앞 'O' 없음, 입고일 없음)은 입고예정으로 만들거나 갱신, 끝난 줄은 연결된 입고예정을 입고완료로."""
    existing = {r["src_key"]: dict(r) for r in c.execute("SELECT * FROM shipments WHERE src_key != ''")}
    manual = [dict(r) for r in c.execute("SELECT * FROM shipments WHERE src_key = '' AND status != 'arrived'")]
    stat = {"rows": len(rows), "open": 0, "created": 0, "updated": 0, "linked": 0, "arrived": 0}
    ts = now()
    seen = set()
    for r in rows:
        key = _inb_key(r)
        if key in seen:
            continue
        seen.add(key)
        sh = existing.get(key)
        finished = r["done"] or bool(r["recd"])
        if finished:
            if sh and sh["status"] != "arrived":
                c.execute("UPDATE shipments SET status = 'arrived', arrived_at = ?, updated_at = ? WHERE id = ?",
                          ((r["recd"] or ts[:10]) + " 00:00:00" if r["recd"] else ts, ts, sh["id"]))
                stat["arrived"] += 1
            continue
        stat["open"] += 1
        eta, guessed = _inb_eta(r)
        status = "customs" if r["clear"] and not (r["clear_raw"] or "").strip().startswith("→") else "shipped" if (r["etd"] or r["desp"]) and (r["etd"] or r["desp"]) <= ts[:10] \
            else "ordered"
        note = " · ".join(x for x in (
            f"[인바운딩] {r['order']}" + (f" / {r['ref']}" if r["ref"] else ""),
            "ETA 미정 — 추정일" if guessed else "", f"출고 {r['desp_raw']}" if r["desp_raw"] and not r["desp"] else "",
            f"통관 {r['clear_raw']}" if r["clear_raw"] else "", f"결제 {r['pymt']}" if r["pymt"] else "",
            r["memo"], f"위험물 {r['danger']}" if r["danger"] else "", f"CAS {r['cas']}" if r["cas"] else "") if x)
        vals = {"item": r["product"][:150], "supplier": r["supplier"][:100], "customer": r["client"][:60],
                "qty": r["qty"], "eta": eta, "note": note[:1000]}
        # 인바운딩 'Clear' 칸에 날짜(또는 표시)가 있으면 통관 완료 → 진행중·홈에서 빠짐
        raw = (r["clear_raw"] or "").strip()
        if raw.startswith("→") or re.search(r"eta|예정", raw, re.I):
            cleared = ""                          # '→ 날짜' 는 예정일이지 통관 완료가 아님
        elif r["clear"]:
            cleared = r["clear"]
        else:
            cleared = ts[:10] if re.fullmatch(r"(?i)o|ok|완료|통관완료|cleared|done|v|✓|✔", raw) else ""
        if not sh:
            # 직접 만들어 둔 입고예정과 같은 건이면(품목·공급사 같고 예정일 ±45일) 새로 만들지 않고 연결
            ni, ns = _item_norm(r["product"]), _item_norm(r["supplier"])
            for m in manual:
                mi = _item_norm(m["item"])
                if mi and (mi in ni or ni in mi) and (not m["supplier"] or _item_norm(m["supplier"])[:5] == ns[:5]) \
                        and abs((date.fromisoformat(m["eta"]) - date.fromisoformat(eta)).days) <= 45:
                    sh = m
                    manual.remove(m)
                    c.execute("UPDATE shipments SET src_key = ? WHERE id = ?", (key, m["id"]))
                    stat["linked"] += 1
                    break
        if sh:
            if sh["status"] == "arrived":
                continue                         # TeamHub 에서 입고완료로 바꾼 건은 그대로 둔다
            # 통관 단계는 UNI-PASS 가 더 정확하면 그쪽을 따름 (이미 customs 면 내리지 않음)
            st = sh["status"] if sh["status"] == "customs" else status
            c.execute("UPDATE shipments SET item = ?, supplier = ?, customer = ?, qty = ?, eta = ?, note = ?, status = ?,"
                      " cs_cleared_at = CASE WHEN cs_cleared_at = '' THEN ? ELSE cs_cleared_at END,"
                      " updated_at = ? WHERE id = ?", (vals["item"], vals["supplier"], vals["customer"], vals["qty"],
                                                       vals["eta"], vals["note"], st, cleared, ts, sh["id"]))
            stat["updated"] += 1
        else:
            c.execute("INSERT INTO shipments (item, spec, supplier, customer, qty, unit, eta, status, bl_no, hbl_no, warehouse,"
                      " note, arrived_at, created_by, created_at, updated_at, src_key, cs_cleared_at) VALUES"
                      " (?, '', ?, ?, ?, 'kg', ?, ?, '', '', '', ?, NULL, ?, ?, ?, ?, ?)",
                      (vals["item"], vals["supplier"], vals["customer"], vals["qty"], vals["eta"], status, vals["note"],
                       by_id, ts, ts, key, cleared))
            stat["created"] += 1
    return stat


@app.post("/api/inbound/upload")
async def inbound_upload(file: UploadFile = File(...), dry_run: bool = False, user: dict = Depends(upload_user),
                         x_file_name: str = Header(default="")):
    data = await file.read()
    filename = urllib.parse.unquote(x_file_name) if x_file_name else (file.filename or "")
    if not filename.lower().endswith((".xlsx", ".xlsm")):
        raise HTTPException(400, "xlsx 엑셀 파일만 올릴 수 있습니다.")
    try:
        rows = parse_inbound(data)
    except Exception as e:
        raise HTTPException(400, f"엑셀을 읽지 못했습니다: {e}")
    if not rows:
        raise HTTPException(400, "인바운딩 시트(Supplier·Product·ETA 머리글)를 찾지 못했습니다.")
    open_rows = [r for r in rows if not (r["done"] or r["recd"])]
    if dry_run:
        return {"rows": len(rows), "open": len(open_rows)}
    with db() as c:
        by = user.get("id") or _first_admin(c)
        stat = sync_inbound(c, rows, by)
        stat["merged"] = merge_auto_bl_shipments(c)
        meta = {"filename": filename, "uploaded_at": now(), "by": user["name"], **stat}
        set_setting(c, "inbound_meta", json.dumps(meta, ensure_ascii=False))
        if stat["created"]:
            for a in c.execute("SELECT id FROM users WHERE role = 'admin' AND active = 1"):
                notify(c, a[0], f"📋 인바운딩: 새 수입 예정 {stat['created']}건을 입고예정에 등록했습니다.")
    return meta


@app.get("/api/inbound/meta")
def inbound_meta(_: dict = Depends(current_user)):
    with db() as c:
        return json.loads(get_setting(c, "inbound_meta", "{}") or "{}")


# ---- UNI-PASS 로 B/L 진행 확인 (입항·반입·통관 수리·반출)
CS_MILESTONES = (("cs_arrived", "🛳 입항"), ("cs_in_at", "📦 반입"), ("cs_cleared_at", "✅ 통관 수리"), ("cs_out_at", "🚚 반출"))


def refresh_unipass(sid: int, quiet: bool = False) -> dict:
    """입고예정 하나를 UNI-PASS 로 조회해 저장. 새로 생긴 단계(입항·반입·수리·반출)는 등록한 사람에게 알림."""
    with db() as c:
        sh = c.execute("SELECT * FROM shipments WHERE id = ?", (sid,)).fetchone()
        key = get_setting(c, "unipass_key", "")
    if not sh:
        raise HTTPException(404, "입고 예정을 찾을 수 없습니다.")
    try:
        year = int((sh["eta"] or "")[:4] or 0)
        r = unipass.lookup(key, sh["bl_no"], sh["hbl_no"], 0)
        if not r.get("found") and year and year not in (datetime.now().year, datetime.now().year - 1):
            r = unipass.lookup(key, sh["bl_no"], sh["hbl_no"], year)
        err = "" if r.get("found") else "UNI-PASS 에서 이 B/L 을 찾지 못했습니다 (아직 적하목록이 안 올라왔거나 번호·연도가 다를 수 있음)."
    except unipass.UnipassError as e:
        r, err = {"found": False}, str(e)
    with db() as c:
        if not r.get("found"):
            c.execute("UPDATE shipments SET cs_checked_at = ?, cs_error = ? WHERE id = ?", (now(), err, sid))
            return {"found": False, "error": err}
        new = {"cs_arrived": r["arrived"], "cs_in_at": r["in_at"], "cs_cleared_at": r["cleared_at"], "cs_out_at": r["out_at"]}
        status = sh["status"]
        if status in ("ordered", "shipped") and (r["in_at"] or r["arrived"]):
            status = "customs"
        if sh["item"] == COURIER_ITEM and r.get("item"):      # 특송: 품명을 몰랐으면 UNI-PASS 품명·중량으로
            w = re.match(r"([\d.]+)\s*(\w*)", r.get("weight") or "")
            c.execute("UPDATE shipments SET item = ?, qty = CASE WHEN qty = 0 THEN ? ELSE qty END,"
                      " unit = CASE WHEN qty = 0 THEN ? ELSE unit END WHERE id = ?",
                      (clean_prnm(r["item"])[:120] or COURIER_ITEM, float(w[1]) if w else 0,
                       (w[2] or "kg").lower() if w else "kg", sid))
        c.execute("UPDATE shipments SET cs_cargo_no = ?, cs_status = ?, cs_arrived = ?, cs_in_at = ?, cs_shed = ?,"
                  " cs_cleared_at = CASE WHEN ? != '' THEN ? ELSE cs_cleared_at END, cs_out_at = ?, cs_events = ?,"
                  " cs_checked_at = ?, cs_error = '', status = ?, updated_at = ?,"
                  " bl_found_at = CASE WHEN bl_found_at = '' THEN ? ELSE bl_found_at END WHERE id = ?",
                  (r["cargo_no"], " · ".join(x for x in (r["status"], r["clearance"]) if x), r["arrived"], r["in_at"],
                   r["shed"], r["cleared_at"], r["cleared_at"], r["out_at"], json.dumps(r["events"], ensure_ascii=False), now(), status,
                   now(), min([e["at"] for e in r["events"] if e.get("at")] or [now()[:16]]), sid))
        if not quiet:
            for col, label in CS_MILESTONES:
                if new[col] and not sh[col]:
                    where = f" · {r['shed']}" if col == "cs_in_at" and r["shed"] else ""
                    notify(c, sh["created_by"], f"{label}: {sh['item']} ({new[col]}{where}) — UNI-PASS")
    return {"found": True, **r}


UNIPASS_EVERY_MIN = int(os.getenv("TEAMHUB_UNIPASS_MIN", "25"))    # 같은 화물을 다시 조회하는 간격(분)


def unipass_loop():
    """진행 중인 입고예정(B/L 있음)을 낮 시간(6~22시)에 25분마다 UNI-PASS 로 확인 — 반출될 때까지.
    (통관 수리 뒤에도 반출을 놓치지 않게 계속 보고, 반출되거나 입고완료면 그만)"""
    time.sleep(30)
    while True:
        try:
            if 6 <= datetime.now().hour < 22:
                with db() as c:
                    key = get_setting(c, "unipass_key", "")
                    cutoff = (datetime.now() - timedelta(minutes=UNIPASS_EVERY_MIN)).strftime("%Y-%m-%d %H:%M:%S")
                    ids = [r[0] for r in c.execute(
                        "SELECT id FROM shipments WHERE status != 'arrived' AND (bl_no != '' OR hbl_no != '')"
                        f" AND cs_out_at = '' AND cs_checked_at < ? AND NOT {stale_courier()}"   # 반출됐거나 출발 안 한 특송은 그만
                        " ORDER BY cs_checked_at LIMIT 200", (cutoff,))] if key else []
                process_bl_watch()
                for sid in ids:
                    try:
                        refresh_unipass(sid)
                    except Exception as e:  # noqa: BLE001
                        print("[TeamHub] unipass error:", e)
                    time.sleep(1)
        except Exception as e:  # noqa: BLE001
            print("[TeamHub] unipass loop error:", e)
        time.sleep(300)


# ---- 메일에 나온 B/L·운송장 번호 → UNI-PASS 조회 → 입고예정 자동 등록
def shipment_by_number(c, num: str):
    n = mailin.norm_bl(num)
    for r in c.execute("SELECT id, bl_no, hbl_no, track_no FROM shipments WHERE bl_no != '' OR hbl_no != '' OR track_no != ''"):
        if n and n in (mailin.norm_bl(r["bl_no"]), mailin.norm_bl(r["hbl_no"]), mailin.norm_bl(r["track_no"])):
            return r["id"]
    return None


def watch_bl_numbers(c, mail_id: int, owner_id, it: dict, bulk: bool):
    """메일 본문에서 B/L·운송장 번호를 찾아 대기 목록에 넣는다 (이미 입고예정에 있는 번호는 제외)."""
    text = f"{it['subject']}\n{mailin.own_text(it['body']) or it['body']}"
    nums = mailin.find_bl_numbers(text)
    if not nums:
        return
    # 예전 메일을 한꺼번에 가져올 때는 최근 두 달 메일의 번호만 UNI-PASS 로 찾는다 (오래된 화물은 이미 끝났으므로)
    if bulk and it["sent_at"][:10] < (date.today() - timedelta(days=60)).isoformat():
        return
    eta = next((cd["date"] for cd in it["candidates"] if cd["kind"] == "ship" and not
                re.match(r"(etd|선적|출항)", (cd.get("label") or "").lower())), "")
    for num, kind in nums:
        if shipment_by_number(c, num):
            continue
        c.execute("INSERT OR IGNORE INTO bl_watch (number, kind, owner_id, mail_id, subject, sender, eta_hint, created_at)"
                  " VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (num, kind, owner_id, mail_id, it["subject"][:200],
                                                       it["from_name"][:100], eta, now()))


COURIER_ITEM = "특송 화물"


def courier_mail(c, owner_id, it: dict, bulk: bool = False):
    """특송사(DHL·FedEx·UPS…) 운송장 번호가 있는 메일 → 입고예정을 바로 만든다 (H B/L = 운송장 번호로 UNI-PASS 확인).
    이미 있는 번호면 예정일만 고치고, '배송 완료' 메일이면 입고완료로."""
    body = mailin.own_text(it["body"]) or it["body"]
    courier = mailin.courier_of(it["from_addr"], it["subject"], body)
    if not courier:
        return
    nums = mailin.find_tracking_numbers(it["subject"], body, courier)
    if not nums:
        return
    try:
        sent = datetime.strptime(it["sent_at"][:10], "%Y-%m-%d").date()
    except ValueError:
        sent = date.today()
    if bulk and sent < date.today() - timedelta(days=60):
        return                           # 예전 메일 한꺼번에 가져올 때 오래된 운송장은 이미 끝난 것
    eta = mailin.courier_eta(body, sent)
    delivered = mailin.is_delivered(it["subject"])
    ship_c = next((cd for cd in it["candidates"] if cd.get("kind") == "ship"), None)
    if not eta and ship_c and ship_c.get("label") != "ETD" and ship_c["date"] >= sent.isoformat():
        eta = ship_c["date"]             # 본문의 'ETA 10/09' 같은 날짜
    ubl = mailin.ups_bl(f"{it['subject']}\n{body}") if courier == "UPS" or any(co == "UPS" for _, co in nums) else ""
    for num, co in nums:
        cbl = ubl if co == "UPS" and ubl else num     # UNI-PASS 로 조회할 번호 (UPS 는 938V…)
        sid = shipment_by_number(c, num) or (shipment_by_number(c, cbl) if cbl != num else None)
        if sid:
            sh = c.execute("SELECT * FROM shipments WHERE id = ?", (sid,)).fetchone()
            if cbl != num and mailin.norm_bl(sh["hbl_no"]) != cbl:   # 운송장으로 만든 UPS 건에 B/L(938V…)을 알게 됨
                c.execute("UPDATE shipments SET hbl_no = ?, track_no = ?, updated_at = ? WHERE id = ?", (cbl, num, now(), sid))
                if sh["status"] != "arrived":
                    unipass_soon(sid)
            if sh["status"] == "arrived":
                continue
            if delivered:
                c.execute("UPDATE shipments SET status = 'arrived', arrived_at = ?, updated_at = ? WHERE id = ?",
                          (it["sent_at"] + ":00", now(), sid))
                notify(c, sh["created_by"], f"📦 {co} 배송 완료: {sh['item']} · {num}")
            elif eta and eta != sh["eta"]:
                c.execute("UPDATE shipments SET eta = ?, updated_at = ? WHERE id = ?", (eta, now(), sid))
            continue
        if delivered and sent < date.today() - timedelta(days=3):
            continue
        oid = owner_id or _first_admin(c)
        shipper = mailin.courier_shipper(body)
        item = (ship_c or {}).get("item") or ""
        if item:
            same = find_open_shipment(c, item, eta or sent.isoformat())
            if same:                     # 인바운딩 등에 이미 있는 건이면 운송장만 붙인다
                c.execute("UPDATE shipments SET hbl_no = ?, track_no = ?, eta = CASE WHEN ? != '' THEN ? ELSE eta END,"
                          " note = note || ?, updated_at = ? WHERE id = ?",
                          (cbl, num, eta, eta, f" · {co} {num}" + (f" (B/L {cbl})" if cbl != num else ""), now(), same["id"]))
                c.execute("DELETE FROM bl_watch WHERE number = ?", (num,))
                unipass_soon(same["id"])
                continue
        ts = now()
        cur = c.execute(
            f"INSERT INTO shipments ({', '.join(SHIP_FIELDS)}, arrived_at, created_by, created_at, updated_at)"
            f" VALUES ({', '.join('?' * len(SHIP_FIELDS))}, ?, ?, ?, ?)",
            ((item or COURIER_ITEM)[:120], co, shipper, "", (ship_c or {}).get("qty") or 0, (ship_c or {}).get("unit") or "kg",
             eta or (sent + timedelta(days=3)).isoformat(), "arrived" if delivered else "shipped", "", cbl, "",
             f"[특송] {co} 운송장 {num}" + (f" · B/L {cbl}" if cbl != num else "")
             + (f" · 메일: {it['subject'][:150]}" if it["subject"] else "")
             + ("" if eta else " · 도착일 미정 — 발송일+3일로 추정"),
             it["sent_at"] + ":00" if delivered else None, oid, ts, ts))
        c.execute("UPDATE shipments SET track_no = ? WHERE id = ?", (num, cur.lastrowid))
        c.execute("DELETE FROM bl_watch WHERE number IN (?, ?)", (num, cbl))
        if not delivered and not bulk:
            unipass_soon(cur.lastrowid)
            notify(c, oid, f"📦 {co} 특송 입고예정 등록: {item or shipper or num}" + (f" · 도착 {eta}" if eta else ""))


def fill_courier_items(c, cands: list):
    """AI 가 메일 쓰레드에서 운송장 번호와 함께 찾은 품목·수량·수출사로, 품명을 몰라 '특송 화물'로 둔 입고예정을 채운다."""
    for cd in cands:
        num = mailin.norm_bl(cd.get("bl_no") or "")
        if not num or not cd.get("item"):
            continue
        sid = shipment_by_number(c, num)
        sh = c.execute("SELECT * FROM shipments WHERE id = ?", (sid,)).fetchone() if sid else None
        if sh and sh["item"] == COURIER_ITEM:
            c.execute("UPDATE shipments SET item = ?, qty = CASE WHEN qty = 0 THEN ? ELSE qty END,"
                      " unit = CASE WHEN qty = 0 AND ? != '' THEN ? ELSE unit END,"
                      " supplier = CASE WHEN supplier = '' THEN ? ELSE supplier END, updated_at = ? WHERE id = ?",
                      (cd["item"][:120], cd.get("qty") or 0, cd.get("unit") or "", cd.get("unit") or "",
                       "" if "@" in (cd.get("supplier") or "") else (cd.get("supplier") or "")[:100], now(), sid))


def _first_admin(c):
    r = c.execute("SELECT id FROM users WHERE role = 'admin' AND active = 1 ORDER BY id LIMIT 1").fetchone()
    return r[0] if r else 1


def clean_prnm(name: str) -> str:
    """UNI-PASS 품명에서 품목분류(HS) 설명 빼기: 'CIS 6 NONENAL HS ALDEHYDES WHETHER OR NOT…' → 'CIS 6 NONENAL'"""
    n = str(name or "").strip()
    m = re.search(r"\b(H\.?S\.?(\s*CODE)?|WHETHER\s+OR\s+NOT|OF\s+HEADING|N\.?E\.?S\.?|OTHER\s+THAN)\b", n, re.I)
    if m and m.start() > 2:
        n = n[:m.start()]
    return re.sub(r"[\s,;:\-]+$", "", n).strip()


def find_open_shipment(c, item: str, eta: str):
    """B/L 이 아직 없는 진행 중 입고예정 중 같은 제품(이름이 같거나 한쪽이 다른 쪽을 포함)이고 예정일이 가까운 것."""
    rows = [dict(r) for r in c.execute("SELECT * FROM shipments WHERE status != 'arrived' AND bl_no = '' AND hbl_no = ''")]
    if not rows or not item:
        return None
    match = ItemMatcher([r["item"] for r in rows], {})
    hit = match(clean_prnm(item))
    if not hit:
        return None
    try:
        d0 = date.fromisoformat(eta[:10])
    except ValueError:
        d0 = date.today()
    cands = [r for r in rows if r["item"] == hit and -60 <= (date.fromisoformat(r["eta"]) - d0).days <= 90]
    return min(cands, key=lambda r: abs((date.fromisoformat(r["eta"]) - d0).days)) if cands else None


def merge_auto_bl_shipments(c) -> int:
    """예전에 B/L 로 따로 만들어진 입고예정이 인바운딩 등 기존 건과 같은 제품이면 합친다 (B/L·통관 정보를 옮기고 지움)."""
    merged = 0
    autos = [dict(r) for r in c.execute("SELECT * FROM shipments WHERE note LIKE '[자동 등록] UNI-PASS%' AND src_key = ''"
                                        " AND status != 'arrived'")]
    for a in autos:
        same = find_open_shipment(c, a["item"], a["eta"])
        if not same or same["id"] == a["id"]:
            continue
        cols = ("bl_no", "hbl_no", "cs_cargo_no", "cs_status", "cs_arrived", "cs_in_at", "cs_shed", "cs_cleared_at",
                "cs_out_at", "cs_events", "cs_checked_at", "cs_error")
        c.execute(f"UPDATE shipments SET {', '.join(k + ' = ?' for k in cols)}, status = ?,"
                  " eta = CASE WHEN ? != '' THEN ? ELSE eta END, updated_at = ? WHERE id = ?",
                  (*[a[k] for k in cols], a["status"] if a["status"] == "customs" else same["status"],
                   a["cs_arrived"], a["cs_arrived"], now(), same["id"]))
        c.execute("UPDATE bl_watch SET shipment_id = ? WHERE shipment_id = ?", (same["id"], a["id"]))
        c.execute("DELETE FROM shipments WHERE id = ?", (a["id"],))
        merged += 1
    return merged


def register_from_bl(num: str, kind: str = "", owner_id=None, subject: str = "", sender: str = "",
                     eta_hint: str = "", quiet: bool = False) -> dict:
    """번호 하나를 UNI-PASS 로 조회해서 찾으면 입고예정을 만든다. → {state, shipment_id, message}"""
    with db() as c:
        key = get_setting(c, "unipass_key", "")
        existing = shipment_by_number(c, num)
    if existing:
        return {"state": "exists", "shipment_id": existing, "message": "이미 입고예정에 있는 번호입니다."}
    if not key:
        return {"state": "wait", "message": "UNI-PASS 인증키가 없습니다."}
    r = {"found": False}
    order = [("hbl", "mbl")] if kind == "H" else [("mbl", "hbl")]
    for first, second in order:
        for as_ in (first, second):
            r = unipass.lookup(key, num if as_ == "mbl" else "", num if as_ == "hbl" else "")
            if r.get("found"):
                break
    if not r.get("found"):
        return {"state": "wait", "message": "UNI-PASS 에 아직 없습니다 (적하목록 제출 전일 수 있음). 30분마다 다시 찾습니다."}
    # 이미 반출된 지 오래된 화물은 등록하지 않음 (예전 메일을 한꺼번에 가져온 경우)
    if r["out_at"] and r["out_at"][:10] < (date.today() - timedelta(days=3)).isoformat():
        return {"state": "old", "message": f"이미 {r['out_at'][:10]} 에 반출된 화물이라 등록하지 않았습니다."}
    w = re.match(r"([\d.]+)\s*(\w*)", r["weight"] or "")
    item = (clean_prnm(r["item"]) or mailin.clean_subject(subject) or num)[:120]
    eta = r["arrived"] or eta_hint or date.today().isoformat()
    status = "customs" if (r["arrived"] or r["in_at"]) else "shipped"
    mbl = r["mbl_no"] or (num if kind != "H" else "")
    hbl = r["hbl_no"] or (num if kind == "H" else "")
    with db() as c:
        if shipment_by_number(c, r["mbl_no"] or num) or shipment_by_number(c, r["hbl_no"] or num):
            return {"state": "exists", "message": "이미 입고예정에 있는 번호입니다."}
        oid = owner_id or _first_admin(c)
        # 인바운딩 등으로 이미 있는 입고예정(B/L 없음)과 같은 제품이면 새로 만들지 않고 B/L 만 붙인다
        same = find_open_shipment(c, item, eta)
        if same:
            c.execute("UPDATE shipments SET bl_no = ?, hbl_no = ?, eta = CASE WHEN ? != '' THEN ? ELSE eta END,"
                      " updated_at = ? WHERE id = ?", (mbl, hbl, r["arrived"], r["arrived"], now(), same["id"]))
            sid = same["id"]
    if same:
        refresh_unipass(sid, quiet=True)
        with db() as c:
            c.execute("UPDATE bl_watch SET state = 'done', shipment_id = ?, message = '기존 입고예정에 B/L 을 연결했습니다.'"
                      " WHERE number = ?", (sid, mailin.norm_bl(num)))
            if not quiet:
                notify(c, oid, f"🚢 B/L 연결: {same['item']} ← {num}" + (f" · 입항 {r['arrived']}" if r["arrived"] else ""))
        return {"state": "done", "shipment_id": sid, "message": f"기존 입고예정({same['item']})에 B/L 을 연결했습니다."}
    supplier = "" if "@" in (sender or "") else (sender or "")[:100]     # 메일 주소(택배·포워더 담당자)는 수출사가 아님
    with db() as c:
        ts = now()
        cur = c.execute(
            f"INSERT INTO shipments ({', '.join(SHIP_FIELDS)}, arrived_at, created_by, created_at, updated_at)"
            f" VALUES ({', '.join('?' * len(SHIP_FIELDS))}, NULL, ?, ?, ?)",
            (item, "", supplier, "", float(w[1]) if w else 0, (w[2] or "kg").lower() if w else "kg", eta, status,
             mbl, hbl, "",
             f"[자동 등록] UNI-PASS {num}" + (f" · 메일: {subject}" if subject else ""), oid, ts, ts))
        sid = cur.lastrowid
    refresh_unipass(sid, quiet=True)
    with db() as c:      # 같은 번호가 대기 목록에 있으면 끝난 것으로
        c.execute("UPDATE bl_watch SET state = 'done', shipment_id = ?, message = '입고예정에 등록했습니다.' WHERE number = ?",
                  (sid, mailin.norm_bl(num)))
    if not quiet:
        with db() as c:
            notify(c, oid, f"🚢 입고예정 자동 등록: {item} · {num}" + (f" · 입항 {r['arrived']}" if r["arrived"] else "")
                   + (f" · 반입 {r['in_at'][:10]}" if r["in_at"] else ""))
    return {"state": "done", "shipment_id": sid, "message": "입고예정에 등록했습니다."}


BL_LOCK = threading.Lock()


def process_bl_watch():
    """대기 목록의 번호를 UNI-PASS 로 다시 찾아본다. 3주 동안 못 찾으면 그만 찾는다."""
    if not BL_LOCK.acquire(blocking=False):
        return
    try:
        with db() as c:
            if not get_setting(c, "unipass_key", ""):
                return
            cutoff = (datetime.now() - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
            stale = (datetime.now() - timedelta(days=21)).strftime("%Y-%m-%d %H:%M:%S")
            c.execute("UPDATE bl_watch SET state = 'gave_up' WHERE state = 'wait' AND created_at < ?", (stale,))
            rows = [dict(r) for r in c.execute("SELECT * FROM bl_watch WHERE state = 'wait' AND last_try < ?"
                                               " ORDER BY created_at DESC LIMIT 50", (cutoff,))]
        for w in rows:
            try:
                res = register_from_bl(w["number"], w["kind"], w["owner_id"], w["subject"], w["sender"], w["eta_hint"])
            except unipass.UnipassError as e:
                res = {"state": "wait", "message": str(e)}
            with db() as c:
                c.execute("UPDATE bl_watch SET state = ?, shipment_id = ?, tries = tries + 1, last_try = ?, message = ?"
                          " WHERE number = ?", (res["state"], res.get("shipment_id"), now(), res["message"], w["number"]))
            time.sleep(2)
    finally:
        BL_LOCK.release()


def bl_watch_soon():
    threading.Thread(target=lambda: (time.sleep(2), process_bl_watch()), daemon=True).start()


class BlIn(BaseModel):
    number: str
    kind: str = ""


@app.post("/api/shipments/from-bl")
def shipment_from_bl(body: BlIn, user: dict = Depends(current_user)):
    """B/L·운송장 번호를 넣으면 UNI-PASS 로 찾아 바로 입고예정 등록. 아직 없으면 대기 목록에 넣는다."""
    num = mailin.norm_bl(body.number)
    if len(num) < 6:
        raise HTTPException(400, "번호를 확인하세요.")
    try:
        res = register_from_bl(num, body.kind, user["id"], quiet=True)
    except unipass.UnipassError as e:
        raise HTTPException(400, str(e))
    if res["state"] == "wait":
        with db() as c:
            c.execute("INSERT OR REPLACE INTO bl_watch (number, kind, owner_id, state, last_try, tries, message, created_at)"
                      " VALUES (?, ?, ?, 'wait', ?, 1, ?, ?)", (num, body.kind, user["id"], now(), res["message"], now()))
    return res


@app.get("/api/bl-watch")
def bl_watch_list(user: dict = Depends(current_user)):
    with db() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM bl_watch WHERE state = 'wait' ORDER BY created_at DESC LIMIT 100")]
        return [r for r in rows if not shipment_by_number(c, r["number"])]


@app.delete("/api/bl-watch/{number}")
def bl_watch_delete(number: str, user: dict = Depends(current_user)):
    with db() as c:
        c.execute("UPDATE bl_watch SET state = 'removed' WHERE number = ?", (number,))
    return {"ok": True}


@app.post("/api/shipments/{sid}/unipass")
def shipment_unipass(sid: int, _: dict = Depends(current_user)):
    return refresh_unipass(sid)


@app.get("/api/unipass/settings")
def unipass_settings(_: dict = Depends(admin_user)):
    with db() as c:
        key = get_setting(c, "unipass_key", "")
    return {"has_key": bool(key), "key_tail": key[-4:] if key else ""}


@app.put("/api/unipass/settings")
def unipass_put_settings(body: dict, _: dict = Depends(admin_user)):
    key = str(body.get("key", "")).strip()
    with db() as c:
        set_setting(c, "unipass_key", key)
    return {"ok": True, "has_key": bool(key)}


@app.post("/api/unipass/test")
def unipass_test(body: dict, _: dict = Depends(admin_user)):
    with db() as c:
        key = get_setting(c, "unipass_key", "")
    try:
        r = unipass.lookup(key, body.get("mbl", ""), body.get("hbl", ""), int(body.get("year") or 0))
    except unipass.UnipassError as e:
        raise HTTPException(400, str(e))
    return r


@app.delete("/api/shipments/{sid}")
def delete_shipment(sid: int, user: dict = Depends(current_user)):
    with db() as c:
        old = c.execute("SELECT created_by FROM shipments WHERE id = ?", (sid,)).fetchone()
        if not old:
            raise HTTPException(404, "입고 예정을 찾을 수 없습니다.")
        if old["created_by"] != user["id"] and user["role"] != "admin":
            raise HTTPException(403, "등록한 사람 또는 관리자만 삭제할 수 있습니다.")
        c.execute("DELETE FROM shipments WHERE id = ?", (sid,))
    return {"ok": True}


# ---------------------------------------------------------------- Notifications / Dashboard
@app.get("/api/notifications")
def list_notifications(read: bool = False, user: dict = Depends(current_user)):
    """안 읽은 알림만 (읽으면 목록에서 사라짐). read=true 면 최근 읽은 알림."""
    with db() as c:
        rows = c.execute(
            "SELECT * FROM notifications WHERE user_id = ? AND is_read = ? ORDER BY id DESC LIMIT 50",
            (user["id"], 1 if read else 0)).fetchall()
        unread = c.execute(
            "SELECT COUNT(*) FROM notifications WHERE user_id = ? AND is_read = 0", (user["id"],)
        ).fetchone()[0]
    return {"unread": unread, "items": [dict(r) for r in rows]}


@app.post("/api/notifications/{nid}/read")
def read_one(nid: int, user: dict = Depends(current_user)):
    with db() as c:
        c.execute("UPDATE notifications SET is_read = 1 WHERE id = ? AND user_id = ?", (nid, user["id"]))
    return {"ok": True}


@app.post("/api/notifications/read-all")
def read_all(user: dict = Depends(current_user)):
    with db() as c:
        c.execute("UPDATE notifications SET is_read = 1 WHERE user_id = ?", (user["id"],))
    return {"ok": True}


@app.get("/api/dashboard")
def dashboard(user: dict = Depends(current_user)):
    today = datetime.now().strftime("%Y-%m-%d")
    clause, params = visible_event_clause(user)
    with db() as c:
        counts = {
            r["status"]: r["n"]
            for r in c.execute(
                "SELECT status, COUNT(*) AS n FROM tasks WHERE assignee_id = ? GROUP BY status",
                (user["id"],),
            )
        }
        overdue = c.execute(
            "SELECT COUNT(*) FROM tasks WHERE assignee_id = ? AND status != 'done' AND due_date < ?",
            (user["id"], today),
        ).fetchone()[0]
        sent_open = c.execute(
            "SELECT COUNT(*) FROM tasks WHERE assigner_id = ? AND status != 'done'", (user["id"],)
        ).fetchone()[0]
        today_events = c.execute(
            "SELECT e.*, u.name AS creator_name FROM events e JOIN users u ON u.id = e.created_by"
            f" WHERE {clause} AND substr(e.start, 1, 10) <= ? AND substr(e.end, 1, 10) >= ?"
            " ORDER BY e.all_day DESC, e.start",
            (*params, today, today),
        ).fetchall()
        my_tasks = c.execute(
            TASK_SELECT + " WHERE t.assignee_id = ? AND t.status != 'done'"
            " ORDER BY COALESCE(t.due_date, '9999-12-31'),"
            " CASE t.priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1 WHEN 'normal' THEN 2 ELSE 3 END"
            " LIMIT 8",
            (user["id"],),
        ).fetchall()
    week_end = (datetime.now() + timedelta(days=7)).strftime("%Y-%m-%d")
    with db() as c:
        # 진행중 화면과 같은 순서: 반입 → 입항·통관 → 선적 → 발주
        rank = ("CASE WHEN cs_in_at != '' THEN 0 WHEN cs_arrived != '' OR status = 'customs' THEN 1"
                " WHEN status = 'shipped' THEN 2 ELSE 3 END")
        open_ = f"status != 'arrived' AND cs_cleared_at = '' AND NOT {stale_courier()}"
        ships_port = c.execute(f"SELECT * FROM shipments WHERE {open_} AND (cs_in_at != '' OR cs_arrived != ''"
                               " OR status = 'customs') ORDER BY " + rank + ", CASE WHEN cs_in_at != '' THEN cs_in_at"
                               " ELSE eta END, id").fetchall()
        port_ids = {r["id"] for r in ships_port}
        ships_today = [r for r in c.execute(f"SELECT * FROM shipments WHERE eta = ? AND cs_cleared_at = ''"
                                            f" AND NOT {stale_courier()}"
                                            f" ORDER BY status = 'arrived', {rank}, id", (today,)).fetchall()
                       if r["id"] not in port_ids]
        ships_week = [r for r in c.execute(f"SELECT * FROM shipments WHERE eta > ? AND eta <= ? AND {open_}"
                                           f" ORDER BY {rank}, eta", (today, week_end)).fetchall()
                      if r["id"] not in port_ids]
        ships_late = [r for r in c.execute(f"SELECT * FROM shipments WHERE eta < ? AND {open_} ORDER BY {rank}, eta",
                                           (today,)).fetchall() if r["id"] not in port_ids]
        # 홈: 통관이 끝나 창고 입고만 남은 화물 (통관 끝난 순)
        ships_cleared = c.execute(
            "SELECT * FROM shipments WHERE status != 'arrived' AND cs_cleared_at != ''"
            " ORDER BY cs_cleared_at, id").fetchall()
    week_ago = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
    with db() as c:
        stmts = c.execute(
            "SELECT q.id, q.quote_date, q.customer_name, q.title, q.grand_total, q.status, u.name AS creator_name,"
            " (SELECT name FROM quote_items qi WHERE qi.quote_id = q.id ORDER BY seq LIMIT 1) AS first_item,"
            " (SELECT COUNT(*) FROM quote_items qi WHERE qi.quote_id = q.id) AS item_count"
            " FROM quotes q JOIN users u ON u.id = q.created_by"
            " WHERE q.doc_type = 'statement' AND q.imported = 0 AND ("
            "   (q.quote_date = ? AND q.status IN ('sent', 'won'))"
            "   OR (q.quote_date BETWEEN ? AND ? AND q.status = 'sent'))"
            " ORDER BY q.status = 'won', q.quote_date, q.id",
            (today, week_ago, today),
        ).fetchall()
    return {
        "statements_todo": [dict(r) for r in stmts],
        "ships_today": [dict(r) for r in ships_today],
        "ships_week": [dict(r) for r in ships_week],
        "ships_late": [dict(r) for r in ships_late],
        "ships_port": [dict(r) for r in ships_port],
        "ships_cleared": [dict(r) for r in ships_cleared],
        "today": today,
        "counts": {s: counts.get(s, 0) for s in STATUSES},
        "overdue": overdue,
        "sent_open": sent_open,
        "today_events": [dict(r) for r in today_events],
        "my_tasks": [dict(r) for r in my_tasks],
    }


# ---------------------------------------------------------------- Outlook 메일 연동
def mail_page(title: str, body: str, ok: bool = True) -> HTMLResponse:
    color = "#16a34a" if ok else "#dc2626"
    return HTMLResponse(f"""<!DOCTYPE html><html lang="ko"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>TeamHub</title></head>
<body style="font-family:'Malgun Gothic',sans-serif;background:#f4f6fb;margin:0;padding:40px 16px">
<div style="max-width:440px;margin:0 auto;background:#fff;border-radius:12px;padding:28px;box-shadow:0 4px 16px rgba(0,0,0,.06)">
<div style="color:#2563eb;font-weight:800;font-size:18px;margin-bottom:12px">TeamHub</div>
<h2 style="color:{color};margin:0 0 12px">{html.escape(title)}</h2>{body}
<p style="margin-top:20px"><a href="/">TeamHub 열기 →</a></p></div></body></html>""")


def mail_task_lookup(tid: int, u: int, s: str, sig: str):
    with db() as c:
        secret = get_setting(c, "secret")
        if s not in STATUSES or not mailer.verify(secret, tid, u, s, sig):
            return None, None
        t = c.execute(TASK_SELECT + " WHERE t.id = ?", (tid,)).fetchone()
        actor = c.execute("SELECT * FROM users WHERE id = ? AND active = 1", (u,)).fetchone()
    if not t or not actor or t["assignee_id"] != u:
        return None, None
    return t, dict(actor)


@app.get("/mail/task/{tid}", response_class=HTMLResponse)
def mail_task_confirm(tid: int, u: int, s: str, sig: str):
    # 메일 보안 스캐너(Safe Links)가 링크를 미리 열어도 상태가 바뀌지 않도록 GET 은 확인 화면만 보여준다.
    t, _actor = mail_task_lookup(tid, u, s, sig)
    if not t:
        return mail_page("유효하지 않은 링크입니다", "<p>업무가 삭제되었거나 링크가 올바르지 않습니다.</p>", ok=False)
    label = STATUS_LABEL[s]
    return mail_page(f"업무를 [{label}](으)로 변경할까요?", f"""
<p><b>{html.escape(t['title'])}</b><br><small>지시: {html.escape(t['assigner_name'])} · 현재 상태: {STATUS_LABEL[t['status']]}</small></p>
<form method="post"><input type="hidden" name="u" value="{u}"><input type="hidden" name="s" value="{s}">
<input type="hidden" name="sig" value="{html.escape(sig)}">
<button style="background:#2563eb;color:#fff;border:0;border-radius:8px;padding:12px 20px;font-size:15px;font-weight:bold;cursor:pointer">
[{label}] 처리하기</button></form>""")


@app.post("/mail/task/{tid}", response_class=HTMLResponse)
def mail_task_apply(tid: int, u: int = Form(...), s: str = Form(...), sig: str = Form(...)):
    t, actor = mail_task_lookup(tid, u, s, sig)
    if not t:
        return mail_page("유효하지 않은 링크입니다", "<p>업무가 삭제되었거나 링크가 올바르지 않습니다.</p>", ok=False)
    with db() as c:
        mail = change_status(c, t, actor, s, via_mail=True)
    if mail:
        mailer.send_async(db, *mail)
    return mail_page(f"[{STATUS_LABEL[s]}] 처리되었습니다",
                     f"<p><b>{html.escape(t['title'])}</b></p><p>{html.escape(t['assigner_name'])}님에게 알림이 전송되었습니다.</p>")


class MailTestIn(BaseModel):
    to: str


@app.get("/api/mail/status")
def mail_status(_: dict = Depends(admin_user)):
    with db() as c:
        logs = c.execute("SELECT * FROM mail_log ORDER BY id DESC LIMIT 30").fetchall()
        last = get_setting(c, "last_reminder")
    return {**mailer.status_info(), "last_reminder": last, "logs": [dict(r) for r in logs]}


@app.post("/api/mail/test")
def mail_test(body: MailTestIn, _: dict = Depends(admin_user)):
    if not mailer.enabled():
        raise HTTPException(400, "메일 설정이 없습니다. README 의 Outlook 연동 설정을 확인하세요.")
    try:
        mailer._send(body.to.strip(), "[TeamHub] 테스트 메일",
                     mailer._layout("테스트 메일", "<p>Outlook 메일 연동이 정상 동작합니다.</p>"))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"발송 실패: {e}")
    return {"ok": True}


def run_daily_reminders(today: str):
    """하루 한 번: 담당자에게 마감 임박/지연 업무, 지시자에게 지연 업무 요약 메일."""
    with db() as c:
        if get_setting(c, "last_reminder") == today:
            return
        set_setting(c, "last_reminder", today)
        secret = get_setting(c, "secret")
        open_rows = c.execute(
            TASK_SELECT + " WHERE t.status != 'done' AND t.due_date IS NOT NULL AND t.due_date <= ?"
            " ORDER BY t.due_date", (today,),
        ).fetchall()
    by_assignee, by_assigner = {}, {}
    for t in open_rows:
        by_assignee.setdefault(t["assignee_id"], []).append(t)
        if t["due_date"] < today and t["assigner_id"] != t["assignee_id"]:
            by_assigner.setdefault(t["assigner_id"], []).append(t)
    for tasks in by_assignee.values():
        subject, body_html = mailer.reminder_mail(secret, tasks[0]["assignee_name"], tasks, today)
        mailer.send_async(db, tasks[0]["assignee_email"], subject, body_html, None, "reminder")
    for tasks in by_assigner.values():
        subject, body_html = mailer.assigner_summary_mail(tasks[0]["assigner_name"], tasks, today)
        mailer.send_async(db, tasks[0]["assigner_email"], subject, body_html, None, "summary")


# ---------------------------------------------------------------- 📥 메일에서 일정 찾기 (쓰레드 단위)
# 같은 대화(회신·전달로 이어진 메일)는 thread_key 로 묶는다. 가장 최근 메일이 '대표'이고, 화면에는 대표만 보인다
# (나머지는 status='merged'). 일정 후보는 쓰레드 전체를 읽고 대표의 t_candidates 에 넣는다.
def _thread_key(c, oid, it) -> str:
    for ref in reversed(it["refs"]):
        row = c.execute("SELECT thread_key FROM mail_items WHERE owner_id IS ? AND msg_ref = ? AND thread_key != ''",
                        (oid, ref)).fetchone()
        if row:
            return row[0]
    return f"{oid or 0}:{mailin.thread_subject(it['subject'])}"


def save_mail_items(c, raw: bytes, owner_id: Optional[int] = None, bulk: bool = False) -> dict:
    """원본 메일을 읽어 저장. 전달한 사람(직원 메일 주소)으로 주인을 정한다. 같은 메일은 한 번만."""
    items = mailin.parse_raw(raw)
    emails = {r["email"].lower(): r["id"] for r in c.execute("SELECT id, email FROM users WHERE email != ''")}
    collect = (mailer.MAIL_FROM or "").lower()
    added, dup, skipped, touched = 0, 0, 0, {}
    for it in items:
        # 모으는 주소(info@ = 발송 메일함)는 주인 판단에서 뺀다 (관리자 메일로 등록돼 있어도 모든 메일이 관리자 것이 되지 않게)
        oid = owner_id or next((emails[a] for a in it["owners"] if a in emails and a != collect), None)
        courier_mail(c, oid, it, bulk)       # DHL·FedEx·UPS 운송장 → 입고예정 (자동 발송 알림 메일도)
        if it["bulk"]:
            skipped += 1
            continue                     # 광고·뉴스레터·자동 발송 메일은 저장하지 않음
        uniq = it["msg_id"] or hashlib.sha1(f"{it['from_addr']}|{it['subject']}|{it['sent_at']}".encode()).hexdigest()
        if c.execute("SELECT 1 FROM mail_items WHERE owner_id IS ? AND (fp = ? OR (msg_ref != '' AND msg_ref = ?))",
                     (oid, it["fp"], it["msg_id"])).fetchone():
            dup += 1
            continue                     # 같은 메일이 이미 있음 (첨부 전달·자동 전달로 두 번 온 경우 등)
        key = _thread_key(c, oid, it)
        cur = c.execute("INSERT OR IGNORE INTO mail_items (owner_id, uniq, from_addr, from_name, subject, sent_at, body,"
                        " candidates, status, created_at, thread_key, msg_ref, fp, rcpt)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'merged', ?, ?, ?, ?, ?)",
                        (oid, f"{oid or 0}:{uniq}", it["from_addr"], it["from_name"], it["subject"], it["sent_at"], it["body"],
                         json.dumps(it["candidates"], ensure_ascii=False), now(), key, it["msg_id"], it["fp"],
                         it.get("rcpt", "")))
        if cur.rowcount:
            added += 1
            touched[key] = oid
            watch_bl_numbers(c, cur.lastrowid, oid, it, bulk)
    found, ai_queue, heads = 0, [], []
    for key in touched:
        head_id, cands, foreign = refresh_thread(c, key)
        found += bool(cands)
        if bulk:                         # 한꺼번에 가져오기: 알림·AI 는 다 끝난 뒤 한 번에
            heads.append(head_id)
            continue
        notify_watchers(c, head_id)
        if foreign and auto_translate_on(c):  # 해외 메일은 들어오자마자 구글 번역 (AI 요약·일정은 따로)
            gtranslate_soon(head_id)
        if ai_mail.enabled() and (cands or foreign):
            c.execute("UPDATE mail_items SET ai_status = 'pending' WHERE id = ?", (head_id,))
            ai_queue.append(head_id)
        else:
            notify_thread(c, head_id)
    # 일정을 못 찾은 쓰레드는 마지막 메일 뒤 30일이 지나면 정리
    cutoff = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    c.execute("DELETE FROM mail_items WHERE thread_key IN (SELECT thread_key FROM mail_items WHERE status = 'none')"
              " AND thread_key NOT IN (SELECT thread_key FROM mail_items WHERE created_at >= ?)", (cutoff,))
    if ai_queue:
        threading.Thread(target=run_ai_queue, args=(ai_queue,), daemon=True).start()
    if added and not bulk:
        bl_watch_soon()
    out = {"messages": len(items), "added": added, "duplicates": dup, "skipped": skipped, "with_schedule": found}
    if bulk:
        out["heads"] = heads
    return out


# ---- 메일함 통째로 가져오기 (Outlook 내보내기 .pst / Gmail Takeout .mbox / .zip / .eml)
MAIL_IMPORT_DIR = Path(os.getenv("TEAMHUB_IMPORT_DIR", "/tmp/teamhub-mail-import"))


def pst_check(path: Path):
    """PST 머리글 확인: 진짜 PST 인지, 읽을 수 있는 형식인지 (Outlook 2013 이후 OST/4K 형식은 못 읽음)."""
    with open(path, "rb") as f:
        head = f.read(16)
    if head[:4] != b"!BDN":
        raise RuntimeError("PST 파일 형식이 아닙니다 (파일 앞부분이 Outlook 데이터 파일과 다름). 다 올라가지 않았거나 다른 종류의 파일일 수 있습니다.")
    client, ver = head[8:10], int.from_bytes(head[10:12], "little")
    if client == b"SO" or ver >= 36:
        raise RuntimeError("이 파일은 Outlook 이 계정용으로 쓰는 오프라인 데이터 파일(OST / 2013 이후 4K 형식)이라 서버에서 열 수 없습니다."
                           " Outlook 에서 '파일 → 열기 및 내보내기 → 가져오기/내보내기 → 파일로 내보내기 → Outlook 데이터 파일(.pst)'로"
                           " 새로 내보낸 파일을 올려 주세요.")


def _iter_mailbox(path: Path, workdir: Path, password: str = ""):
    """파일 → 메일 원본(bytes) 하나씩."""
    import mailbox
    import shutil
    import subprocess
    import zipfile
    name = path.name.lower()
    if name.endswith((".pst", ".ost")):
        if not shutil.which("readpst"):
            raise RuntimeError("서버에 PST 변환 프로그램(readpst)이 없습니다. 서버 업데이트(update.sh)를 다시 실행하세요.")
        pst_check(path)
        out = workdir / "pst"
        big = path.stat().st_size > 2 * 1024 ** 3
        # 첨부파일은 빼고(-a 로 없는 확장자만 남김 = 모두 버림) 메일만(-te) 꺼낸다 → 큰 PST 도 디스크를 적게 씀.
        # 안 되면 옵션 없이 한 번 더.
        errs = []
        for opts in (["-e", "-b", "-te", "-a", ".teamhub-none"], ["-e", "-b"]):
            shutil.rmtree(out, ignore_errors=True)
            out.mkdir(parents=True, exist_ok=True)
            r = subprocess.run(["readpst", *opts, "-o", str(out), str(path)],
                               capture_output=True, timeout=12 * 3600 if big else 3600)
            if r.returncode == 0:
                break
            tail = [x for x in ((r.stderr or b"") + b"\n" + (r.stdout or b"")).decode(errors="replace").splitlines()
                    if x.strip() and not x.startswith(("Processing", "Opening", "Saving"))]
            errs.append(" / ".join(tail[-3:])[-300:])
        else:
            raise RuntimeError("PST 파일을 읽지 못했습니다 (읽기 프로그램 오류: " + (errs[-1] or "알 수 없음") + ")."
                               " Outlook 이 켜진 상태에서 데이터 파일을 복사했다면 파일이 깨졌을 수 있습니다 —"
                               " Outlook 의 '가져오기/내보내기 → 파일로 내보내기'로 새로 만든 .pst 를 올려 주세요.")
        for f in sorted(out.rglob("*")):
            if f.is_file() and not f.name.startswith("."):
                folder = "/".join(f.relative_to(out).parts[:-1][-3:])
                yield f.read_bytes(), folder
                f.unlink(missing_ok=True)        # 읽은 것은 바로 지워 디스크를 아낌
    elif name.endswith(".mbox") or name.endswith(".mbx"):
        for msg in mailbox.mbox(str(path), create=False):
            yield msg.as_bytes(), path.stem
    elif name.endswith(".zip"):
        with zipfile.ZipFile(path) as z:
            pwd = password.encode() if password else None
            for info in z.infolist():
                low = info.filename.lower()
                if info.is_dir() or not low.endswith((".eml", ".mbox", ".pst", ".ost")):
                    continue
                target = workdir / "zip" / Path(info.filename).name
                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    with z.open(info, pwd=pwd) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                except RuntimeError as e:          # 암호 걸린 zip
                    raise RuntimeError("압축 파일 비밀번호가 필요합니다. 비밀번호 칸에 입력하세요." if "password required" in str(e)
                                       else "압축 파일 비밀번호가 맞지 않습니다.") from e
                except NotImplementedError as e:   # AES 방식 암호 (반디집·7-Zip 의 'AES' 선택)
                    raise RuntimeError("이 압축 파일은 AES 방식 암호라 서버에서 풀 수 없습니다. PC에서 압축을 푼 뒤 안의"
                                       " .pst/.mbox 파일을 올려 주세요.") from e
                if low.endswith(".eml"):
                    yield target.read_bytes(), str(Path(info.filename).parent).strip(".")
                else:
                    yield from _iter_mailbox(target, workdir / f"z{info.header_offset}", password)
                target.unlink(missing_ok=True)
    else:
        yield path.read_bytes(), ""


def _set_import(uid: int, **kw):
    with db() as c:
        st = json.loads(get_setting(c, f"mail_import:{uid}", "{}") or "{}")
        st.update(kw)
        set_setting(c, f"mail_import:{uid}", json.dumps(st, ensure_ascii=False))


def run_mail_import(path: Path, uid: int, months: int, password: str = "", archive: bool = True):
    """백그라운드: 메일함 파일을 읽어 최근 N개월 메일만 저장 → 앞으로의 일정이 있는 쓰레드만 AI 분석 → 알림 한 번."""
    import shutil
    from email.parser import BytesHeaderParser
    from email.utils import parsedate_to_datetime
    workdir = path.parent
    since = datetime.now() - timedelta(days=31 * months) if months else datetime.min
    total = added = dup = old = archived = 0
    heads, batch, abatch = set(), [], []

    def flush():
        nonlocal added, dup
        with db() as c:
            for raw in batch:
                try:
                    r = save_mail_items(c, raw, owner_id=uid, bulk=True)
                except Exception:
                    continue
                added += r["added"]
                dup += r["duplicates"]
                heads.update(r["heads"])
        batch.clear()
        _set_import(uid, read=total, added=added, duplicates=dup, skipped_old=old, archived=archived)

    def aflush():
        nonlocal archived
        with db() as c:
            for raw, folder in abatch:
                try:
                    archived += archive_mail(c, uid, raw, folder)
                except Exception:
                    continue
        abatch.clear()
        _set_import(uid, read=total, archived=archived)

    try:
        if path.name.lower().endswith((".pst", ".ost")):
            _set_import(uid, stage="PST 파일 푸는 중 (큰 파일은 몇십 분~몇 시간 걸립니다)")
        first = True
        for raw, folder in _iter_mailbox(path, workdir, password):
            if first:
                _set_import(uid, stage="메일 읽는 중" + (" · 보관함에 저장" if archive else ""))
                first = False
            total += 1
            if archive:
                abatch.append((raw, folder))
                if len(abatch) >= 200:
                    aflush()
            try:
                d = parsedate_to_datetime(BytesHeaderParser().parsebytes(raw[:20000])["date"])
                if d.tzinfo:
                    d = d.astimezone().replace(tzinfo=None)
                if d < since:
                    old += 1
                    continue
            except Exception:
                pass
            batch.append(raw)
            if len(batch) >= 100:
                flush()
        flush()
        if archive:
            aflush()
        with db() as c:
            live = [r["id"] for r in c.execute(
                f"SELECT id FROM mail_items WHERE id IN ({','.join('?' * len(heads)) or 'NULL'}) AND status = 'new'"
                " ORDER BY sent_at DESC", list(heads))]
            ai_ids = live[:150] if ai_mail.enabled() else []
            for i in ai_ids:
                c.execute("UPDATE mail_items SET ai_status = 'pending' WHERE id = ?", (i,))
            notify(c, uid, f"📥 메일함 가져오기 완료: 일정 메일 {added}통 · 확인할 일정 {len(live)}건"
                           + (f" · 🗄 보관함 {archived}통" if archive else "") + (f" (중복 {dup}통 제외)" if dup else ""))
        _set_import(uid, status="done", read=total, added=added, duplicates=dup, skipped_old=old, threads=len(live),
                    archived=archived, finished_at=now())
        bl_watch_soon()
        if ai_ids:
            run_ai_queue(ai_ids, quiet=True)      # 알림은 위에서 한 번만
    except Exception as e:
        keep = path.exists() and path.stat().st_size > 200 * 1024 ** 2
        _set_import(uid, status="error", error=str(e)[:400], finished_at=now(),
                    retry=str(path) if keep else "", retry_months=months, retry_archive=archive)
        if keep:                         # 큰 파일은 다시 올리지 않고 '다시 시도'할 수 있게 남겨 둠 (풀던 것만 지움)
            for x in workdir.iterdir():
                if x != path:
                    shutil.rmtree(x, ignore_errors=True) if x.is_dir() else x.unlink(missing_ok=True)
            return
        shutil.rmtree(workdir, ignore_errors=True)
        return
    shutil.rmtree(workdir, ignore_errors=True)


@app.post("/api/mailin/import")
async def mailin_import(file: UploadFile = File(...), months: int = 3, password: str = Form(""), archive: bool = True,
                       user: dict = Depends(current_user)):
    """내 메일함 파일(.pst/.mbox/.zip/.eml)을 올리면 백그라운드에서 가져온다."""
    import shutil
    name = Path(file.filename or "mail").name
    if not name.lower().endswith((".pst", ".ost", ".mbox", ".mbx", ".zip", ".eml")):
        raise HTTPException(400, "pst, mbox, zip, eml 파일만 올릴 수 있습니다.")
    with db() as c:
        st = json.loads(get_setting(c, f"mail_import:{user['id']}", "{}") or "{}")
    if st.get("status") == "running":
        raise HTTPException(400, "이미 가져오는 중입니다. 끝난 뒤 다시 올려 주세요.")
    workdir = MAIL_IMPORT_DIR / f"{user['id']}-{secrets.token_hex(4)}"
    workdir.mkdir(parents=True, exist_ok=True)
    path = workdir / name
    with open(path, "wb") as out:
        shutil.copyfileobj(file.file, out, 1024 * 1024)
    months = max(0, min(int(months), 240))      # 0 = 전체 기간
    _set_import(user["id"], status="running", file=name, size=path.stat().st_size, months=months, read=0, added=0,
                duplicates=0, skipped_old=0, threads=0, error="", started_at=now(), finished_at="")
    # 비밀번호는 저장하지 않고 이번 가져오기에만 쓴다
    threading.Thread(target=run_mail_import, args=(path, user["id"], months, password, archive), daemon=True).start()
    return {"ok": True}


# ---- 큰 메일함 파일(수십 GB): 32MB씩 나눠 올리고, 끊기면 이어서 올린다
def _chunk_path(uid: int, upload_id: str, name: str) -> Path:
    uid_s = re.sub(r"[^0-9a-f]", "", upload_id.lower())[:40]
    if not uid_s:
        raise HTTPException(400, "잘못된 업로드 번호입니다.")
    name = Path(name or "mail.pst").name
    if not name.lower().endswith((".pst", ".ost", ".mbox", ".mbx", ".zip", ".eml")):
        raise HTTPException(400, "pst, mbox, zip, eml 파일만 올릴 수 있습니다.")
    d = MAIL_IMPORT_DIR / f"up-{uid}-{uid_s}"
    return d / name


@app.get("/api/mailin/import/chunk")
def mailin_chunk_status(upload_id: str, name: str, total: int, reset: bool = False, user: dict = Depends(current_user)):
    """이어 올리기: 지금까지 받은 크기 + 서버 여유 공간 확인. reset=true 면 받아 둔 것을 지우고 처음부터."""
    import shutil
    path = _chunk_path(user["id"], upload_id, name)
    MAIL_IMPORT_DIR.mkdir(parents=True, exist_ok=True)
    if reset:
        shutil.rmtree(path.parent, ignore_errors=True)
        with db() as c:
            st = json.loads(get_setting(c, f"mail_import:{user['id']}", "{}") or "{}")
        if st.get("retry") and Path(st["retry"]).parent == path.parent:
            _set_import(user["id"], retry="")
    for d in MAIL_IMPORT_DIR.glob("up-*"):      # 3일 넘게 손대지 않은 올리다 만 파일은 지움
        if d != path.parent and time.time() - d.stat().st_mtime > 3 * 86400:
            shutil.rmtree(d, ignore_errors=True)
    got = path.stat().st_size if path.exists() else 0
    free = shutil.disk_usage(MAIL_IMPORT_DIR).free
    need = (total - got) + max(2 * 1024 ** 3, int(total * 0.3))       # 남은 파일 + 메일을 풀어 놓을 공간 + 보관함
    if free < need:
        raise HTTPException(400, f"서버 여유 공간이 부족합니다: 남은 공간 {free / 1024 ** 3:.1f}GB, 필요 약 {need / 1024 ** 3:.1f}GB. "
                                 "기간을 줄여 내보낸 파일을 올리거나 서버 디스크를 늘려 주세요.")
    with db() as c:
        st = json.loads(get_setting(c, f"mail_import:{user['id']}", "{}") or "{}")
    if st.get("status") == "running" and not got:
        raise HTTPException(400, "이미 가져오는 중입니다. 끝난 뒤 다시 올려 주세요.")
    return {"received": got, "free": free}


@app.post("/api/mailin/import/chunk")
async def mailin_chunk(request: Request, upload_id: str, name: str, offset: int, total: int,
                       user: dict = Depends(current_user)):
    path = _chunk_path(user["id"], upload_id, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    got = path.stat().st_size if path.exists() else 0
    if offset != got:                    # 순서가 어긋나면 지금 받은 곳부터 다시 보내게
        return {"received": got, "retry": True}
    data = await request.body()
    if got + len(data) > total:
        raise HTTPException(400, "파일 크기가 맞지 않습니다.")
    with open(path, "ab") as out:
        out.write(data)
    return {"received": got + len(data)}


@app.post("/api/mailin/import/finish")
def mailin_chunk_finish(body: dict, user: dict = Depends(current_user)):
    path = _chunk_path(user["id"], str(body.get("upload_id", "")), str(body.get("name", "")))
    total = int(body.get("total") or 0)
    if not path.exists() or path.stat().st_size != total:
        raise HTTPException(400, "파일이 다 올라오지 않았습니다. 다시 골라서 이어 올리세요.")
    months = max(0, min(int(body.get("months") or 0), 240))
    _set_import(user["id"], status="running", file=path.name, size=total, months=months, read=0, added=0,
                duplicates=0, skipped_old=0, threads=0, archived=0, error="", started_at=now(), finished_at="", stage="")
    threading.Thread(target=run_mail_import, args=(path, user["id"], months, str(body.get("password") or ""),
                                                   body.get("archive", True) is not False), daemon=True).start()
    return {"ok": True}


# ---- 🗄 메일 보관함: 메일함 파일의 메일을 모두(본문 글자) 보관하고 검색
def archive_mail(c, uid: int, raw: bytes, folder: str = "") -> int:
    from email import policy
    from email.utils import getaddresses, parseaddr
    msg = email.message_from_bytes(raw, policy=policy.default)
    subject = str(msg.get("subject", "") or "")[:500]
    name, addr = parseaddr(str(msg.get("from", "") or ""))
    try:
        sent = mailin._sent_at(msg).strftime("%Y-%m-%d %H:%M")
    except Exception:
        sent = ""
    mid = str(msg.get("message-id", "") or "").strip()
    uniq = mid or hashlib.sha1(f"{addr}|{subject}|{sent}".encode()).hexdigest()
    body = mailin.message_text(msg)[:100000]
    atts = []
    for part in msg.walk():
        fn = part.get_filename()
        if fn:
            atts.append(str(fn)[:120])
    tos = ", ".join(f"{n} <{a}>" if n else a for n, a in getaddresses([str(msg.get("to", "") or "")]))[:2000]
    ccs = ", ".join(f"{n} <{a}>" if n else a for n, a in getaddresses([str(msg.get("cc", "") or "")]))[:2000]
    cur = c.execute("INSERT OR IGNORE INTO mail_archive (owner_id, uniq, folder, from_name, from_addr, to_addr, cc, subject,"
                    " sent_at, body, attach, size, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (uid, uniq[:300], folder[:200], (name or addr)[:200], (addr or "").lower()[:200], tos, ccs, subject, sent,
                     body, " / ".join(atts)[:1000], len(raw), now()))
    if not cur.rowcount:
        return 0
    try:
        c.execute("INSERT INTO mail_archive_fts (rowid, subject, body, people) VALUES (?, ?, ?, ?)",
                  (cur.lastrowid, subject, body, f"{name} {addr} {tos} {ccs} {folder}"))
    except sqlite3.OperationalError:
        pass
    return 1


def archive_visible(c, user: dict):
    if user["role"] == "admin" or get_setting(c, "mail_share_all", "1") == "1":
        return "1 = 1", []
    return "a.owner_id = ?", [user["id"]]


@app.get("/api/mail-archive")
def mail_archive_list(q: str = "", folder: str = "", date_from: str = "", date_to: str = "", page: int = 0,
                      user: dict = Depends(current_user)):
    with db() as c:
        vis, params = archive_visible(c, user)
        where, args = [vis], list(params)
        q = q.strip()
        if q:
            terms = [t for t in re.split(r"\s+", q) if t]
            fts_terms = [t for t in terms if len(t) >= 3]
            short = [t for t in terms if len(t) < 3]
            if fts_terms:
                where.append("a.id IN (SELECT rowid FROM mail_archive_fts WHERE mail_archive_fts MATCH ?)")
                args.append(" AND ".join('"' + t.replace('"', '""') + '"' for t in fts_terms))
            for t in short:              # 두 글자 이하는 제목·보낸 사람에서만 찾음
                where.append("(a.subject LIKE ? OR a.from_name LIKE ? OR a.from_addr LIKE ? OR a.to_addr LIKE ?)")
                args += [f"%{t}%"] * 4
        if folder:
            where.append("a.folder = ?")
            args.append(folder)
        if date_from:
            where.append("a.sent_at >= ?")
            args.append(date_from)
        if date_to:
            where.append("a.sent_at <= ?")
            args.append(date_to + " 23:59")
        w = " AND ".join(where)
        try:
            total = c.execute(f"SELECT COUNT(*) FROM mail_archive a WHERE {w}", args).fetchone()[0]
            rows = [dict(r) for r in c.execute(
                f"SELECT a.id, a.folder, a.from_name, a.from_addr, a.subject, a.sent_at, a.attach, substr(a.body, 1, 160) AS snippet"
                f" FROM mail_archive a WHERE {w} ORDER BY a.sent_at DESC LIMIT 50 OFFSET ?", args + [max(page, 0) * 50])]
        except sqlite3.OperationalError:
            raise HTTPException(400, "검색어를 확인하세요.")
        stats = c.execute(f"SELECT COUNT(*), MIN(sent_at), MAX(sent_at), SUM(size) FROM mail_archive a WHERE {vis}", params).fetchone()
        folders = [{"name": r[0], "count": r[1]} for r in c.execute(
            f"SELECT folder, COUNT(*) FROM mail_archive a WHERE {vis} GROUP BY folder ORDER BY 2 DESC LIMIT 100", params)]
    for r in rows:
        r["snippet"] = re.sub(r"\s+", " ", r["snippet"] or "")
    return {"total": total, "rows": rows, "page": page, "count": stats[0], "first": stats[1] or "", "last": stats[2] or "",
            "folders": folders}


@app.get("/api/mail-archive/{aid}")
def mail_archive_get(aid: int, user: dict = Depends(current_user)):
    with db() as c:
        vis, params = archive_visible(c, user)
        r = c.execute(f"SELECT * FROM mail_archive a WHERE a.id = ? AND {vis}", [aid] + params).fetchone()
    if not r:
        raise HTTPException(404, "메일을 찾을 수 없습니다.")
    return dict(r)


@app.post("/api/mail-archive/{aid}/translate")
def mail_archive_translate(aid: int, user: dict = Depends(current_user)):
    m = mail_archive_get(aid, user)
    with db() as c:
        return {"translation": google_translate(c, mailin.own_text(m["body"]) or m["body"])}


@app.delete("/api/mail-archive")
def mail_archive_clear(_: dict = Depends(admin_user)):
    with db() as c:
        n = c.execute("DELETE FROM mail_archive").rowcount
        try:
            c.execute("INSERT INTO mail_archive_fts(mail_archive_fts) VALUES('delete-all')")
        except sqlite3.OperationalError:
            pass
    return {"deleted": n}


@app.post("/api/mailin/import/retry")
def mailin_import_retry(body: dict, user: dict = Depends(current_user)):
    """실패한 큰 파일을 다시 올리지 않고 다시 읽기 (지우기: {"discard": true})"""
    import shutil
    with db() as c:
        st = json.loads(get_setting(c, f"mail_import:{user['id']}", "{}") or "{}")
    path = Path(st.get("retry") or "")
    if not st.get("retry") or not path.exists() or MAIL_IMPORT_DIR not in path.parents:
        raise HTTPException(400, "다시 시도할 파일이 없습니다. 파일을 다시 올려 주세요.")
    if body.get("discard"):
        shutil.rmtree(path.parent, ignore_errors=True)
        _set_import(user["id"], retry="")
        return {"ok": True}
    _set_import(user["id"], status="running", error="", retry="", read=0, added=0, archived=0, duplicates=0,
                skipped_old=0, started_at=now(), finished_at="", stage="")
    threading.Thread(target=run_mail_import, args=(path, user["id"], int(st.get("retry_months") or 0), "",
                                                   st.get("retry_archive", True) is not False), daemon=True).start()
    return {"ok": True}


@app.get("/api/mailin/import/status")
def mailin_import_status(user: dict = Depends(current_user)):
    with db() as c:
        return json.loads(get_setting(c, f"mail_import:{user['id']}", "{}") or "{}")


def thread_rows(c, key: str) -> list:
    return c.execute("SELECT * FROM mail_items WHERE thread_key = ? ORDER BY sent_at, id", (key,)).fetchall()


def match_shipments(c, cands: list, subject: str = "") -> list:
    """입고 후보가 이미 등록된 입고예정(아직 입고 전)과 같으면 연결 → 새로 만들지 않고 날짜 변경을 제안."""
    open_ships = [dict(r) for r in c.execute("SELECT id, item, eta, bl_no, hbl_no, supplier FROM shipments"
                                             " WHERE status != 'arrived'")]
    norm = lambda s: re.sub(r"[^0-9a-z가-힣]", "", str(s or "").lower())
    for cd in cands:
        # 출발(ETD·선적·출항) 날짜는 입고예정일(ETA)이 아니므로 연결하지 않음
        if cd["kind"] != "ship" or re.match(r"(etd|선적|출항)", (cd.get("label") or "").lower()):
            continue
        best = None
        for sh in open_ships:
            if cd.get("bl_no") and norm(cd["bl_no"]) in {norm(sh["bl_no"]), norm(sh["hbl_no"])} - {""}:
                best = sh
                break
            item = norm(cd.get("item") or cd.get("title") or subject)
            if item and len(item) >= 4 and norm(sh["item"]) and (norm(sh["item"]) in item or item in norm(sh["item"])):
                if not best or abs((date.fromisoformat(sh["eta"]) - date.fromisoformat(cd["date"])).days) < \
                        abs((date.fromisoformat(best["eta"]) - date.fromisoformat(cd["date"])).days):
                    best = sh
        if best:
            cd.update({"ship_id": best["id"], "ship_eta": best["eta"], "ship_item": best["item"]})
    return cands


def merge_rule_candidates(rows) -> list:
    """메일마다 찾은 날짜를 시간순으로 합침: 같은 종류·구분은 나중 메일 날짜로 바꾸고 이전 날짜를 prev_date 로."""
    merged = {}
    for r in rows:
        for cd in json.loads(r["candidates"] or "[]"):
            k = (cd["kind"], cd.get("label") or "", cd.get("time") or "" if cd["kind"] == "event" else "")
            if cd["kind"] == "event":
                k = (cd["kind"], cd["date"], cd.get("time") or "")
            old = merged.get(k)
            if old and old["date"] != cd["date"]:
                cd = {**cd, "prev_date": old.get("prev_date") or old["date"]}
            elif old and old.get("prev_date"):
                cd = {**cd, "prev_date": old["prev_date"]}
            merged[k] = cd
    return sorted(merged.values(), key=lambda c: ({"ship": 0, "event": 1, "task": 2}[c["kind"]], c["date"]))[:12]


# ---- 받는 사람별 확인 담당: 예) 김건동 이사에게 온 메일 → 조정무·이수철·심혜지가 확인
MAIL_WATCH_SEED = [{"label": "김건동 이사", "match": "김건동", "users": "조정무,이수철,심혜지"}]


def watch_rules(c) -> list:
    raw = get_setting(c, "mail_watch", "")
    if not raw:
        rules = [dict(r) for r in MAIL_WATCH_SEED]
        for r in rules:                  # 직원관리에 그 사람 메일 주소가 있으면 같이 찾음
            for u in c.execute("SELECT email FROM users WHERE REPLACE(name, ' ', '') = ? AND email != ''",
                               (r["match"].split(",")[0].strip(),)):
                r["match"] += f", {u['email']}"
        set_setting(c, "mail_watch", json.dumps(rules, ensure_ascii=False))
        return rules
    try:
        return json.loads(raw) or []
    except ValueError:
        return []


def watch_match(c, rows) -> tuple:
    """쓰레드 메일들의 받는 사람(To·Cc·전달 주소)에 규칙의 이름·주소가 있으면 → ('김건동 이사', [확인할 직원 id])"""
    rcpt = " ".join(str(r["rcpt"] or "") for r in rows).lower()
    if not rcpt.strip():
        return "", []
    labels, ids = [], []
    names = {r["name"].replace(" ", ""): r["id"] for r in c.execute("SELECT id, name FROM users WHERE active = 1")}
    for rule in watch_rules(c):
        terms = [t.strip().lower() for t in str(rule.get("match", "")).split(",") if t.strip()]
        if any(t in rcpt for t in terms):
            labels.append(rule.get("label") or terms[0])
            for n in str(rule.get("users", "")).split(","):
                uid = names.get(n.strip().replace(" ", ""))
                if uid and uid not in ids:
                    ids.append(uid)
    return ", ".join(labels), ids


def notify_watchers(c, head_id: int):
    m = c.execute("SELECT * FROM mail_items WHERE id = ?", (head_id,)).fetchone()
    if not m or not m["watchers"] or m["private"]:
        return
    for uid in [int(x) for x in m["watchers"].strip(",").split(",") if x]:
        notify(c, uid, f"📩 [{m['watch_label']}] 메일: {m['subject'][:50]} — {m['from_name'][:30]}")


def recompute_watch(c):
    for r in c.execute("SELECT thread_key FROM mail_items WHERE status != 'merged'").fetchall():
        rows = thread_rows(c, r["thread_key"])
        label, ids = watch_match(c, rows)
        c.execute("UPDATE mail_items SET watchers = ?, watch_label = ?,"
                  " status = CASE WHEN ? != '' AND status = 'none' THEN 'new' ELSE status END"
                  " WHERE thread_key = ? AND status != 'merged'",
                  ("," + ",".join(map(str, ids)) + "," if ids else "", label, label, r["thread_key"]))


@app.get("/api/mailin/watch")
def get_mail_watch(_: dict = Depends(current_user)):
    with db() as c:
        return {"rules": watch_rules(c)}


@app.put("/api/mailin/watch")
def put_mail_watch(body: dict, _: dict = Depends(admin_user)):
    rules = [{"label": str(r.get("label", "")).strip()[:40], "match": str(r.get("match", "")).strip()[:300],
              "users": str(r.get("users", "")).strip()[:300]} for r in (body.get("rules") or []) if str(r.get("match", "")).strip()]
    with db() as c:
        set_setting(c, "mail_watch", json.dumps(rules, ensure_ascii=False))
        recompute_watch(c)
    return {"rules": rules}


def refresh_thread(c, key: str):
    """쓰레드의 대표(가장 최근 메일)를 정하고 규칙 방식 후보를 다시 계산. → (대표 id, 후보, 해외메일 여부)"""
    rows = thread_rows(c, key)
    head = rows[-1]
    prev = next((r for r in rows if r["status"] != "merged"), None)     # 지금까지의 대표
    cands = match_shipments(c, merge_rule_candidates(rows), head["subject"])
    # 상태: 예전 대표가 '무시'면 계속 무시 / 대표가 그대로이고 이미 처리했으면 유지 /
    #       아니면 앞으로(일주일 전 이후) 날짜가 있을 때만 '확인할 것' (예전 메일을 한꺼번에 가져와도 지난 일정은 쌓이지 않게)
    soon = (date.today() - timedelta(days=7)).isoformat()
    if prev is not None and prev["status"] == "ignored":
        status = "ignored"
    elif prev is not None and prev["id"] == head["id"] and prev["status"] == "done":
        status = "done"
    else:
        status = "new" if any(cd["date"] >= soon for cd in cands) else "none"
    # 업무 분류: 사람이 정했으면 그대로, 아니면 쓰레드 제목·본문으로 다시 / 🔒(공유 안 함)은 이어받음
    if prev is not None and prev["topic_set"]:
        topic, topic_set = prev["topic"], 1
    else:
        topic, topic_set = mailin.topic_of(head["subject"], "\n".join(mailin.own_text(r["body"]) or r["body"][:2000]
                                                                       for r in rows[-5:])), 0
    private = prev["private"] if prev is not None else 0
    label, watchers = watch_match(c, rows)
    if watchers and status == "none":
        status = "new"                   # 확인 담당이 정해진 사람(예: 김건동 이사)에게 온 메일은 일정이 없어도 '확인할 것'
    c.execute("UPDATE mail_items SET status = 'merged' WHERE thread_key = ? AND id != ?", (key, head["id"]))
    c.execute("UPDATE mail_items SET status = ?, t_candidates = ?, t_count = ?, summary = CASE WHEN ? != '' THEN ? ELSE summary END,"
              " topic = ?, topic_set = ?, private = ?, watchers = ?, watch_label = ? WHERE id = ?",
              (status, json.dumps(cands, ensure_ascii=False), len(rows), prev["summary"] if prev else "",
               prev["summary"] if prev else "", topic, topic_set, private,
               "," + ",".join(map(str, watchers)) + "," if watchers else "", label, head["id"]))
    return head["id"], cands, ai_mail.is_foreign(head["body"])


def notify_thread(c, head_id: int):
    m = c.execute("SELECT * FROM mail_items WHERE id = ?", (head_id,)).fetchone()
    cands = json.loads(m["t_candidates"] or "[]")
    if m["owner_id"] and cands and m["status"] == "new":
        changed = [x for x in cands if x.get("prev_date") or x.get("ship_id")]
        what = f"일정 변경 {len(changed)}건" if changed else f"일정 {len(cands)}건"
        notify(c, m["owner_id"], f"📥 메일에서 {what}을 찾았습니다: {m['subject'][:40]}")
    if cands and m["status"] == "new" and not m["private"] and m["topic"]:
        owner = c.execute("SELECT name FROM users WHERE id IS ?", (m["owner_id"],)).fetchone()
        share = get_setting(c, "mail_share_all", "1") == "1"
        members = topic_members(c, m["topic"])         # 담당자에게 / 전체 공개인데 담당자가 없으면 모두에게
        if share and not members:
            members = [r[0] for r in c.execute("SELECT id FROM users WHERE active = 1")]
        for u in members:
            if u != m["owner_id"]:
                notify(c, u, f"📥 [{MAIL_TOPICS.get(m['topic'], '')} 담당] {owner['name'] + '님 ' if owner else ''}메일 일정: {m['subject'][:40]}")


AI_LOCK = threading.Lock()


def ai_analyze_item(mid: int, quiet: bool = False):
    """쓰레드 전체를 Claude 로 읽기: 최신 메일 번역 + 쓰레드 기준 최신 일정. 결과로 후보를 바꾸고 주인에게 알림."""
    with db() as c:
        m = c.execute("SELECT * FROM mail_items WHERE id = ?", (mid,)).fetchone()
        if not m or m["status"] == "merged":
            return                       # 그 사이 새 메일이 와서 대표가 바뀜 → 새 대표가 다시 분석됨
        rows = thread_rows(c, m["thread_key"])
    msgs = [{"from": f"{r['from_name']} <{r['from_addr']}>", "sent_at": r["sent_at"], "subject": r["subject"],
             "body": r["body"] if r["id"] == m["id"] else (mailin.own_text(r["body"]) or r["body"][:3000])} for r in rows]
    try:
        res = ai_mail.analyze(m["subject"], f"{m['from_name']} <{m['from_addr']}>", m["sent_at"], ai_mail.thread_text(msgs))
        cands, err = ai_mail.to_candidates(res), ""
    except Exception as e:
        res, cands, err = {}, None, str(e)[:200]
    with db() as c:
        cur = c.execute("SELECT status FROM mail_items WHERE id = ?", (mid,)).fetchone()
        if not cur or cur["status"] == "merged":
            return
        if cands is not None:
            fill_courier_items(c, cands)
            cands = match_shipments(c, cands, m["subject"])
            st = cur["status"]
            if st in ("new", "none"):
                soon = (date.today() - timedelta(days=7)).isoformat()
                st = "new" if any(cd["date"] >= soon for cd in cands) else "none"
            topic = res.get("topic", "") if res.get("topic") in MAIL_TOPICS else ""
            c.execute("UPDATE mail_items SET translation = CASE WHEN ? != '' THEN ? ELSE translation END, summary = ?,"
                      " t_candidates = ?, status = ?, ai_status = 'done',"
                      " topic = CASE WHEN topic_set = 0 AND ? != '' THEN ? ELSE topic END WHERE id = ?",
                      (res.get("translation", ""), res.get("translation", ""), res.get("summary", ""),
                       json.dumps(cands, ensure_ascii=False), st, topic, topic, mid))
        else:
            c.execute("UPDATE mail_items SET ai_status = ? WHERE id = ?", ("error: " + err, mid))
        if not quiet:
            notify_thread(c, mid)


def run_ai_queue(ids: list, quiet: bool = False):
    time.sleep(1)      # 메일 저장(트랜잭션)이 끝난 뒤 시작
    with AI_LOCK:      # 한 번에 하나씩 (요금·속도 제한)
        for mid in ids:
            ai_analyze_item(mid, quiet)


# ---- 구글 번역 (Cloud Translation API 키가 있으면 해외 메일을 바로 한국어로)
def gtranslate_key(c) -> str:
    return os.getenv("TEAMHUB_GOOGLE_TRANSLATE_KEY") or get_setting(c, "gtranslate_key", "")


def _known_products(c) -> list:
    names = set()
    for sql in ("SELECT DISTINCT item FROM inv_lots", "SELECT DISTINCT item FROM shipments",
                "SELECT DISTINCT name FROM quote_items"):
        for (n,) in c.execute(sql):
            n = item_base(str(n or "")).strip()
            if 4 <= len(n) <= 60 and re.search(r"[A-Za-z]", n):
                names.add(n)
    return sorted(names, key=len, reverse=True)[:3000]


def _keep_spans(c, text: str) -> list:
    """번역하지 않을 곳: 이미 아는 제품명(재고·입고예정·명세서) + 제품 코드·B/L·인보이스 번호 (F13865, 937450, HDMU1234567)"""
    keep, low = [], text.lower()
    for n in _known_products(c):
        i = low.find(n.lower())
        while i >= 0:
            if not any(a < i + len(n) and i < b for a, b in keep):
                keep.append((i, i + len(n)))
            i = low.find(n.lower(), i + len(n))
    for m in re.finditer(r"\b(?=[A-Z0-9\-]*\d)[A-Z0-9][A-Z0-9\-]{4,}\b", text):
        if not any(a < m.end() and m.start() < b for a, b in keep):
            keep.append((m.start(), m.end()))
    return sorted(keep)


def _free_translate(text: str) -> str:
    """API 키 없이 구글 번역 (웹 번역기와 같은 무료 주소). 4천 자씩 나눠 보낸다."""
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) > 4000 and cur:
            chunks.append(cur)
            cur = ""
        cur += line[:4000] + "\n"
    chunks.append(cur)
    out = []
    for ch in chunks:
        if not ch.strip():
            out.append(ch)
            continue
        req = urllib.request.Request(
            "https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=ko&dt=t",
            data=urllib.parse.urlencode({"q": ch}).encode(), method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8", "User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read().decode("utf-8"))
        out.append("".join(seg[0] for seg in (data[0] or []) if seg and seg[0]))
    return "".join(out).rstrip("\n")


def google_translate(c, text: str) -> str:
    """영문 등 → 한국어. 제품명·코드·번호는 번역하지 않는다.
    API 키가 있으면 Cloud Translation API, 없으면 무료 웹 번역 주소."""
    key = gtranslate_key(c)
    text = text[:30000]
    keep = _keep_spans(c, text)
    if not key:
        # 지킬 부분은 표시(ZQZ번호ZQZ)로 바꿔 보내고 번역 뒤 되돌린다
        parts, pos, saved = [], 0, []
        for a, b in keep:
            parts.append(text[pos:a])
            parts.append(f" ZQZ{len(saved)}ZQZ ")
            saved.append(text[a:b])
            pos = b
        parts.append(text[pos:])
        try:
            out = _free_translate("".join(parts))
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"구글 번역에 연결하지 못했습니다: {e}")
        out = re.sub(r"\s?Z\s*Q\s*Z\s*(\d+)\s*Z\s*Q\s*Z\s?",
                     lambda m: f" {saved[int(m[1])]} " if int(m[1]) < len(saved) else m[0], out, flags=re.I)
        out = re.sub(r"[ \t]{2,}", " ", out).replace(" \n", "\n")
        out = re.sub(r" ([,.:;!?)])", r"\1", out)
        for tok in set(saved):          # 'Vanillin 를' → 'Vanillin를' 처럼 조사 앞 띄어쓰기 정리
            out = re.sub(re.escape(tok) + r" (?=(을|를|이|가|은|는|의|와|과|에|에서|로|으로|도|만|까지|부터)(?![가-힣]))", tok, out)
        return out.strip()
    parts, pos = [], 0
    for a, b in keep:
        parts.append(html.escape(text[pos:a]))
        parts.append(f'<span translate="no">{html.escape(text[a:b])}</span>')
        pos = b
    parts.append(html.escape(text[pos:]))
    body = "".join(parts).replace("\n", "<br>")
    req = urllib.request.Request(
        "https://translation.googleapis.com/language/translate/v2?key=" + urllib.parse.quote(key),
        data=json.dumps({"q": body, "target": "ko", "format": "html"}).encode(), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            out = json.loads(r.read())["data"]["translations"][0]["translatedText"]
    except urllib.error.HTTPError as e:
        raise HTTPException(400, f"구글 번역 실패: {e.read().decode(errors='ignore')[:200]}")
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"구글 번역 실패: {e}")
    out = re.sub(r"<br\s*/?>", "\n", out)
    out = re.sub(r'</?span[^>]*>', "", out)
    return html.unescape(out)


def auto_translate_on(c) -> bool:
    return get_setting(c, "auto_translate", "1") == "1"


def gtranslate_mail(mid: int) -> str:
    with db() as c:
        m = c.execute("SELECT * FROM mail_items WHERE id = ?", (mid,)).fetchone()
        text = mailin.own_text(m["body"]) or m["body"]
        tr = google_translate(c, text)
        c.execute("UPDATE mail_items SET translation = ? WHERE id = ?", (tr, mid))
    return tr


def gtranslate_soon(mid: int):
    def run():
        time.sleep(1)
        try:
            gtranslate_mail(mid)
        except Exception as e:  # noqa: BLE001
            print("[TeamHub] google translate error:", getattr(e, "detail", e))
    threading.Thread(target=run, daemon=True).start()


@app.post("/api/mailin/{mid}/gtranslate")
def mailin_gtranslate(mid: int, user: dict = Depends(current_user)):
    with db() as c:
        mail_item(c, mid, user)
    return {"translation": gtranslate_mail(mid)}


@app.get("/api/mailin/gtranslate")
def get_gtranslate(_: dict = Depends(current_user)):
    with db() as c:
        return {"enabled": True, "api_key": bool(gtranslate_key(c)), "auto": auto_translate_on(c)}


@app.put("/api/mailin/gtranslate")
def put_gtranslate(body: dict, _: dict = Depends(admin_user)):
    with db() as c:
        if "key" in body:
            set_setting(c, "gtranslate_key", str(body.get("key", "")).strip())
        if "auto" in body:
            set_setting(c, "auto_translate", "1" if body["auto"] else "0")
        return {"enabled": True, "api_key": bool(gtranslate_key(c)), "auto": auto_translate_on(c)}


@app.post("/api/mailin/{mid}/analyze")
def mailin_analyze(mid: int, user: dict = Depends(current_user)):
    if not ai_mail.enabled():
        raise HTTPException(400, "AI 번역 설정(TEAMHUB_ANTHROPIC_API_KEY)이 없습니다.")
    with db() as c:
        mail_item(c, mid, user)
        c.execute("UPDATE mail_items SET ai_status = 'pending' WHERE id = ?", (mid,))
    threading.Thread(target=run_ai_queue, args=([mid],), daemon=True).start()
    return {"ok": True}


@app.post("/api/mailin")
async def mailin_receive(request: Request, x_upload_key: str = Header(default="")):
    """info@ 메일함(구글 Apps Script)이 받은 메일 원본을 보내는 곳. 업로드 키 필요."""
    with db() as c:
        key = get_setting(c, "inv_upload_key", "")
    if not key or not secrets.compare_digest(key, x_upload_key.strip()):
        raise HTTPException(403, "업로드 키가 맞지 않습니다.")
    raw = await request.body()
    if not raw or len(raw) > 40_000_000:
        raise HTTPException(400, "메일 내용이 없거나 너무 큽니다.")
    with db() as c:
        return save_mail_items(c, raw)


MAIL_TOPICS = {"import": "🚢 수입·통관", "freight": "✈️ 운임 문의", "overseas": "🌏 해외 영업", "order": "🧾 발주 문의",
               "finance": "💳 회계·결제",
               "quality": "🧪 샘플·품질", "etc": "📁 기타"}
# 처음 한 번 담당자 지정 (직원관리에서 바꿀 수 있음)
MAIL_TOPIC_SEED = {"조정무": "import,order,freight", "이수철": "overseas,order,freight", "심혜지": "overseas,freight",
                   "오근학": "order"}


def user_topics(user: dict) -> list:
    return [t for t in str(user.get("mail_topics") or "").split(",") if t in MAIL_TOPICS]


def topic_members(c, topic: str) -> list:
    return [r["id"] for r in c.execute("SELECT id, mail_topics FROM users WHERE active = 1")
            if topic in str(r["mail_topics"] or "").split(",")]


def topic_people() -> dict:
    out = {}
    with db() as c:
        for r in c.execute("SELECT name, mail_topics FROM users WHERE active = 1 ORDER BY name"):
            for t in str(r["mail_topics"] or "").split(","):
                if t in MAIL_TOPICS:
                    out.setdefault(t, []).append(r["name"])
    return out


def mail_share_all() -> bool:
    with db() as c:
        return get_setting(c, "mail_share_all", "1") == "1"


def mail_visible(user: dict):
    # 전체 공개(기본 — 회사 메인 메일 하나만 연결): 모든 직원이 모든 메일을 봄(🔒 나만 보기 제외).
    # 아니면 본인 메일 + 내가 맡은 업무로 분류된 다른 사람 메일. 관리자는 주인을 못 찾은 메일도 본다.
    if mail_share_all():
        return "(m.owner_id IS ? OR m.private = 0)", [user["id"]]
    clause, params = "m.owner_id = ? OR m.watchers LIKE ?", [user["id"], f"%,{user['id']},%"]
    tops = user_topics(user)
    if tops:
        clause += f" OR (m.private = 0 AND m.topic IN ({', '.join('?' * len(tops))}))"
        params += tops
    if user["role"] == "admin":
        clause += " OR m.owner_id IS NULL"
    return f"({clause})", params


def mail_owner_check(row, user: dict):
    if row["owner_id"] != user["id"] and not (user["role"] == "admin" and row["owner_id"] is None):
        raise HTTPException(403, "메일 주인만 할 수 있습니다.")


@app.get("/api/mailin")
def mailin_list(status: str = "new", q: str = "", topic: str = "", user: dict = Depends(current_user)):
    clause, params = mail_visible(user)
    sql = (f"SELECT m.id, m.owner_id, m.from_addr, m.from_name, m.subject, m.sent_at, m.t_candidates AS candidates,"
           f" m.status, m.summary, m.ai_status, m.t_count, m.translation != '' AS translated, m.topic, m.topic_set,"
           f" m.private, m.watch_label, m.watchers, u.name AS owner_name FROM mail_items m LEFT JOIN users u ON u.id = m.owner_id"
           f" WHERE {clause} AND m.status != 'merged'")
    if status in ("new", "done", "ignored", "none"):
        sql += " AND m.status = ?"
        params.append(status)
    if topic == "mine":
        sql += " AND m.owner_id = ?"
        params.append(user["id"])
    elif topic == "assigned":
        tops = user_topics(user) or ["-"]
        sql += f" AND (m.topic IN ({', '.join('?' * len(tops))}) OR m.watchers LIKE ?)"
        params += tops + [f"%,{user['id']},%"]
    elif topic in MAIL_TOPICS:
        sql += " AND m.topic = ?"
        params.append(topic)
    if q.strip():
        like = f"%{q.strip()}%"
        sql += (" AND m.thread_key IN (SELECT thread_key FROM mail_items WHERE subject LIKE ? OR from_name LIKE ?"
                " OR from_addr LIKE ? OR body LIKE ?)")
        params += [like] * 4
    with db() as c:
        rows = [dict(r) for r in c.execute(sql + " ORDER BY m.sent_at DESC LIMIT 300", params)]
        vc, vp = mail_visible(user)
        counts = {r[0]: r[1] for r in c.execute(f"SELECT m.status, COUNT(*) FROM mail_items m WHERE {vc} GROUP BY 1", vp)}
        rules = watch_rules(c)
        tcounts = {r[0]: r[1] for r in c.execute(f"SELECT m.topic, COUNT(*) FROM mail_items m WHERE {vc}"
                                                  " AND m.status = 'new' GROUP BY 1", vp)}
        for r in rows:        # 그 사이 등록된 입고예정과 다시 맞춰 봄 (자동 등록된 B/L 등)
            r["candidates"] = match_shipments(c, json.loads(r["candidates"] or "[]"), r["subject"])
    return {"items": rows, "counts": counts, "ai": ai_mail.enabled(), "topics": MAIL_TOPICS, "my_topics": user_topics(user),
            "share_all": mail_share_all(), "topic_people": topic_people(), "watch_rules": rules,
            "my_watch": [r["label"] for r in rules if user["name"].replace(" ", "") in
                         [n.strip().replace(" ", "") for n in r["users"].split(",")]],
            "topic_counts": tcounts}


def mail_item(c, mid: int, user: dict):
    clause, params = mail_visible(user)
    row = c.execute(f"SELECT * FROM mail_items m WHERE m.id = ? AND {clause}", (mid, *params)).fetchone()
    if not row:
        raise HTTPException(404, "메일을 찾을 수 없습니다.")
    return row


@app.get("/api/mailin/{mid}")
def mailin_get(mid: int, user: dict = Depends(current_user)):
    with db() as c:
        r = dict(mail_item(c, mid, user))
        o = c.execute("SELECT name FROM users WHERE id IS ?", (r["owner_id"],)).fetchone()
        r["owner_name"] = o["name"] if o else ""
        r["thread"] = [{"id": t["id"], "from_name": t["from_name"], "from_addr": t["from_addr"], "sent_at": t["sent_at"],
                        "subject": t["subject"], "body": t["body"]} for t in thread_rows(c, r["thread_key"])]
        r["candidates"] = match_shipments(c, json.loads(r["t_candidates"] or "[]"), r["subject"])
    return r


@app.put("/api/mailin/share")
def mailin_share(body: dict, _: dict = Depends(admin_user)):
    """모든 직원이 모든 메일 보기 켜기/끄기"""
    with db() as c:
        set_setting(c, "mail_share_all", "1" if body.get("all") else "0")
    return {"ok": True}


@app.patch("/api/mailin/{mid}")
def mailin_status(mid: int, body: dict, user: dict = Depends(current_user)):
    """상태(확인할 것/처리함/무시) — 같이 보는 사람 누구나. 업무 분류·🔒 공유 안 함 — 주인(업무 분류는 같은 업무 담당자도)."""
    st, topic, private = body.get("status"), body.get("topic"), body.get("private")
    if st is not None and st not in ("new", "done", "ignored"):
        raise HTTPException(400, "잘못된 상태입니다.")
    if topic is not None and topic not in MAIL_TOPICS:
        raise HTTPException(400, "잘못된 업무 분류입니다.")
    with db() as c:
        row = mail_item(c, mid, user)
        if row["status"] == "merged":
            raise HTTPException(400, "이 쓰레드에 새 메일이 와서 목록이 바뀌었습니다. 새로고침하세요.")
        if st is not None:
            c.execute("UPDATE mail_items SET status = ? WHERE id = ?", (st, mid))
        if topic is not None:
            c.execute("UPDATE mail_items SET topic = ?, topic_set = 1 WHERE id = ?", (topic, mid))
        if private is not None:
            mail_owner_check(row, user)
            c.execute("UPDATE mail_items SET private = ? WHERE id = ?", (1 if private else 0, mid))
    return {"ok": True}


@app.delete("/api/mailin/{mid}")
def mailin_delete(mid: int, user: dict = Depends(current_user)):
    """쓰레드 전체를 TeamHub 에서 지운다 (원래 메일함은 그대로)."""
    with db() as c:
        row = mail_item(c, mid, user)
        mail_owner_check(row, user)
        key = row["thread_key"]
        c.execute("DELETE FROM mail_items WHERE thread_key = ? AND owner_id IS (SELECT owner_id FROM mail_items WHERE id = ?)",
                  (key, mid))
    return {"ok": True}


@app.get("/api/push/key")
def push_key(user: dict = Depends(current_user)):
    with db() as c:
        n = c.execute("SELECT COUNT(*) FROM push_subs WHERE user_id = ?", (user["id"],)).fetchone()[0]
        return {"key": vapid_keys(c)["public"], "devices": n}


@app.post("/api/push/subscribe")
def push_subscribe(body: dict, user: dict = Depends(current_user), user_agent: str = Header(default="")):
    endpoint = str(body.get("endpoint", ""))
    keys = body.get("keys") or {}
    if not endpoint.startswith("https://") or not keys.get("p256dh") or not keys.get("auth"):
        raise HTTPException(400, "알림 구독 정보가 올바르지 않습니다.")
    with db() as c:
        c.execute("INSERT INTO push_subs (user_id, endpoint, p256dh, auth, ua, created_at) VALUES (?, ?, ?, ?, ?, ?)"
                  " ON CONFLICT(endpoint) DO UPDATE SET user_id = excluded.user_id, p256dh = excluded.p256dh,"
                  " auth = excluded.auth, ua = excluded.ua",
                  (user["id"], endpoint, keys["p256dh"], keys["auth"], user_agent[:200], now()))
    return {"ok": True}


@app.post("/api/push/unsubscribe")
def push_unsubscribe(body: dict, user: dict = Depends(current_user)):
    with db() as c:
        c.execute("DELETE FROM push_subs WHERE endpoint = ? AND user_id = ?", (str(body.get("endpoint", "")), user["id"]))
    return {"ok": True}


@app.post("/api/push/test")
def push_test(user: dict = Depends(current_user)):
    res = push_send(user["id"], {"title": "TeamHub", "body": f"{user['name']}님, 알림이 잘 옵니다 ✅", "url": "/",
                                 "tag": "test"})
    if not res:
        raise HTTPException(400, "이 계정에 알림을 켠 기기가 없습니다.")
    return {"sent": sum(1 for r in res if 200 <= r < 300), "total": len(res), "codes": res}


# ---------------------------------------------------------------- Frontend
@app.get("/sw.js")
def service_worker():
    return FileResponse(BASE_DIR / "static" / "sw.js", media_type="application/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(BASE_DIR / "static" / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/icon-{size}.png")
def icon(size: int):
    if size not in (180, 192, 512):
        raise HTTPException(404)
    return FileResponse(BASE_DIR / "static" / f"icon-{size}.png", media_type="image/png",
                        headers={"Cache-Control": "max-age=86400"})


# ---------------------------------------------------------------- 💳 입금: 거래명세서 → 월별 입금 예정, 은행 거래내역 → 실제 입금
BANK_COLS = {
    "date": ("거래일시", "거래일자", "거래일", "일자", "날짜", "거래날짜", "입금일", "거래시간"),
    "time": ("시간", "거래시각"),
    "in": ("입금액", "입금", "맡기신금액", "입금금액", "받은금액", "입금액(원)", "입금(원)", "들어온금액"),
    "out": ("출금액", "출금", "찾으신금액", "출금금액", "지급액", "출금액(원)", "출금(원)"),
    "name": ("입금자명", "입금자", "보낸분", "보낸사람", "의뢰인", "기재내용", "받는분/보낸분", "보낸분/받는분", "거래내용", "내용"),
    "memo": ("적요", "거래구분", "메모", "비고", "거래점", "취급점"),
    "balance": ("잔액", "거래후잔액", "잔고", "거래후잔고"),
}


def _bank_date(v) -> str:
    """'2026.10.01 14:22:11' / '2026-10-01' / '20261001' / 엑셀 날짜숫자 → 'YYYY-MM-DD HH:MM:SS'"""
    s = str(v or "").strip()
    m = re.match(r"^(\d{4})[.\-/년\s]*(\d{1,2})[.\-/월\s]*(\d{1,2})일?(?:\D+(\d{1,2}):(\d{2})(?::(\d{2}))?)?", s)
    if m:
        try:
            return datetime(int(m[1]), int(m[2]), int(m[3]), int(m[4] or 0), int(m[5] or 0),
                            int(m[6] or 0)).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            return ""
    m = re.match(r"^(20\d{2})(\d{2})(\d{2})(\d{2})?(\d{2})?(\d{2})?$", s)
    if m:
        try:
            return datetime(*[int(x or 0) for x in m.groups()]).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            return ""
    if re.match(r"^\d{5}(\.\d+)?$", s) and 30000 < float(s) < 60000:
        return (datetime(1899, 12, 30) + timedelta(days=float(s))).strftime("%Y-%m-%d %H:%M:%S")
    return ""


def _html_tables(data: bytes) -> list:
    """은행 '엑셀' 중 실제로는 HTML 표인 파일 → 행 목록"""
    from html.parser import HTMLParser
    for enc in ("utf-8", "cp949", "euc-kr"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = data.decode("utf-8", errors="ignore")

    class P(HTMLParser):
        def __init__(self):
            super().__init__()
            self.rows, self.row, self.cell, self.in_cell = [], None, "", False

        def handle_starttag(self, tag, attrs):
            if tag == "tr":
                self.row = []
            elif tag in ("td", "th"):
                self.in_cell, self.cell = True, ""
            elif tag == "br" and self.in_cell:
                self.cell += " "

        def handle_endtag(self, tag):
            if tag in ("td", "th") and self.row is not None:
                self.row.append(re.sub(r"\s+", " ", self.cell).strip())
                self.in_cell = False
            elif tag == "tr" and self.row is not None:
                self.rows.append(self.row)
                self.row = None

        def handle_data(self, d):
            if self.in_cell:
                self.cell += d
    p = P()
    p.feed(text)
    return p.rows


def bank_sheets(data: bytes, filename: str) -> list:
    """은행 거래내역 파일(xlsx / xls / HTML로 된 xls / csv) → [행 목록, …]"""
    name = (filename or "").lower()
    if data[:2] == b"PK":
        return [read_xlsx_values(data, n) for n in xlsx_sheet_names(data)]
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return list(read_xls_sheets(data).values())
    head = data[:2000].lower()
    if b"<table" in head or b"<html" in head or b"<tr" in data[:20000].lower():
        return [_html_tables(data)]
    if name.endswith((".csv", ".txt")) or b"," in head:
        import csv
        import io
        for enc in ("utf-8-sig", "cp949"):
            try:
                return [list(csv.reader(io.StringIO(data.decode(enc))))]
            except UnicodeDecodeError:
                continue
    raise HTTPException(400, "은행 거래내역 파일 형식을 알 수 없습니다 (엑셀·CSV).")


def parse_bank(data: bytes, filename: str) -> list:
    """머리글(거래일시·입금액·출금액·잔액·내용…)을 찾아 거래 줄만 읽는다."""
    out = []
    for rows in bank_sheets(data, filename):
        hi = None
        for i, r in enumerate(rows[:40]):
            h = [_inv_h(x) for x in r]
            if any(x in h for x in map(_inv_h, BANK_COLS["date"])) and any(x in h for x in map(_inv_h, BANK_COLS["in"])):
                hi = i
                break
        if hi is None:
            continue
        hdr = [_inv_h(x) for x in rows[hi]]
        col = {f: next((hdr.index(_inv_h(k)) for k in keys if _inv_h(k) in hdr), None) for f, keys in BANK_COLS.items()}
        account = ""
        for r in rows[:hi]:              # 머리글 위의 계좌번호
            m = re.search(r"\d{2,6}-\d{2,6}-\d{2,8}(?:-\d+)?", " ".join(map(str, r)))
            if m:
                account = m[0]
                break
        g = lambda r, f: (str(r[col[f]]).strip() if col.get(f) is not None and col[f] < len(r) else "")
        for r in rows[hi + 1:]:
            when = _bank_date(g(r, "date") + (" " + g(r, "time") if g(r, "time") and ":" not in g(r, "date") else ""))
            if not when:
                continue
            ain, aout = _numn(g(r, "in")) or 0, _numn(g(r, "out")) or 0
            if not ain and not aout:
                continue
            bal = _numn(g(r, "balance"))
            name, memo = g(r, "name"), g(r, "memo")
            if not name:
                name = memo
            out.append({"tx_at": when, "name": name[:100], "memo": memo[:100], "amount_in": ain, "amount_out": aout,
                        "balance": bal, "account": account,
                        "uniq": hashlib.sha1(f"{account}|{when}|{ain}|{aout}|{bal}|{name}".encode()).hexdigest()})
    seen = {}
    for r in out:   # 한 파일 안에 똑같은 줄이 여러 번(같은 날 같은 사람이 같은 금액 두 번 입금 등) → 둘째부터 번호를 붙여 따로 저장
        n = seen.get(r["uniq"], 0)
        seen[r["uniq"]] = n + 1
        if n:
            r["uniq"] = hashlib.sha1(f"{r['uniq']}|{n}".encode()).hexdigest()
    return out


@app.post("/api/bank/upload")
async def bank_upload(file: UploadFile = File(...), dry_run: bool = False, user: dict = Depends(upload_user),
                      x_file_name: str = Header(default="")):
    data = await file.read()
    filename = urllib.parse.unquote(x_file_name) if x_file_name else (file.filename or "")
    rows = parse_bank(data, filename)
    if not rows:
        raise HTTPException(400, "거래내역(거래일시·입금액 머리글)을 찾지 못했습니다. 은행에서 내려받은 거래내역 엑셀을 그대로 올려 주세요.")
    first, last = min(r["tx_at"] for r in rows), max(r["tx_at"] for r in rows)
    summary = {"rows": len(rows), "from": first[:10], "to": last[:10], "in_total": sum(r["amount_in"] for r in rows),
               "in_count": sum(1 for r in rows if r["amount_in"])}
    if dry_run:
        return summary
    added = 0
    with db() as c:
        # 겹치는 거래 빼기: ① 완전히 같은 줄(uniq) ② 같은 날·같은 금액·같은 잔액(잔액이 없으면 같은 입금자명)이 이미 있으면
        #   — 은행·파일 형식에 따라 시간이 빠지거나 계좌번호가 없어도 같은 거래로 봄 (같은 날 같은 금액이 여러 번이면 개수만큼은 넣음)
        norm = lambda n: re.sub(r"[\s()㈜주식회사]", "", n or "")
        key2 = lambda r: (r["tx_at"][:10], r["amount_in"], r["amount_out"],
                          r["balance"] if r["balance"] is not None else norm(r["name"]))
        groups = {}
        for r in rows:
            groups.setdefault(key2(r), []).append(r)
        for k, grp in groups.items():
            day, ain, aout, b = k
            if isinstance(b, (int, float)):
                have = c.execute("SELECT COUNT(*) FROM bank_tx WHERE substr(tx_at, 1, 10) = ? AND amount_in = ? AND amount_out = ?"
                                 " AND balance = ?", (day, ain, aout, b)).fetchone()[0]
            else:
                have = sum(1 for x in c.execute("SELECT name FROM bank_tx WHERE substr(tx_at, 1, 10) = ? AND amount_in = ?"
                                                " AND amount_out = ?", (day, ain, aout)) if norm(x["name"]) == b)
            for r in grp[have:]:
                added += c.execute("INSERT OR IGNORE INTO bank_tx (uniq, tx_at, name, memo, amount_in, amount_out, balance, account,"
                                   " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                   (r["uniq"], r["tx_at"], r["name"], r["memo"], r["amount_in"], r["amount_out"], r["balance"],
                                    r["account"], now())).rowcount
        set_setting(c, "bank_meta", json.dumps({"filename": filename, "uploaded_at": now(), "by": user["name"]},
                                               ensure_ascii=False))
    return {**summary, "added": added, "duplicates": len(rows) - added}


# 결제 조건: 'next_end' 익월 말 / 'this_end' 당월 말 / 'next2_end' 익익월 말 / 'days:N' 명세서일 + N일 / 'next:N' 익월 N일 / 'now' 즉시
PAY_TERMS = {"now": "즉시(선결제·현금)", "this_end": "당월 말", "next_end": "익월 말", "next2_end": "익익월 말"}


def parse_term(text: str) -> str:
    t = re.sub(r"\s", "", str(text or ""))
    if not t:
        return ""
    if re.search(r"익익월|2개월|60일|두달", t):
        return "next2_end"
    m = re.search(r"익월(\d{1,2})일", t)
    if m:
        return f"next:{int(m[1])}"
    if re.search(r"익월|다음달|30일|월말마감", t):
        return "next_end"
    if re.search(r"당월|이번달", t):
        return "this_end"
    m = re.search(r"(\d{1,3})일", t)
    if m:
        return f"days:{int(m[1])}"
    if re.search(r"선결제|선입금|현금|즉시|입금후|t/?t", t, re.I):
        return "now"
    return ""


def term_label(code: str) -> str:
    if code.startswith("days:"):
        return f"명세서일 + {code[5:]}일"
    if code.startswith("next:"):
        return f"익월 {code[5:]}일"
    return PAY_TERMS.get(code, code)


def due_date(d: str, code: str) -> str:
    base = date.fromisoformat(d[:10])
    month_end = lambda y, m: (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1))
    shift = lambda k: (base.year + (base.month - 1 + k) // 12, (base.month - 1 + k) % 12 + 1)
    if code == "now":
        r = base
    elif code == "this_end":
        r = month_end(base.year, base.month)
    elif code == "next2_end":
        r = month_end(*shift(2))
    elif code.startswith("days:"):
        r = base + timedelta(days=int(code[5:]))
    elif code.startswith("next:"):
        y, m = shift(1)
        r = date(y, m, min(int(code[5:]), month_end(y, m).day))
    else:
        r = month_end(*shift(1))
    return r.isoformat()


def bank_matcher(c, customers: list):
    """은행 입금자명 → 거래처. 직접 연결한 것 → 이름 키가 같음 → 한쪽이 다른 쪽 앞부분(은행은 이름을 잘라서 보냄)."""
    try:
        alias = json.loads(get_setting(c, "bank_alias", "{}") or "{}")
    except ValueError:
        alias = {}
    keys = {}
    for cu in customers:
        k = _company_key(cu)
        if k:
            keys.setdefault(k, cu)

    def fn(name: str):
        if name in alias:
            return alias[name] or None      # '' = 거래처 아님
        k = _company_key(re.sub(r"^\(?(주|유|합)\)?|\(?(주|유)\)?$", "", name or ""))
        if not k or len(k) < 2:
            return None
        if k in keys:
            return keys[k]
        cands = [cu for kk, cu in keys.items() if len(min(k, kk, key=len)) >= 3 and (kk.startswith(k) or k.startswith(kk))]
        return cands[0] if len(set(cands)) == 1 else None
    return fn, alias


@app.get("/api/collections")
def collections(year: int = 0, user: dict = Depends(current_user)):
    with db() as c:
        if not can_see_cost(c, user):
            raise HTTPException(403, "볼 수 있는 권한이 없습니다.")
        canon, is_ex = canon_fn(c), exclude_matcher(c)
        stm = [dict(r) for r in c.execute(
            "SELECT quote_date, customer_name, grand_total, payment_terms FROM quotes"
            " WHERE doc_type = 'statement' AND status != 'draft' ORDER BY quote_date")]
        try:
            terms_set = json.loads(get_setting(c, "pay_terms", "{}") or "{}")
        except ValueError:
            terms_set = {}
        txs = [dict(r) for r in c.execute("SELECT * FROM bank_tx WHERE amount_in > 0 ORDER BY tx_at")]
        meta = json.loads(get_setting(c, "bank_meta", "{}") or "{}")
        customers = sorted({canon(s["customer_name"]) for s in stm})
        match, alias = bank_matcher(c, customers)
    # 거래처별 결제 조건: 직접 정한 것 → 명세서에 적힌 결제 조건(가장 최근) → 익월 말
    from_doc = {}
    for s in stm:
        t = parse_term(s["payment_terms"])
        if t:
            from_doc[canon(s["customer_name"])] = t
    term = lambda cu: terms_set.get(cu) or from_doc.get(cu) or "next_end"
    today = date.today().isoformat()
    y = year or date.today().year
    yms = [f"{y}-{m:02d}" for m in range(1, 13)]
    month = {ym: {"sales": 0, "expected": 0, "received": 0, "other_in": 0} for ym in yms}
    cust = {}
    bank_from = txs[0]["tx_at"][:10] if txs else ""
    for s in stm:
        cu = canon(s["customer_name"])
        if is_ex(cu):
            continue
        amt = s["grand_total"] or 0
        due = due_date(s["quote_date"], term(cu))
        if s["quote_date"][:7] in month:
            month[s["quote_date"][:7]]["sales"] += amt
        if due[:7] in month:
            month[due[:7]]["expected"] += amt
        e = cust.setdefault(cu, {"name": cu, "term": term(cu), "term_set": cu in terms_set, "term_doc": from_doc.get(cu, ""),
                                 "expected_due": 0, "received": 0, "next_due": 0, "next_due_date": "",
                                 "oldest_unpaid": "", "last_paid": "", "dues": []})
        if bank_from and bank_from <= due <= today:
            e["expected_due"] += amt
            e["dues"].append((due, amt))
        elif due > today:
            e["next_due"] += amt
            e["next_due_date"] = min(e["next_due_date"] or due, due)
    unmatched = {}
    for t in txs:
        cu = match(t["name"])
        ym = t["tx_at"][:7]
        if cu and not is_ex(cu):
            if ym in month:
                month[ym]["received"] += t["amount_in"]
            e = cust.setdefault(cu, {"name": cu, "term": term(cu), "term_set": cu in terms_set, "term_doc": from_doc.get(cu, ""),
                                     "expected_due": 0, "received": 0, "next_due": 0, "next_due_date": "",
                                     "oldest_unpaid": "", "last_paid": "", "dues": []})
            if t["tx_at"][:10] <= today:
                e["received"] += t["amount_in"]
            e["last_paid"] = max(e["last_paid"], t["tx_at"][:10])
        else:
            if ym in month:
                month[ym]["other_in"] += t["amount_in"]
            if t["name"] not in alias:
                u = unmatched.setdefault(t["name"], {"name": t["name"], "count": 0, "amount": 0, "last": ""})
                u["count"] += 1
                u["amount"] += t["amount_in"]
                u["last"] = max(u["last"], t["tx_at"][:10])
    rows = []
    for e in cust.values():
        e["unpaid"] = round(e["expected_due"] - e["received"])
        if e["unpaid"] > 0:              # 가장 오래 안 들어온 예정일 (먼저 들어온 돈이 오래된 것부터 갚았다고 봄)
            paid = e["received"]
            for due, amt in sorted(e["dues"]):
                if paid >= amt:
                    paid -= amt
                    continue
                e["oldest_unpaid"] = due
                break
        e["late_days"] = (date.today() - date.fromisoformat(e["oldest_unpaid"])).days if e["oldest_unpaid"] else 0
        e["term_label"] = term_label(e["term"])
        e.pop("dues")
        if e["expected_due"] or e["received"] or e["next_due"]:
            rows.append(e)
    rows.sort(key=lambda e: (-(e["unpaid"] > 0), -e["late_days"], -e["unpaid"]))
    years = sorted({int(s["quote_date"][:4]) for s in stm if s["quote_date"][:4].isdigit()} |
                   {int(t["tx_at"][:4]) for t in txs} | {date.today().year})
    return {"year": y, "years": years, "months": [{"ym": ym, **month[ym]} for ym in yms], "customers": rows,
            "unmatched": sorted(unmatched.values(), key=lambda u: -u["amount"])[:60], "bank_from": bank_from,
            "bank_to": txs[-1]["tx_at"][:10] if txs else "", "bank_meta": meta, "terms": PAY_TERMS,
            "customer_names": customers, "today": today}


@app.put("/api/collections/term")
def put_pay_term(body: dict, _: dict = Depends(admin_user)):
    cu, code = str(body.get("customer", "")).strip(), str(body.get("term", "")).strip()
    if code and not (code in PAY_TERMS or re.match(r"^(days|next):\d{1,3}$", code)):
        raise HTTPException(400, "잘못된 결제 조건입니다.")
    with db() as c:
        terms = json.loads(get_setting(c, "pay_terms", "{}") or "{}")
        if code:
            terms[cu] = code
        else:
            terms.pop(cu, None)
        set_setting(c, "pay_terms", json.dumps(terms, ensure_ascii=False))
    return {"ok": True}


@app.put("/api/bank/alias")
def put_bank_alias(body: dict, _: dict = Depends(admin_user)):
    """은행 입금자명 → 거래처 직접 연결 (customer 가 '' 이면 '거래처 입금 아님', remove 면 연결 해제)"""
    name = str(body.get("name", "")).strip()
    with db() as c:
        alias = json.loads(get_setting(c, "bank_alias", "{}") or "{}")
        if body.get("remove"):
            alias.pop(name, None)
        else:
            alias[name] = str(body.get("customer", "")).strip()
        set_setting(c, "bank_alias", json.dumps(alias, ensure_ascii=False))
    return {"ok": True}


@app.get("/")
def index():
    # 업데이트 후 브라우저가 예전 화면을 쓰지 않도록 항상 새로 받게 한다
    return FileResponse(BASE_DIR / "static" / "index.html", headers={"Cache-Control": "no-cache"})


init_db()

# ---------------------------------------------------------------- 🤖 이카운트 판매현황 자동 받기 (브라우저 자동 조작)
ECWEB_DIR = Path(os.getenv("TEAMHUB_ECWEB_DIR", str(Path(DB_PATH).parent / "ecount_web")))
ECWEB_LOCK = threading.Lock()
ECWEB_DEFAULT = {"on": False, "time": "07:30", "login_url": "https://loginab.ecount.com/", "com_code": "", "user_id": "",
                 "menu_hash": ""}


def ecweb_cfg(c) -> dict:
    try:
        cfg = {**ECWEB_DEFAULT, **(json.loads(get_setting(c, "ecweb", "{}")) or {})}
    except ValueError:
        cfg = dict(ECWEB_DEFAULT)
    cfg["password"] = os.getenv("TEAMHUB_ECOUNT_WEB_PW") or get_setting(c, "ecweb_pw", "")
    return cfg


def ecweb_runs(c) -> list:
    try:
        return json.loads(get_setting(c, "ecweb_runs", "[]")) or []
    except ValueError:
        return []


def ecweb_run(by: str = "자동"):
    """판매현황 엑셀을 받아 거래명세서로 가져옴 (이미 있는 전표는 건너뛰고 빈 창고·통관만 채움)."""
    import ecount_web
    if not ECWEB_LOCK.acquire(blocking=False):
        return
    rid = datetime.now().strftime("%Y%m%d-%H%M%S")
    run = {"id": rid, "at": now(), "by": by, "ok": False, "steps": [], "message": "실행 중…"}
    out = ECWEB_DIR / rid

    def save():
        with db() as c:
            runs = [r for r in ecweb_runs(c) if r["id"] != rid]
            set_setting(c, "ecweb_runs", json.dumps(([run] + runs)[:15], ensure_ascii=False))
    try:
        save()
        with db() as c:
            cfg = ecweb_cfg(c)
            admin = c.execute("SELECT id FROM users WHERE role = 'admin' AND active = 1 ORDER BY id LIMIT 1").fetchone()
        log = lambda step, msg, shot: (run["steps"].append({"step": step, "msg": msg, "shot": shot or ""}), save())
        path = ecount_web.run(cfg, out, log)
        r = import_docs_data(path.name, path.read_bytes(), "statement", False,
                             {"id": admin["id"] if admin else 1, "name": "이카운트 자동", "role": "admin"})
        run.update(ok=True, file=path.name, period=r.get("period") or [], created=r["created"], skipped=r["skipped"],
                   wh_filled=r.get("wh_filled", 0),
                   message=f"새 거래명세서 {r['created']}건 · 이미 있음 {r['skipped']}건"
                           + (f" · 창고(회사) 채움 {r['wh_filled']}건" if r.get("wh_filled") else ""))
    except Exception as e:
        msg = e.detail if isinstance(e, HTTPException) else str(e)
        run.update(ok=False, message=str(msg)[:300])
        with db() as c:
            for u in c.execute("SELECT id FROM users WHERE role = 'admin' AND active = 1"):
                notify(c, u["id"], f"⚠ 이카운트 판매현황 자동 받기 실패: {str(msg)[:120]} (관리자 → 🤖 이카운트 자동 받기에서 화면 확인)")
    finally:
        save()
        ECWEB_LOCK.release()
        try:   # 오래된 실행 기록 화면 지우기 (15회분만 남김)
            import shutil
            dirs = sorted(d for d in ECWEB_DIR.iterdir() if d.is_dir())
            for d in dirs[:-15]:
                shutil.rmtree(d, ignore_errors=True)
        except Exception:
            pass


def ecweb_loop():
    """매일 정한 시각(서버 기준 한국 시간)에 한 번."""
    while True:
        time.sleep(60)
        try:
            with db() as c:
                cfg = ecweb_cfg(c)
                last = get_setting(c, "ecweb_last_day", "")
            today = datetime.now().strftime("%Y-%m-%d")
            if cfg.get("on") and last != today and datetime.now().strftime("%H:%M") >= (cfg.get("time") or "07:30"):
                with db() as c:
                    set_setting(c, "ecweb_last_day", today)
                ecweb_run("자동")
        except Exception:
            pass


@app.get("/api/ecount-web")
def ecweb_get(_: dict = Depends(admin_user)):
    with db() as c:
        cfg = ecweb_cfg(c)
        runs = ecweb_runs(c)
    pw_env = bool(os.getenv("TEAMHUB_ECOUNT_WEB_PW"))
    cfg.pop("password")
    try:
        import playwright  # noqa: F401
        # 서버에선 update.sh 가 브라우저를 뒤에서 설치하고 다 되면 .ok 를 남김
        ready = not Path("/opt/teamhub/venv").exists() or Path("/opt/teamhub/pw-browsers/.ok").exists() \
            or bool(os.getenv("TEAMHUB_CHROMIUM"))
    except ImportError:
        ready = False
    with db() as c:
        has_pw = pw_env or bool(get_setting(c, "ecweb_pw", ""))
    return {"cfg": cfg, "has_pw": has_pw, "pw_env": pw_env, "runs": runs, "running": ECWEB_LOCK.locked(), "ready": ready}


@app.put("/api/ecount-web")
def ecweb_put(body: dict, _: dict = Depends(admin_user)):
    with db() as c:
        cfg = ecweb_cfg(c)
        cfg.pop("password")
        for k in ECWEB_DEFAULT:
            if k in body:
                cfg[k] = bool(body[k]) if k == "on" else str(body[k] or "").strip()
        if not re.match(r"^\d{2}:\d{2}$", cfg["time"]):
            raise HTTPException(400, "시각은 07:30 처럼 넣어 주세요.")
        set_setting(c, "ecweb", json.dumps(cfg, ensure_ascii=False))
        if body.get("password"):
            set_setting(c, "ecweb_pw", str(body["password"]))
    return {"ok": True}


@app.post("/api/ecount-web/run")
def ecweb_run_now(user: dict = Depends(admin_user)):
    if ECWEB_LOCK.locked():
        return {"ok": True, "running": True}
    threading.Thread(target=ecweb_run, args=(user["name"],), daemon=True).start()
    return {"ok": True}


@app.get("/api/ecount-web/shot/{rid}/{name}")
def ecweb_shot(rid: str, name: str, _: dict = Depends(admin_user)):
    if not re.match(r"^[\d\-]+$", rid) or not re.match(r"^[\w.\-]+\.(png|html)$", name):
        raise HTTPException(404, "없습니다.")
    f = ECWEB_DIR / rid / name
    if not f.exists():
        raise HTTPException(404, "없습니다.")
    return Response(content=f.read_bytes(), media_type="image/png" if name.endswith(".png") else "text/plain; charset=utf-8")


# ---------------------------------------------------------------- 🧾 매출관리대장(수금 내역) 채우기
#   월 시트(작성일자·사업자번호·거래처·품목·공급가액·부가세)에 TeamHub 거래명세서(이알씨 창고) 월 매출을 거래처마다 한 줄로.
#   이미 그 달에 그 거래처 줄이 있으면 금액이 같으면 그대로, 다르면 안 고치고 '확인' 표시. 임대료 줄·입금 칸은 안 건드림.
#   빈 줄이 모자라면 Total 위에 줄을 더하고, '2026년도' 시트의 그 달 합계 범위·새 거래처 줄도 같이 맞춤.
SALES_TPL = Path(os.getenv("TEAMHUB_LEDGER_TPL_DIR", str(Path(DB_PATH).parent / "ledger_tpl"))) / "sales_ledger.xlsx"
_REF_RE = re.compile(r"(?<![A-Za-z0-9_$!'\.])(\$?)([A-Z]{1,3})(\$?)(\d+)(?::(\$?)([A-Z]{1,3})(\$?)(\d+))?(?![\d(A-Za-z_])")


def _shift_formula(f: str, at: int, k: int) -> str:
    """at 행에 k 줄을 끼워 넣은 뒤 이 시트 안 참조 고치기: at 이상 행은 +k, 여러 행 범위가 at-1 에서 끝나면 늘림 (SUM(F4:F23) → F4:F25).
    다른 시트 참조('10월'!…)·따옴표 안 글자는 그대로."""
    if not isinstance(f, str) or not f.startswith("="):
        return f
    parts = re.split(r'("[^"]*")', f)

    def fix(m):
        d1, c1, d2, r1, e1, c2, e2, r2 = m.groups()
        r1 = int(r1)
        if r2 is None:
            return f"{d1}{c1}{d2}{r1 + k if r1 >= at else r1}"
        r2 = int(r2)
        n1 = r1 + k if r1 >= at else r1
        n2 = r2 + k if r2 >= at or (r2 == at - 1 and r1 < r2) else r2
        return f"{d1}{c1}{d2}{n1}:{e1}{c2}{e2}{n2}"
    return "".join(p if p.startswith('"') else _REF_RE.sub(fix, p) for p in parts)


def _insert_rows(ws, at: int, k: int):
    """at 행 앞에 k 줄 (아래 줄 수식도 맞추고, 새 줄은 바로 위 데이터 줄의 서식·수식을 옮겨 씀)."""
    from openpyxl.formula.translate import Translator
    from copy import copy
    src = at - 1
    ws.insert_rows(at, k)
    for row in ws.iter_rows():
        for cell in row:
            if isinstance(cell.value, str) and cell.value.startswith("="):
                cell.value = _shift_formula(cell.value, at, k)
    for r in range(at, at + k):
        ws.row_dimensions[r].height = ws.row_dimensions[src].height
        for col in range(1, ws.max_column + 1):
            s, t = ws.cell(row=src, column=col), ws.cell(row=r, column=col)
            if s.has_style:
                t._style = copy(s._style)
            v = s.value
            if isinstance(v, str) and v.startswith("="):
                try:
                    t.value = Translator(v, origin=s.coordinate).translate_formula(t.coordinate)
                except Exception:
                    t.value = None


def _biz(v) -> str:
    d = re.sub(r"\D", "", str(v or ""))
    return f"{d[:3]}-{d[3:5]}-{d[5:]}" if len(d) == 10 else ""


_KO_LETTER = dict(zip("abcdefghijklmnopqrstuvwxyz", "에이 비 씨 디 이 에프 지 에이치 아이 제이 케이 엘 엠 엔 오 피 큐 알 에스 티 유 브이 더블유 엑스 와이 제트".split()))


def _ko_key(name) -> str:
    """거래처 이름 비교용: (주)·주식회사·띄어쓰기 빼고, 영문 약자는 한글 읽기로 (F&S → 에프앤에스, KPC → 케이피씨)."""
    s = re.sub(r"\(주\)|㈜|주식회사|\(유\)|유한회사|\(합\)", "", str(name or ""))
    s = s.replace("&", "앤").replace("＆", "앤")
    s = re.sub(r"(?<![A-Za-z])[A-Z]{1,4}(?![A-Za-z])", lambda m: "".join(_KO_LETTER[ch] for ch in m.group(0).lower()), s)
    return re.sub(r"[^0-9a-z가-힣]", "", s.lower())


def sales_ledger_rows(c, ym: str) -> list:
    """그 달 이알씨 거래명세서(작성중 제외)를 거래처마다 한 줄로: 사업자번호·거래처·작성일자(그 달 마지막 명세서 날짜)·품목·공급가액·부가세."""
    comp = stmt_company(c)
    biz_by_name, biz_by_cd = {}, {}
    for r in c.execute("SELECT code, name, biz_no FROM ecount_customers"):
        b = _biz(r["biz_no"]) or _biz(r["code"])
        if b:
            biz_by_name[_norm_company(r["name"])] = b
            biz_by_cd[r["code"]] = b
    groups = {}
    for r in c.execute(
            "SELECT q.id, q.quote_date, q.customer_name, q.cust_cd, q.customer_biz_no, q.ecount_wh, qi.name, qi.supply, qi.vat, qi.wh"
            " FROM quote_items qi JOIN quotes q ON q.id = qi.quote_id WHERE q.doc_type = 'statement' AND q.status != 'draft'"
            " AND substr(q.quote_date, 1, 7) = ? AND qi.name != '' ORDER BY q.quote_date, q.id, qi.seq", (ym,)):
        if comp(r["wh"], r["ecount_wh"]) != "이알씨":
            continue
        b = (_biz(r["customer_biz_no"]) or biz_by_cd.get(r["cust_cd"] or "") or _biz(r["cust_cd"])   # 이카운트 거래처 코드가 사업자번호인 경우도
             or biz_by_name.get(_norm_company(r["customer_name"]), ""))
        key = b or _norm_company(r["customer_name"])
        g = groups.setdefault(key, {"biz": b, "name": r["customer_name"], "date": "", "items": [], "supply": 0, "vat": 0, "docs": set()})
        g["date"] = max(g["date"], r["quote_date"])
        g["supply"] += r["supply"] or 0
        g["vat"] += r["vat"] or 0
        g["docs"].add(r["id"])
        if r["name"] not in g["items"]:
            g["items"].append(r["name"])
    out = []
    for g in groups.values():
        if not round(g["supply"]):
            continue
        n = len(g["items"])
        out.append({"biz": g["biz"], "name": g["name"], "date": g["date"], "supply": round(g["supply"]), "vat": round(g["vat"]),
                    "item": g["items"][0] + (f" 외 {n - 1}종" if n > 1 else ""), "docs": len(g["docs"])})
    out.sort(key=lambda x: (x["date"], x["name"]))
    return out


def _month_sheet(wb, ym: str):
    mm = f"{int(ym[5:7]):02d}월"
    return next((wb[n] for n in wb.sheetnames if n.startswith(mm)), None)


def _sheet_bounds(ws, key="Total") -> tuple:
    hdr = next((r for r in range(1, 15) if str(ws.cell(row=r, column=1).value or "").strip() == "NO"), 3)
    total = next((r for r in range(hdr + 1, ws.max_row + 1) if str(ws.cell(row=r, column=1).value or "").strip() == key), None)
    return hdr, total


def sales_ledger_fill(data: bytes, by_month: dict) -> tuple:
    import difflib
    import io
    import openpyxl
    from openpyxl.formula.translate import Translator
    wb = openpyxl.load_workbook(io.BytesIO(data))
    year = next((wb[n] for n in wb.sheetnames if re.search(r"\d{4}년", n)), None)
    # 대장에서 배우기: 사업자번호 → 거래처 이름(최근 월 시트 표기), 이름 → 사업자번호
    name_of, biz_of, seen_cnt, orig = {}, {}, {}, []   # orig: (대장에 적힌 이름 그대로, 사업자번호)
    for n in wb.sheetnames:
        ws = wb[n]
        if ws is year:
            for r in range(1, ws.max_row + 1):
                b = _biz(ws.cell(row=r, column=2).value)
                if b and ws.cell(row=r, column=3).value:
                    biz_of.setdefault(_norm_company(ws.cell(row=r, column=3).value), b)
                    orig.append((str(ws.cell(row=r, column=3).value), b))
            continue
        if not re.match(r"^\d{2}월", n):
            continue
        hdr, total = _sheet_bounds(ws)
        for r in range(hdr + 1, total or ws.max_row + 1):
            b, nm = _biz(ws.cell(row=r, column=3).value), ws.cell(row=r, column=4).value
            if b and nm and "임대료" not in str(ws.cell(row=r, column=5).value or ""):
                name_of[b] = str(nm)
                biz_of[_norm_company(nm)] = b
                seen_cnt[b] = seen_cnt.get(b, 0) + 1
                orig.append((str(nm), b))

    def find_biz(name):
        """대장의 거래처 이름으로 사업자번호 찾기: (주)위웰F&S = 위웰에프앤에스(주), (주)한빛향료 = 한빛향료 제1공장(주),
        서울향료(주) 2공장 = 서울향료(주) 인천제2공장 (숫자가 둘 다 있으면 같아야)."""
        k = _norm_company(name)
        if k in biz_of:
            return biz_of[k]
        kk = _ko_key(name)
        if len(kk) < 2:
            return ""
        cands = {(_ko_key(n2), b) for n2, b in orig}
        dk = re.findall(r"\d+", kk)
        num_ok = lambda k2: not dk or re.findall(r"\d+", k2) == dk   # '2공장'이면 대장에도 2가 있어야 (서울향료 1·2공장·진천은 다른 거래처)
        same = {b for k2, b in cands if k2 == kk}
        if len(same) == 1:
            return same.pop()
        # 한쪽 이름이 다른 쪽에 들어 있으면 (한빛향료 ⊂ 한빛향료제1공장) — 사업자번호가 여러 개면(서울향료 → 1·2공장·진천) 고르지 않음
        inside = {b for k2, b in cands if num_ok(k2) and len(k2) >= 2 and (kk in k2 or k2 in kk)}
        if inside:
            return inside.pop() if len(inside) == 1 else ""
        scored = sorted(((difflib.SequenceMatcher(None, kk, k2).ratio(), b) for k2, b in cands if num_ok(k2)), reverse=True)
        best = scored[0] if scored else (0, "")
        if any(sc >= best[0] - 0.05 and b != best[1] for sc, b in scored[1:]):   # 비슷한 후보가 둘 이상이면 고르지 않음
            return ""
        return best[1] if best[0] >= 0.75 else ""

    res = {}
    for ym, rows in by_month.items():
        ws = _month_sheet(wb, ym)
        if ws is None:
            res[ym] = {"sheet": "", "added": 0, "same": 0, "diff": 0, "error": f"{int(ym[5:7]):02d}월 시트가 없습니다."}
            for x in rows:
                x["status"] = "시트 없음"
            continue
        hdr, total = _sheet_bounds(ws)
        if not total:
            res[ym] = {"sheet": ws.title, "added": 0, "same": 0, "diff": 0, "error": "Total 줄을 찾지 못했습니다."}
            continue
        have = {}
        for r in range(hdr + 1, total):
            if "임대료" in str(ws.cell(row=r, column=5).value or ""):
                continue
            b = _biz(ws.cell(row=r, column=3).value) or find_biz(ws.cell(row=r, column=4).value or "")
            nm = ws.cell(row=r, column=4).value
            if b or nm:
                e = have.setdefault(b or _norm_company(nm), {"sum": 0, "rows": []})
                e["sum"] += float(ws.cell(row=r, column=6).value or 0) if isinstance(ws.cell(row=r, column=6).value, (int, float)) else 0
                e["rows"].append(r)
        todo = []
        for x in rows:
            x["biz"] = x["biz"] or find_biz(x["name"])
            x["ledger_name"] = name_of.get(x["biz"]) or x["name"]
            e = have.get(x["biz"] or _norm_company(x["name"]))
            if e:
                if abs(e["sum"] - x["supply"]) <= 10:
                    x["status"] = "그대로 (같은 금액)"
                else:
                    x["status"] = f"금액 다름 — 대장 {int(e['sum']):,} / 팀허브 {x['supply']:,}, 확인"
                continue
            todo.append(x)
        free = [r for r in range(hdr + 1, total) if not any(ws.cell(row=r, column=k).value for k in (2, 3, 4, 5, 6))]
        if len(todo) > len(free):   # 빈 줄이 모자라면 Total 위에 더함 + 연도 시트의 그 달 범위도 늘림
            k = len(todo) - len(free)
            _insert_rows(ws, total, k)
            free += list(range(total, total + k))
            if year is not None:
                pat = re.compile(r"('" + re.escape(ws.title) + r"'!\$?[A-Z]{1,3}\$?\d+:\$?[A-Z]{1,3}\$?)(\d+)")
                for row in year.iter_rows():
                    for cell in row:
                        if isinstance(cell.value, str) and ws.title in cell.value:
                            cell.value = pat.sub(lambda m: m.group(1) + str(int(m.group(2)) + k if int(m.group(2)) == total - 1 else m.group(2)),
                                                 cell.value)
            total += k
        for x in todo:
            r = free.pop(0)
            for col, v in ((2, x["date"]), (3, x["biz"] or None), (4, x["ledger_name"]), (5, x["item"]), (6, x["supply"]), (7, x["vat"])):
                ws.cell(row=r, column=col).value = v
            if not ws.cell(row=r, column=8).value:
                ws.cell(row=r, column=8).value = f"=SUM(F{r}:G{r})"
            if not ws.cell(row=r, column=12).value:
                ws.cell(row=r, column=12).value = f"=H{r}-K{r}"
            if not ws.cell(row=r, column=1).value:
                ws.cell(row=r, column=1).value = f"=ROW()-{hdr}"
            x["status"] = "새로" + ("" if x["biz"] else " — 사업자번호 없음 (연도 합계에 안 잡힘), 확인")
        res[ym] = {"sheet": ws.title, "added": len(todo), "same": sum(1 for x in rows if x["status"].startswith("그대로")),
                   "diff": sum(1 for x in rows if x["status"].startswith("금액 다름"))}
    # 연도 시트에 없는 거래처(사업자번호)는 줄을 더함 — 위 거래처 줄 수식을 그대로 옮겨서
    if year is not None:
        _, ytotal = _sheet_bounds(year)
        if ytotal:
            listed = {_biz(year.cell(row=r, column=2).value) for r in range(1, ytotal)}
            new = []
            for rows in by_month.values():
                for x in rows:
                    if x["biz"] and x["biz"] not in listed and x["biz"] not in [n[0] for n in new]:
                        new.append((x["biz"], x["ledger_name"]))
            proto = next((r for r in range(ytotal - 1, 0, -1) if _biz(year.cell(row=r, column=2).value)
                          and "임대료" not in str(year.cell(row=r, column=3).value or "")), None)
            if new and proto:
                _insert_rows(year, ytotal, len(new))
                for i, (b, nm) in enumerate(new):
                    r = ytotal + i
                    for col in range(1, year.max_column + 1):   # 수식은 '임대료' 아닌 거래처 줄에서
                        v = year.cell(row=proto, column=col).value
                        if isinstance(v, str) and v.startswith("="):
                            year.cell(row=r, column=col).value = Translator(v, origin=year.cell(row=proto, column=col).coordinate) \
                                .translate_formula(year.cell(row=r, column=col).coordinate)
                    year.cell(row=r, column=2).value = b
                    year.cell(row=r, column=3).value = nm
                for rv in res.values():
                    rv["year_added"] = len(new)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue(), res


@app.post("/api/sales-ledger/template")
async def sales_ledger_template(file: UploadFile = File(...), user: dict = Depends(upload_user), x_file_name: str = Header(default="")):
    """매출관리대장 엑셀(양식) — 관리자가 올리거나 사무실 PC 자동 업로드가 폴더의 최신 파일을 올림."""
    import hashlib
    data = await file.read()
    name = (urllib.parse.unquote(x_file_name) if x_file_name else (file.filename or "")).replace("\\", "/").split("/")[-1]
    if not name.lower().endswith((".xlsx", ".xlsm")):
        raise HTTPException(400, "매출관리대장 엑셀(.xlsx)을 올려 주세요.")
    SALES_TPL.parent.mkdir(parents=True, exist_ok=True)
    SALES_TPL.write_bytes(data)
    with db() as c:
        set_setting(c, "sales_tpl_meta", json.dumps({"filename": name, "uploaded_at": now(), "by": user["name"],
                                                    "sha": hashlib.sha256(data).hexdigest()}, ensure_ascii=False))
    return {"ok": True}


@app.get("/api/sales-ledger")
def sales_ledger(month: str = "", month_to: str = "", download: bool = False, user: dict = Depends(current_user)):
    """그 기간 매출관리대장에 들어갈 줄 미리보기 / 채운 엑셀 받기."""
    months = _imp_months(month, month_to)
    with db() as c:
        if not can_see_cost(c, user):
            raise HTTPException(403, "이익 분석은 관리자만 볼 수 있습니다.")
        by_month = {ym: sales_ledger_rows(c, ym) for ym in months}
        meta = json.loads(get_setting(c, "sales_tpl_meta", "{}") or "{}")
    if not download:
        res = {"months": months, "by_month": by_month, "template": SALES_TPL.exists(), "meta": meta}
        if SALES_TPL.exists():
            _, res["result"] = sales_ledger_fill(SALES_TPL.read_bytes(), by_month)
        return res
    if not SALES_TPL.exists():
        raise HTTPException(400, "매출관리대장 엑셀(양식)을 먼저 올려 주세요.")
    out, _ = sales_ledger_fill(SALES_TPL.read_bytes(), by_month)
    tag = months[0] if len(months) == 1 else f"{months[0]}~{months[-1][5:]}"
    name = (meta.get("filename") or "매출관리대장.xlsx").rsplit(".", 1)[0] + f"_{tag}.xlsx"
    return Response(content=out, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": "attachment; filename*=UTF-8''" + urllib.parse.quote(name)})


def sales_auto_run(by: str = "자동") -> dict:
    """매출관리대장: 수입관리대장 매일 자동 설정(시각·최근 몇 달·원본/따로)을 같이 씀."""
    if not SALES_TPL.exists():
        return {"ok": False, "message": "매출관리대장 양식이 아직 없습니다."}
    with db() as c:
        cfg = imp_auto_cfg(c)
        y, m = datetime.now().year, datetime.now().month
        months = []
        for _ in range(max(1, min(int(cfg.get("months") or 3), 12))):
            months.insert(0, f"{y}-{m:02d}")
            y, m = (y - 1, 12) if m == 1 else (y, m - 1)
        by_month = {ym: sales_ledger_rows(c, ym) for ym in months}
        meta = json.loads(get_setting(c, "sales_tpl_meta", "{}") or "{}")
    out, res = sales_ledger_fill(SALES_TPL.read_bytes(), by_month)
    orig = re.sub(r"[\\/]", "_", meta.get("filename") or "매출관리대장.xlsx")
    overwrite = cfg.get("mode", "overwrite") == "overwrite" and orig.lower().endswith(".xlsx")
    name = orig if overwrite else orig.rsplit(".", 1)[0] + "_팀허브채움.xlsx"
    added = sum(r.get("added", 0) for r in res.values())
    info = {"at": now(), "by": by, "file": name, "months": months, "added": added,
            "diff": sum(r.get("diff", 0) for r in res.values())}
    if overwrite and not added:
        info["skipped"] = "더할 내용 없음"
    else:
        with db() as c:
            cost_outbox_add(c, "이알씨", name, out, dest="sales", base_sha=meta.get("sha", "") if overwrite else "")
    with db() as c:
        set_setting(c, "sales_auto_last", json.dumps(info, ensure_ascii=False))
    return {"ok": True, **info}


@app.get("/api/sales-ledger/auto")
def sales_auto_get(user: dict = Depends(admin_user)):
    with db() as c:
        return {"cfg": imp_auto_cfg(c), "last": json.loads(get_setting(c, "sales_auto_last", "{}") or "{}"),
                "path": get_setting(c, "sales_path", "")}


@app.post("/api/sales-ledger/auto/run")
def sales_auto_now(user: dict = Depends(admin_user)):
    r = sales_auto_run(user["name"])
    if not r["ok"]:
        raise HTTPException(400, r["message"])
    return r


# ---- 🖼 PDF → 그림: PDF 쪽마다 JPG/PNG 로 (여러 쪽이면 ZIP, 또는 한 장으로 이어 붙이기)
def _parse_pages(spec: str, n: int) -> list:
    """'1-3,5' → [0,1,2,4] (빈칸이면 전부)."""
    spec = (spec or "").replace(" ", "")
    if not spec:
        return list(range(n))
    out = []
    for part in spec.split(","):
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if not m:
            raise HTTPException(400, f"쪽 번호를 알 수 없습니다: {part} (예: 1-3,5)")
        a, b = int(m[1]), int(m[2] or m[1])
        out += [i - 1 for i in range(min(a, b), max(a, b) + 1) if 1 <= i <= n]
    if not out:
        raise HTTPException(400, f"이 PDF는 {n}쪽입니다.")
    return list(dict.fromkeys(out))


def pdf_to_images(data: bytes, fmt: str = "jpg", dpi: int = 150, mode: str = "pages", pages: str = "",
                  mask: bool = False, split: bool = False) -> list:
    """[(파일 이름 꼬리, 바이트, 정해진 이름 또는 None)] — mode 'one' 이면 모든 쪽을 세로로 이어 붙인 한 장.
    mask=True 면 수입신고필증·수입신고확인증의 값(금액·번호·중량 등)을 지운 그림을 만든다.
    split=True 면 필증은 품목별로 나누고(품목이 여럿이면 빈 갑지 한 장 더), 이름을 '수입신고필증_제품명 (식향)'·
    '수입신고확인증_제품명' 으로 붙인다."""
    import io
    import pypdfium2 as pdfium
    from PIL import Image
    import pdf_mask
    try:
        pdf = pdfium.PdfDocument(data)
    except Exception:
        raise HTTPException(400, "PDF를 열지 못했습니다 (암호가 걸렸거나 깨진 파일일 수 있음).")
    dpi = max(72, min(int(dpi or 150), 400))
    try:
        idx = _parse_pages(pages, len(pdf))
        if len(idx) > 300:
            raise HTTPException(400, "한 번에 300쪽까지 바꿀 수 있습니다.")
        kind = ""
        if mask or split:
            txt = ""
            for i in range(min(len(pdf), 3)):
                tp = pdf[i].get_textpage()
                txt += tp.get_text_range()
                tp.close()
            kind = pdf_mask.doc_kind(txt)
            if not kind:                  # 필증·확인증이 아니면 가리지 않고 그대로 바꿈 (값 가리기가 기본이라)
                mask = False
        plan = None                       # [(이름, 쪽, 지울 범위)]
        if split and kind == "decl":
            plan = pdf_mask.split_plan(pdf, idx)
        elif split and kind == "conf":
            nm = "수입신고확인증_" + pdf_mask.safe_name(pdf_mask.conf_name(pdf[idx[0]]) or "제품")
            plan = [(nm if len(idx) == 1 else f"{nm}_{i + 1}", i, []) for i in idx]
        if plan is None:
            imgs = [(pdf_mask.render_masked(pdf[i], dpi / 72, kind) if kind and mask
                     else pdf[i].render(scale=dpi / 72).to_pil()) for i in idx]
        else:
            imgs = []
            for nm, i, spans in plan:     # 쪽을 고쳐 그리므로 매번 새로 열기
                d = pdfium.PdfDocument(data)
                try:
                    imgs.append(pdf_mask.render_masked(d[i], dpi / 72, kind, mask, spans))
                finally:
                    d.close()
    finally:
        pdf.close()

    def enc(im):
        b = io.BytesIO()
        if fmt == "png":
            im.save(b, "PNG", optimize=True)
        elif fmt == "pdf":
            im.convert("RGB").save(b, "PDF", resolution=dpi)
        else:
            im.convert("RGB").save(b, "JPEG", quality=90, optimize=True)
        return b.getvalue()

    res = _PdfOut()
    res.masked = bool(kind and mask)
    res.extend(_pdf_out(plan, imgs, idx, fmt, mode, dpi, enc))
    return res


class _PdfOut(list):
    masked = False


def _pdf_out(plan, imgs, idx, fmt, mode, dpi, enc):
    import io
    from PIL import Image
    if plan is not None:                  # 이름 붙인 파일들 (그림 PDF 도 품목마다 한 파일)
        return [("", enc(im), nm) for (nm, _, _), im in zip(plan, imgs)]
    if fmt == "pdf":                       # 그림으로 만든 PDF (쪽마다 그림 한 장 — 어떤 뷰어에서도 똑같이 보이고 글자를 못 고침)
        b = io.BytesIO()
        rgb = [im.convert("RGB") for im in imgs]
        rgb[0].save(b, "PDF", save_all=True, append_images=rgb[1:], resolution=dpi)
        return [("", b.getvalue(), None)]
    if mode == "one" and len(imgs) > 1:
        w = max(im.width for im in imgs)
        total = sum(im.height for im in imgs) + 20 * (len(imgs) - 1)
        k = min(1.0, 60000 / total)            # 너무 길면 줄여서 (그림 프로그램이 열 수 있게)
        if k < 1:
            imgs = [im.resize((max(1, int(im.width * k)), max(1, int(im.height * k)))) for im in imgs]
            w = max(im.width for im in imgs)
        gap = int(20 * k)
        sheet = Image.new("RGB", (w, sum(im.height for im in imgs) + gap * (len(imgs) - 1)), "white")
        y = 0
        for im in imgs:
            sheet.paste(im.convert("RGB"), ((w - im.width) // 2, y))
            y += im.height + gap
        return [("", enc(sheet), None)]
    return [(f"_{i + 1}" if len(imgs) > 1 else "", enc(im), None) for i, im in zip(idx, imgs)]


@app.post("/api/tools/pdf-to-image")
async def tool_pdf_to_image(file: UploadFile = File(...), fmt: str = Form("jpg"), dpi: int = Form(150),
                            mode: str = Form("pages"), pages: str = Form(""), mask: str = Form(""),
                            split: str = Form(""), user: dict = Depends(current_user)):
    import io
    import zipfile
    data = await file.read()
    if len(data) > 80 * 1024 * 1024:
        raise HTTPException(400, "80MB 보다 큰 PDF는 바꿀 수 없습니다.")
    if data[:5] != b"%PDF-" and b"%PDF-" not in data[:1024]:
        raise HTTPException(400, "PDF 파일이 아닙니다.")
    fmt = fmt if fmt in ("png", "pdf") else "jpg"
    on = lambda v: v.lower() in ("1", "true", "on", "yes")
    masked = on(mask)
    stem = re.sub(r"\.pdf$", "", file.filename or "그림", flags=re.I) or "그림"
    out = await asyncio.to_thread(pdf_to_images, data, fmt, dpi, mode, pages, masked, on(split))
    masked = out.masked
    if masked and not out[0][2]:
        stem += "_가림"
    named = bool(out[0][2])
    media = {"png": "image/png", "pdf": "application/pdf"}.get(fmt, "image/jpeg")
    if len(out) == 1:
        name, body = f"{out[0][2] or stem + out[0][0]}{'' if named or fmt != 'pdf' else '_그림'}.{fmt}", out[0][1]
    else:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:   # 그림은 이미 압축돼 있음
            for tail, b, nm in out:
                z.writestr(f"{nm or stem + tail}.{fmt}", b)
        name, media, body = f"{stem}_그림.zip", "application/zip", buf.getvalue()
    return Response(content=body, media_type=media, headers={
        "Content-Disposition": "attachment; filename*=UTF-8''" + urllib.parse.quote(name), "X-Pages": str(len(out)), "X-Masked": "1" if masked else "0"})


# ---------------------------------------------------------------- 카톡 발주방 (사무실 PC 가 단체방 창을 찍어 올림)
KAKAO_PNG = Path(DB_PATH).with_name("kakao_last.png")
KAKAO_LOCK = threading.Lock()


def _kakao_table(c):
    c.execute("""CREATE TABLE IF NOT EXISTS kakao_msgs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, room TEXT NOT NULL DEFAULT '', mkey TEXT UNIQUE NOT NULL,
        sender TEXT NOT NULL DEFAULT '', sent_at TEXT NOT NULL DEFAULT '', text TEXT NOT NULL DEFAULT '',
        is_order INTEGER NOT NULL DEFAULT 0, order_json TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'new', created_at TEXT NOT NULL)""")


def _kakao_cfg(c) -> dict:
    model = get_setting(c, "kakao_model", "") or ai_mail.KAKAO_MODEL
    return {"room": get_setting(c, "kakao_room", "켐코스"), "enabled": get_setting(c, "kakao_on", "1") == "1",
            "ai": get_setting(c, "kakao_ai", "1") == "1", "model": model if model in ai_mail.KAKAO_MODELS else ai_mail.KAKAO_MODEL}


def _kakao_read(png: bytes, room: str):
    """찍힌 화면을 AI 로 읽어 새 메시지·발주를 저장. 같은 메시지(보낸 사람·시각·글자)는 한 번만."""
    if not KAKAO_LOCK.acquire(blocking=False):
        return
    try:
        with db() as c:
            model = _kakao_cfg(c)["model"]
        msgs = ai_mail.extract_kakao(png, room, date.today().isoformat(), model)
        new_orders = []
        with db() as c:
            _kakao_table(c)
            for m in msgs:
                text = (m.get("text") or "").strip()
                if not text:
                    continue
                sent = f"{m.get('date') or ''} {m.get('time') or ''}".strip()
                flat = re.sub(r"\s+", "", text)
                key = hashlib.sha1(f"{room}|{m.get('sender')}|{sent}|{flat}".encode()).hexdigest()
                # 이미 있는 메시지: 전에 발주로 못 봤던 걸 이번에 발주로 읽으면 바꿈 ('발주 아님'으로 손댄 건 그대로)
                cur = c.execute("INSERT INTO kakao_msgs (room, mkey, sender, sent_at, text, is_order, order_json, created_at)"
                                " VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(mkey) DO UPDATE SET is_order = 1, order_json = excluded.order_json"
                                " WHERE kakao_msgs.is_order = 0 AND excluded.is_order = 1 AND kakao_msgs.status != 'ignored'",
                                (room, key, m.get("sender") or "", sent, text, 1 if m.get("is_order") else 0,
                                 json.dumps(m.get("order") or {}, ensure_ascii=False), now()))
                if cur.rowcount and m.get("is_order"):
                    new_orders.append((m.get("sender") or "", text))
            set_setting(c, "kakao_read_at", now())
            set_setting(c, "kakao_read_hash", hashlib.sha1(png).hexdigest())   # 이 화면은 읽었음
            n_order = sum(1 for m in msgs if m.get("is_order"))
            set_setting(c, "kakao_read_info", f"메시지 {len(msgs)}개 읽음 · 그중 발주 {n_order}개 · 새 발주 {len(new_orders)}개 ({model.replace('claude-', '')})")
            set_setting(c, "kakao_error", "")
            if new_orders:
                for a in c.execute("SELECT id FROM users WHERE role = 'admin' AND active = 1").fetchall():
                    for who, t in new_orders:
                        notify(c, a[0], f"📥 {room} 발주: {who} — {t[:60]}")
                    push_async(a[0], {"title": f"📥 {room} 새 발주 {len(new_orders)}건", "body": new_orders[0][1][:80], "url": "/#kakao"})
    except Exception as e:
        with db() as c:
            set_setting(c, "kakao_error", f"{now()} {str(e)[:300]}")
    finally:
        KAKAO_LOCK.release()


KAKAO_QUIET = 90        # 화면이 이만큼(초) 그대로면 읽음 — 메시지가 몰려 오면 한 번에
KAKAO_MAXWAIT = 300     # 계속 바뀌어도 이만큼(초) 지나면 읽음
_kakao_pending = {"first": 0.0}


def _kakao_schedule(h: str, room: str):
    """새 화면이 올 때마다: 잠시 기다렸다가 그사이 더 바뀌지 않았으면(또는 너무 오래 밀렸으면) 그때 AI 로 읽음."""
    now_t = time.time()
    _kakao_pending["h"] = h
    if not _kakao_pending["first"]:
        _kakao_pending["first"] = now_t

    def later():
        time.sleep(KAKAO_QUIET)
        with db() as c:
            latest = get_setting(c, "kakao_hash", "")
        first = _kakao_pending["first"]
        if latest != h and not (first and time.time() - first >= KAKAO_MAXWAIT):
            return                       # 더 새 화면이 왔음 → 그 화면 차례에 읽음
        _kakao_pending["first"] = 0.0
        _kakao_pending["h"] = ""
        _kakao_read(KAKAO_PNG.read_bytes(), room)

    threading.Thread(target=later, daemon=True).start()


@app.get("/api/kakao/config")
def kakao_config(_: dict = Depends(upload_user)):
    import base64
    with db() as c:
        cfg = _kakao_cfg(c)
    # 윈도우 PowerShell 5 는 charset 없는 응답의 한글을 깨뜨려 읽음 → 방 이름은 base64 로도
    return {**cfg, "room_b64": base64.b64encode(cfg["room"].encode("utf-8")).decode()}


@app.post("/api/kakao/snap")
async def kakao_snap(file: Optional[UploadFile] = File(None), status: str = Form(""), user: dict = Depends(upload_user)):
    """PC 가 1분마다: 창을 찍었으면 file(PNG), 못 찍었으면 status(이유)만."""
    with db() as c:
        cfg = _kakao_cfg(c)
        set_setting(c, "kakao_seen_at", now())
        seen = ""
        if status.startswith("nowin:"):          # PC 에 열린 카톡 창 제목들 (base64)
            import base64
            try:
                seen = base64.b64decode(status[6:]).decode("utf-8", "ignore")[:300]
            except Exception:
                seen = ""
            status = "nowin"
        msg = {"nowin": f"카톡 '{cfg['room']}' 방 창을 찾지 못했습니다 — 그 PC 에서 방을 따로 창으로 열어 두세요."
                        + (f" (지금 열린 카톡 창: {seen})" if seen else " (지금 열린 카톡 창이 없습니다 — 카톡이 켜져 있나요?)"),
               "min": f"'{cfg['room']}' 창이 최소화되어 있어 못 찍습니다 — 작업표시줄에서 다시 띄워 두세요."}.get(status, "ok")
        set_setting(c, "kakao_pc_status", "ok" if file else msg)
    if not file:
        return {"ok": True}
    png = await file.read()
    if len(png) > 15 * 1024 * 1024 or png[:8] != b"\x89PNG\r\n\x1a\n":
        raise HTTPException(400, "PNG 그림이 아닙니다.")
    h = hashlib.sha1(png).hexdigest()
    with db() as c:
        same = get_setting(c, "kakao_hash", "") == h
        set_setting(c, "kakao_hash", h)
        set_setting(c, "kakao_snap_at", now())
    KAKAO_PNG.write_bytes(png)
    with db() as c:
        unread = get_setting(c, "kakao_read_hash", "") != h
    # 새 화면이거나, 같은 화면인데 아직 못 읽었으면(서버를 다시 켜서 기다리던 읽기가 사라진 경우 등) 읽기 예약
    if (not same or (unread and _kakao_pending.get("h") != h)) and cfg["enabled"] and cfg["ai"] and ai_mail.enabled():
        _kakao_schedule(h, cfg["room"])
    return {"ok": True, "same": same}


@app.get("/api/kakao/snap.png")
def kakao_snap_png(_: dict = Depends(current_user)):
    if not KAKAO_PNG.exists():
        raise HTTPException(404, "아직 찍힌 화면이 없습니다.")
    return Response(content=KAKAO_PNG.read_bytes(), media_type="image/png", headers={"Cache-Control": "no-store"})


@app.get("/api/kakao")
def kakao_list(show: str = "orders", user: dict = Depends(current_user)):
    with db() as c:
        _kakao_table(c)
        where = "WHERE is_order = 1" if show == "orders" else ""
        rows = [dict(r) for r in c.execute(f"SELECT * FROM kakao_msgs {where} ORDER BY sent_at DESC, id DESC LIMIT 200")]
        for r in rows:
            r["order"] = json.loads(r.pop("order_json") or "{}")
        return {**_kakao_cfg(c), "snap_at": get_setting(c, "kakao_snap_at", ""), "seen_at": get_setting(c, "kakao_seen_at", ""),
                "pc_status": get_setting(c, "kakao_pc_status", ""), "read_at": get_setting(c, "kakao_read_at", ""),
                "error": get_setting(c, "kakao_error", ""), "ai_ready": ai_mail.enabled(), "rows": rows,
                "read_info": get_setting(c, "kakao_read_info", ""),
                "models": ai_mail.KAKAO_MODELS,
                "has_snap": KAKAO_PNG.exists()}


@app.post("/api/kakao/settings")
def kakao_settings(body: dict, _: dict = Depends(admin_user)):
    with db() as c:
        if "room" in body:
            set_setting(c, "kakao_room", str(body["room"]).strip()[:60] or "켐코스")
        if body.get("model") in ai_mail.KAKAO_MODELS:
            set_setting(c, "kakao_model", body["model"])
        for k in ("enabled", "ai"):
            if k in body:
                set_setting(c, "kakao_on" if k == "enabled" else "kakao_ai", "1" if body[k] else "0")
        return _kakao_cfg(c)


@app.post("/api/kakao/{mid}")
def kakao_update(mid: int, body: dict, _: dict = Depends(current_user)):
    with db() as c:
        _kakao_table(c)
        if body.get("status") in ("new", "done", "ignored"):
            c.execute("UPDATE kakao_msgs SET status = ? WHERE id = ?", (body["status"], mid))
        if "order" in body:
            c.execute("UPDATE kakao_msgs SET order_json = ?, is_order = 1 WHERE id = ?",
                      (json.dumps(body["order"], ensure_ascii=False), mid))
        if body.get("is_order") is False:
            c.execute("UPDATE kakao_msgs SET is_order = 0, status = 'ignored' WHERE id = ?", (mid,))
        if body.get("is_order") is True:
            c.execute("UPDATE kakao_msgs SET is_order = 1, status = 'new' WHERE id = ?", (mid,))
    return {"ok": True}


@app.post("/api/kakao-reread")
def kakao_reread(_: dict = Depends(admin_user)):
    if not KAKAO_PNG.exists():
        raise HTTPException(404, "아직 찍힌 화면이 없습니다.")
    if not ai_mail.enabled():
        raise HTTPException(400, "AI 키가 없습니다 (설정에서 Anthropic 키를 넣어 주세요).")
    with db() as c:
        room = _kakao_cfg(c)["room"]
    threading.Thread(target=_kakao_read, args=(KAKAO_PNG.read_bytes(), room), daemon=True).start()
    return {"ok": True}


# ---------------------------------------------------------------- 카톡 발주 → 서류·라벨 (재고 로트·필증·확인증·이전 단가 찾기)
def _nm(s: str) -> str:
    return re.sub(r"[^0-9a-z가-힣]", "", (s or "").lower())


def _name_sim(a: str, b: str) -> float:
    """품목 이름 비슷한 정도 0~1 (괄호 안은 빼고도 비교)."""
    import difflib
    best = 0.0
    strip = lambda s: re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", s or "")
    for x, y in ((a, b), (strip(a), strip(b)), (strip(a), b), (a, strip(b))):
        nx, ny = _nm(x), _nm(y)
        if not nx or not ny:
            continue
        if nx == ny:
            return 1.0
        short, long_ = sorted((nx, ny), key=len)
        if len(short) >= 3 and short in long_:
            best = max(best, 0.8 + 0.2 * len(short) / len(long_))
        tx = {t for t in re.split(r"[^0-9a-z가-힣]+", x.lower()) if len(t) >= 2}
        ty = {t for t in re.split(r"[^0-9a-z가-힣]+", y.lower()) if len(t) >= 2}
        if tx and ty:
            best = max(best, len(tx & ty) / len(tx | ty))
        best = max(best, difflib.SequenceMatcher(None, nx, ny).ratio() * 0.9)
    return best


def _doc_index_table(c):
    c.execute("""CREATE TABLE IF NOT EXISTS doc_index (
        src TEXT NOT NULL, sid INTEGER NOT NULL, kind TEXT NOT NULL DEFAULT '', filename TEXT NOT NULL DEFAULT '',
        dated TEXT NOT NULL DEFAULT '', items TEXT NOT NULL DEFAULT '[]', text TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (src, sid))""")


def _doc_path(src: str, sid: int) -> Path:
    return (IMP_DOC_DIR if src == "imp" else LOT_DOC_DIR) / str(sid)


def _index_pdf(data: bytes) -> tuple:
    """PDF → (종류 decl/conf/'', 품목들, 글자 전부)."""
    import pypdfium2 as pdfium
    import pdf_mask
    pdf = pdfium.PdfDocument(data)
    try:
        txt = ""
        for i in range(len(pdf)):
            tp = pdf[i].get_textpage()
            txt += tp.get_text_range() + "\n"
            tp.close()
        kind = pdf_mask.doc_kind(txt[:20000])
        items = []
        if kind == "decl":
            for i in range(len(pdf)):
                for it in pdf_mask.decl_items(pdf[i]):
                    items.append({"page": i, "no": it["no"], "name": it["name"], "use": it["use"], "blob": it["blob"][:1500]})
        elif kind == "conf":
            for i in range(len(pdf)):
                ci = pdf_mask.conf_info(pdf[i])
                if ci["name"]:
                    items.append({"page": i, "no": "", "name": ci["name"], "use": "", "bl": ci["bl"], "blob": ci["blob"][:3000]})
        return kind, items, re.sub(r"\s+", " ", txt)[:30000]
    finally:
        pdf.close()


DOC_INDEX_LOCK = threading.Lock()


def doc_index_bg():
    if not DOC_INDEX_LOCK.acquire(blocking=False):
        return
    try:
        with db() as c:
            _doc_index_update(c)
    except Exception:
        pass
    finally:
        DOC_INDEX_LOCK.release()


def _doc_index_update(c, budget: float = 0) -> bool:
    """새로 올라온 PDF(수입서류·로트 서류)를 읽어 필증/확인증이면 품목을 적어 둠 (한 번만).
    budget(초)이 있으면 그만큼만 하고 남았으면 False."""
    t0 = time.time()
    _doc_index_table(c)
    done = {(r[0], r[1]) for r in c.execute("SELECT src, sid FROM doc_index")}
    todo = [("imp", r["id"], r["filename"], r["extract"]) for r in c.execute("SELECT id, filename, extract FROM imp_docs")]
    todo += [("lot", r["id"], r["filename"], "") for r in c.execute("SELECT id, filename FROM lot_docs WHERE filename != ''")]
    for src, sid, fname, ext in todo:
        if (src, sid) in done or not str(fname).lower().endswith(".pdf"):
            continue
        if budget and time.time() - t0 > budget:
            return False
        p = _doc_path(src, sid)
        kind, items, text = "", [], ""
        try:
            if p.exists() and p.stat().st_size < 30 * 1024 * 1024:
                kind, items, text = _index_pdf(p.read_bytes())
        except Exception:
            pass
        dated = ""
        try:
            dated = (json.loads(ext or "{}") or {}).get("decl_date") or ""
        except Exception:
            pass
        if not dated:
            m = re.search(r"(20\d\d)[.\-/년 ]+(\d{1,2})[.\-/월 ]+(\d{1,2})", text)
            dated = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else ""
        c.execute("INSERT OR REPLACE INTO doc_index (src, sid, kind, filename, dated, items, text) VALUES (?, ?, ?, ?, ?, ?, ?)",
                  (src, sid, kind, str(fname).split("/")[-1], dated, json.dumps(items, ensure_ascii=False), text if kind else ""))
        c.commit()               # 한 장마다 바로 저장 — 몇천 장을 한 번에 잡고 있으면 그동안 원가계산서 저장 등 다른 쓰기가 다 막힘
        if not budget:
            time.sleep(0.05)     # 뒤에서 돌 때는 사이사이 쉬어 화면 요청이 먼저
    return True


def _use_of(s: str) -> str:
    s = s or ""
    if "식향" in s or "식품" in s:
        return "식향"
    if "향장" in s or "화장" in s:
        return "향장"
    return ""


def _flat(s: str) -> str:
    return re.sub(r"\s+", "", (s or "")).upper()


def _num_qty(s: str):
    """'10kg x2' · '20KG' · '25 kg/drum' → (10.0, 'kg')."""
    m = re.search(r"(\d+(?:\.\d+)?)\s*(kg|g|l|ml|lb)\b", (s or "").lower())
    return (float(m.group(1)), m.group(2)) if m else (None, "")


_CASE_DIR = re.compile(r"^\d{6}\b")


def case_folders(c) -> list:
    """통관서류 폴더의 건 폴더들 ('Tianke/260306 (Decanoic acid (Capric acid) 360kg 180식 180향) 26.02.03 하나B/…').
    건 폴더 = 이름이 YYMMDD 로 시작하는 폴더. 그 아래(하위 폴더 포함) 파일을 모음."""
    cases = {}
    for r in c.execute("SELECT id, filename FROM imp_docs"):
        parts = str(r["filename"]).replace("\\", "/").split("/")
        idx = next((i for i in range(len(parts) - 1) if _CASE_DIR.match(parts[i])), None)
        if idx is None:
            continue
        key = "/".join(parts[:idx + 1])
        cs = cases.get(key)
        if not cs:
            folder = parts[idx]
            inner = re.search(r"\((.*)\)", folder)                      # 바깥 괄호 (안에 괄호가 또 있을 수 있음)
            d = folder[:6]
            cs = cases[key] = {"path": key, "folder": folder, "supplier": parts[idx - 1] if idx else "",
                               "date": f"20{d[:2]}-{d[2:4]}-{d[4:6]}", "items": inner[1] if inner else folder[7:], "files": []}
        cs["files"].append({"id": r["id"], "name": "/".join(parts[idx + 1:]), "kind": _case_file_kind("/".join(parts[idx + 1:]))})
    return list(cases.values())


def _case_file_kind(name: str) -> str:
    n = name.replace(" ", "").split("/")[-1]
    low = n.lower()
    if "필증" in n:
        return "decl"
    if "확인증" in n:
        return "conf"
    if "coa" in low or "성적서" in n:
        return "coa"
    if "msds" in low or "sds" in low:
        return "msds"
    if "입고사진" in name or "사진" in n:
        return "photo"
    return "other"


_HINT_DATE = re.compile(r"(?<![\d.\-/])(?:(\d{2})(\d{2})(\d{2})|(20\d{2}|\d{2})\s*[./\-년]\s*(\d{1,2})\s*[./\-월]\s*(\d{1,2})\s*일?)(?![\d.\-/])")
_HINT_MD = re.compile(r"(?<![\d.\-/])(\d{1,2})\s*(?:[./]|월\s*)(\d{1,2})\s*일?(?![\d.\-/])")     # '3/26', '3.26', '3월 26일' — '통관' 옆에서만


def _hint_find(s: str, md: bool = False):
    """문자열에서 첫 날짜 → ('YYYY-MM-DD', match). md=True 면 연도 없는 '3/26' 도 (오늘보다 미래면 작년)."""
    today = datetime.now()
    for m in _HINT_DATE.finditer(s or ""):
        y, mo, d = (m[1], m[2], m[3]) if m[1] else (m[4], m[5], m[6])
        y = int(y) + (2000 if len(y) == 2 else 0)
        try:
            dt = datetime(y, int(mo), int(d))
        except ValueError:
            continue
        if today.year - 6 <= dt.year <= today.year + 1:
            return dt.strftime("%Y-%m-%d"), m
    if md:
        for m in _HINT_MD.finditer(s or ""):
            try:
                dt = datetime(today.year, int(m[1]), int(m[2]))
            except ValueError:
                continue
            if dt > today:
                dt = dt.replace(year=today.year - 1)
            return dt.strftime("%Y-%m-%d"), m
    return "", None


def _name_tokens(name: str) -> list:
    return [t for t in (_nm(x) for x in re.split(r"[\s()\[\]/,_\-]+", name or "")) if len(t) >= 3 and not t.isdigit()
            and t not in ("acid", "oil", "extract", "natural", "식향", "향장")]


def _customs_hint(name: str, text: str, single: bool = True) -> tuple:
    """주문에 적힌 통관일자 → (날짜 'YYYY-MM-DD' 또는 '', 날짜를 뺀 품목명).
    ① 품목명 안 ('Benzaldehyde (Vidara) 250326 식향') ② 그 품목이 적힌 줄 ③ '통관' 이 있는 줄 (품목이 여럿이면 품목 이름도 같이 있는 줄 먼저,
    없으면 다른 날짜 없는 '통관' 줄) ④ 품목이 하나면 납기 줄이 아닌 곳의 YYMMDD. 납기·도착·배송 줄은 뺌."""
    hint, m = _hint_find(name)
    clean = re.sub(r"\s{2,}", " ", (name[:m.start()] + name[m.end():]) if m else name).strip(" -_/")
    if hint:
        return hint, clean
    toks = _name_tokens(clean)
    lines = [l for l in (text or "").splitlines() if l.strip() and not re.search(r"납기|도착|배송|까지|입고\s*예정|발주일|요청일", l)]
    mine = [l for l in lines if toks and any(t in _nm(l) for t in toks)]
    for l in mine:                                           # 이 품목 줄
        h, _ = _hint_find(l, md="통관" in l)
        if h:
            return h, clean
    customs = [l for l in lines if "통관" in l]
    for l in [x for x in customs if x in mine] + [x for x in customs if x not in mine]:
        h, _ = _hint_find(l, md=True)
        if h:
            return h, clean
    if single:
        for l in lines:
            h, _ = _hint_find(l)
            if h:
                return h, clean
    return "", clean


def _days_apart(a: str, b: str) -> int:
    try:
        return abs((datetime.strptime(a[:10], "%Y-%m-%d") - datetime.strptime(b[:10], "%Y-%m-%d")).days)
    except (TypeError, ValueError):
        return 9999


def _case_score(name: str, cs: dict) -> float:
    """주문 품목 ↔ 건 폴더: 괄호 안 품목 이름이 비슷한 정도 (어느 건인지는 화면에서 고른 로트의 통관일로 정함)."""
    segs = [re.sub(r"\b\d+(?:\.\d+)?\s*(kg|g|l|ml|드럼|통|ea)\b.*$", "", x, flags=re.I).strip()
            for x in re.split(r"[,+]", cs["items"])]
    return max((_name_sim(name, x) for x in segs if x), default=0.0)


def _prepare_order(c, order: dict, text: str) -> dict:
    indexing = False
    if DOC_INDEX_LOCK.acquire(blocking=False):
        try:
            done = _doc_index_update(c, budget=12)
        finally:
            DOC_INDEX_LOCK.release()
        if not done:                     # 처음엔 PDF 가 많아서 — 나머지는 뒤에서 마저
            c.commit()
            threading.Thread(target=doc_index_bg, daemon=True).start()
            indexing = True
    else:
        indexing = True
    docs = [dict(r) for r in c.execute("SELECT src, sid, kind, filename, dated, items, text FROM doc_index WHERE kind != ''")]
    for d in docs:
        d["items"] = json.loads(d["items"] or "[]")

    # 거래처: 이전 문서·이카운트 거래처 중 가장 비슷한 이름
    cname = (order.get("customer") or "").strip()
    names = {r[0] for r in c.execute("SELECT DISTINCT customer_name FROM quotes WHERE customer_name != ''")}
    names |= {r[0] for r in c.execute("SELECT name FROM ecount_customers WHERE name != ''")}
    scored = sorted(((_name_sim(cname, n), n) for n in names), reverse=True) if cname else []
    cust = scored[0][1] if scored and scored[0][0] >= 0.6 else cname
    last = c.execute("SELECT * FROM quotes WHERE customer_name = ? ORDER BY doc_type = 'statement' DESC, quote_date DESC, id DESC LIMIT 1",
                     (cust,)).fetchone()
    customer = {"name": cust, "asked": cname, "known": bool(last),
                "candidates": [n for s, n in scored[:5] if s >= 0.4]}
    if last:
        for k in ("cust_cd", "customer_contact", "customer_phone", "customer_email", "customer_biz_no", "customer_ceo",
                  "customer_address", "customer_fax", "payment_terms", "transport", "vat_mode"):
            customer[k] = last[k] if k in last.keys() else ""
    else:
        r = c.execute("SELECT code FROM ecount_customers WHERE name = ?", (cust,)).fetchone()
        customer["cust_cd"] = r[0] if r else ""

    cases = case_folders(c)
    lots_all = [dict(r) for r in c.execute("SELECT id, item, cas, fema, kind, lot_no, bat_no, packing, origin, mfg_date, expiry,"
                                           " customs_date, stock_qty, location FROM inv_lots")]
    out_items = []
    for it in order.get("items") or []:
        name = re.sub(r"\s*(식향|향장)\s*", " ", (it.get("name") or "")).strip()
        hint, name = _customs_hint(name, text, len(order.get("items") or []) == 1)
        use = _use_of(it.get("name") or "") or _use_of(text if len(order.get("items") or []) == 1 else "")
        # 재고 로트: 이름이 비슷한 것 → 재고 있는 것 먼저, 오래된(먼저 들어온) 것부터
        cands = []
        for l in lots_all:
            s = _name_sim(name, l["item"])
            if s >= 0.55:
                cands.append((s, l))
        if cands:
            top = max(s for s, _ in cands)
            cands = [(s, l) for s, l in cands if s >= top - 0.15]
        # 주문에 통관일자를 적었으면 그 날짜(±2일) 로트가 맨 앞 — 그다음 재고 있는 것 · 먼저 들어온 것
        # (재고리스트엔 통관일 대신 입고일이 적힌 것도 있어 ±10일 안에서 가장 가까운 것)
        cands.sort(key=lambda x: (min(_days_apart(hint, x[1]["customs_date"]), 11) if hint else 0,
                                  -(1 if (x[1]["stock_qty"] or 0) > 0 else 0), x[1]["customs_date"] or "9999", x[1]["expiry"] or "9999"))
        lots = []
        for s, l in cands[:12]:
            l = dict(l)
            l["key"] = lot_key(l)
            l["score"] = round(s, 2)
            l["hint_hit"] = bool(hint) and _days_apart(hint, l["customs_date"]) <= 10
            l["docs"] = [dict(d) for d in c.execute("SELECT id, kind, doc_date, new_expiry, filename FROM lot_docs WHERE lot_key = ? ORDER BY id DESC",
                                                    (l["key"],))]
            lots.append(l)
        cas = next((l["cas"] for l in lots if l["cas"]), "")

        # 이전 단가 (같은 거래처 → 아무 거래처) · 이카운트 품목코드
        prev = None
        for where, args in (("q.customer_name = ?", (cust,)), ("1 = 1", ())):
            best = (0, None)
            for r in c.execute(f"SELECT i.name, i.spec, i.unit, i.unit_price, i.prod_cd, i.cas_no, i.origin, q.quote_date, q.customer_name, q.doc_type"
                               f" FROM quote_items i JOIN quotes q ON q.id = i.quote_id WHERE {where} AND i.name != ''"
                               f" ORDER BY q.doc_type = 'statement' DESC, q.quote_date DESC, i.id DESC LIMIT 3000", args):
                s = 1.0 if cas and r["cas_no"] and r["cas_no"].strip() == cas.strip() else _name_sim(name, r["name"])
                if s > best[0] + 0.001:
                    best = (s, dict(r))
            if best[0] >= 0.7:
                prev = best[1]
                break
        prod = None
        if prev and prev.get("prod_cd"):
            prod = {"code": prev["prod_cd"]}
        else:
            ps = sorted(((_name_sim(name, r["name"]), dict(r)) for r in c.execute("SELECT code, name, spec, unit, price FROM ecount_products")),
                        key=lambda x: -x[0])
            if ps and ps[0][0] >= 0.75:
                prod = ps[0][1]

        # 필증: 품목 칸에 CAS·Bat·Lot 이 있거나 이름이 비슷한 것, 용도(식향/향장)가 맞으면 더
        keys = []
        for l in lots[:4]:
            for k, w in (("bat_no", 3), ("lot_no", 2)):
                v = _flat(l.get(k))
                if len(v) >= 4:
                    keys.append((v, w, l["id"]))
        decl = []
        for d in docs:
            if d["kind"] != "decl":
                continue
            for x in d["items"]:
                blob = _flat(x["blob"])
                s = 2 * _name_sim(name, x["name"])
                lot_hit = None
                if cas and _flat(cas) in blob:
                    s += 3
                for v, w, lid in keys:
                    if v in blob:
                        s += w
                        lot_hit = lot_hit or lid
                if use and x["use"]:
                    s += 1 if x["use"] == use else -1.5
                if hint and s >= 1.6:          # 적어 준 통관일자와 신고일이 가까우면 확실히 위로, 멀면 아래로
                    s += 4 if _days_apart(hint, d["dated"]) <= 7 else -1
                if s >= 1.6:
                    decl.append({"src": d["src"], "sid": d["sid"], "page": x["page"], "no": x["no"], "name": x["name"], "use": x["use"],
                                 "filename": d["filename"], "dated": d["dated"], "lot_id": lot_hit, "score": round(s, 2),
                                 "n_items": len(d["items"])})
        decl.sort(key=lambda x: (-x["score"], -int(re.sub(r"\D", "", x["dated"])[:8] or 0)))
        decl = decl[:6]
        # 확인증: 같은 B/L 의 필증과 짝 · 이름 · CAS
        decl_texts = {(d["src"], d["sid"]): _flat(d["text"]) for d in docs if d["kind"] == "decl"}
        top_decl = [(x["src"], x["sid"]) for x in decl[:2]]
        conf = []
        for d in docs:
            if d["kind"] != "conf":
                continue
            for x in d["items"]:
                s = 2 * _name_sim(name, x["name"])
                if cas and _flat(cas) in _flat(x["blob"]):
                    s += 2
                bl = _flat(x.get("bl"))
                if len(bl) >= 6 and any(bl in decl_texts.get(k, "") for k in top_decl):
                    s += 3
                if hint and s >= 1.6:
                    s += 2 if _days_apart(hint, d["dated"]) <= 10 else -1
                if s >= 1.6:
                    conf.append({"src": d["src"], "sid": d["sid"], "page": x["page"], "no": "", "name": x["name"], "use": "",
                                 "filename": d["filename"], "dated": d["dated"], "score": round(s, 2)})
        conf.sort(key=lambda x: -x["score"])
        # 통관서류 건 폴더 (폴더 이름 괄호에 품목이 적혀 있음) — 그 안에 이미 만들어 둔 필증·확인증·COA 그림이 있으면 그대로 씀
        cf = [(round(_case_score(name, cs), 2), cs) for cs in cases]
        top = max((x[0] for x in cf), default=0)
        cf = [dict(cs, score=sc) for sc, cs in cf if sc >= 0.55 and sc >= top - 0.25]   # 1등보다 한참 낮은 비슷한 이름(Lauric↔Capric)은 뺌
        cf.sort(key=lambda x: x["date"], reverse=True)
        cf = cf[:40]
        out_items.append({"name": name, "qty": it.get("qty"), "unit": it.get("unit") or "kg", "use": use, "cas": cas, "hint": hint,
                          "lots": lots, "prev": prev, "prod": prod, "decl": decl, "conf": conf[:6], "cases": cf})
    company = {k: get_setting(c, "company_" + k) for k in COMPANY_KEYS}
    n_docs = {k: sum(1 for d in docs if d["kind"] == k) for k in ("decl", "conf")}
    due = order.get("due") or ""
    if not due:          # AI 가 납기를 안 넣었으면 '납기 : 12월15일' · '납기 12/15' 를 글에서
        m = re.search(r"납\s*기\s*(?:일)?\s*[:：]?\s*((?:20\d{2}\s*[-./년]\s*)?\d{1,2}\s*(?:월|[-./])\s*\d{1,2}\s*일?|\d{6})", text or "")
        due = m[1].strip() if m else ""
    return {"customer": customer, "items": out_items, "company": company, "due": due,
            "indexing": indexing, "n_decl": n_docs["decl"], "n_conf": n_docs["conf"],
            "note": order.get("note") or "", "address": order.get("address") or "",
            "storage": get_setting(c, "label_storage", "직사광선을 피하고 서늘하고 건조한 곳에 밀봉하여 보관"),
            "label_layout": get_setting(c, "label_layout", "")}


@app.get("/api/kakao/{mid}/prepare")
def kakao_prepare(mid: int, _: dict = Depends(current_user)):
    with db() as c:
        _kakao_table(c)
        r = c.execute("SELECT * FROM kakao_msgs WHERE id = ?", (mid,)).fetchone()
        if not r:
            raise HTTPException(404, "메시지가 없습니다.")
        order = json.loads(r["order_json"] or "{}")
        res = _prepare_order(c, order, r["text"])
        res["msg"] = {"id": r["id"], "sender": r["sender"], "sent_at": r["sent_at"], "text": r["text"]}
        return res


@app.post("/api/order-prepare")
def order_prepare(body: dict, _: dict = Depends(current_user)):
    """카톡 말고 손으로 넣은 주문도: {customer, items:[{name, qty, unit}]}"""
    with db() as c:
        return _prepare_order(c, body, "")


@app.post("/api/label-settings")
def label_settings(body: dict, _: dict = Depends(current_user)):
    with db() as c:
        if "storage" in body:
            set_setting(c, "label_storage", str(body["storage"])[:300])
        if "layout" in body:
            set_setting(c, "label_layout", json.dumps(body["layout"], ensure_ascii=False)[:2000])
    return {"ok": True}


@app.post("/api/label-xlsx")
def label_xlsx(body: dict, _: dict = Depends(current_user)):
    """폼텍 디자인프로 '데이터 병합'용 엑셀: 라벨 한 장 = 한 줄 (장수만큼 줄 반복)."""
    import io
    import openpyxl
    from openpyxl.styles import Font
    cols = ["제품명", "CAS", "중량", "Lot", "제조일", "유통기한", "원산지", "보관방법", "거래처", "회사명", "주소", "전화"]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "라벨"
    ws.append(cols)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    with db() as c:
        co = {k: get_setting(c, "company_" + k) for k in COMPANY_KEYS}
    for r in (body.get("rows") or [])[:200]:
        line = [str(r.get(k) or "") for k in ("pname", "cas", "net", "lot_no", "mfg", "exp", "origin")]
        line += [str(body.get("storage") or ""), str(body.get("customer") or ""), co.get("company_name", ""), co.get("address", ""), co.get("phone", "")]
        n = max(0, min(int(r.get("copies") or 1), 500)) if body.get("repeat", True) else 1
        for _ in range(n):
            ws.append(line)
    for i, w in enumerate([34, 14, 10, 14, 12, 12, 10, 40, 16, 16, 40, 16], 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
    buf = io.BytesIO()
    wb.save(buf)
    name = f"라벨데이터_{date.today().isoformat()}.xlsx"
    return Response(content=buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": "attachment; filename*=UTF-8''" + urllib.parse.quote(name)})


@app.get("/api/coa-template")
def coa_template(name: str = "", lot: str = "", _: dict = Depends(current_user)):
    with db() as c:
        tpl = get_setting(c, "coa_tpl:" + _nm(name), "") if name else ""
        res = get_setting(c, "coa_res:" + lot.lower(), "") if lot else ""
        return {"rows": json.loads(tpl) if tpl else [], "results": json.loads(res) if res else {}}


@app.post("/api/coa-template")
def coa_template_save(body: dict, _: dict = Depends(current_user)):
    """COA 시험 항목·기준은 품목별로, 결과는 로트별로 저장 (다음에 그대로)."""
    rows = [[str(x)[:200] for x in r[:2]] for r in (body.get("rows") or []) if isinstance(r, list) and r and str(r[0]).strip()][:40]
    with db() as c:
        if body.get("name"):
            set_setting(c, "coa_tpl:" + _nm(body["name"]), json.dumps(rows, ensure_ascii=False))
        if body.get("lot"):
            res = {str(k)[:200]: str(v)[:200] for k, v in (body.get("results") or {}).items()}
            set_setting(c, "coa_res:" + str(body["lot"]).lower(), json.dumps(res, ensure_ascii=False))
    return {"ok": True}


def _customs_images(picks: list, gap: bool = True, dpi: int = 150) -> list:
    """고른 필증 품목·확인증 쪽 → [(파일 이름, JPG)] — 값 가림, 필증은 그 품목만 (품목이 여럿이면 빈 갑지도)."""
    import io
    import pypdfium2 as pdfium
    import pdf_mask
    out, used, gap_done = [], {}, set()

    def uniq(n):
        used[n] = used.get(n, 0) + 1
        return n if used[n] == 1 else f"{n} {used[n]}"

    def jpg(im):
        b = io.BytesIO()
        im.convert("RGB").save(b, "JPEG", quality=90, optimize=True)
        return b.getvalue()

    for p in picks:
        src = "lot" if p.get("src") == "lot" else "imp"
        path = _doc_path(src, int(p.get("sid") or 0))
        if not path.exists():
            continue
        data = path.read_bytes()
        pdf = pdfium.PdfDocument(data)
        try:
            txt = "".join(pdf[i].get_textpage().get_text_range() for i in range(min(3, len(pdf))))
            kind = pdf_mask.doc_kind(txt)
            page = int(p.get("page") or 0)
            if not kind or page >= len(pdf):
                continue
            if kind == "conf":
                plan = [(uniq("수입신고확인증_" + pdf_mask.safe_name(pdf_mask.conf_name(pdf[page]) or "제품")), page, [])]
            else:
                per = {i: pdf_mask.decl_items(pdf[i]) for i in range(len(pdf))}
                total = sum(len(v) for v in per.values())
                its = per.get(page, [])
                it = next((x for x in its if x["no"] == str(p.get("no"))), its[0] if its else None)
                if not it:
                    continue
                plan = []
                if gap and total > 1 and (src, p.get("sid")) not in gap_done:
                    gap_done.add((src, p.get("sid")))
                    plan.append((uniq("수입신고필증_갑지"), 0, [x["span"] for x in per.get(0, [])]))
                nm = "수입신고필증_" + pdf_mask.safe_name(it["name"] or f"품목{it['no']}") + (f" ({it['use']})" if it["use"] else "")
                plan.append((uniq(nm), page, [x["span"] for x in its if x is not it]))
        finally:
            pdf.close()
        for nm, pg, spans in plan:
            d = pdfium.PdfDocument(data)
            try:
                out.append((nm, jpg(pdf_mask.render_masked(d[pg], dpi / 72, kind, True, spans))))
            finally:
                d.close()
    return out


@app.post("/api/customs-pack")
async def customs_pack(body: dict, _: dict = Depends(current_user)):
    """필증·확인증 받기: picks = PDF 에서 값 가려 그림으로, files = 통관서류 건 폴더에 이미 있는 파일(imp_docs id) 그대로."""
    import io
    import mimetypes
    import zipfile
    picks = (body.get("picks") or [])[:30]
    ids = [int(x) for x in (body.get("files") or []) if str(x).isdigit()][:60]
    if not picks and not ids:
        raise HTTPException(400, "고른 서류가 없습니다.")
    out = [(nm + ".jpg", b) for nm, b in (await asyncio.to_thread(_customs_images, picks, body.get("gap", True) is not False) if picks else [])]
    out += _imp_doc_files(ids)
    if not out:
        raise HTTPException(404, "서류 파일을 찾지 못했습니다.")
    if len(out) == 1:
        name, data = out[0]
        media = mimetypes.guess_type(name)[0] or "application/octet-stream"
    else:
        buf, used = io.BytesIO(), set()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
            for nm, b in out:
                base, k = nm, 2
                while nm in used:                       # 다른 품목 폴더에 같은 이름 (COA.jpg 등)
                    stem, dot, ext = base.rpartition(".")
                    nm, k = f"{stem}_{k}.{ext}" if dot else f"{base}_{k}", k + 1
                used.add(nm)
                z.writestr(nm, b)
        name, media, data = (pdf_mask_zipname(body.get("title")) or "수입서류") + ".zip", "application/zip", buf.getvalue()
    return Response(content=data, media_type=media, headers={
        "Content-Disposition": "attachment; filename*=UTF-8''" + urllib.parse.quote(name), "X-Files": str(len(out))})


def _imp_doc_files(ids: list, tag: bool = True) -> list:
    """imp_docs 파일 그대로 [(파일 이름, 내용)] — 이름 앞에 품목 폴더 이름의 괄호 속 품목을 붙여 어느 건 것인지 알게."""
    if not ids:
        return []
    with db() as c:
        rows = {r["id"]: r["filename"] for r in c.execute(f"SELECT id, filename FROM imp_docs WHERE id IN ({','.join('?' * len(ids))})", ids)}
    out = []
    for i in ids:
        f = IMP_DOC_DIR / str(i)
        if i not in rows or not f.exists():
            continue
        parts = rows[i].replace("\\", "/").split("/")
        case = next((x for x in parts[:-1] if _CASE_DIR.match(x)), "")
        m = re.search(r"\((.*)\)", case)
        first = re.split(r"[,+]|\s\d+(?:\.\d+)?\s*(?:kg|g|l|ml)\b", m[1] if m else case[7:], flags=re.I)[0]
        name_tag = re.sub(r"[\\/:*?\"<>|]", "", first)[:40].strip()
        out.append(((name_tag + "_" if name_tag and tag else "") + parts[-1], f.read_bytes()))
    return out


def pdf_mask_zipname(t) -> str:
    import pdf_mask
    return pdf_mask.safe_name(str(t)) if t else ""


# ---- 📁 납품서류 폴더 만들기: TeamHub 에서 작업을 만들면 사무실 PC(카톡 보기와 같이 1분마다)가 가져가서
#      납품서류\<거래처>\<YYMMDD 품목 중량>\ 에 필증·확인증·COA 를 넣고, 지난 라벨(.dgz)을 양식으로 새 라벨을 만들어 넣음
DELIV_DIR = Path(os.getenv("TEAMHUB_DELIV_DIR", str(Path(DB_PATH).parent / "deliveries")))


def _deliv_table(c):
    c.execute("""CREATE TABLE IF NOT EXISTS delivery_jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, customer TEXT NOT NULL, folder TEXT NOT NULL,
        files TEXT NOT NULL DEFAULT '[]', labels TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL DEFAULT 'pending',
        log TEXT NOT NULL DEFAULT '', path TEXT NOT NULL DEFAULT '', created_by TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL, done_at TEXT NOT NULL DEFAULT '')""")


def _deliv_name(stem: str, pname: str, ext: str) -> str:
    """'수입신고필증(식)' + 'Capric acid' → '수입신고필증(식)_CAPRIC ACID.jpg' (지금 납품서류에 쓰는 이름 모양)."""
    import pdf_mask
    stem = re.sub(r"_?(COA|수입신고필증|수입신고확인증)", r"\1", stem).strip(" _")
    return pdf_mask.safe_name(f"{stem}_{pname.upper()}" if pname else stem) + ext


@app.post("/api/delivery-jobs")
async def delivery_create(body: dict, user: dict = Depends(current_user)):
    """{customer, folder, items:[{pname, picks:[…필증 PDF 고른 것], files:[imp_doc id], label:{lot, mfg, exp, net, importer} | null}]}"""
    import pdf_mask
    customer = pdf_mask.safe_name(str(body.get("customer") or "").strip()) if str(body.get("customer") or "").strip() else ""
    folder = pdf_mask.safe_name(str(body.get("folder") or "").strip()) if str(body.get("folder") or "").strip() else ""
    if not customer or not folder:
        raise HTTPException(400, "거래처와 폴더 이름을 넣어 주세요.")
    files, labels, used = [], [], set()
    for it in (body.get("items") or [])[:20]:
        pname = str(it.get("pname") or "").strip()
        out = []
        if it.get("picks"):
            out += [(nm, ".jpg", b) for nm, b in await asyncio.to_thread(_customs_images, it["picks"][:10], True)]
        for nm, b in _imp_doc_files([int(x) for x in (it.get("files") or []) if str(x).isdigit()][:20], tag=False):
            stem, dot, ext = nm.rpartition(".")
            out.append((stem, "." + ext.lower(), b) if dot else (nm, "", b))
        for stem, ext, b in out:
            name = _deliv_name(stem, pname, ext)
            k = 2
            while name.lower() in used:
                name = _deliv_name(f"{stem} ({k})", pname, ext)
                k += 1
            used.add(name.lower())
            files.append((name, b))
        lb = it.get("label")
        if lb and pname:
            labels.append({"pname": pname, "hint": str(it.get("hint") or pname), "new": {k: str(lb.get(k) or "").strip() for k in ("lot", "mfg", "exp", "net", "importer")}})
    import base64
    for x in (body.get("extra") or [])[:5]:            # 화면에서 만든 거래명세서 PDF 등
        try:
            b = base64.b64decode(str(x.get("b64") or ""), validate=True)
        except ValueError:
            continue
        nm = pdf_mask.safe_name(str(x.get("name") or "").strip())
        if b and len(b) <= 15 * 1024 * 1024 and nm and nm.lower() not in used:
            used.add(nm.lower())
            files.insert(0, (nm, b))
    if not files and not labels:
        raise HTTPException(400, "넣을 서류나 라벨이 없습니다.")
    with db() as c:
        _deliv_table(c)
        jid = c.execute("INSERT INTO delivery_jobs (customer, folder, files, labels, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                        (customer, folder, json.dumps([n for n, _ in files], ensure_ascii=False), json.dumps(labels, ensure_ascii=False),
                         user["name"], now())).lastrowid
    d = DELIV_DIR / str(jid)
    d.mkdir(parents=True, exist_ok=True)
    for i, (_, b) in enumerate(files):
        (d / str(i)).write_bytes(b)
    return {"id": jid, "files": len(files), "labels": len(labels)}


@app.get("/api/delivery-jobs")
def delivery_list(_: dict = Depends(current_user)):
    with db() as c:
        _deliv_table(c)
        rows = [dict(r) for r in c.execute("SELECT id, customer, folder, files, labels, status, log, path, created_by, created_at, done_at"
                                           " FROM delivery_jobs ORDER BY id DESC LIMIT 30")]
    for r in rows:
        r["files"], r["labels"] = json.loads(r["files"]), [x["pname"] for x in json.loads(r["labels"])]
    return rows


@app.delete("/api/delivery-jobs/{jid}")
def delivery_cancel(jid: int, _: dict = Depends(current_user)):
    with db() as c:
        _deliv_table(c)
        c.execute("UPDATE delivery_jobs SET status = 'cancel' WHERE id = ? AND status = 'pending'", (jid,))
    return {"ok": True}


@app.get("/api/delivery-jobs/pending")
def delivery_pending(_: dict = Depends(upload_user)):
    """사무실 PC 가 가져갈 작업 (한글은 PowerShell 5 에서 깨지지 않게 _enc 로도)."""
    q = urllib.parse.quote
    with db() as c:
        _deliv_table(c)
        rows = [dict(r) for r in c.execute("SELECT id, customer, folder, files, labels FROM delivery_jobs WHERE status = 'pending' ORDER BY id LIMIT 5")]
    return [{"id": r["id"], "customer_enc": q(r["customer"]), "folder_enc": q(r["folder"]),
             "files": [{"n": i, "name_enc": q(n)} for i, n in enumerate(json.loads(r["files"]))],
             "labels": [{"i": i, "pname_enc": q(x["pname"])} for i, x in enumerate(json.loads(r["labels"]))]} for r in rows]


@app.get("/api/delivery-jobs/{jid}/file/{n}")
def delivery_file(jid: int, n: int, _: dict = Depends(upload_user)):
    f = DELIV_DIR / str(jid) / str(n)
    if not f.exists():
        raise HTTPException(404, "파일이 없습니다.")
    return Response(content=f.read_bytes(), media_type="application/octet-stream")


def _deliv_label(c, jid: int, i: int) -> dict:
    _deliv_table(c)
    r = c.execute("SELECT customer, labels FROM delivery_jobs WHERE id = ?", (jid,)).fetchone()
    if not r:
        raise HTTPException(404, "작업이 없습니다.")
    labels = json.loads(r["labels"])
    if not 0 <= i < len(labels):
        raise HTTPException(404, "라벨이 없습니다.")
    return {**labels[i], "customer": r["customer"]}


@app.post("/api/delivery-jobs/{jid}/label/{i}/pick")
def delivery_label_pick(jid: int, i: int, body: dict, _: dict = Depends(upload_user)):
    """PC 가 보낸 지난 라벨 목록 [{p: '디에스에프/260202 Capric acid 20kg/카프릭 엑시드.dgz', t: 'yyyyMMddHHmm'}] 중
    같은 품목의 가장 최근 라벨 → {pick: 번호 | -1}. 폴더 이름(영문 품목)·파일 이름(한글 품목) 둘 다 봄, 같은 거래처면 조금 더."""
    with db() as c:
        lb = _deliv_label(c, jid, i)
    scored = []
    for k, x in enumerate((body.get("cands") or [])[:20000]):
        parts = str(x.get("p") or "").replace("\\", "/").split("/")
        if len(parts) < 2:
            continue
        names = [parts[-1].rsplit(".", 1)[0]] + [re.sub(r"^\d{6}\s*|\b\d+(?:\.\d+)?\s*(kg|g|l|ml)\b.*$|^\d+\)\s*", "", p, flags=re.I).strip() for p in parts[1:-1]]
        s = max((_name_sim(lb["pname"], n) for n in names if n), default=0.0)
        if s < 0.72:
            continue
        s += 0.15 if _nm(parts[0]) == _nm(lb["customer"]) else 0
        scored.append(((round(s, 1), str(x.get("t") or "")), k))
    scored.sort(reverse=True)
    picks = [k for _, k in scored[:5]]          # PC 가 차례로 써 보다가 수입원이 안 맞는 양식(켐코스 라벨 등)은 건너뜀
    return {"pick": picks[0] if picks else -1, "picks": picks}


@app.post("/api/delivery-jobs/{jid}/label/{i}")
async def delivery_label_make(jid: int, i: int, file: UploadFile = File(...), _: dict = Depends(upload_user),
                              x_file_name: str = Header(default="")):
    """PC 가 올린 지난 라벨(.dgz) → 새 값 넣은 라벨 (X-Report: 바꾼 내용)."""
    import formtec
    with db() as c:
        lb = _deliv_label(c, jid, i)
    src = urllib.parse.unquote(x_file_name or file.filename or "label.dgz").replace("\\", "/").split("/")[-1]
    stem = src.rsplit(".", 1)[0]
    try:
        data, rep, missing = formtec.make_label(await file.read(), stem, lb["new"])
    except Exception as e:
        raise HTTPException(422, f"라벨을 못 만들었습니다: {e}")
    names = {"lot": "Lot", "mfg": "제조일", "exp": "유통기한", "net": "내용량", "importer": "수입원", "warn": "⚠"}
    msg = "; ".join(f"{names.get(k, k)} {', '.join(v)}" for k, v in rep.items() if not k.startswith("keep_"))
    keep = "; ".join(f"{names.get(k[5:], k[5:])} 값이 없어 그대로({', '.join(v)})" for k, v in rep.items() if k.startswith("keep_"))
    if missing:
        keep += ("; " if keep else "") + "라벨에서 못 찾은 칸: " + ", ".join(names[k] for k in missing)
    return Response(content=data, media_type="application/octet-stream", headers={
        "X-Name": urllib.parse.quote(src), "X-Warn": "1" if rep.get("warn") else "0", "X-Report": urllib.parse.quote(f"{lb['pname']}: {msg or '바꾼 칸 없음'}" + (f" ({keep})" if keep else ""))})


@app.post("/api/delivery-jobs/{jid}/done")
def delivery_done(jid: int, body: dict, _: dict = Depends(upload_user)):
    with db() as c:
        _deliv_table(c)
        c.execute("UPDATE delivery_jobs SET status = ?, log = ?, path = ?, done_at = ? WHERE id = ?",
                  ("done" if body.get("ok") else "error", str(body.get("log") or "")[:4000], str(body.get("path") or "")[:500], now(), jid))
    if body.get("ok"):
        import shutil
        shutil.rmtree(DELIV_DIR / str(jid), ignore_errors=True)
    return {"ok": True}


@app.get("/api/customs-doc/{src}/{sid}")
def customs_doc_file(src: str, sid: int, _: dict = Depends(current_user)):
    """원본 PDF 보기."""
    p = _doc_path("lot" if src == "lot" else "imp", sid)
    if not p.exists():
        raise HTTPException(404, "파일이 없습니다.")
    return Response(content=p.read_bytes(), media_type="application/pdf")

# ---- 📦 통관 건(통관서류 폴더) ↔ 원가계산서 맞추기: 통관서류는 있는데 원가계산서가 없는 건 찾기
_CASE_WORDS = re.compile(r"\b(?:N-?DG|DG|PSS|by\s+sea|by\s+air|FCC|Tin)\b|\d+\s*월(?:\s*\d+\s*일)?|\d*\s*공장|\d\s*공\b|\d+\s*종|"
                         r"식|향|서울|재고|추가|신규|블렌티드|납기|샘플|통관|목록|유상|선적|전|외|용", re.I)
_CASE_NUM = re.compile(r"(?<!\S)[\d.,]+\s*(?:kg|g|l|ml|ea)?(?!\S)", re.I)   # 따로 떨어진 숫자·중량만 (2,3,5,6-… 은 그대로)


def _case_item_names(items: str) -> list:
    """'DG, Allyl heptanoate 360kg, L-borneol 200kg' → ['Allyl heptanoate', 'L-borneol'] (2-trans,4-trans-… 처럼 이름 안 쉼표는 그대로)."""
    t = re.sub(r"\((?:[^()]*CAS[^()]*|[A-Z]\d{2,4}\b[^()]*)\)", " ", items or "", flags=re.I)   # (D009, CAS No. …) 같은 괄호 속은 뺌
    out = []
    for part in re.split(r",\s+|\s*\+\s*|\s/\s|→", t):
        x = _CASE_NUM.sub(" ", _CASE_WORDS.sub(" ", part))
        x = re.sub(r"\s+", " ", x).strip(" -_,.")
        if len(re.sub(r"[^A-Za-z가-힣]", "", x)) >= 3:
            out.append(x)
    return out


def case_cost_status(c, since_days: int = 400) -> list:
    """통관서류 건 폴더마다 원가계산서가 있는지: 같은 회사(공급사 이름 표기가 달라도) · 통관일 ±15일 · 품목 이름."""
    today = datetime.now()
    sheets = {}
    for r in c.execute("SELECT filename, supplier, customs_date, item FROM cost_sheets"):
        sh = sheets.setdefault(r["filename"], {"filename": r["filename"], "supplier": r["supplier"], "date": r["customs_date"], "items": []})
        sh["items"].append(r["item"])
    sheets = [x for x in sheets.values() if _valid_date(x["date"])]
    for x in sheets:
        x["od"] = datetime.strptime(x["date"], "%Y-%m-%d").toordinal()
    sup_alias = cost_sup_alias(c)
    _case_auto_table(c)
    case_auto = {r["path"]: dict(r) for r in c.execute("SELECT * FROM case_auto")}
    out = []
    for cs in case_folders(c):
        folder, sup = cs["folder"], cs["supplier"]
        try:
            d = datetime.strptime(cs["date"], "%Y-%m-%d")
        except ValueError:
            d = None
        if d and (today - d).days > since_days:
            continue
        names = _case_item_names(cs["items"])
        sups = [sup] + [v for k, v in sup_alias.items() if _sup_same(k, sup)]
        near = [x for x in sheets if d and abs(x["od"] - d.toordinal()) <= 15
                and any(_sup_same(s_, x["supplier"]) or _sup_same(s_, cost_file_supplier(x["filename"]) or "") for s_ in sups)]
        best, best_hit = None, -1
        for x in near:
            hit = sum(1 for n in names if any(_item_same(n, it) for it in x["items"]))
            if hit > best_hit:
                best, best_hit = x, hit
        note = []
        if re.search(r"PSS|샘플|목록\s*통관|sample", folder, re.I):
            note.append("샘플·PSS·목록통관 — 원가계산서를 안 만드는 경우가 많음")
        cn = courier_name(folder + " " + " ".join(f["name"] for f in cs["files"]))
        if cn:
            note.append(f"{cn} 특송 — 관세사 정산서 없음, 특송사 청구서로")
        if re.search(r"선적\s*전|출고\s*전", folder) or (d is None):
            note.append("아직 선적·통관 전")
        elif d and (today - d).days <= 30:
            note.append(f"통관 {(today - d).days}일 전 — 아직 원가계산서를 안 만들었을 수 있음")
        auto0 = case_auto.get(cs["path"])
        if best and auto0 and auto0["status"] == "auto" and best["filename"] == auto0["cost_filename"]:
            status = "none"          # 자동으로 만든 것 — 확인 전이라 '확인 필요' 로 보여 줌 (아래에서 auto 로)
        elif best and (best_hit > 0 or not names):
            status = "ok"
        elif best:
            status = "item_diff"
            note.insert(0, f"같은 공급사·날짜 원가계산서는 있는데 품목이 다름: {best['filename']} ({', '.join(best['items'][:4])})")
        else:
            status = "none"
            other = [x for x in sheets if d and abs(x["od"] - d.toordinal()) <= 15 and any(_item_same(n, it) for n in names for it in x["items"])]
            if other:
                note.insert(0, f"품목·날짜가 맞는 원가계산서가 다른 공급사 이름으로 있음: {other[0]['filename']} (공급사 '{other[0]['supplier']}')")
            elif d:   # 같은 공급사·품목의 예전 원가계산서 (이번 건은 아직 안 만든 것)
                prev = [x for x in sheets if x["od"] < d.toordinal() - 15 and any(_sup_same(s_, x["supplier"]) for s_ in sups)
                        and any(_item_same(n, it) for n in names for it in x["items"])]
                if prev:
                    p_ = max(prev, key=lambda x: x["od"])
                    note.append(f"같은 품목 예전 원가계산서는 있음: {p_['date']} ({p_['filename']}) — 이번 건은 아직 안 만든 것으로 보임")
        auto = case_auto.get(cs["path"])
        if auto and auto["status"] == "auto" and status != "ok":
            status = "auto"
        out.append({"path": cs["path"], "supplier": sup, "folder": folder, "date": cs["date"], "items": names, "status": status,
                    "auto_file": auto["cost_filename"] if auto else "", "auto_error": auto["error"] if auto else "",
                    "skip_hint": bool(re.search(r"PSS|샘플|목록\s*통관|sample|선적\s*전|출고\s*전", folder, re.I)) or d is None,
                    "sheet": best["filename"] if best and status != "none" else "", "note": " · ".join(note)})
    out.sort(key=lambda x: x["date"] or "", reverse=True)
    return out


@app.get("/api/costs/cases")
def costs_cases(days: int = 400, user: dict = Depends(current_user)):
    """통관서류 건 폴더 중 원가계산서가 없는 것 (이유 짐작과 함께)."""
    with db() as c:
        if not can_see_cost(c, user):
            raise HTTPException(403, "이익 분석은 관리자만 볼 수 있습니다.")
        rows = case_cost_status(c, days)
    miss = [r for r in rows if r["status"] != "ok"]
    return {"total": len(rows), "ok": len(rows) - len(miss), "missing": miss, "ai": ai_mail.enabled(), "running": CASE_LOCK.locked()}


def _case_auto_table(c):
    c.execute("""CREATE TABLE IF NOT EXISTS case_auto (path TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT '',
        cost_filename TEXT NOT NULL DEFAULT '', extract TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)""")


CASE_LOCK = threading.Lock()


def _case_files(c, path: str) -> list:
    """통관서류 건 폴더에서 원가계산서에 쓸 서류 (필증 먼저, 인보이스·송금증·정산서 등) + 같은 건 정산서 PDF."""
    cs = next((x for x in case_folders(c) if x["path"] == path), None)
    if not cs:
        raise HTTPException(404, "통관서류 폴더를 찾지 못했습니다.")
    skip = re.compile(r"사진|라벨|label|msds|sds|coa|성적서|확인증|spec|규격", re.I)
    files = [f for f in cs["files"] if f["kind"] in ("decl", "other") and not skip.search(f["name"])]
    order = lambda f: (0 if f["kind"] == "decl" else 1 if re.search(r"invoice|인보이스|c\.?i\b", f["name"], re.I) else
                       2 if _COURIER.search(f["name"]) or re.search(r"청구|세금계산서|tax", f["name"], re.I) else
                       3 if re.search(r"송금|remit|외국환", f["name"], re.I) else 4)
    files.sort(key=order)
    out, size = [], 0
    for n, b in _imp_doc_files([f["id"] for f in files[:8]], tag=False):
        if size + len(b) > 18 * 1024 * 1024:
            break
        size += len(b)
        out.append((n, b))
    # 같은 건의 정산서(통관수수료) — 같은 공급사, 폴더 날짜 −5~+40일, 청구서 말고 정산서.
    # FedEx·UPS·DHL 특송 건은 관세사 정산서가 없음 — 특송사 청구서(운임·관세·수수료)가 폴더에 있으면 그게 정산서 역할
    cs["courier"] = courier_name(cs["folder"] + " " + " ".join(f["name"] for f in cs["files"]))
    try:
        if cs["courier"]:
            raise ValueError
        d = datetime.strptime(cs["date"], "%Y-%m-%d")
        for s_ in _settle_match(c):
            if s_["kind"] != "settle" or not s_["doc_date"] or not _sup_same(s_["supplier"], cs["supplier"]):
                continue
            gap = (datetime.strptime(s_["doc_date"], "%Y-%m-%d") - d).days
            f = SETTLE_DIR / f"{s_['id']}.pdf"
            if -5 <= gap <= 40 and f.exists() and size + f.stat().st_size <= 22 * 1024 * 1024:
                out.append((f"정산서_{s_['filename'].split('/')[-1]}", f.read_bytes()))
                break
    except ValueError:
        pass
    if not out:
        raise HTTPException(400, "이 폴더에 원가계산서를 만들 서류(수입신고필증·인보이스)가 없습니다.")
    return out, cs


def case_read(path: str) -> dict:
    """통관서류 건 폴더의 서류를 AI 로 읽어 원가계산서 입력값 (한 번 읽으면 저장)."""
    with db() as c:
        _case_auto_table(c)
        row = c.execute("SELECT extract FROM case_auto WHERE path = ?", (path,)).fetchone()
        if row and row["extract"]:
            return json.loads(row["extract"])
        files, cs = _case_files(c, path)
    blocks = [b for b in (_ai_file_block(n, d) for n, d in files) if b]
    with AI_LOCK:
        r = ai_mail.extract_costs(blocks)
    if not r.get("supplier"):
        r["supplier"] = cs["supplier"]
    has_settle = any(n.startswith("정산서_") for n, _ in files)
    if cs.get("courier"):
        r["mode"] = cs["courier"] if cs["courier"] != "Courier" else (r.get("mode") or "Courier")
        warn = ("" if any(_COURIER.search(n) or re.search(r"청구|세금계산서|tax", n, re.I) for n, _ in files)
                else f" — {cs['courier']} 특송 건: 특송사 청구서(운임·관세·수수료)가 폴더에 없어 운임 등이 빠졌을 수 있음")
    else:
        warn = "" if has_settle else " — 정산서가 없어 통관수수료(운송료·창고료 등)가 빠졌을 수 있음"
    r["notes"] = ((r.get("notes") or "") + f" (읽은 서류: {', '.join(n for n, _ in files)})" + warn).strip()
    with db() as c:
        c.execute("INSERT INTO case_auto (path, status, extract, error, updated_at) VALUES (?, 'read', ?, '', ?)"
                  " ON CONFLICT(path) DO UPDATE SET extract = excluded.extract, error = '', updated_at = excluded.updated_at",
                  (path, json.dumps(r, ensure_ascii=False), now()))
    return r


@app.post("/api/costs/cases/read")
async def costs_case_read(body: dict, user: dict = Depends(current_user)):
    """🤖 이 통관 건의 서류를 AI 로 읽어 원가계산서 칸을 채움 (창에서 확인하고 저장)."""
    path = str(body.get("path") or "")
    with db() as c:
        if not can_see_cost(c, user):
            raise HTTPException(403, "이익 분석은 관리자만 볼 수 있습니다.")
        if body.get("again"):
            _case_auto_table(c)
            c.execute("UPDATE case_auto SET extract = '' WHERE path = ?", (path,))
    if not ai_mail.enabled():
        raise HTTPException(400, "AI 키가 없어 서류를 읽을 수 없습니다.")
    try:
        r = await asyncio.to_thread(case_read, path)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, f"서류를 읽지 못했습니다: {e}")
    body2 = settle_body(r)      # 송금 폴더 이름의 송금환율·송금전신료·외화 비용을 반영한 값으로 창을 채움
    return {**r, "remit_date": body2.remit_date, "remit_rate": body2.remit_rate,
            "fees": [{"name": f.name, "amount": f.amount, "amount_fx": f.amount_fx} for f in body2.fees]}


def case_auto_run(paths: list):
    """고른 통관 건마다 AI 로 읽어 원가계산서를 자동 작성(확인 필요)."""
    if not CASE_LOCK.acquire(blocking=False):
        return
    made = []
    try:
        for p_ in paths[:60]:
            try:
                r = case_read(p_)
                body = settle_body(r)
                res = cost_compute(body)
                with db() as c:
                    cost_save(c, body, res)
                    c.execute("UPDATE case_auto SET status = 'auto', cost_filename = ?, error = '', updated_at = ? WHERE path = ?",
                              (res["filename"], now(), p_))
                made.append(f"{body.supplier} {body.customs_date[5:]}")
            except Exception as e:
                msg = e.detail if isinstance(e, HTTPException) else str(e)
                with db() as c:
                    c.execute("INSERT INTO case_auto (path, status, error, updated_at) VALUES (?, 'error', ?, ?)"
                              " ON CONFLICT(path) DO UPDATE SET status = 'error', error = excluded.error, updated_at = excluded.updated_at",
                              (p_, str(msg)[:300], now()))
        if made:
            with db() as c:
                for u in c.execute("SELECT id FROM users WHERE role = 'admin' AND active = 1"):
                    notify(c, u["id"], f"🧮 통관서류로 원가계산서 자동 작성 {len(made)}건: {', '.join(made[:4])}{' 외' if len(made) > 4 else ''}"
                                       " — 송금환율·통관수수료 확인 필요 (이익분석 → 원가 체크 → 📦)")
    finally:
        CASE_LOCK.release()


@app.post("/api/costs/cases/auto")
def costs_case_auto(body: dict, user: dict = Depends(admin_user)):
    paths = [str(p_) for p_ in (body.get("paths") or []) if p_][:60]
    if not paths:
        raise HTTPException(400, "만들 건이 없습니다.")
    if not ai_mail.enabled():
        raise HTTPException(400, "AI 키가 없어 서류를 읽을 수 없습니다.")
    if CASE_LOCK.locked():
        raise HTTPException(409, "이미 자동 작성 중입니다.")
    threading.Thread(target=case_auto_run, args=(paths,), daemon=True).start()
    return {"ok": True, "n": len(paths)}


@app.post("/api/costs/cases/confirm")
def costs_case_confirm(body: dict, user: dict = Depends(current_user)):
    """자동 작성한 원가계산서를 확인·저장했으면 '확인 필요' 에서 뺌."""
    with db() as c:
        _case_auto_table(c)
        c.execute("UPDATE case_auto SET status = 'done', updated_at = ? WHERE path = ?", (now(), str(body.get("path") or "")))
    return {"ok": True}


# ---- 💬 AI 채팅: TeamHub 자료를 말로 물어보기 (AI 는 데이터베이스를 읽기만)
import ai_chat

AI_PROGRESS = {}    # 대화 id → 지금 하는 일 (화면 표시용)


def _ai_table(c):
    c.execute("""CREATE TABLE IF NOT EXISTS ai_chats (
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, title TEXT NOT NULL DEFAULT '',
        messages TEXT NOT NULL DEFAULT '[]', display TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL DEFAULT 'done',
        error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
    if "prefix" not in {r[1] for r in c.execute("PRAGMA table_info(ai_chats)")}:
        c.execute("ALTER TABLE ai_chats ADD COLUMN prefix TEXT NOT NULL DEFAULT ''")   # 대화마다 처음 만든 시스템 글·도구


def _ai_case_status(inp: dict) -> dict:
    with db() as c:
        rows = case_cost_status(c, int(inp.get("days") or 400))
    sup = (inp.get("supplier") or "").strip()
    if sup:
        rows = [r for r in rows if _sup_same(sup, r["supplier"]) or sup.lower() in r["supplier"].lower()]
    miss = [r for r in rows if r["status"] != "ok"]
    return {"cases": len(rows), "with_cost_sheet": len(rows) - len(miss), "missing": miss[:150]}


def _ai_extra_tools(user: dict, can_cost: bool) -> dict:
    """run_sql 말고 TeamHub 계산을 그대로 쓰는 도구 — 원가 체크처럼 규칙이 복잡한 것."""
    if not can_cost:
        return {}
    return {"cost_trace": {
        "def": {"name": "cost_trace",
                "description": "일계장(또는 판매) 한 줄에 대해 TeamHub 원가 체크가 원가계산서를 어떻게 찾는지(못 찾는 이유 포함) 단계별로 보여줍니다. "
                               "'왜 원가계산서를 못 찾아?' 같은 질문에 쓰세요.",
                "input_schema": {"type": "object", "properties": {
                    "item": {"type": "string", "description": "품목 (일계장에 적힌 그대로)"},
                    "date": {"type": "string", "description": "판매일 YYYY-MM-DD"},
                    "supplier": {"type": "string", "description": "일계장 매입처 칸 그대로 (예: 'ZJC 260807')"},
                    "purpose": {"type": "string", "description": "무엇을 알아보려는지 한 줄"}},
                    "required": ["item", "date", "supplier", "purpose"], "additionalProperties": False}, "strict": True},
        "run": lambda inp: costs_why(item=inp.get("item", ""), date=inp.get("date", ""), supplier=inp.get("supplier", ""), user=user)},
        "case_cost_status": {
            "def": {"name": "case_cost_status",
                    "description": "통관서류 건 폴더(공급사/YYMMDD (품목…))마다 원가계산서가 있는지 TeamHub 규칙(같은 회사 — 공급사 이름 표기가 달라도, "
                                   "통관일 ±15일, 품목 이름 비교)으로 확인합니다. '원가계산서 없는 통관 건' 질문에는 run_sql 로 직접 맞추지 말고 이것을 쓰세요. "
                                   "결과의 status: ok(있음) / item_diff(같은 공급사·날짜 원가계산서는 있는데 품목이 다름) / none(없음), note 에 짐작되는 이유.",
                    "input_schema": {"type": "object", "properties": {
                        "days": {"type": "integer", "description": "최근 며칠 안의 건만 (기본 400)"},
                        "supplier": {"type": "string", "description": "공급사 이름으로 거르기 (없으면 빈 글자)"},
                        "purpose": {"type": "string", "description": "무엇을 알아보려는지 한 줄"}},
                        "required": ["days", "supplier", "purpose"], "additionalProperties": False}, "strict": True},
            "run": lambda inp: _ai_case_status(inp)}}


@app.get("/api/ai/chats")
def ai_chats(user: dict = Depends(current_user)):
    with db() as c:
        _ai_table(c)
        rows = [dict(r) for r in c.execute("SELECT id, title, status, updated_at FROM ai_chats WHERE user_id = ? ORDER BY updated_at DESC LIMIT 50",
                                          (user["id"],))]
    return {"enabled": ai_mail.enabled(), "chats": rows}


@app.get("/api/ai/chats/{cid}")
def ai_chat_get(cid: int, user: dict = Depends(current_user)):
    with db() as c:
        _ai_table(c)
        r = c.execute("SELECT * FROM ai_chats WHERE id = ? AND user_id = ?", (cid, user["id"])).fetchone()
    if not r:
        raise HTTPException(404, "대화가 없습니다.")
    status, err = r["status"], r["error"]
    if status == "running" and cid not in ai_chat._RUNNING:   # 서버가 다시 시작되면서 멈춘 것
        status, err = "error", "서버가 다시 시작되어 답을 만들다 멈췄습니다. 다시 물어봐 주세요."
    return {"id": r["id"], "title": r["title"], "status": status, "error": err, "display": json.loads(r["display"]),
            "progress": (AI_PROGRESS.get(cid) or {}).get("status", "") if status == "running" else "",
            "partial": (AI_PROGRESS.get(cid) or {}).get("text", "") if status == "running" else ""}


@app.delete("/api/ai/chats/{cid}")
def ai_chat_delete(cid: int, user: dict = Depends(current_user)):
    with db() as c:
        _ai_table(c)
        c.execute("DELETE FROM ai_chats WHERE id = ? AND user_id = ? AND status != 'running'", (cid, user["id"]))
    return {"ok": True}


@app.post("/api/ai/chat")
def ai_chat_ask(body: dict, user: dict = Depends(current_user)):
    """{chat_id?, text} → 뒤에서 답을 만들기 시작하고 대화 id 를 돌려줌 (화면은 GET 으로 상태를 물어봄)."""
    text = str(body.get("text") or "").strip()[:4000]
    if not text:
        raise HTTPException(400, "질문을 적어 주세요.")
    if not ai_mail.enabled():
        raise HTTPException(400, "AI 키가 없어 쓸 수 없습니다. 관리자가 서버에 AI 키를 넣어야 합니다.")
    cid = int(body.get("chat_id") or 0)
    with db() as c:
        _ai_table(c)
        can_cost = can_see_cost(c, user)
        if cid:
            r = c.execute("SELECT * FROM ai_chats WHERE id = ? AND user_id = ?", (cid, user["id"])).fetchone()
            if not r:
                raise HTTPException(404, "대화가 없습니다.")
            if r["status"] == "running" and cid in ai_chat._RUNNING:
                raise HTTPException(409, "앞 질문에 아직 답하는 중입니다.")
            display = json.loads(r["display"])
        else:
            cid = c.execute("INSERT INTO ai_chats (user_id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
                            (user["id"], text[:60], now(), now())).lastrowid
            display = []
        display.append({"role": "user", "text": text, "at": now()})
        c.execute("UPDATE ai_chats SET display = ?, status = 'running', error = '', updated_at = ? WHERE id = ?",
                  (json.dumps(display, ensure_ascii=False), now(), cid))

    def work():
        AI_PROGRESS[cid] = {"status": "생각하는 중", "text": ""}

        def prog(status, text):
            cur = AI_PROGRESS.get(cid) or {}
            AI_PROGRESS[cid] = {"status": status if status is not None else cur.get("status", ""),
                                "text": text if text is not None else cur.get("text", "")}
        try:
            extra = _ai_extra_tools(user, can_cost)
            with db() as c:
                row = c.execute("SELECT messages, prefix FROM ai_chats WHERE id = ?", (cid,)).fetchone()
                hist = json.loads(row[0])
                prefix = json.loads(row[1]) if row[1] else None
                if not prefix:      # 이 대화의 첫 질문 (또는 예전 대화) → 지금 것으로 정해 두고 계속 씀
                    prefix = ai_chat.make_prefix(DB_PATH, user, can_cost, extra)
                    c.execute("UPDATE ai_chats SET prefix = ? WHERE id = ?", (json.dumps(prefix, ensure_ascii=False), cid))
            msgs, final, used = ai_chat.answer(DB_PATH, hist, text, user, can_cost, extra, progress=prog, prefix=prefix)
            with db() as c:
                d = json.loads(c.execute("SELECT display FROM ai_chats WHERE id = ?", (cid,)).fetchone()[0])
                d.append({"role": "assistant", "text": final, "queries": [{"purpose": a, "sql": b} for a, b in used], "at": now()})
                c.execute("UPDATE ai_chats SET messages = ?, display = ?, status = 'done', updated_at = ? WHERE id = ?",
                          (json.dumps(msgs, ensure_ascii=False, default=str), json.dumps(d, ensure_ascii=False), now(), cid))
        except Exception as e:
            print(f"[ai-chat] {cid}: {e}", flush=True)
            with db() as c:
                d = json.loads(c.execute("SELECT display FROM ai_chats WHERE id = ?", (cid,)).fetchone()[0])
                d.append({"role": "assistant", "text": f"⚠ 답을 만들지 못했습니다: {str(e)[:300]}", "error": True, "at": now()})
                c.execute("UPDATE ai_chats SET display = ?, status = 'error', error = ?, updated_at = ? WHERE id = ?",
                          (json.dumps(d, ensure_ascii=False), str(e)[:500], now(), cid))
        finally:
            AI_PROGRESS.pop(cid, None)

    if not ai_chat.start(cid, work):
        raise HTTPException(409, "앞 질문에 아직 답하는 중입니다.")
    return {"chat_id": cid}


if __name__ == "__main__":
    uvicorn.run(app, host=os.getenv("HOST", "0.0.0.0"), port=int(os.getenv("PORT", "8100")),
                proxy_headers=True, forwarded_allow_ips="127.0.0.1")
