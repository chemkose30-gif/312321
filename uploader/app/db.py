"""SQLite 저장소: 연결된 계정 / 업로드 작업 / 플랫폼별 대상."""
import json
import sqlite3
import threading
import time
import uuid
from typing import Any

from .config import DB_PATH, decrypt, encrypt

_lock = threading.Lock()
_conn: sqlite3.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id            TEXT PRIMARY KEY,
    platform      TEXT NOT NULL,
    external_id   TEXT NOT NULL,
    name          TEXT NOT NULL,
    label         TEXT,
    category      TEXT,
    avatar        TEXT,
    access_token  TEXT,
    refresh_token TEXT,
    expires_at    REAL,
    meta          TEXT NOT NULL DEFAULT '{}',
    created_at    REAL NOT NULL,
    UNIQUE (platform, external_id)
);

CREATE TABLE IF NOT EXISTS jobs (
    id          TEXT PRIMARY KEY,
    created_at  REAL NOT NULL,
    title       TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    hashtags    TEXT NOT NULL DEFAULT '[]',
    video_path  TEXT NOT NULL,
    video_name  TEXT NOT NULL,
    video_size  INTEGER NOT NULL DEFAULT 0,
    thumb_path  TEXT,
    media_token TEXT NOT NULL DEFAULT '',
    options     TEXT NOT NULL DEFAULT '{}',
    status      TEXT NOT NULL DEFAULT 'pending',
    scheduled_at REAL
);

CREATE TABLE IF NOT EXISTS job_targets (
    id         TEXT PRIMARY KEY,
    job_id     TEXT NOT NULL,
    platform   TEXT NOT NULL,
    account_id TEXT NOT NULL,
    title      TEXT,
    retry_at   REAL,
    retry_count INTEGER NOT NULL DEFAULT 0,
    status     TEXT NOT NULL DEFAULT 'pending',
    progress   INTEGER NOT NULL DEFAULT 0,
    message    TEXT NOT NULL DEFAULT '',
    remote_id  TEXT,
    url        TEXT,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS media (
    id          TEXT PRIMARY KEY,
    token       TEXT NOT NULL UNIQUE,
    path        TEXT NOT NULL,
    name        TEXT NOT NULL,
    size        INTEGER NOT NULL,
    content_type TEXT NOT NULL DEFAULT 'video/mp4',
    thumb_path  TEXT,
    created_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS channel_sets (
    id             TEXT PRIMARY KEY,
    name           TEXT NOT NULL,
    accounts       TEXT NOT NULL DEFAULT '[]',
    category       TEXT,
    title_template TEXT,
    created_at     REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS oauth_states (
    state      TEXT PRIMARY KEY,
    provider   TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS stats (
    target_id  TEXT NOT NULL,
    day        TEXT NOT NULL,          -- YYYY-MM-DD (한국 시간)
    views      INTEGER NOT NULL DEFAULT 0,
    watch_sec  INTEGER NOT NULL DEFAULT 0,
    likes      INTEGER NOT NULL DEFAULT 0,
    comments   INTEGER NOT NULL DEFAULT 0,
    shares     INTEGER NOT NULL DEFAULT 0,
    fetched_at REAL NOT NULL,
    PRIMARY KEY (target_id, day)
);

-- 각 채널에 실제로 올라가 있는 영상 목록. 앱으로 올린 것뿐 아니라
-- 사용자가 유튜브에서 직접 올린 것까지 들어온다(주간 집계에 쓴다).
CREATE TABLE IF NOT EXISTS channel_uploads (
    account_id   TEXT NOT NULL,
    remote_id    TEXT NOT NULL,
    published_at REAL NOT NULL,
    title        TEXT NOT NULL DEFAULT '',
    fetched_at   REAL NOT NULL,
    PRIMARY KEY (account_id, remote_id)
);

CREATE INDEX IF NOT EXISTS idx_targets_job ON job_targets(job_id);
CREATE INDEX IF NOT EXISTS idx_stats_day ON stats(day);
CREATE INDEX IF NOT EXISTS idx_uploads_at ON channel_uploads(published_at);
CREATE INDEX IF NOT EXISTS idx_targets_updated ON job_targets(updated_at);
CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created_at);
"""


def connect() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        # WAL 이 아니면 쓰는 동안 읽기가 막힌다. 6시간마다 도는 수집이 수천 줄을
        # 쓰는데, 그때 성과 화면이 그 뒤에 줄을 서게 된다. 네트워크 디스크에서는
        # 커밋 한 번의 비용도 커서 차이가 크다.
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA synchronous=NORMAL")
        _conn.execute("PRAGMA busy_timeout=5000")
        _conn.row_factory = sqlite3.Row
        _conn.executescript(SCHEMA)
        _migrate(_conn)
        _conn.commit()
    return _conn


def _migrate(conn: sqlite3.Connection) -> None:
    """이전 버전 DB에 없는 컬럼을 채운다."""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(accounts)")}
    if "label" not in columns:
        conn.execute("ALTER TABLE accounts ADD COLUMN label TEXT")
    if "category" not in columns:
        conn.execute("ALTER TABLE accounts ADD COLUMN category TEXT")

    # 토큰 갱신이 실패하면 그 사유를 남긴다. 유튜브처럼 '자동 갱신' 으로 보이는
    # 계정도 실제로는 연결이 끊겨 있을 수 있어서, 그걸 화면에 띄우려면 필요하다.
    if "token_error" not in columns:
        conn.execute("ALTER TABLE accounts ADD COLUMN token_error TEXT")
    if "token_error_at" not in columns:
        conn.execute("ALTER TABLE accounts ADD COLUMN token_error_at REAL")

    set_columns = {row["name"] for row in conn.execute("PRAGMA table_info(channel_sets)")}
    if "category" not in set_columns:
        conn.execute("ALTER TABLE channel_sets ADD COLUMN category TEXT")
    if "title_template" not in set_columns:
        conn.execute("ALTER TABLE channel_sets ADD COLUMN title_template TEXT")

    job_columns = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)")}
    if "scheduled_at" not in job_columns:
        conn.execute("ALTER TABLE jobs ADD COLUMN scheduled_at REAL")

    target_columns = {row["name"] for row in conn.execute("PRAGMA table_info(job_targets)")}
    if "title" not in target_columns:
        conn.execute("ALTER TABLE job_targets ADD COLUMN title TEXT")
    if "retry_at" not in target_columns:
        conn.execute("ALTER TABLE job_targets ADD COLUMN retry_at REAL")
    if "retry_count" not in target_columns:
        conn.execute("ALTER TABLE job_targets ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0")


def _exec(sql: str, params: tuple = ()) -> sqlite3.Cursor:
    with _lock:
        cur = connect().execute(sql, params)
        connect().commit()
        return cur


def _exec_many(sql: str, rows: list[tuple]) -> None:
    """여러 줄을 한 번의 커밋으로 쓴다."""
    with _lock:
        conn = connect()
        conn.executemany(sql, rows)
        conn.commit()


def _rows(sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    with _lock:
        return connect().execute(sql, params).fetchall()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


# ── OAuth state ──────────────────────────────────────────────
def save_state(state: str, provider: str) -> None:
    _exec("INSERT OR REPLACE INTO oauth_states VALUES (?,?,?)", (state, provider, time.time()))
    # 10분 지난 state 정리.
    _exec("DELETE FROM oauth_states WHERE created_at < ?", (time.time() - 600,))


def pop_state(state: str) -> str | None:
    rows = _rows("SELECT provider FROM oauth_states WHERE state=?", (state,))
    if not rows:
        return None
    _exec("DELETE FROM oauth_states WHERE state=?", (state,))
    return rows[0]["provider"]


# ── accounts ─────────────────────────────────────────────────
def _account_dict(row: sqlite3.Row, *, with_tokens: bool = False) -> dict[str, Any]:
    data = {
        "id": row["id"],
        "platform": row["platform"],
        "external_id": row["external_id"],
        "name": row["name"],
        "label": row["label"],
        "display_name": row["label"] or row["name"],
        "category": row["category"] or "",
        "linked": bool(row["access_token"]),
        # 값은 내보내지 않고, 갱신용 토큰을 가지고 있는지만 알려준다
        "has_refresh": bool(row["refresh_token"]),
        "token_error": _col(row, "token_error"),
        "token_error_at": _col(row, "token_error_at"),
        "manual": bool(json.loads(row["meta"] or "{}").get("manual")),
        # 인스타는 연결 방식이 두 가지라 계정마다 다를 수 있다
        "auth": json.loads(row["meta"] or "{}").get("auth") or "",
        "avatar": row["avatar"],
        "expires_at": row["expires_at"],
        "meta": json.loads(row["meta"] or "{}"),
        "created_at": row["created_at"],
    }
    if with_tokens:
        data["access_token"] = decrypt(row["access_token"])
        data["refresh_token"] = decrypt(row["refresh_token"])
    return data


def upsert_account(
    platform: str,
    external_id: str,
    name: str,
    *,
    avatar: str | None = None,
    access_token: str | None = None,
    refresh_token: str | None = None,
    expires_at: float | None = None,
    meta: dict | None = None,
) -> str:
    existing = _rows(
        "SELECT id, refresh_token FROM accounts WHERE platform=? AND external_id=?",
        (platform, external_id),
    )
    account_id = existing[0]["id"] if existing else new_id("acc")
    # 재연결 시 refresh_token이 안 오는 경우(구글)에는 기존 값을 유지한다.
    refresh_enc = encrypt(refresh_token) if refresh_token else (existing[0]["refresh_token"] if existing else "")
    _exec(
        """INSERT INTO accounts (id, platform, external_id, name, avatar, access_token,
                                 refresh_token, expires_at, meta, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(platform, external_id) DO UPDATE SET
             name=excluded.name, avatar=excluded.avatar, access_token=excluded.access_token,
             refresh_token=excluded.refresh_token, expires_at=excluded.expires_at, meta=excluded.meta""",
        (
            account_id, platform, external_id, name, avatar, encrypt(access_token),
            refresh_enc, expires_at, json.dumps(meta or {}, ensure_ascii=False), time.time(),
        ),
    )
    return account_id


def list_accounts(*, with_tokens: bool = False) -> list[dict]:
    rows = _rows("SELECT * FROM accounts ORDER BY created_at")
    return [_account_dict(r, with_tokens=with_tokens) for r in rows]


def get_account(account_id: str, *, with_tokens: bool = True) -> dict | None:
    rows = _rows("SELECT * FROM accounts WHERE id=?", (account_id,))
    return _account_dict(rows[0], with_tokens=with_tokens) if rows else None


def update_account_tokens(
    account_id: str, access_token: str, refresh_token: str | None, expires_at: float | None
) -> None:
    if refresh_token:
        _exec(
            "UPDATE accounts SET access_token=?, refresh_token=?, expires_at=? WHERE id=?",
            (encrypt(access_token), encrypt(refresh_token), expires_at, account_id),
        )
    else:
        _exec(
            "UPDATE accounts SET access_token=?, expires_at=? WHERE id=?",
            (encrypt(access_token), expires_at, account_id),
        )


def set_account_label(account_id: str, label: str) -> None:
    _exec("UPDATE accounts SET label=? WHERE id=?", (label or None, account_id))


def set_account_category(account_id: str, category: str) -> None:
    _exec("UPDATE accounts SET category=? WHERE id=?", (category or None, account_id))


def list_categories() -> list[str]:
    rows = _rows(
        "SELECT DISTINCT category FROM accounts WHERE category IS NOT NULL AND category <> ''"
        " ORDER BY category"
    )
    return [r["category"] for r in rows]


def count_accounts(platform: str) -> int:
    return _rows("SELECT COUNT(*) AS n FROM accounts WHERE platform=?", (platform,))[0]["n"]


def delete_account(account_id: str) -> None:
    _exec("DELETE FROM accounts WHERE id=?", (account_id,))


def delete_platform_accounts(platform: str) -> None:
    _exec("DELETE FROM accounts WHERE platform=?", (platform,))


# ── jobs ─────────────────────────────────────────────────────
def create_job(
    *,
    title: str,
    description: str,
    hashtags: list[str],
    video_path: str,
    video_name: str,
    video_size: int,
    thumb_path: str | None,
    media_token: str,
    options: dict,
    scheduled_at: float | None = None,
) -> str:
    job_id = new_id("job")
    _exec(
        """INSERT INTO jobs (id, created_at, title, description, hashtags, video_path, video_name,
                             video_size, thumb_path, media_token, options, status, scheduled_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            job_id, time.time(), title, description, json.dumps(hashtags, ensure_ascii=False),
            video_path, video_name, video_size, thumb_path, media_token,
            json.dumps(options, ensure_ascii=False),
            "scheduled" if scheduled_at else "pending",
            scheduled_at,
        ),
    )
    return job_id


def add_target(job_id: str, platform: str, account_id: str, title: str = "") -> str:
    target_id = new_id("tgt")
    _exec(
        "INSERT INTO job_targets (id, job_id, platform, account_id, title,"
        " status, progress, message, updated_at)"
        " VALUES (?,?,?,?,?,'pending',0,'대기 중',?)",
        (target_id, job_id, platform, account_id, title or None, time.time()),
    )
    return target_id


def update_target(
    target_id: str,
    *,
    status: str | None = None,
    progress: int | None = None,
    message: str | None = None,
    remote_id: str | None = None,
    url: str | None = None,
    retry_at: float | None = None,
    retry_count: int | None = None,
) -> None:
    sets, params = ["updated_at=?"], [time.time()]
    for column, value in (
        ("status", status), ("progress", progress), ("message", message),
        ("remote_id", remote_id), ("url", url), ("retry_at", retry_at),
        ("retry_count", retry_count),
    ):
        if value is not None:
            sets.append(f"{column}=?")
            params.append(value)
    params.append(target_id)
    _exec(f"UPDATE job_targets SET {', '.join(sets)} WHERE id=?", tuple(params))


def set_job_status(job_id: str, status: str) -> None:
    _exec("UPDATE jobs SET status=? WHERE id=?", (status, job_id))


def _job_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "created_at": row["created_at"],
        "title": row["title"],
        "description": row["description"],
        "hashtags": json.loads(row["hashtags"] or "[]"),
        "video_path": row["video_path"],
        "video_name": row["video_name"],
        "video_size": row["video_size"],
        "thumb_path": row["thumb_path"],
        "media_token": row["media_token"],
        "options": json.loads(row["options"] or "{}"),
        "status": row["status"],
        "scheduled_at": (row["scheduled_at"] if "scheduled_at" in row.keys() else None),
    }


def get_job(job_id: str) -> dict | None:
    rows = _rows("SELECT * FROM jobs WHERE id=?", (job_id,))
    if not rows:
        return None
    job = _job_dict(rows[0])
    job["targets"] = get_targets(job_id)
    return job


def get_target(target_id: str) -> dict | None:
    rows = _rows("SELECT * FROM job_targets WHERE id=?", (target_id,))
    return dict(rows[0]) if rows else None


def get_targets(job_id: str) -> list[dict]:
    rows = _rows("SELECT * FROM job_targets WHERE job_id=? ORDER BY rowid", (job_id,))
    return [dict(r) for r in rows]


def _job_window(since: float | None, until: float | None) -> tuple[str, list]:
    where, params = "", []
    if since:
        where += " AND created_at >= ?"; params.append(since)
    if until:
        where += " AND created_at < ?"; params.append(until)
    return where, params


def count_jobs(since: float | None = None, until: float | None = None) -> int:
    where, params = _job_window(since, until)
    return _rows(f"SELECT COUNT(*) AS c FROM jobs WHERE 1=1{where}", tuple(params))[0]["c"]


def list_jobs(limit: int = 30, offset: int = 0,
              since: float | None = None, until: float | None = None) -> list[dict]:
    where, params = _job_window(since, until)
    rows = _rows(
        f"SELECT * FROM jobs WHERE 1=1{where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
        (*params, limit, offset),
    )
    jobs = []
    for row in rows:
        job = _job_dict(row)
        job.pop("video_path", None)
        job["targets"] = get_targets(job["id"])
        jobs.append(job)
    return jobs


def active_video_paths() -> set[str]:
    """아직 게시 중이거나 재시도를 기다리는 작업의 영상 — 정리에서 제외해야 한다."""
    rows = _rows(
        "SELECT video_path FROM jobs WHERE status IN ('running','pending','retrying','scheduled')"
        " OR id IN (SELECT job_id FROM job_targets WHERE status='retry')"
    )
    return {r["video_path"] for r in rows if r["video_path"]}


def list_scheduled_jobs() -> list[dict]:
    """아직 실행되지 않은 예약 게시 목록(빠른 시각 순)."""
    rows = _rows("SELECT * FROM jobs WHERE status='scheduled' ORDER BY scheduled_at")
    jobs = []
    for row in rows:
        job = _job_dict(row)
        job.pop("video_path", None)
        job["targets"] = get_targets(job["id"])
        jobs.append(job)
    return jobs


def due_scheduled_jobs(now: float) -> list[str]:
    """실행할 때가 된 예약 게시의 id 목록."""
    rows = _rows(
        "SELECT id FROM jobs WHERE status='scheduled' AND scheduled_at IS NOT NULL"
        " AND scheduled_at <= ? ORDER BY scheduled_at",
        (now,),
    )
    return [r["id"] for r in rows]


def set_job_schedule(job_id: str, when: float) -> None:
    _exec("UPDATE jobs SET scheduled_at=? WHERE id=? AND status='scheduled'", (when, job_id))


def delete_job(job_id: str) -> None:
    _exec("DELETE FROM job_targets WHERE job_id=?", (job_id,))
    _exec("DELETE FROM jobs WHERE id=?", (job_id,))


# ── 성과(조회수·시청시간) ────────────────────────────────────
def save_stats(target_id: str, day: str, data: dict) -> None:
    _exec(
        """INSERT INTO stats (target_id, day, views, watch_sec, likes, comments, shares, fetched_at)
           VALUES (?,?,?,?,?,?,?,?)
           ON CONFLICT(target_id, day) DO UPDATE SET
             views=excluded.views, watch_sec=excluded.watch_sec, likes=excluded.likes,
             comments=excluded.comments, shares=excluded.shares, fetched_at=excluded.fetched_at""",
        (
            target_id, day, int(data.get("views") or 0), int(data.get("watch_sec") or 0),
            int(data.get("likes") or 0), int(data.get("comments") or 0),
            int(data.get("shares") or 0), time.time(),
        ),
    )


def published_targets(since: float | None = None) -> list[dict]:
    """게시에 성공해 통계를 볼 수 있는 대상들 (작업 정보까지 붙여서)."""
    sql = (
        "SELECT t.*, j.title AS job_title, j.created_at AS job_created_at,"
        "       j.video_name AS video_name"
        "  FROM job_targets t JOIN jobs j ON j.id = t.job_id"
        " WHERE t.status='success' AND t.remote_id IS NOT NULL AND t.remote_id <> ''"
    )
    params: tuple = ()
    if since:
        sql += " AND j.created_at >= ?"
        params = (since,)
    return [dict(r) for r in _rows(sql + " ORDER BY j.created_at DESC", params)]


def save_channel_uploads(account_id: str, rows: list[dict]) -> int:
    """채널에서 받아온 영상 목록을 저장한다(이미 있으면 갱신).

    수백 줄이 한꺼번에 들어오므로 한 줄씩 커밋하지 않고 한 번에 쓴다.
    (커밋마다 디스크 동기화가 일어나고, 그동안 읽기가 기다린다.)
    """
    now = time.time()
    values = [
        (account_id, rid, float(row.get("published_at") or 0),
         (row.get("title") or "")[:300], now)
        for row in rows
        if (rid := (row.get("remote_id") or "").strip())
    ]
    if not values:
        return 0
    _exec_many(
        """INSERT INTO channel_uploads (account_id, remote_id, published_at, title, fetched_at)
           VALUES (?,?,?,?,?)
           ON CONFLICT(account_id, remote_id) DO UPDATE SET
             published_at=excluded.published_at, title=excluded.title,
             fetched_at=excluded.fetched_at""",
        values,
    )
    return len(values)


def _col(row, name):
    """예전 DB 에 없는 컬럼이면 None."""
    try:
        return row[name]
    except (IndexError, KeyError):
        return None


def set_token_error(account_id: str, message: str | None) -> None:
    """토큰 갱신 실패 사유를 남긴다(성공하면 None 으로 지운다)."""
    _exec(
        "UPDATE accounts SET token_error=?, token_error_at=? WHERE id=?",
        ((message or "")[:400] or None, time.time() if message else None, account_id),
    )


def app_remote_ids() -> set[str]:
    """앱이 올려서 id 를 받아둔 것들 — 직접 올린 것과 구분하는 데 쓴다."""
    rows = _rows(
        "SELECT DISTINCT remote_id FROM job_targets"
        " WHERE status='success' AND remote_id IS NOT NULL AND remote_id <> ''"
    )
    return {r["remote_id"] for r in rows}


def channel_uploads_since(since: float) -> list[dict]:
    rows = _rows(
        "SELECT * FROM channel_uploads WHERE published_at >= ? ORDER BY published_at DESC",
        (since,),
    )
    return [dict(r) for r in rows]


def uploads_fetched_at() -> float:
    rows = _rows("SELECT MAX(fetched_at) AS at FROM channel_uploads")
    return (rows[0]["at"] or 0) if rows else 0


def targets_published_since(since: float) -> list[dict]:
    """그 시각 이후에 올라간 게시 대상만. (주간 집계용)

    예전에는 전부 읽어 파이썬에서 걸렀는데, 기록이 쌓일수록 느려져서
    SQL 에서 자른다.
    """
    return [dict(r) for r in _rows(
        "SELECT t.account_id, t.platform, t.remote_id, t.updated_at, t.job_id"
        "  FROM job_targets t"
        " WHERE t.status='success' AND t.remote_id IS NOT NULL AND t.remote_id <> ''"
        "   AND t.updated_at >= ?",
        (since,),
    )]


def job_publish_times(since: float) -> list[float]:
    """그 시각 이후에 게시가 끝난 작업마다 '마지막으로 올라간 시각' 하나씩.

    영상 개수(같은 영상을 여러 채널에 올려도 하나)를 세는 데 쓴다.
    예전에는 작업 500개를 읽고 작업마다 대상을 또 조회했다(쿼리 501번).
    """
    return [r["at"] for r in _rows(
        "SELECT MAX(t.updated_at) AS at FROM job_targets t"
        " WHERE t.status='success'"
        " GROUP BY t.job_id HAVING at >= ?",
        (since,),
    )]


def latest_stats() -> dict[str, dict]:
    """대상별 가장 최근 통계 한 줄씩."""
    rows = _rows(
        "SELECT s.* FROM stats s JOIN ("
        "  SELECT target_id, MAX(day) AS day FROM stats GROUP BY target_id"
        ") m ON m.target_id = s.target_id AND m.day = s.day"
    )
    return {r["target_id"]: dict(r) for r in rows}


def stats_by_day(days: int = 30) -> list[dict]:
    """최근 N일간 날짜별 합계 (추이 그래프용)."""
    return [dict(r) for r in _rows(
        "SELECT day, SUM(views) AS views, SUM(watch_sec) AS watch_sec"
        "  FROM stats GROUP BY day ORDER BY day DESC LIMIT ?",
        (days,),
    )]


def targets_due_for_retry(now: float) -> list[dict]:
    """다시 시도할 때가 된 대상들."""
    rows = _rows(
        "SELECT * FROM job_targets WHERE status='retry' AND retry_at IS NOT NULL"
        " AND retry_at <= ? ORDER BY retry_at",
        (now,),
    )
    return [dict(r) for r in rows]


def has_pending_retry(job_id: str) -> bool:
    return bool(_rows(
        "SELECT 1 FROM job_targets WHERE job_id=? AND status='retry' LIMIT 1", (job_id,)
    ))


def find_job_by_media_token(token: str) -> dict | None:
    rows = _rows("SELECT * FROM jobs WHERE media_token=?", (token,))
    return _job_dict(rows[0]) if rows else None


# ── media ────────────────────────────────────────────────────
def create_media(
    *, path: str, name: str, size: int, content_type: str, thumb_path: str | None = None
) -> dict:
    import secrets

    media_id, token = new_id("med"), secrets.token_urlsafe(24)
    _exec(
        "INSERT INTO media (id, token, path, name, size, content_type, thumb_path, created_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (media_id, token, path, name, size, content_type, thumb_path, time.time()),
    )
    return get_media(media_id)  # type: ignore[return-value]


def get_media(media_id: str) -> dict | None:
    rows = _rows("SELECT * FROM media WHERE id=?", (media_id,))
    return dict(rows[0]) if rows else None


def get_media_by_token(token: str) -> dict | None:
    rows = _rows("SELECT * FROM media WHERE token=?", (token,))
    return dict(rows[0]) if rows else None


def set_media_thumb(media_id: str, thumb_path: str) -> None:
    _exec("UPDATE media SET thumb_path=? WHERE id=?", (thumb_path or None, media_id))


# ── 채널 세트 ────────────────────────────────────────────────
def _set_dict(row: sqlite3.Row, valid: set[str]) -> dict:
    """세트에 담긴 계정 중 이미 삭제된 것은 빼고 돌려준다."""
    ids = [i for i in json.loads(row["accounts"] or "[]") if i in valid]
    return {
        "id": row["id"],
        "name": row["name"],
        "account_ids": ids,
        "category": (row["category"] if "category" in row.keys() else None) or "",
        "title_template": (row["title_template"] if "title_template" in row.keys() else None) or "",
        "created_at": row["created_at"],
    }


def _valid_account_ids() -> set[str]:
    return {r["id"] for r in _rows("SELECT id FROM accounts")}


def list_sets() -> list[dict]:
    valid = _valid_account_ids()
    return [_set_dict(r, valid) for r in _rows("SELECT * FROM channel_sets ORDER BY created_at")]


def get_set(set_id: str) -> dict | None:
    rows = _rows("SELECT * FROM channel_sets WHERE id=?", (set_id,))
    return _set_dict(rows[0], _valid_account_ids()) if rows else None


def create_set(
    name: str, account_ids: list[str], category: str = "", title_template: str = ""
) -> str:
    set_id = new_id("set")
    _exec(
        "INSERT INTO channel_sets (id, name, accounts, category, title_template, created_at)"
        " VALUES (?,?,?,?,?,?)",
        (set_id, name, json.dumps(account_ids), category or None,
         title_template or None, time.time()),
    )
    return set_id


def update_set(
    set_id: str,
    *,
    name: str | None = None,
    account_ids: list[str] | None = None,
    category: str | None = None,
    title_template: str | None = None,
) -> None:
    if name is not None:
        _exec("UPDATE channel_sets SET name=? WHERE id=?", (name, set_id))
    if account_ids is not None:
        _exec("UPDATE channel_sets SET accounts=? WHERE id=?", (json.dumps(account_ids), set_id))
    if category is not None:
        _exec("UPDATE channel_sets SET category=? WHERE id=?", (category or None, set_id))
    if title_template is not None:
        _exec(
            "UPDATE channel_sets SET title_template=? WHERE id=?",
            (title_template or None, set_id),
        )


def delete_set(set_id: str) -> None:
    _exec("DELETE FROM channel_sets WHERE id=?", (set_id,))


# ── 설정값 ───────────────────────────────────────────────────
def get_setting(key: str) -> str | None:
    rows = _rows("SELECT value FROM settings WHERE key=?", (key,))
    return rows[0]["value"] if rows else None


def set_setting(key: str, value: str) -> None:
    _exec(
        "INSERT INTO settings (key, value) VALUES (?,?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def delete_setting(key: str) -> None:
    _exec("DELETE FROM settings WHERE key=?", (key,))


def fail_interrupted_jobs() -> int:
    """서버가 죽는 바람에 '진행 중'으로 남은 작업을 실패로 정리한다.

    (재시작 뒤에도 영원히 진행 중으로 보이는 것을 막는다.)
    """
    # 예약 게시는 아직 시작도 안 했으므로 건드리면 안 된다. 예약된 작업의 채널은
    # 모두 '대기 중'이 정상이라, 재시작 때 실패로 바뀐 것이 있으면 되돌린다.
    _exec(
        "UPDATE job_targets SET status='pending', message='대기 중', progress=0, updated_at=?"
        " WHERE status!='pending'"
        " AND job_id IN (SELECT id FROM jobs WHERE status='scheduled')",
        (time.time(),),
    )
    cur = _exec(
        "UPDATE job_targets SET status='failed', message='서버가 재시작되어 중단되었습니다. 다시 올려주세요.',"
        " updated_at=? WHERE status IN ('running','pending')"
        " AND job_id NOT IN (SELECT id FROM jobs WHERE status='scheduled')",
        (time.time(),),
    )
    changed = cur.rowcount or 0
    # 재시도 대기(retry)는 서버가 다시 떠도 그대로 유지한다.
    _exec(
        "UPDATE jobs SET status='failed' WHERE status IN ('running','pending')"
        " AND id NOT IN (SELECT job_id FROM job_targets WHERE status='retry')"
    )
    _exec(
        "UPDATE jobs SET status='retrying' WHERE status IN ('running','pending')"
        " AND id IN (SELECT job_id FROM job_targets WHERE status='retry')"
    )
    return changed
