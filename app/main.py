from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import importlib
import ipaddress
import json
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

import qrcode
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator, model_validator

BASE_DIR = Path(__file__).resolve().parent
RUNTIME_BACKEND = os.getenv("RUNTIME_BACKEND", "native").strip().lower()
if RUNTIME_BACKEND not in {"native", "docker"}:
    raise RuntimeError("RUNTIME_BACKEND must be native or docker")
NODELITE_HOME = Path(os.getenv("NODELITE_HOME", "/opt/nodelite"))
DB_PATH = Path(os.getenv("DB_PATH", str(NODELITE_HOME / "data/panel.db") if RUNTIME_BACKEND == "native" else "/data/panel.db"))
XRAY_CONFIG_PATH = Path(os.getenv("XRAY_CONFIG_PATH", str(NODELITE_HOME / "xray-config/config.json") if RUNTIME_BACKEND == "native" else "/xray-config/config.json"))
XRAY_CONTAINER = os.getenv("XRAY_CONTAINER", "simple-node-xray")
NETGUARD_CONTAINER = os.getenv("NETGUARD_CONTAINER", "simple-node-netguard")
XRAY_SERVICE = "nodelite-xray.service"
NETGUARD_SERVICE = "nodelite-netguard.service"
NATIVE_XRAY_BIN = NODELITE_HOME / "bin/xray"
NATIVE_NETGUARD_BIN = NODELITE_HOME / "bin/nodelite-netguard"
NATIVE_NETGUARD_SOCKET = Path(os.getenv("NETGUARD_SOCKET", "/run/nodelite/netguard.sock"))
NETGUARD_DB_PATH = Path(os.getenv("NETGUARD_DB_PATH", "/var/lib/nodelite/netguard.db"))
TSUBASA_SERVICE = "nodelite-tsubasa.service"
NATIVE_TSUBASA_BIN = NODELITE_HOME / "bin/tsubasa-tun"
TSUBASA_DIR = Path(os.getenv("TSUBASA_DIR", str(NODELITE_HOME / "tsubasa") if RUNTIME_BACKEND == "native" else "/tsubasa"))
TSUBASA_EXIT_PATH = TSUBASA_DIR / "exit.toml"
TSUBASA_PEERS_PATH = TSUBASA_DIR / "peers.toml"
# Tsubasa + REALITY 叠加：一个 tsubasa-tun 网关服务全部叠加节点（peers.toml
# 里每节点一个密码 + 一个隧道地址），内层 REALITY 入站只监听隧道网关地址，
# 客户端先连隧道、再用节点链接。网关本身不做 NAT 出口，出口仍走 Xray。
TSUBASA_TUN_ADDR = "10.9.0.1"
TSUBASA_TUN_CIDR = "10.9.0.1/24"
TSUBASA_LISTEN = ":15300-15307"
TSUBASA_CLIENT_PORT = 15300
# look quic 伪装（代替 obfs，两端必须一致）：会话以 Chrome 的 QUIC 握手开场，
# 探测网关端口的陌生流量被转给 look-site 的真站应答。
TSUBASA_LOOK_SITE = os.getenv("TSUBASA_LOOK_SITE", "www.microsoft.com:443")
TSUBASA_LOOK_NAME = TSUBASA_LOOK_SITE.rsplit(":", 1)[0]
TSUBASA_MAX_CLIENTS = 64
NETGUARD_REQUIRED = os.getenv("NETGUARD_REQUIRED", "1") != "0"
ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_CREDENTIAL = os.getenv("ADMIN_" + "PASSWORD", "")
SIGNING_SECRET = os.getenv("APP_" + "SECRET", "")
PUBLIC_HOST = os.getenv("PUBLIC_HOST", "127.0.0.1")
BACKGROUND_INTERVAL = max(1.0, float(os.getenv("BACKGROUND_INTERVAL_SECONDS", "2")))


def _reserved_panel_ports() -> set[int]:
    """Ports that must never be handed to a node.

    netguard rejects traffic on a node port once its device limit is full. If a
    node ever shares the panel's public or internal port, filling that node's
    limit takes the panel itself offline, so the web UI stops loading.
    """
    reserved: set[int] = set()
    for name in ("LISTEN_PORT", "PANEL_INTERNAL_PORT", "PANEL_PORT"):
        raw = os.getenv(name, "").strip()
        if not raw.isdigit():
            continue
        value = int(raw)
        if 1 <= value <= 65535:
            reserved.add(value)
    return reserved


RESERVED_PORTS = _reserved_panel_ports()

if RUNTIME_BACKEND == "native":
    # The native process neither imports nor connects to Docker.
    docker = None
    DockerException = NotFound = ()
else:
    docker = importlib.import_module("docker")
    DockerException = docker.errors.DockerException
    NotFound = docker.errors.NotFound

DEFAULT_SS_METHOD = "2022-blake3-aes-128-gcm"
SS_METHOD_KEY_BYTES = {
    "2022-blake3-aes-128-gcm": 16,
    "2022-blake3-aes-256-gcm": 32,
    "aes-128-gcm": None,
    "aes-256-gcm": None,
    "chacha20-poly1305": None,
}
REALITY_NETWORK = "raw"
REALITY_FLOW = "xtls-rprx-vision"
REALITY_FINGERPRINT = "chrome"
REALITY_SPIDER_X = "/"
XRAY_API_ADDRESS = "127.0.0.1:10085"
# Prometheus metrics 只是可观测性入口，默认 11111 经常和机器上已有的
# xray/其他 exporter 撞端口；由安装器在 env 里挑一个空闲端口。
XRAY_METRICS_ADDRESS = f"127.0.0.1:{int(os.getenv('XRAY_METRICS_PORT', '11111'))}"
MIB = 1024 * 1024
MAX_TRAFFIC_LIMIT_MB = 1_000_000_000
# 会话：cookie 里只放随机 token，库里存 sha256；改密码时 cred_epoch 变化，
# 所有旧会话立即失效（旧实现的 cookie 是 HMAC(密码)，等于永久令牌）。
SESSION_COOKIE = "node_panel_session"
SESSION_TTL_SECONDS = 7 * 24 * 3600
SESSION_TOUCH_SECONDS = 60
SESSION_MAX_PER_USER = 20
# 登录失败限速：每 IP 10 次失败 / 10 分钟。成功登录清零。
LOGIN_RATE_LIMIT = (10, 600.0)
LOGIN_RATE_MAX_KEYS = 10000

if not ADMIN_CREDENTIAL or not SIGNING_SECRET:
    raise RuntimeError("Administrator credential and application signing secret are required")

app = FastAPI(title="NodeLite", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

STATE_LOCK = threading.RLock()
REBUILD_LOCK = threading.Lock()
TELEMETRY_LOCK = threading.Lock()
STOP_EVENT = threading.Event()
WORKER: threading.Thread | None = None
RATE_STATE: dict[int, tuple[int, int, float]] = {}
LOGIN_RATE: dict[str, list] = {}
LOGIN_RATE_LOCK = threading.Lock()
SESSION_PURGED_AT = 0.0
TELEMETRY: dict[int, dict] = {}
RUNTIME_DIRTY = False
LAST_SERVICE_STATUSES = {
    "xray": "starting",
    "netguard": "starting" if NETGUARD_REQUIRED else "disabled",
    "tsubasa": "starting" if RUNTIME_BACKEND == "native" else "disabled",
}


class ExpirationFields(BaseModel):
    expiration_mode: Literal["never", "date", "days"] | None = None
    expires_at: datetime | None = None
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)


class TrafficLimitFields(BaseModel):
    traffic_limit_mb: int | None = None

    @field_validator("traffic_limit_mb", mode="before")
    @classmethod
    def validate_traffic_limit_mb(cls, value):
        if value is None or value == "":
            return None
        if isinstance(value, bool):
            raise ValueError("流量上限必须是整数 MB")
        if isinstance(value, str):
            if not value.strip().isdigit():
                raise ValueError("流量上限必须是整数 MB")
            value = int(value.strip())
        if not isinstance(value, int):
            raise ValueError("流量上限必须是整数 MB")
        if not 1 <= value <= MAX_TRAFFIC_LIMIT_MB:
            raise ValueError(f"流量上限必须在 1 到 {MAX_TRAFFIC_LIMIT_MB} MB 之间")
        return value


class DeviceLimitFields(BaseModel):
    max_devices: int | None = Field(default=None, ge=1, le=100000)
    # Deprecated request alias retained for clients deployed before the device
    # limit replaced the old aggregate TCP connection limit.
    max_connections: int | None = Field(default=None, ge=1, le=100000)

    @model_validator(mode="after")
    def matching_device_limit_aliases(self):
        fields = self.model_fields_set
        if {"max_devices", "max_connections"}.issubset(fields) and self.max_devices != self.max_connections:
            raise ValueError("max_devices 与旧字段 max_connections 不能冲突")
        return self

    def requested_device_limit(self):
        if "max_devices" in self.model_fields_set:
            return self.max_devices
        if "max_connections" in self.model_fields_set:
            return self.max_connections
        return ...


def normalize_egress_ip(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("出口 IP 必须是有效的 IPv4 或 IPv6 地址")
    value = value.strip()
    if not value:
        return None
    try:
        return str(ipaddress.ip_address(value.strip("[]")))
    except ValueError:
        raise ValueError("出口 IP 必须是有效的 IPv4 或 IPv6 地址") from None


def normalize_advertised_host(value: str | None) -> str | None:
    """Display-only host for link / QR / subscription (e.g. a relay address).

    Accepts an IP literal or a DNS name; never touches the xray config.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("对外 IP 必须是 IP 或域名")
    value = value.strip().strip("[]").split("%", 1)[0]
    if not value:
        return None
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        pass
    if len(value) <= 253 and re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", value) and "." in value:
        return value
    raise ValueError("对外 IP 必须是 IP 或域名")


class NodeInput(ExpirationFields, TrafficLimitFields, DeviceLimitFields):
    name: str = Field(min_length=1, max_length=80)
    protocol: str
    port: int | None = Field(default=None, ge=1, le=65535)
    username: str | None = None
    password: str | None = None
    method: str | None = None
    destination: str | None = None
    server_name: str | None = None
    egress_ip: str | None = None
    advertised_host: str | None = None
    advertised_port: int | None = Field(default=None, ge=1, le=65535)

    @field_validator("advertised_host", mode="before")
    @classmethod
    def validate_advertised_host(cls, value):
        return normalize_advertised_host(value)

    @field_validator("egress_ip", mode="before")
    @classmethod
    def validate_egress_ip(cls, value):
        return normalize_egress_ip(value)


class NodeUpdate(ExpirationFields, TrafficLimitFields, DeviceLimitFields):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    egress_ip: str | None = None
    advertised_host: str | None = None
    advertised_port: int | None = Field(default=None, ge=1, le=65535)

    @field_validator("advertised_host", mode="before")
    @classmethod
    def validate_advertised_host(cls, value):
        return normalize_advertised_host(value)

    @field_validator("egress_ip", mode="before")
    @classmethod
    def validate_egress_ip(cls, value):
        return normalize_egress_ip(value)


class TelemetrySample(dict):
    def __init__(self, telemetry: dict[int, dict], exceeded_ids: list[int]):
        super().__init__(telemetry)
        self.exceeded_ids = exceeded_ids


def connect_db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


# The columns the panel itself creates. A `nodes` table missing any of them was
# not created by the panel and cannot store a node.
NODES_BASE_COLUMNS = (
    ("id", "INTEGER PRIMARY KEY AUTOINCREMENT"),
    ("name", "TEXT NOT NULL"),
    ("protocol", "TEXT NOT NULL"),
    ("port", "INTEGER NOT NULL UNIQUE"),
    ("enabled", "INTEGER NOT NULL DEFAULT 1"),
    ("config", "TEXT NOT NULL"),
    ("created_at", "INTEGER NOT NULL"),
)
NODES_REQUIRED_COLUMNS = tuple(name for name, _ in NODES_BASE_COLUMNS)
NODES_BASE_SCHEMA = ", ".join(f"{name} {definition}" for name, definition in NODES_BASE_COLUMNS)
NODE_MIGRATIONS = (
    (1, "expires_at", "expires_at INTEGER"),
    (2, "max_connections", "max_connections INTEGER"),
    (3, "traffic_uplink_base", "traffic_uplink_base INTEGER NOT NULL DEFAULT 0"),
    (4, "traffic_downlink_base", "traffic_downlink_base INTEGER NOT NULL DEFAULT 0"),
    (5, "traffic_uplink_raw", "traffic_uplink_raw INTEGER NOT NULL DEFAULT 0"),
    (6, "traffic_downlink_raw", "traffic_downlink_raw INTEGER NOT NULL DEFAULT 0"),
    (7, "traffic_sampled_at", "traffic_sampled_at REAL"),
    (8, "traffic_limit_mb", "traffic_limit_mb INTEGER"),
    (9, "traffic_uplink_origin", "traffic_uplink_origin INTEGER NOT NULL DEFAULT 0"),
    (10, "traffic_downlink_origin", "traffic_downlink_origin INTEGER NOT NULL DEFAULT 0"),
    (11, "disabled_reason", "disabled_reason TEXT"),
    (12, "max_devices", "max_devices INTEGER"),
    # Per-node bearer token for the public subscription URL (<base>/sub/<token>).
    # Existing rows receive a random token in init_db.
    (13, "sub_token", "sub_token TEXT"),
    # Optional per-node source/exit IP. Empty means the system default route.
    (14, "egress_ip", "egress_ip TEXT"),
    # Optional port advertised to clients (link / QR / subscription). The node
    # keeps listening on `port`; this only changes what the client is told, so a
    # relay that maps 1.1.1.1:200 -> node:100 needs no xray change.
    (15, "advertised_port", "advertised_port INTEGER"),
    # Display-only host for link / QR / subscription (relay address). Never
    # written into the xray config: `egress_ip` remains the sendThrough binding.
    (16, "advertised_host", "advertised_host TEXT"),
)
# The fully migrated schema, used when rebuilding a table that still holds rows.
NODES_FULL_SCHEMA = ", ".join(
    [NODES_BASE_SCHEMA] + [definition for _, _, definition in NODE_MIGRATIONS]
)


def publish_netguard_snapshot():
    """Publish a closed SQLite backup without exposing the live WAL database."""
    if RUNTIME_BACKEND != "native" or not NETGUARD_REQUIRED:
        return
    NETGUARD_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(NETGUARD_DB_PATH.parent, 0o750)
    fd, temporary_name = __import__("tempfile").mkstemp(
        prefix=f".{NETGUARD_DB_PATH.name}.", suffix=".tmp", dir=NETGUARD_DB_PATH.parent
    )
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        with STATE_LOCK, closing(connect_db()) as source:
            target = sqlite3.connect(temporary)
            try:
                source.backup(target)
                target.commit()
            finally:
                target.close()
        os.chmod(temporary, 0o640)
        os.replace(temporary, NETGUARD_DB_PATH)
        directory_fd = os.open(NETGUARD_DB_PATH.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)


def _columns(conn, table: str = "nodes") -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _table_exists(conn, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def repair_nodes_schema(conn):
    """Rebuild a `nodes` table that is missing columns the panel itself creates.

    Installers up to v0.3.9 pre-created a five column `nodes` stub before the
    panel ever started. Because the panel creates its table with CREATE TABLE
    IF NOT EXISTS, the real schema was silently skipped and every insert failed
    with "table nodes has no column named name". Upgrading alone cannot fix such
    a database, so heal it here on every start.
    """
    if not _table_exists(conn, "nodes"):
        return None
    existing = _columns(conn, "nodes")
    missing = [column for column in NODES_REQUIRED_COLUMNS if column not in existing]
    if not missing:
        # A healthy table is never touched.
        return None
    rows = conn.execute("SELECT count(*) FROM nodes").fetchone()[0]
    if not rows:
        # Nothing to preserve: drop the stub and let init_db create the real
        # schema immediately below.
        conn.execute("DROP TABLE nodes")
        conn.commit()
        print(
            "NodeLite repaired an incomplete nodes table (empty, recreated): "
            f"missing {', '.join(missing)}",
            flush=True,
        )
        return "recreated"
    backup = f"nodes_corrupt_{int(time.time())}"
    if conn.in_transaction:
        # Never nest inside an implicit transaction opened by an earlier write.
        conn.commit()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(f"ALTER TABLE nodes RENAME TO {backup}")
        conn.execute(f"CREATE TABLE nodes ({NODES_FULL_SCHEMA})")
        targets, sources = _nodes_copy_plan(existing)
        conn.execute(
            f"INSERT INTO nodes({', '.join(targets)}) "
            f"SELECT {', '.join(sources)} FROM {backup}"
        )
        conn.commit()
    except sqlite3.Error as exc:
        conn.rollback()
        # The original table is untouched. Move it aside so the panel can serve
        # a correct schema while the old rows stay recoverable by hand.
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(f"ALTER TABLE nodes RENAME TO {backup}")
        conn.execute(f"CREATE TABLE nodes ({NODES_FULL_SCHEMA})")
        conn.commit()
        print(
            f"NodeLite could not copy {rows} row(s) out of an incomplete nodes "
            f"table ({exc}); the original rows are preserved in {backup}",
            flush=True,
        )
        return "preserved"
    print(
        f"NodeLite repaired an incomplete nodes table: missing "
        f"{', '.join(missing)}, {rows} row(s) migrated, backup kept as {backup}",
        flush=True,
    )
    return "migrated"


def _nodes_copy_plan(existing: set[str]) -> tuple[list[str], list[str]]:
    """Map the surviving columns of a broken table onto the correct schema."""
    identifier = "COALESCE(id, rowid)" if "id" in existing else "rowid"
    now = int(time.time())
    # A row without a protocol and a config cannot describe the inbound it used
    # to serve. Rebuild it as a disabled socks node with unique random
    # credentials so listings and links still render and re-enabling it cannot
    # expose a guessable account.
    recoverable = {"protocol", "config"} <= existing
    placeholder = (
        "'{\"username\":\"recovered\",\"password\":\"' || lower(hex(randomblob(16))) || '\"}'"
    )
    plan = [
        ("id", identifier),
        ("name", f"COALESCE(NULLIF(name, ''), 'recovered-' || {identifier})"
                 if "name" in existing else f"'recovered-' || {identifier}"),
        ("port", "port" if "port" in existing else "NULL"),
        ("created_at", f"COALESCE(created_at, {now})" if "created_at" in existing else str(now)),
    ]
    if recoverable:
        plan += [
            ("protocol", "protocol"),
            ("config", "config"),
            ("enabled", "COALESCE(enabled, 1)" if "enabled" in existing else "1"),
        ]
    else:
        plan += [("protocol", "'socks'"), ("config", placeholder), ("enabled", "0")]
    # Every other column is copied only when the broken table still has it, so
    # the declared defaults apply to the rest.
    for _, column, _ in NODE_MIGRATIONS:
        if column in existing:
            plan.append((column, column))
    return [target for target, _ in plan], [source for _, source in plan]


def new_sub_token() -> str:
    return secrets.token_urlsafe(24)


def init_db():
    """Create the original schema, then apply repeatable additive migrations."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with STATE_LOCK, closing(connect_db()) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        repair_nodes_schema(conn)
        conn.execute(f"CREATE TABLE IF NOT EXISTS nodes ({NODES_BASE_SCHEMA})")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
          version INTEGER PRIMARY KEY,
          applied_at INTEGER NOT NULL
        )
        """)
        conn.execute(
            """CREATE TABLE IF NOT EXISTS sessions (
              token_hash TEXT PRIMARY KEY,
              created_at INTEGER NOT NULL,
              last_seen INTEGER NOT NULL,
              expires_at INTEGER NOT NULL,
              cred_epoch TEXT NOT NULL
            )"""
        )
        migrations = [
            (version, column, f"ALTER TABLE nodes ADD COLUMN {definition}")
            for version, column, definition in NODE_MIGRATIONS
        ]
        columns = _columns(conn)
        legacy_without_disabled_reason = "disabled_reason" not in columns
        for version, column, statement in migrations:
            if column not in columns:
                conn.execute(statement)
                columns.add(column)
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES(?,?)",
                (version, int(time.time())),
            )
        # Every node needs its own subscription token. Rows created before the
        # subscription feature (or recovered by repair_nodes_schema) get one
        # here; the unique index prevents two nodes sharing a token.
        for (node_id,) in conn.execute(
            "SELECT id FROM nodes WHERE sub_token IS NULL OR sub_token=''"
        ).fetchall():
            conn.execute("UPDATE nodes SET sub_token=? WHERE id=?", (new_sub_token(), node_id))
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS nodes_sub_token_unique ON nodes(sub_token)"
        )
        # Do not reinterpret the legacy aggregate TCP connection limit as a
        # device limit. Existing installations start with no device limit until
        # the administrator explicitly saves one.
        now = int(time.time())
        if legacy_without_disabled_reason:
            # Upgrade inference is deliberately conservative: expired wins
            # over quota, quota is inferred only when persisted counters prove
            # it, and every other legacy disabled row remains manual/unknown.
            conn.execute(
                """UPDATE nodes SET enabled=0, disabled_reason='expired'
                   WHERE expires_at IS NOT NULL AND expires_at<=?""",
                (now,),
            )
            conn.execute(
                """UPDATE nodes SET enabled=0, disabled_reason='traffic_limit'
                   WHERE disabled_reason IS NULL AND traffic_limit_mb IS NOT NULL
                     AND traffic_uplink_base + MAX(traffic_uplink_raw-traffic_uplink_origin, 0)
                       + traffic_downlink_base + MAX(traffic_downlink_raw-traffic_downlink_origin, 0)
                       >= traffic_limit_mb * ?""",
                (MIB,),
            )
            conn.execute(
                "UPDATE nodes SET disabled_reason='manual' WHERE enabled=0 AND disabled_reason IS NULL"
            )
        else:
            # On normal restarts preserve the explicit reason already stored.
            # Only active rows can acquire a new automatic stop reason.
            conn.execute("UPDATE nodes SET disabled_reason=NULL WHERE enabled=1")
            conn.execute(
                """UPDATE nodes SET enabled=0, disabled_reason='expired'
                   WHERE enabled=1 AND expires_at IS NOT NULL AND expires_at<=?""",
                (now,),
            )
            conn.execute(
                """UPDATE nodes SET enabled=0, disabled_reason='traffic_limit'
                   WHERE enabled=1 AND traffic_limit_mb IS NOT NULL
                     AND traffic_uplink_base + MAX(traffic_uplink_raw-traffic_uplink_origin, 0)
                       + traffic_downlink_base + MAX(traffic_downlink_raw-traffic_downlink_origin, 0)
                       >= traffic_limit_mb * ?""",
                (MIB,),
            )
            conn.execute(
                "UPDATE nodes SET disabled_reason='manual' WHERE enabled=0 AND disabled_reason IS NULL"
            )
        conn.commit()


def cred_epoch() -> str:
    """密码/用户名一变就变，用来一次性吊销所有会话。"""
    raw = f"epoch\0{ADMIN_USER}\0{ADMIN_CREDENTIAL}".encode()
    return hmac.new(SIGNING_SECRET.encode(), raw, hashlib.sha256).hexdigest()[:32]


def _session_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session() -> str:
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    with STATE_LOCK, closing(connect_db()) as conn:
        conn.execute(
            "INSERT INTO sessions(token_hash, created_at, last_seen, expires_at, cred_epoch) "
            "VALUES(?,?,?,?,?)",
            (_session_hash(token), now, now, now + SESSION_TTL_SECONDS, cred_epoch()),
        )
        # 只保留最近的 N 个会话，避免表无限增长
        conn.execute(
            "DELETE FROM sessions WHERE token_hash NOT IN ("
            " SELECT token_hash FROM sessions ORDER BY last_seen DESC LIMIT ?)",
            (SESSION_MAX_PER_USER,),
        )
        conn.commit()
    return token


def session_valid(token: str | None, *, touch: bool = True) -> bool:
    if not token or len(token) > 200:
        return False
    digest = _session_hash(token)
    now = int(time.time())
    with closing(connect_db()) as conn:
        row = conn.execute(
            "SELECT expires_at, cred_epoch, last_seen FROM sessions WHERE token_hash=?",
            (digest,),
        ).fetchone()
        if row is None:
            return False
        if row["expires_at"] <= now or not secrets.compare_digest(str(row["cred_epoch"]), cred_epoch()):
            conn.execute("DELETE FROM sessions WHERE token_hash=?", (digest,))
            conn.commit()
            return False
        if touch and now - int(row["last_seen"]) >= SESSION_TOUCH_SECONDS:
            conn.execute("UPDATE sessions SET last_seen=? WHERE token_hash=?", (now, digest))
            conn.commit()
    return True


def drop_session(token: str | None) -> None:
    if not token:
        return
    with STATE_LOCK, closing(connect_db()) as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash=?", (_session_hash(token),))
        conn.commit()


def purge_sessions(now: int | None = None) -> int:
    global SESSION_PURGED_AT
    moment = time.time()
    if now is None and moment - SESSION_PURGED_AT < 600:
        return 0
    SESSION_PURGED_AT = moment
    stamp = int(now if now is not None else moment)
    with STATE_LOCK, closing(connect_db()) as conn:
        cursor = conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (stamp,))
        conn.commit()
        return cursor.rowcount


def login_blocked(ip: str, now: float) -> bool:
    entry = LOGIN_RATE.get(ip)
    limit, window = LOGIN_RATE_LIMIT
    return bool(entry and now - entry[0] < window and entry[1] >= limit)


def login_failed(ip: str, now: float) -> None:
    limit, window = LOGIN_RATE_LIMIT
    entry = LOGIN_RATE.get(ip)
    if entry is None or now - entry[0] >= window:
        if len(LOGIN_RATE) >= LOGIN_RATE_MAX_KEYS:
            for stale in [key for key, value in LOGIN_RATE.items() if now - value[0] >= window]:
                LOGIN_RATE.pop(stale, None)
            if len(LOGIN_RATE) >= LOGIN_RATE_MAX_KEYS:
                LOGIN_RATE.clear()
        LOGIN_RATE[ip] = [now, 1]
    else:
        entry[1] += 1


def require_admin(request: Request):
    if session_valid(request.cookies.get(SESSION_COOKIE)):
        return ADMIN_USER
    raise HTTPException(401, "请先登录")


def _run_native(command: list[str], *, failure_status: int = 500) -> str:
    try:
        result = subprocess.run(command, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HTTPException(failure_status, f"本地服务命令失败：{exc}") from exc
    text = (result.stdout or result.stderr).strip()
    if result.returncode:
        raise HTTPException(failure_status, text or "本地服务命令失败")
    return text


def _systemctl(action: str, service: str, *, failure_status: int = 500) -> str:
    if action not in {"is-active", "restart", "reset-failed"} or service not in {XRAY_SERVICE, NETGUARD_SERVICE, TSUBASA_SERVICE}:
        raise RuntimeError("refusing non-whitelisted systemctl operation")
    if action == "restart":
        # Clear any accumulated start-limit counter first. Otherwise a service
        # that failed repeatedly earlier (for example while the database was
        # broken) makes systemd refuse to start it at all, and editing a device
        # limit fails with "start of the service was attempted too often" even
        # though the configuration is valid.
        _run_native(["systemctl", "reset-failed", service], failure_status=failure_status)
    return _run_native(["systemctl", action, service], failure_status=failure_status)


def _native_netguard_health() -> bool:
    try:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(2)
        try:
            client.connect(str(NATIVE_NETGUARD_SOCKET))
            payload = client.recv(4096)
        finally:
            client.close()
        return json.loads(payload.decode()).get("status") == "ok"
    except (OSError, ValueError, json.JSONDecodeError):
        return False


def native_service_status(service: str) -> str:
    try:
        value = _systemctl("is-active", service, failure_status=503)
        running = value == "active"
        if running and service == NETGUARD_SERVICE:
            running = _native_netguard_health()
        return "running" if running else (value if value != "active" else "unhealthy")
    except HTTPException:
        return "unavailable"


def runtime_service_statuses() -> dict[str, str]:
    if RUNTIME_BACKEND == "native":
        return {
            "xray": native_service_status(XRAY_SERVICE),
            "netguard": "disabled" if not NETGUARD_REQUIRED else native_service_status(NETGUARD_SERVICE),
            "tsubasa": native_service_status(TSUBASA_SERVICE) if NATIVE_TSUBASA_BIN.exists() else "disabled",
        }
    statuses = {"xray": "unavailable", "netguard": "disabled" if not NETGUARD_REQUIRED else "unavailable"}
    for key, name in (("xray", XRAY_CONTAINER), ("netguard", NETGUARD_CONTAINER)):
        if key == "netguard" and not NETGUARD_REQUIRED:
            continue
        try:
            container = named_container(name)
            if container:
                container.reload()
                statuses[key] = "running" if container.status == "running" else container.status
            else:
                statuses[key] = "starting"
        except HTTPException:
            pass
    return statuses


def refresh_runtime_service_statuses() -> dict[str, str]:
    statuses = runtime_service_statuses()
    with TELEMETRY_LOCK:
        LAST_SERVICE_STATUSES.update(statuses)
        return dict(LAST_SERVICE_STATUSES)


def mark_runtime_service_statuses(*, xray: str | None = None, netguard: str | None = None, tsubasa: str | None = None):
    with TELEMETRY_LOCK:
        if xray is not None:
            LAST_SERVICE_STATUSES["xray"] = xray
        if netguard is not None:
            LAST_SERVICE_STATUSES["netguard"] = netguard
        if tsubasa is not None:
            LAST_SERVICE_STATUSES["tsubasa"] = tsubasa


def docker_client():
    if RUNTIME_BACKEND != "docker":
        raise RuntimeError("Docker API is disabled by the native runtime backend")
    try:
        return docker.DockerClient(base_url="unix://var/run/docker.sock")
    except Exception as exc:
        if DockerException and isinstance(exc, DockerException):
            raise HTTPException(500, f"Docker 连接失败：{exc}") from exc
        raise


def named_container(name: str):
    try:
        return docker_client().containers.get(name)
    except Exception as exc:
        if NotFound and isinstance(exc, NotFound):
            return None
        if DockerException and isinstance(exc, DockerException):
            raise HTTPException(500, f"读取容器失败：{exc}") from exc
        raise


def xray_container():
    return named_container(XRAY_CONTAINER)


def xray_exec(*args):
    if RUNTIME_BACKEND == "native":
        return _run_native([str(NATIVE_XRAY_BIN), *args], failure_status=503)
    container = xray_container()
    if not container:
        raise HTTPException(503, "Xray 尚未启动")
    result = container.exec_run(["xray", *args])
    text = result.output.decode(errors="replace").strip()
    if result.exit_code:
        raise HTTPException(500, text)
    return text


def netguard_exec(*args):
    if not NETGUARD_REQUIRED:
        return "{}"
    if RUNTIME_BACKEND == "native":
        return _run_native([str(NATIVE_NETGUARD_BIN), *args], failure_status=503)
    container = named_container(NETGUARD_CONTAINER)
    if not container:
        raise HTTPException(503, "连接限制执行器尚未启动")
    result = container.exec_run(["python3", "/netguard.py", *args])
    text = result.output.decode(errors="replace").strip()
    if result.exit_code:
        raise HTTPException(500, text or "连接限制规则执行失败")
    return text


def reconcile_limits():
    if NETGUARD_REQUIRED:
        publish_netguard_snapshot()
        netguard_exec("reconcile")


def active_devices(ports: list[int]) -> dict[int, int]:
    if not ports:
        return {}
    if not NETGUARD_REQUIRED:
        return {port: 0 for port in ports}
    text = netguard_exec("status", *[str(port) for port in ports])
    payload = json.loads(text or "{}")
    return {port: int(payload.get(str(port), 0)) for port in ports}


def active_connections(ports: list[int]) -> dict[int, int]:
    """Deprecated internal alias retained for integrations/tests."""
    return active_devices(ports)


def free_port():
    with closing(connect_db()) as conn:
        used = {row[0] for row in conn.execute("SELECT port FROM nodes")}
    used |= RESERVED_PORTS
    for _ in range(300):
        port = 20000 + secrets.randbelow(30000)
        if port in used:
            continue
        sock = socket.socket()
        try:
            sock.bind(("0.0.0.0", port))
            return port
        except OSError:
            pass
        finally:
            sock.close()
    raise HTTPException(500, "没有可用端口")


def x25519():
    output = xray_exec("x25519")
    private_key = public_key = ""
    for line in output.splitlines():
        label, separator, value = line.partition(":")
        if not separator:
            continue
        normalized = "".join(character for character in label.lower() if character.isalnum())
        if normalized == "privatekey":
            private_key = value.strip()
        elif normalized in {"password", "publickey", "passwordpublickey"}:
            public_key = value.strip()
    if not private_key or not public_key:
        raise HTTPException(500, "Reality 密钥生成失败")
    return private_key, public_key


def ss2022_key(value: str | None = None):
    if not value:
        return base64.b64encode(secrets.token_bytes(SS2022_KEY_BYTES)).decode()
    candidate = value.strip()
    try:
        decoded = base64.b64decode(candidate, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(422, "SS-2022 密钥必须是 Base64 编码的 16 字节密钥") from exc
    if len(decoded) != SS2022_KEY_BYTES:
        raise HTTPException(422, "SS-2022 密钥解码后必须正好为 16 字节")
    return base64.b64encode(decoded).decode()


def reality_values(server_name: str | None, destination: str | None):
    name = (server_name or "www.debian.org").strip()
    if not name or "://" in name or any(character in name for character in "/?# "):
        raise HTTPException(422, "SNI 域名格式不正确")
    target = (destination or f"{name}:443").strip()
    host, separator, port_text = target.rpartition(":")
    if "://" in target or not separator or not host or not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
        raise HTTPException(422, "Reality 目标必须使用 主机:端口 格式")
    return name, target


def resolve_expiration(fields: ExpirationFields, *, creating: bool, now: float | None = None):
    now = now if now is not None else time.time()
    mode = fields.expiration_mode
    if mode is None:
        if creating:
            mode = "never"
        else:
            return ...
    if mode == "never":
        if fields.expires_at is not None or fields.expires_in_days is not None:
            raise HTTPException(422, "永不过期模式不能同时填写日期或天数")
        return None
    if mode == "date":
        if fields.expires_at is None or fields.expires_in_days is not None:
            raise HTTPException(422, "按日期到期必须且只能填写 expires_at")
        value = fields.expires_at
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        timestamp = int(value.timestamp())
    else:
        if fields.expires_in_days is None or fields.expires_at is not None:
            raise HTTPException(422, "按天数到期必须且只能填写 expires_in_days")
        timestamp = int(now + fields.expires_in_days * 86400)
    if timestamp <= int(now):
        raise HTTPException(422, "到期时间必须晚于当前时间")
    return timestamp


def is_expired(row, now: int | None = None):
    expires_at = row["expires_at"]
    return expires_at is not None and expires_at <= (now if now is not None else int(time.time()))


def shadowsocks_method(value: str | None) -> str:
    method = (value or DEFAULT_SS_METHOD).strip().lower()
    if method not in SS_METHOD_KEY_BYTES:
        raise HTTPException(422, "不支持的 Shadowsocks 加密方式")
    return method


def shadowsocks_password(method: str, password: str | None) -> str:
    key_bytes = SS_METHOD_KEY_BYTES[method]
    if key_bytes is None:
        return password or secrets.token_urlsafe(18)
    if not password:
        return base64.b64encode(secrets.token_bytes(key_bytes)).decode()
    try:
        decoded = base64.b64decode(password, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(422, "SS-2022 密钥必须是有效的 Base64") from exc
    if len(decoded) != key_bytes:
        raise HTTPException(422, f"该 SS-2022 加密方式需要 {key_bytes} 字节密钥")
    return password


def config_shadowsocks_method(config: dict) -> str:
    # Configs written before cipher selection did not persist a method.
    return shadowsocks_method(config.get("method"))


def inbound(row):
    cfg = json.loads(row["config"])
    item = {
        "tag": f"node-{row['id']}",
        # 叠加节点的 REALITY 入站只在隧道内可达，不直接暴露在公网。
        "listen": TSUBASA_TUN_ADDR if row["protocol"] == "tsubasa" else "0.0.0.0",
        "port": row["port"],
        "protocol": "vless" if row["protocol"] == "tsubasa" else row["protocol"],
    }
    if row["protocol"] == "socks":
        item["settings"] = {
            "auth": "password",
            "accounts": [{"user": cfg["username"], "pass": cfg["password"]}],
            "udp": True,
        }
    elif row["protocol"] == "shadowsocks":
        item["settings"] = {
            "method": config_shadowsocks_method(cfg),
            "password": cfg["password"],
            "network": "tcp,udp",
        }
    else:
        item["settings"] = {
            "clients": [{"id": cfg["uuid"], "flow": REALITY_FLOW, "email": row["name"]}],
            "decryption": "none",
        }
        item["streamSettings"] = {
            "network": REALITY_NETWORK,
            "security": "reality",
            "realitySettings": {
                "show": False,
                "dest": cfg["destination"],
                "xver": 0,
                "serverNames": [cfg["server_name"]],
                "privateKey": cfg["private_key"],
                "shortIds": [cfg["short_id"]],
            },
        }
    return item


def config_for(rows, now: int | None = None):
    now = now if now is not None else int(time.time())
    active = [row for row in rows if row["enabled"] and not is_expired(row, now)]
    outbounds = [{"protocol": "freedom", "tag": "direct"}]
    rules = [{"type": "field", "ip": ["geoip:private"], "outboundTag": "blocked"}]
    for row in active:
        egress = _row_egress(row)
        if not egress:
            continue
        tag = f"direct-{row['id']}"
        outbounds.append({"protocol": "freedom", "tag": tag, "sendThrough": egress})
        rules.append({"type": "field", "inboundTag": [f"node-{row['id']}"], "outboundTag": tag})
    outbounds.append({"protocol": "blackhole", "tag": "blocked"})
    return {
        "log": {"loglevel": "warning"},
        "api": {"tag": "api", "listen": XRAY_API_ADDRESS, "services": ["StatsService"]},
        "metrics": {"tag": "Metrics", "listen": XRAY_METRICS_ADDRESS},
        "stats": {},
        "policy": {"system": {"statsInboundUplink": True, "statsInboundDownlink": True}},
        "inbounds": [inbound(row) for row in active],
        "outbounds": outbounds,
        "routing": {"rules": rules},
    }


def local_public_ips() -> list[str]:
    """Public IPs assigned to this host, for the per-node egress selector."""
    values: set[str] = set()

    def add(value) -> None:
        try:
            address = ipaddress.ip_address(str(value).strip().strip("[]").split("%", 1)[0])
        except ValueError:
            return
        if address.is_global:
            values.add(str(address))

    try:
        output = subprocess.check_output(
            ["ip", "-j", "addr", "show"], text=True, timeout=3, stderr=subprocess.DEVNULL
        )
        links = json.loads(output or "[]")
        if isinstance(links, list):
            for link in links:
                if not isinstance(link, dict):
                    continue
                for info in link.get("addr_info", []):
                    if isinstance(info, dict) and info.get("scope") == "global":
                        add(info.get("local", ""))
    except (OSError, subprocess.SubprocessError, TypeError, ValueError):
        pass
    if not values:
        try:
            output = subprocess.check_output(
                ["hostname", "-I"], text=True, timeout=3, stderr=subprocess.DEVNULL
            )
            for token in output.split():
                add(token)
        except (OSError, subprocess.SubprocessError):
            pass
    add(PUBLIC_HOST.strip())
    return sorted(values, key=lambda item: (ipaddress.ip_address(item).version != 4, ipaddress.ip_address(item)))


def current_rows():
    with closing(connect_db()) as conn:
        return conn.execute("SELECT * FROM nodes ORDER BY id").fetchall()


def write_config(rows=None):
    rows = rows if rows is not None else current_rows()
    XRAY_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(config_for(rows), ensure_ascii=False, indent=2)
    # A per-call temporary name keeps concurrent writers from replacing the
    # live config with another writer's partially written file.
    handle, temp_name = tempfile.mkstemp(
        dir=str(XRAY_CONFIG_PATH.parent), prefix=f"{XRAY_CONFIG_PATH.name}.", suffix=".tmp"
    )
    temp = Path(temp_name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        # 里面有所有节点的私钥/UUID/SS 密码，只给 root 读
        os.chmod(temp, 0o600)
        temp.replace(XRAY_CONFIG_PATH)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def _write_text_atomic(path: Path, text: str, mode: int = 0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f"{path.name}.", suffix=".tmp"
    )
    temp = Path(temp_name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp, mode)
        temp.replace(path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def _toml_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def tsubasa_active_rows(rows, now: int | None = None):
    now = now if now is not None else int(time.time())
    return [
        row for row in rows
        if row["protocol"] == "tsubasa" and row["enabled"] and not is_expired(row, now)
    ]


def render_tsubasa_exit() -> str:
    return (
        "# 由 NodeLite 面板生成，请勿手动修改。\n"
        'mode = "server"\n'
        f'listen = "{TSUBASA_LISTEN}"\n'
        f'tun-addr = "{TSUBASA_TUN_CIDR}"\n'
        "streams = true\n"
        "fec = true\n"
        'look = "quic"\n'
        f'look-site = "{TSUBASA_LOOK_SITE}"\n'
        "multi = true\n"
        f'peers = "{TSUBASA_PEERS_PATH}"\n'
    )


def render_tsubasa_peers(rows, now: int | None = None) -> str:
    lines = ["# 由 NodeLite 面板生成，请勿手动修改。每个叠加节点一段。"]
    for row in tsubasa_active_rows(rows, now):
        cfg = json.loads(row["config"])
        lines += [
            "",
            f"[node-{row['id']}]",
            f'password = "{_toml_escape(str(cfg["tsubasa_password"]))}"',
            f'ips = ["{cfg["tun_ip"]}"]',
        ]
    return "\n".join(lines) + "\n"


def _tsubasa_managed(rows) -> bool:
    # 没有叠加节点、也没生成过配置的机器完全不碰 tsubasa：旧版本装的机器
    # 没有 nodelite-tsubasa.service，误重启会让所有节点的重建一起失败。
    if RUNTIME_BACKEND != "native":
        return False
    return any(row["protocol"] == "tsubasa" for row in rows) or TSUBASA_EXIT_PATH.exists()


def write_tsubasa_configs(rows) -> bool:
    """Render the tsubasa gateway configs; return True when content changed."""
    changed = False
    for path, text in (
        (TSUBASA_EXIT_PATH, render_tsubasa_exit()),
        (TSUBASA_PEERS_PATH, render_tsubasa_peers(rows)),
    ):
        old = path.read_text(encoding="utf-8") if path.exists() else None
        if old != text:
            _write_text_atomic(path, text)
            changed = True
    return changed


def allocate_tun_ip(conn) -> str:
    used = set()
    for (config_text,) in conn.execute("SELECT config FROM nodes WHERE protocol='tsubasa'"):
        try:
            used.add(json.loads(config_text).get("tun_ip"))
        except (ValueError, AttributeError):
            pass
    for host in range(2, 2 + TSUBASA_MAX_CLIENTS):
        candidate = f"10.9.0.{host}"
        if candidate not in used:
            return candidate
    raise HTTPException(422, f"Tsubasa 叠加节点已达上限（{TSUBASA_MAX_CLIENTS} 个）")


def parse_xray_stats(payload: str | dict) -> dict[int, dict[str, int]]:
    if isinstance(payload, str):
        start = payload.find("{")
        if start < 0:
            raise ValueError("Xray statistics response was not JSON")
        payload = json.loads(payload[start:])
    result: dict[int, dict[str, int]] = {}
    pattern = re.compile(r"^inbound>>>node-(\d+)>>>traffic>>>(uplink|downlink)$")
    for stat in payload.get("stat", []):
        match = pattern.match(str(stat.get("name", "")))
        if match:
            result.setdefault(int(match.group(1)), {})[match.group(2)] = int(stat.get("value", 0))
    return result


def query_xray_stats():
    return parse_xray_stats(xray_exec("api", "statsquery", f"--server={XRAY_API_ADDRESS}"))


def traffic_totals(row) -> tuple[int, int]:
    total_up = int(row["traffic_uplink_base"] + max(row["traffic_uplink_raw"] - row["traffic_uplink_origin"], 0))
    total_down = int(row["traffic_downlink_base"] + max(row["traffic_downlink_raw"] - row["traffic_downlink_origin"], 0))
    return max(0, total_up), max(0, total_down)


def traffic_limit_values(row, used: int | None = None) -> dict:
    used = sum(traffic_totals(row)) if used is None else max(0, int(used))
    limit_mb = row["traffic_limit_mb"]
    limit_bytes = None if limit_mb is None else int(limit_mb) * MIB
    exceeded = limit_bytes is not None and used >= limit_bytes
    return {
        "traffic_limit_mb": limit_mb,
        "traffic_limit_bytes": limit_bytes,
        "traffic_used_bytes": used,
        "traffic_remaining_bytes": None if limit_bytes is None else max(0, limit_bytes - used),
        "traffic_percent": None if limit_bytes is None else round(used * 100 / limit_bytes, 2),
        "traffic_exceeded": exceeded,
    }


def _device_limit(row):
    return row["max_devices"] if "max_devices" in row.keys() else None


def _telemetry_for_row(row, now: float, devices: int, rate: tuple[float, float] = (0.0, 0.0)):
    expires_at = row["expires_at"]
    expired = is_expired(row, int(now))
    total_up, total_down = traffic_totals(row)
    limit = traffic_limit_values(row, total_up + total_down)
    status = "expired" if expired else ("traffic_exceeded" if limit["traffic_exceeded"] else ("active" if row["enabled"] else "disabled"))
    return {
        "traffic_uplink": total_up,
        "traffic_downlink": total_down,
        "uplink_rate": max(0.0, rate[0]),
        "downlink_rate": max(0.0, rate[1]),
        "active_devices": max(0, int(devices)),
        "max_devices": _device_limit(row),
        # Response aliases keep older dashboards/API consumers working. Their
        # semantics are upgraded to source-IP devices, not TCP socket count.
        "active_connections": max(0, int(devices)),
        "max_connections": _device_limit(row),
        "expires_at": expires_at,
        "remaining_seconds": None if expires_at is None else max(0, expires_at - int(now)),
        "expired": expired,
        "status": status,
        **limit,
    }


def sample_telemetry(stats: dict[int, dict[str, int]] | None = None, devices: dict[int, int] | None = None, now: float | None = None):
    """Persist one Xray sample and return telemetry plus newly exceeded IDs.

    Runtime enforcement deliberately happens in ``background_tick`` after this
    function has released both SQLite and ``STATE_LOCK``. This keeps sampling
    free of Xray restarts and prevents rebuild -> sample -> rebuild recursion.
    """
    now = now if now is not None else time.time()
    stats = query_xray_stats() if stats is None else stats
    with closing(connect_db()) as conn:
        rows = conn.execute("SELECT * FROM nodes ORDER BY id").fetchall()
    if devices is None:
        devices = active_devices([row["port"] for row in rows])
    exceeded_ids = []
    with STATE_LOCK, closing(connect_db()) as conn:
        rows = conn.execute("SELECT * FROM nodes ORDER BY id").fetchall()
        for row in rows:
            values = stats.get(row["id"], {})
            raw_up = max(0, int(values.get("uplink", 0)))
            raw_down = max(0, int(values.get("downlink", 0)))
            base_up = int(row["traffic_uplink_base"])
            base_down = int(row["traffic_downlink_base"])
            old_raw_up = int(row["traffic_uplink_raw"])
            old_raw_down = int(row["traffic_downlink_raw"])
            origin_up = int(row["traffic_uplink_origin"])
            origin_down = int(row["traffic_downlink_origin"])
            if raw_up < old_raw_up:
                base_up += max(0, old_raw_up - origin_up)
                origin_up = 0
            if raw_down < old_raw_down:
                base_down += max(0, old_raw_down - origin_down)
                origin_down = 0
            conn.execute(
                """UPDATE nodes SET traffic_uplink_base=?, traffic_downlink_base=?,
                   traffic_uplink_raw=?, traffic_downlink_raw=?, traffic_uplink_origin=?,
                   traffic_downlink_origin=?, traffic_sampled_at=? WHERE id=?""",
                (base_up, base_down, raw_up, raw_down, origin_up, origin_down, now, row["id"]),
            )
        exceeded_ids = [row[0] for row in conn.execute(
            """SELECT id FROM nodes WHERE enabled=1 AND traffic_limit_mb IS NOT NULL
               AND traffic_uplink_base + MAX(traffic_uplink_raw-traffic_uplink_origin, 0)
                 + traffic_downlink_base + MAX(traffic_downlink_raw-traffic_downlink_origin, 0)
                 >= traffic_limit_mb * ?""",
            (MIB,),
        )]
        conn.commit()
        rows = conn.execute("SELECT * FROM nodes ORDER BY id").fetchall()
    with TELEMETRY_LOCK:
        for row in rows:
            total_up, total_down = traffic_totals(row)
            previous = RATE_STATE.get(row["id"])
            rate = (0.0, 0.0)
            if previous and now > previous[2]:
                elapsed = now - previous[2]
                rate = ((total_up - previous[0]) / elapsed, (total_down - previous[1]) / elapsed)
            RATE_STATE[row["id"]] = (total_up, total_down, now)
            TELEMETRY[row["id"]] = _telemetry_for_row(
                row, now, devices.get(row["port"], 0), rate
            )
        live_ids = {row["id"] for row in rows}
        for stale_id in set(TELEMETRY) - live_ids:
            TELEMETRY.pop(stale_id, None)
            RATE_STATE.pop(stale_id, None)
        return TelemetrySample(dict(TELEMETRY), exceeded_ids)


def validate_native_xray_config():
    try:
        result = subprocess.run(
            [str(NATIVE_XRAY_BIN), "run", "-test", "-config", str(XRAY_CONFIG_PATH)],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    except OSError as exc:
        raise HTTPException(422, f"无法执行 Xray 配置验证：{exc}") from exc
    if result.returncode:
        raise HTTPException(422, (result.stderr or result.stdout).strip())


def rebuild():
    global RUNTIME_DIRTY
    # Serialize rebuilds without monopolising STATE_LOCK while Xray validates
    # and restarts. Panel HTTP and SQLite reads remain available throughout.
    with REBUILD_LOCK:
        with STATE_LOCK:
            rows = current_rows()
            old = XRAY_CONFIG_PATH.read_bytes() if XRAY_CONFIG_PATH.exists() else None
            write_config(rows)
            tsubasa_old: dict[Path, bytes | None] = {}
            tsubasa_changed = False
            if _tsubasa_managed(rows):
                for tsubasa_path in (TSUBASA_EXIT_PATH, TSUBASA_PEERS_PATH):
                    tsubasa_old[tsubasa_path] = (
                        tsubasa_path.read_bytes() if tsubasa_path.exists() else None
                    )
                tsubasa_changed = write_tsubasa_configs(rows)
            raw_snapshot = {
                row["id"]: (
                    int(row["traffic_uplink_raw"]), int(row["traffic_downlink_raw"]),
                    int(row["traffic_uplink_origin"]), int(row["traffic_downlink_origin"]),
                ) for row in rows
            }
        try:
            if RUNTIME_BACKEND == "native":
                validate_native_xray_config()
                _systemctl("restart", XRAY_SERVICE)
            else:
                container = xray_container()
                if not container:
                    RUNTIME_DIRTY = True
                    return
                check = container.exec_run(["xray", "run", "-test", "-config", "/etc/xray/config.json"])
                if check.exit_code:
                    raise HTTPException(422, check.output.decode(errors="replace"))
                container.restart(timeout=15)
            if tsubasa_changed:
                _systemctl("restart", TSUBASA_SERVICE)
                mark_runtime_service_statuses(tsubasa="running")
            mark_runtime_service_statuses(xray="running")
        except Exception:
            if old is not None:
                XRAY_CONFIG_PATH.write_bytes(old)
            else:
                XRAY_CONFIG_PATH.unlink(missing_ok=True)
            for tsubasa_path, tsubasa_bytes in tsubasa_old.items():
                if tsubasa_bytes is not None:
                    tsubasa_path.write_bytes(tsubasa_bytes)
                else:
                    tsubasa_path.unlink(missing_ok=True)
            if tsubasa_changed:
                try:
                    _systemctl("restart", TSUBASA_SERVICE)
                except Exception:
                    pass
                mark_runtime_service_statuses(tsubasa="unavailable")
            mark_runtime_service_statuses(xray="unavailable")
            RUNTIME_DIRTY = True
            raise
        with STATE_LOCK, closing(connect_db()) as conn:
            for node_id, (raw_up, raw_down, origin_up, origin_down) in raw_snapshot.items():
                conn.execute(
                    """UPDATE nodes SET traffic_uplink_base=traffic_uplink_base+?,
                       traffic_downlink_base=traffic_downlink_base+?,
                       traffic_uplink_raw=0, traffic_downlink_raw=0,
                       traffic_uplink_origin=0, traffic_downlink_origin=0
                       WHERE id=? AND traffic_uplink_raw=? AND traffic_downlink_raw=?
                         AND traffic_uplink_origin=? AND traffic_downlink_origin=?""",
                    (max(0, raw_up - origin_up), max(0, raw_down - origin_down),
                     node_id, raw_up, raw_down, origin_up, origin_down),
                )
            conn.commit()
        publish_netguard_snapshot()
        RUNTIME_DIRTY = False


def disable_exceeded_nodes(node_ids: list[int]) -> list[int]:
    """Apply sampled quota transitions once, outside the sampling transaction."""
    global RUNTIME_DIRTY
    if not node_ids:
        return []
    placeholders = ",".join("?" for _ in node_ids)
    with STATE_LOCK, closing(connect_db()) as conn:
        applied = [row[0] for row in conn.execute(
            f"SELECT id FROM nodes WHERE enabled=1 AND id IN ({placeholders})", node_ids
        )]
        if applied:
            conn.executemany(
                "UPDATE nodes SET enabled=0, disabled_reason='traffic_limit' WHERE id=?",
                [(node_id,) for node_id in applied],
            )
            conn.commit()
    if applied:
        RUNTIME_DIRTY = True
    return applied


def apply_runtime(*, sample_first: bool = True, force: bool = False):
    """Persist counters, apply state transitions, then rebuild exactly once."""
    global RUNTIME_DIRTY
    if sample_first:
        try:
            exceeded_ids = sample_telemetry().exceeded_ids
        except Exception:
            exceeded_ids = []
        disable_exceeded_nodes(exceeded_ids)
    if force or RUNTIME_DIRTY:
        rebuild()
        reconcile_limits()


def expire_due_nodes(now: int | None = None, apply_runtime: bool = True):
    global RUNTIME_DIRTY
    now = now if now is not None else int(time.time())
    with STATE_LOCK, closing(connect_db()) as conn:
        due = [row[0] for row in conn.execute(
            "SELECT id FROM nodes WHERE enabled=1 AND expires_at IS NOT NULL AND expires_at<=?", (now,)
        )]
        if not due:
            return []
        conn.executemany(
            "UPDATE nodes SET enabled=0, disabled_reason='expired' WHERE id=?",
            [(node_id,) for node_id in due],
        )
        conn.commit()
    RUNTIME_DIRTY = True
    if apply_runtime:
        rebuild()
        reconcile_limits()
    return due


def background_tick():
    global RUNTIME_DIRTY
    purge_sessions()
    expire_due_nodes(apply_runtime=False)
    sample = sample_telemetry()
    disable_exceeded_nodes(getattr(sample, "exceeded_ids", []))
    apply_runtime(sample_first=False)
    refresh_runtime_service_statuses()


def background_loop():
    while not STOP_EVENT.is_set():
        try:
            background_tick()
        except Exception as exc:
            print(f"NodeLite background task failed: {exc}", flush=True)
        STOP_EVENT.wait(BACKGROUND_INTERVAL)


@app.on_event("startup")
def startup():
    global WORKER, RUNTIME_DIRTY
    init_db()
    # Serialize with any in-flight rebuild so startup cannot publish a config
    # generated from a stale snapshot over a newer one.
    with REBUILD_LOCK, STATE_LOCK:
        write_config()
    # The control-plane must restore both the generated Xray configuration and
    # the dedicated connection-limit chain after every container/host restart.
    RUNTIME_DIRTY = True
    try:
        reconcile_limits()
    except Exception:
        if NETGUARD_REQUIRED:
            raise
    STOP_EVENT.clear()
    if WORKER is None or not WORKER.is_alive():
        WORKER = threading.Thread(target=background_loop, name="nodelite-controls", daemon=True)
        WORKER.start()


@app.on_event("shutdown")
def shutdown():
    STOP_EVENT.set()


def _is_ip_literal(value: str) -> bool:
    try:
        ipaddress.ip_address(value.strip().strip("[]").split("%", 1)[0])
        return True
    except ValueError:
        return False


def _is_public_ip(value: str) -> bool:
    try:
        return ipaddress.ip_address(value.strip().strip("[]").split("%", 1)[0]).is_global
    except ValueError:
        return False


def _same_ip(left: str, right: str) -> bool:
    try:
        return ipaddress.ip_address(left.strip().strip("[]")) == ipaddress.ip_address(right.strip().strip("[]"))
    except ValueError:
        return False


def advertised_host(request: Request | None = None) -> str:
    """Host clients should use for node links.

    ``PUBLIC_HOST`` is written at install time. When a VPS changes IP, the
    operator reaches the panel at the new address while the stored value still
    holds the old IP. In that case the request's IP literal is the live address;
    domains and explicitly configured hosts are left untouched.
    """
    configured = PUBLIC_HOST.strip()
    if request is None or not _is_public_ip(configured):
        return configured
    requested = (request.url.hostname or "").strip().strip("[]")
    if requested and _is_public_ip(requested) and not _same_ip(requested, configured):
        return requested
    return configured


def _row_egress(row) -> str:
    try:
        return (row["egress_ip"] or "").strip()
    except (KeyError, IndexError):
        return ""


def node_host(row, host: str | None = None) -> str:
    """Address used in a node's share link and subscription.

    The per-node egress IP wins over the panel's install-time PUBLIC_HOST so a
    multi-IP server can expose different nodes on different addresses.
    """
    try:
        advertised = (row["advertised_host"] or "").strip()
    except (KeyError, IndexError):
        advertised = ""
    return (advertised or _row_egress(row) or host or PUBLIC_HOST).strip()


def node_port(row) -> int:
    """Port advertised to clients: per-node advertised_port wins over listener.

    A relay in front of the node (1.1.1.1:200 -> node:100) only needs the
    advertised value; xray keeps listening on ``port``.
    """
    try:
        advertised = row["advertised_port"]
    except (KeyError, IndexError):
        advertised = None
    return int(advertised or row["port"])


def link_for(row, host: str | None = None):
    cfg = json.loads(row["config"])
    name = quote(row["name"], safe="")
    host = node_host(row, host)
    port = node_port(row)
    if row["protocol"] == "socks":
        username = quote(cfg["username"], safe="")
        password = quote(cfg["password"], safe="")
        return f"socks://{username}:{password}@{host}:{port}#{name}"
    if row["protocol"] == "shadowsocks":
        userinfo = f"{config_shadowsocks_method(cfg)}:{cfg['password']}"
        auth = base64.urlsafe_b64encode(userinfo.encode()).decode().rstrip("=")
        return f"ss://{auth}@{host}:{port}#{name}"
    if row["protocol"] == "tsubasa":
        # 内层 REALITY 只在隧道内可达：链接指向隧道网关地址，客户端先连
        # Tsubasa 隧道（见 serial 的 tsubasa 字段）再用这条链接。
        host = TSUBASA_TUN_ADDR
        port = int(row["port"])
    query = urlencode(
        {
            "type": REALITY_NETWORK,
            "security": "reality",
            "flow": REALITY_FLOW,
            "sni": cfg["server_name"],
            "fp": REALITY_FINGERPRINT,
            "pbk": cfg["public_key"],
            "sid": cfg["short_id"],
            "spx": REALITY_SPIDER_X,
        }, quote_via=quote, safe="",
    )
    return f"vless://{cfg['uuid']}@{host}:{port}?{query}#{name}"


def tsubasa_client_info(row, host: str | None = None) -> dict:
    cfg = json.loads(row["config"])
    server = node_host(row, host)
    tun_ip = str(cfg.get("tun_ip", ""))
    password = str(cfg.get("tsubasa_password", ""))
    snippet = (
        f'password = "{password}"\n'
        f'exits = ["nodelite={server}:{TSUBASA_CLIENT_PORT}"]\n'
        f'tun-addr = "{tun_ip}/24"\n'
        'look = "quic"\n'
        f'look-name = "{TSUBASA_LOOK_NAME}"\n'
        "\n"
        "[fec]\n"
        "enabled = true\n"
    )
    return {
        "password": password,
        "tun_ip": tun_ip,
        "server": server,
        "listen_port": TSUBASA_CLIENT_PORT,
        "look_site": TSUBASA_LOOK_SITE,
        "yamabiko": snippet,
    }


def serial(row, host: str | None = None):
    cfg = json.loads(row["config"])
    if row["protocol"] == "shadowsocks":
        cfg["method"] = config_shadowsocks_method(cfg)
    with TELEMETRY_LOCK:
        telemetry = TELEMETRY.get(row["id"])
    telemetry = telemetry or _telemetry_for_row(row, time.time(), 0)
    result = {
        "id": row["id"],
        "name": row["name"],
        "protocol": row["protocol"],
        "port": row["port"],
        "advertised_host": row["advertised_host"],
        "advertised_port": row["advertised_port"],
        "enabled": bool(row["enabled"]),
        "disabled_reason": row["disabled_reason"],
        "egress_ip": row["egress_ip"],
        "config": {key: value for key, value in cfg.items() if key != "private_key"},
        "link": link_for(row, host),
        "qr": f"api/nodes/{row['id']}/qr",
        # Admin-only: the subscription token is a bearer secret. The UI builds
        # the absolute URL from window.location plus this relative path.
        "sub_token": row["sub_token"],
        "sub_path": f"sub/{row['sub_token']}",
        "sub_qr": f"api/nodes/{row['id']}/sub/qr",
        **telemetry,
    }
    if row["protocol"] == "tsubasa":
        result["tsubasa"] = tsubasa_client_info(row, host)
    return result


def request_app_path(request: Request):
    path = request.scope.get("path", "/")
    root_path = request.scope.get("root_path", "")
    if root_path and path.startswith(root_path):
        path = path[len(root_path):] or "/"
    return path


def request_cookie_path(request: Request):
    forwarded_prefix = request.headers.get("x-forwarded-prefix", "").strip()
    root_path = forwarded_prefix or request.scope.get("root_path", "")
    return "/" if not root_path else "/" + root_path.strip("/") + "/"


def _asset_version(name: str) -> str:
    try:
        return hashlib.sha256((BASE_DIR / "static" / name).read_bytes()).hexdigest()[:12]
    except OSError:
        return "0"


# Browsers heuristically cache static files served without Cache-Control, so after
# an upgrade the panel kept running the old app.js. Fingerprint every asset URL
# with its content hash: a new release always yields new URLs.
ASSET_VERSIONS = {name: _asset_version(name) for name in ("app.js", "app.css", "login.js")}


def versioned_assets(html: str) -> str:
    for name, version in ASSET_VERSIONS.items():
        html = html.replace(f'"static/{name}"', f'"static/{name}?v={version}"')
    return html


def render_login(error: str = ""):
    template = (BASE_DIR / "static/login.html").read_text(encoding="utf-8")
    replacements = {
        "{error_hidden}": "" if error else "hidden",
        "{error_message}": error,
        "{invalid}": 'aria-invalid="true"' if error else "",
    }
    for marker, value in replacements.items():
        template = template.replace(marker, value)
    return versioned_assets(template)


def no_store(response: Response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.exception_handler(HTTPException)
async def handle_http(request, exc):
    path = request_app_path(request)
    if exc.status_code == 401 and not path.startswith("/api/") and path != "/login":
        return RedirectResponse("login", 303)
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)


@app.get("/healthz")
def healthz():
    # Liveness must never wait on Docker/systemctl while a quota rebuild is in
    # progress. The worker refreshes these cached dependency statuses.
    with TELEMETRY_LOCK:
        statuses = dict(LAST_SERVICE_STATUSES)
    with closing(connect_db()) as conn:
        conn.execute("SELECT 1").fetchone()
    return JSONResponse({"status": "ok", **statuses})


@app.get("/readyz")
def readyz():
    """Strict dependency readiness, separate from the non-blocking liveness API."""
    statuses = refresh_runtime_service_statuses()
    with closing(connect_db()) as conn:
        conn.execute("SELECT 1").fetchone()
    healthy = statuses["xray"] == "running" and statuses["netguard"] in {"running", "disabled"}
    return JSONResponse({"status": "ok" if healthy else "degraded", **statuses}, status_code=200 if healthy else 503)


@app.get("/login", response_class=HTMLResponse, response_model=None)
def login_page(request: Request) -> Response:
    if session_valid(request.cookies.get(SESSION_COOKIE), touch=False):
        return RedirectResponse("./", 303)
    return no_store(HTMLResponse(render_login()))


@app.post("/login", response_class=HTMLResponse, response_model=None)
def login(request: Request, username: str = Form(...), password: str = Form(...)) -> Response:
    ip = _client_ip(request)
    now = time.time()
    with LOGIN_RATE_LOCK:
        if login_blocked(ip, now):
            limited = Response(
                render_login("尝试过于频繁，请 10 分钟后再试。"),
                status_code=429, media_type="text/html",
                headers={"Retry-After": str(int(LOGIN_RATE_LIMIT[1]))},
            )
            return no_store(limited)
    if not (secrets.compare_digest(username, ADMIN_USER) and secrets.compare_digest(password, ADMIN_CREDENTIAL)):
        time.sleep(0.2)  # 失败固定延时，拖慢爆破/枚举
        with LOGIN_RATE_LOCK:
            login_failed(ip, time.time())
        return no_store(HTMLResponse(render_login("用户名或密码错误，请重新输入。"), 401))
    with LOGIN_RATE_LOCK:
        LOGIN_RATE.pop(ip, None)
    response = RedirectResponse("./", 303)
    response.set_cookie(
        SESSION_COOKIE, create_session(), httponly=True,
        secure=request.url.scheme == "https", samesite="lax",
        max_age=SESSION_TTL_SECONDS, path=request_cookie_path(request),
    )
    return no_store(response)


@app.post("/logout")
def logout(request: Request):
    drop_session(request.cookies.get(SESSION_COOKIE))
    response = RedirectResponse("login", 303)
    response.delete_cookie(SESSION_COOKIE, path=request_cookie_path(request))
    return no_store(response)


@app.get("/", response_class=HTMLResponse)
def home(_=Depends(require_admin)):
    return no_store(HTMLResponse(versioned_assets((BASE_DIR / "static/index.html").read_text(encoding="utf-8"))))


@app.get("/api/nodes")
def nodes(request: Request, _=Depends(require_admin)):
    host = advertised_host(request)
    with closing(connect_db()) as conn:
        return [serial(row, host) for row in conn.execute("SELECT * FROM nodes ORDER BY id DESC").fetchall()]


@app.get("/api/nodes/telemetry")
def nodes_telemetry(_=Depends(require_admin)):
    with closing(connect_db()) as conn:
        rows = conn.execute("SELECT * FROM nodes ORDER BY id DESC").fetchall()
    with TELEMETRY_LOCK:
        telemetry = dict(TELEMETRY)
    return [{"id": row["id"], **(telemetry.get(row["id"]) or _telemetry_for_row(row, time.time(), 0))} for row in rows]


@app.get("/api/server-ips")
def server_ips(_=Depends(require_admin)):
    return {"ips": local_public_ips()}


def app_version() -> str:
    """Version string baked into the installed tree (VERSION file) or env."""
    for path in (os.environ.get("NODELITE_VERSION_FILE"), str(NODELITE_HOME / "VERSION")):
        if not path:
            continue
        try:
            value = Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if value:
            return value
    return os.environ.get("NODELITE_VERSION", "").strip() or "dev"


@app.get("/api/meta")
def meta(_=Depends(require_admin)):
    return {"version": app_version()}


REALITY_TARGET_GROUPS = [
    {
        "label": "美国 · 开源软件基础设施",
        "targets": [
            {"name": "Debian", "host": "www.debian.org"},
            {"name": "PostgreSQL", "host": "www.postgresql.org"},
        ],
    },
    {
        "label": "英国 · 科研设施 / 高校",
        "targets": [
            {"name": "SKAO", "host": "www.skao.int"},
            {"name": "Imperial College London", "host": "www.imperial.ac.uk"},
        ],
    },
    {
        "label": "日本 · 二次元 / 游戏媒体",
        "targets": [
            {"name": "4Gamer", "host": "www.4gamer.net"},
            {"name": "Famitsu", "host": "www.famitsu.com"},
        ],
    },
    {
        "label": "东南亚 · 科研机构 / 旅游资讯",
        "targets": [
            {"name": "A*STAR", "host": "www.a-star.edu.sg"},
            {"name": "Visit Singapore", "host": "www.visitsingapore.com"},
        ],
    },
    {
        "label": "欧洲 · 科研 / 游戏平台",
        "targets": [
            {"name": "Fraunhofer", "host": "www.fraunhofer.de"},
            {"name": "GOG", "host": "www.gog.com"},
        ],
    },
    {
        "label": "香港 · 科创园区 / 公共服务",
        "targets": [
            {"name": "HKSTP", "host": "www.hkstp.org"},
            {"name": "Hong Kong Observatory", "host": "www.hko.gov.hk"},
        ],
    },
    {
        "label": "迪拜 · 旅游资讯 / 政务服务",
        "targets": [
            {"name": "Visit Dubai", "host": "www.visitdubai.com"},
            {"name": "Dubai Municipality", "host": "www.dm.gov.ae"},
        ],
    },
]


def reality_target_groups():
    """Reality 伪装目标：内嵌常量，不依赖任何文件或网络。"""
    return [{"label": g["label"], "targets": [dict(t) for t in g["targets"]]} for g in REALITY_TARGET_GROUPS]


@app.get("/api/reality-targets")
def reality_targets(_=Depends(require_admin)):
    return {"groups": reality_target_groups()}


@app.post("/api/nodes", status_code=201)
def create(payload: NodeInput, request: Request, _=Depends(require_admin)):
    protocol = payload.protocol.lower().strip()
    if protocol not in {"socks", "shadowsocks", "vless", "tsubasa"}:
        raise HTTPException(422, "不支持的协议")
    name = payload.name.strip()
    if not name:
        raise HTTPException(422, "节点名称不能为空")
    expires_at = resolve_expiration(payload, creating=True)
    port = payload.port or free_port()
    if port in RESERVED_PORTS:
        raise HTTPException(422, "该端口为管理面板端口，不能用于节点")
    if protocol == "socks":
        cfg = {
            "username": (payload.username or f"user{1000 + secrets.randbelow(9000)}").strip(),
            "password": payload.password or secrets.token_urlsafe(12),
        }
        if not cfg["username"]:
            raise HTTPException(422, "SOCKS 用户名不能为空")
    elif protocol == "shadowsocks":
        method = shadowsocks_method(payload.method)
        cfg = {"method": method, "password": shadowsocks_password(method, payload.password)}
    else:
        server_name, destination = reality_values(payload.server_name, payload.destination)
        private_key, public_key = x25519()
        cfg = {
            "uuid": str(uuid.uuid4()), "private_key": private_key, "public_key": public_key,
            "short_id": secrets.token_hex(4), "server_name": server_name, "destination": destination,
        }
    if protocol == "tsubasa":
        if RUNTIME_BACKEND != "native":
            raise HTTPException(422, "Tsubasa + REALITY 叠加协议仅支持原生模式安装")
        if not NATIVE_TSUBASA_BIN.exists():
            raise HTTPException(422, "服务器未安装 Tsubasa 组件，请先升级到带 Tsubasa 的 NodeLite 版本")
        cfg["tsubasa_password"] = payload.password or secrets.token_urlsafe(18)
    requested_device_limit = payload.requested_device_limit()
    max_devices = None if requested_device_limit is ... else requested_device_limit
    if protocol == "tsubasa" and max_devices is not None:
        raise HTTPException(422, "Tsubasa + REALITY 叠加协议暂不支持设备数限制")
    with STATE_LOCK, closing(connect_db()) as conn:
        try:
            if protocol == "tsubasa":
                cfg["tun_ip"] = allocate_tun_ip(conn)
            cursor = conn.execute(
                """INSERT INTO nodes(name, protocol, port, config, created_at, expires_at,
                   max_connections, max_devices, traffic_limit_mb, sub_token, egress_ip,
                   advertised_host, advertised_port)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (name, protocol, port, json.dumps(cfg), int(time.time()), expires_at,
                 None, max_devices, payload.traffic_limit_mb, new_sub_token(), payload.egress_ip,
                 payload.advertised_host, payload.advertised_port),
            )
            conn.commit()
            node_id = cursor.lastrowid
        except sqlite3.IntegrityError as exc:
            raise HTTPException(409, "端口已占用") from exc
    try:
        apply_runtime(force=True)
    except Exception:
        with closing(connect_db()) as conn:
            conn.execute("DELETE FROM nodes WHERE id=?", (node_id,))
            conn.commit()
        apply_runtime(force=True)
        raise
    with closing(connect_db()) as conn:
        return serial(conn.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone(), advertised_host(request))


@app.put("/api/nodes/{node_id}")
def update(node_id: int, payload: NodeUpdate, request: Request, _=Depends(require_admin)):
    expires_at = resolve_expiration(payload, creating=False)
    with STATE_LOCK, closing(connect_db()) as conn:
        old = conn.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()
        if not old:
            raise HTTPException(404, "节点不存在")
        name = old["name"] if payload.name is None else payload.name.strip()
        if not name:
            raise HTTPException(422, "节点名称不能为空")
        new_expiry = old["expires_at"] if expires_at is ... else expires_at
        max_devices = _device_limit(old)
        requested_device_limit = payload.requested_device_limit()
        if requested_device_limit is not ...:
            max_devices = requested_device_limit
        traffic_limit_mb = old["traffic_limit_mb"]
        if "traffic_limit_mb" in payload.model_fields_set:
            traffic_limit_mb = payload.traffic_limit_mb
        egress_ip = old["egress_ip"]
        if "egress_ip" in payload.model_fields_set:
            egress_ip = payload.egress_ip
        adv_host = old["advertised_host"]
        if "advertised_host" in payload.model_fields_set:
            adv_host = payload.advertised_host
        advertised_port = old["advertised_port"]
        if "advertised_port" in payload.model_fields_set:
            advertised_port = payload.advertised_port
        enabled = int(old["enabled"])
        disabled_reason = old["disabled_reason"]
        if new_expiry is not None and new_expiry <= int(time.time()):
            enabled = 0
            if old["enabled"] or disabled_reason is None:
                disabled_reason = "expired"
        elif disabled_reason == "expired" and (new_expiry is None or new_expiry > int(time.time())):
            enabled = 1
            disabled_reason = None
        elif disabled_reason == "traffic_limit" and "traffic_limit_mb" in payload.model_fields_set:
            used = sum(traffic_totals(old))
            if traffic_limit_mb is None or used < traffic_limit_mb * MIB:
                enabled = 1
                disabled_reason = None
        if old["protocol"] == "tsubasa" and max_devices is not None:
            raise HTTPException(422, "Tsubasa + REALITY 叠加协议暂不支持设备数限制")
        conn.execute(
            """UPDATE nodes SET name=?, expires_at=?, max_devices=?, traffic_limit_mb=?,
               egress_ip=?, advertised_host=?, advertised_port=?, enabled=?, disabled_reason=?
               WHERE id=?""",
            (name, new_expiry, max_devices, traffic_limit_mb, egress_ip, adv_host,
             advertised_port, enabled, disabled_reason, node_id),
        )
        conn.commit()
    try:
        apply_runtime(force=True)
    except Exception:
        with closing(connect_db()) as conn:
            conn.execute(
                """UPDATE nodes SET name=?, expires_at=?, max_connections=?, max_devices=?,
                   traffic_limit_mb=?, egress_ip=?, advertised_host=?, advertised_port=?,
                   enabled=?, disabled_reason=? WHERE id=?""",
                (old["name"], old["expires_at"], old["max_connections"], old["max_devices"],
                 old["traffic_limit_mb"], old["egress_ip"], old["advertised_host"],
                 old["advertised_port"], old["enabled"], old["disabled_reason"], node_id),
            )
            conn.commit()
        apply_runtime(force=True)
        raise
    with closing(connect_db()) as conn:
        return serial(conn.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone(), advertised_host(request))


@app.post("/api/nodes/{node_id}/toggle")
def toggle(node_id: int, request: Request, _=Depends(require_admin)):
    with STATE_LOCK, closing(connect_db()) as conn:
        row = conn.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()
        if not row:
            raise HTTPException(404, "节点不存在")
        if not row["enabled"] and is_expired(row):
            raise HTTPException(409, "节点已到期，请先修改有效期")
        if not row["enabled"] and traffic_limit_values(row)["traffic_exceeded"]:
            raise HTTPException(409, "节点流量已达到上限，请先提高或清除上限，或重置已用流量")
        next_enabled = 0 if row["enabled"] else 1
        conn.execute(
            "UPDATE nodes SET enabled=?, disabled_reason=? WHERE id=?",
            (next_enabled, None if next_enabled else "manual", node_id),
        )
        conn.commit()
    try:
        apply_runtime(force=True)
    except Exception:
        with closing(connect_db()) as conn:
            conn.execute(
                "UPDATE nodes SET enabled=?, disabled_reason=? WHERE id=?",
                (row["enabled"], row["disabled_reason"], node_id),
            )
            conn.commit()
        apply_runtime(force=True)
        raise
    with closing(connect_db()) as conn:
        return serial(conn.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone(), advertised_host(request))


@app.post("/api/nodes/{node_id}/traffic/reset")
def reset_traffic(node_id: int, request: Request, _=Depends(require_admin)):
    # Query Xray before taking STATE_LOCK; Docker/systemctl calls may be slow.
    stats = query_xray_stats()
    with STATE_LOCK, closing(connect_db()) as conn:
        row = conn.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()
        if not row:
            raise HTTPException(404, "节点不存在")
        # A reset must use the live Xray counters. Falling back to a stale DB
        # sample would make pre-reset bytes appear again on the next sample.
        current = stats.get(node_id, {})
        raw_up = max(0, int(current.get("uplink", 0)))
        raw_down = max(0, int(current.get("downlink", 0)))
        old = dict(row)
        enable_after_reset = not is_expired(row)
        disabled_after_reset = None
        if not enable_after_reset:
            disabled_after_reset = row["disabled_reason"] if not row["enabled"] and row["disabled_reason"] else "expired"
        conn.execute(
            """UPDATE nodes SET traffic_uplink_base=0, traffic_downlink_base=0,
               traffic_uplink_raw=?, traffic_downlink_raw=?, traffic_uplink_origin=?,
               traffic_downlink_origin=?, traffic_sampled_at=?, enabled=?, disabled_reason=?
               WHERE id=?""",
            (raw_up, raw_down, raw_up, raw_down, time.time(),
             1 if enable_after_reset else 0, disabled_after_reset, node_id),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()
    try:
        apply_runtime(sample_first=False, force=True)
    except Exception:
        with STATE_LOCK, closing(connect_db()) as conn:
            columns = list(old)
            assignments = ",".join(f"{column}=?" for column in columns if column != "id")
            values = [old[column] for column in columns if column != "id"]
            conn.execute(f"UPDATE nodes SET {assignments} WHERE id=?", (*values, node_id))
            conn.commit()
        try:
            apply_runtime(sample_first=False, force=True)
        except Exception:
            pass
        raise
    with TELEMETRY_LOCK:
        RATE_STATE.pop(node_id, None)
        TELEMETRY[node_id] = _telemetry_for_row(row, time.time(), 0)
    return serial(row, advertised_host(request))


@app.delete("/api/nodes/{node_id}", status_code=204)
def delete(node_id: int, _=Depends(require_admin)):
    with STATE_LOCK, closing(connect_db()) as conn:
        row = conn.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()
        if not row:
            raise HTTPException(404, "节点不存在")
        conn.execute("DELETE FROM nodes WHERE id=?", (node_id,))
        conn.commit()
    try:
        apply_runtime(force=True)
    except Exception:
        with closing(connect_db()) as conn:
            columns = [key for key in row.keys()]
            placeholders = ",".join("?" for _ in columns)
            conn.execute(f"INSERT INTO nodes({','.join(columns)}) VALUES({placeholders})", tuple(row[key] for key in columns))
            conn.commit()
        apply_runtime(force=True)
        raise
    with TELEMETRY_LOCK:
        TELEMETRY.pop(node_id, None)
        RATE_STATE.pop(node_id, None)
    return Response(status_code=204)


@app.get("/api/nodes/{node_id}/qr")
def qr(node_id: int, request: Request, _=Depends(require_admin)):
    with closing(connect_db()) as conn:
        row = conn.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()
    if not row:
        raise HTTPException(404, "节点不存在")
    return Response(qr_png(link_for(row, advertised_host(request))), media_type="image/png")


def qr_png(data: str) -> bytes:
    code = qrcode.QRCode(
        error_correction=qrcode.constants.ERROR_CORRECT_H,
        box_size=12,
        border=4,
    )
    code.add_data(data)
    code.make(fit=True)
    image = code.make_image(fill_color="black", back_color="white")
    output = BytesIO()
    image.save(output, "PNG")
    return output.getvalue()


def panel_base_url(request: Request, base: str | None = None) -> str:
    """Absolute panel base URL (with trailing slash) as the admin reaches it.

    The browser passes its own ``new URL('./', document.baseURI)`` so the QR
    code always encodes exactly the URL shown in the UI. It is accepted only
    when it points at the host this request arrived on; otherwise the URL is
    rebuilt from the proxy headers the gateway forwards (Host,
    X-Forwarded-Proto, X-Forwarded-Prefix).
    """
    host = request.headers.get("host", "").strip()
    if base:
        parsed = urlsplit(base)
        if (
            parsed.scheme in {"http", "https"} and parsed.netloc and parsed.netloc == host
            and not parsed.query and not parsed.fragment and parsed.path.endswith("/")
            and "@" not in parsed.netloc
        ):
            return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    scheme = request.url.scheme if request.url.scheme in {"http", "https"} else "http"
    netloc = host or f"{PUBLIC_HOST.strip()}"
    return f"{scheme}://{netloc}{request_cookie_path(request)}"


@app.get("/api/nodes/{node_id}/sub/qr")
def sub_qr(node_id: int, request: Request, base: str | None = None, _=Depends(require_admin)):
    with closing(connect_db()) as conn:
        row = conn.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()
    if not row:
        raise HTTPException(404, "节点不存在")
    url = panel_base_url(request, base) + f"sub/{row['sub_token']}"
    return no_store(Response(qr_png(url), media_type="image/png"))


@app.post("/api/nodes/{node_id}/sub/regenerate")
def regenerate_sub(node_id: int, request: Request, _=Depends(require_admin)):
    """Replace the node's subscription token; the old URL stops working at once."""
    with STATE_LOCK, closing(connect_db()) as conn:
        cursor = conn.execute(
            "UPDATE nodes SET sub_token=? WHERE id=?", (new_sub_token(), node_id)
        )
        conn.commit()
        if not cursor.rowcount:
            raise HTTPException(404, "节点不存在")
        row = conn.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()
    return serial(row, advertised_host(request))


# --- Public subscription endpoint -------------------------------------------
#
# GET <panel base>/sub/<token> needs no cookie: proxy clients fetch it
# unattended. The token is the only credential, so lookups are by exact token
# and every miss is an empty 404. Disabled, expired and over-quota nodes keep
# answering 200 with a valid but EMPTY subscription (no proxies) plus the
# usage/expiry header, so clients show why the node stopped instead of an
# import error, and no working credentials are handed out.

SUB_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{16,128}")
SUB_RATE_LOCK = threading.Lock()
SUB_RATE: dict[str, list[float]] = {}
# Requests per window per client IP. Tokens carry 192 random bits, so this is
# only a cheap flood guard, not brute-force protection. There is deliberately
# no lockout on unknown tokens: clients behind one reverse proxy share an IP
# and one bad actor must not lock valid subscribers out.
SUB_RATE_LIMIT = (120, 60.0)
SUB_RATE_MAX_KEYS = 10000

CLASH_UA_RE = re.compile(r"clash|mihomo|meta|stash|verge|flclash|clashx|nyanpasu|koala", re.I)
SINGBOX_UA_RE = re.compile(r"sing-?box|\bsf[aim]\b", re.I)
SUB_TARGETS = {
    "clash": "clash", "mihomo": "clash", "meta": "clash", "clashmeta": "clash", "stash": "clash",
    "singbox": "singbox", "sing-box": "singbox", "sfa": "singbox", "sfi": "singbox", "sfm": "singbox",
    "base64": "base64", "v2ray": "base64", "v2rayn": "base64", "raw": "base64", "plain": "base64",
}
CLASH_NETWORKS = {"raw": "tcp", "tcp": "tcp", "ws": "ws", "grpc": "grpc", "h2": "h2", "http": "http", "xhttp": "xhttp"}
# Xray's "chacha20-poly1305" is the IETF variant; mihomo and sing-box only
# accept the explicit name.
CLIENT_SS_METHODS = {"chacha20-poly1305": "chacha20-ietf-poly1305"}
SINGBOX_TRANSPORTS = {"ws": "ws", "grpc": "grpc", "h2": "http", "http": "http"}
CLASH_RESERVED_NAMES = {"DIRECT", "REJECT", "REJECT-DROP", "PASS", "COMPATIBLE", "GLOBAL", "PROXY"}
SUB_GROUP = "PROXY"


def _rate_hit(table: dict[str, list[float]], key: str, limit: tuple[int, float], now: float) -> bool:
    """Fixed-window counter. Returns True while the key is within its limit."""
    count_limit, window = limit
    entry = table.get(key)
    if entry is None or now - entry[0] >= window:
        if len(table) >= SUB_RATE_MAX_KEYS:
            for stale in [k for k, v in table.items() if now - v[0] >= window]:
                table.pop(stale, None)
            if len(table) >= SUB_RATE_MAX_KEYS:
                table.clear()
        table[key] = [now, 1]
        return True
    entry[1] += 1
    return entry[1] <= count_limit


def subscription_format(request: Request) -> str:
    for parameter in ("target", "flag", "format"):
        value = request.query_params.get(parameter, "").strip().lower()
        if value in SUB_TARGETS:
            return SUB_TARGETS[value]
    agent = request.headers.get("user-agent", "")
    if CLASH_UA_RE.search(agent):
        return "clash"
    if SINGBOX_UA_RE.search(agent):
        return "singbox"
    return "base64"


def subscription_active(row, now: int | None = None) -> bool:
    return bool(row["enabled"]) and not is_expired(row, now) and not traffic_limit_values(row)["traffic_exceeded"]


def _yaml_str(value) -> str:
    """Double-quoted scalar that is valid YAML 1.1/1.2 and valid JSON."""
    out = ['"']
    for character in str(value):
        code = ord(character)
        if character == '"':
            out.append('\\"')
        elif character == "\\":
            out.append("\\\\")
        elif 0xD800 <= code <= 0xDFFF:
            out.append("\\ufffd")
        elif (code < 0x20 or 0x7F <= code <= 0x9F or code in (0x2028, 0x2029, 0xFEFF, 0xFFFE, 0xFFFF)):
            out.append(f"\\u{code:04x}")
        else:
            out.append(character)
    out.append('"')
    return "".join(out)


def client_ss_method(cfg: dict) -> str:
    method = config_shadowsocks_method(cfg)
    return CLIENT_SS_METHODS.get(method, method)


def clash_proxy_name(row) -> str:
    name = row["name"].strip() or f"node-{row['id']}"
    return f"{name} ({row['id']})" if name.upper() in CLASH_RESERVED_NAMES else name


def clash_proxy(row, host: str | None = None) -> dict:
    """mihomo proxy mapping for one node (values are already YAML-safe)."""
    cfg = json.loads(row["config"])
    proxy = {
        "name": clash_proxy_name(row),
        "server": node_host(row, host),
        "port": node_port(row),
    }
    if row["protocol"] == "socks":
        proxy.update(type="socks5", username=cfg["username"], password=cfg["password"], udp=True)
    elif row["protocol"] == "shadowsocks":
        proxy.update(type="ss", cipher=client_ss_method(cfg), password=cfg["password"], udp=True)
    else:
        proxy.update({
            "type": "vless",
            "uuid": cfg["uuid"],
            "network": CLASH_NETWORKS.get(REALITY_NETWORK, REALITY_NETWORK),
            "tls": True,
            "udp": True,
            "flow": REALITY_FLOW,
            "servername": cfg["server_name"],
            "reality-opts": {"public-key": cfg["public_key"], "short-id": cfg["short_id"]},
            "client-fingerprint": REALITY_FINGERPRINT,
        })
    return proxy


def _yaml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_yaml_str(k)}: {_yaml_value(v)}" for k, v in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_yaml_value(item) for item in value) + "]"
    return _yaml_str(value)


def clash_config(rows, host: str | None = None) -> str:
    """Complete mihomo config. Proxies are JSON-style flow mappings (valid YAML)."""
    # 叠加节点是 Tsubasa 隧道 + 内层 REALITY 的链式结构，mihomo 格式表达不了，
    # 不生成假的直连节点（其 REALITY 入站根本不在公网监听）。
    proxies = [clash_proxy(row, host) for row in rows if row["protocol"] != "tsubasa"]
    lines = [
        "# NodeLite subscription (mihomo / Clash Meta)",
        "mixed-port: 7890",
        "allow-lan: false",
        "mode: rule",
        "log-level: info",
        "proxies:" + ("" if proxies else " []"),
    ]
    lines += [f"  - {_yaml_value(proxy)}" for proxy in proxies]
    members = [proxy["name"] for proxy in proxies] + ["DIRECT"]
    lines += [
        "proxy-groups:",
        f"  - {_yaml_value({'name': SUB_GROUP, 'type': 'select', 'proxies': members})}",
        "rules:",
        f"  - {_yaml_str('MATCH,' + SUB_GROUP)}",
        "",
    ]
    return "\n".join(lines)


def singbox_outbound(row, host: str | None = None) -> dict:
    cfg = json.loads(row["config"])
    outbound = {"tag": clash_proxy_name(row), "server": node_host(row, host), "server_port": node_port(row)}
    if row["protocol"] == "socks":
        outbound.update(type="socks", version="5", username=cfg["username"], password=cfg["password"])
    elif row["protocol"] == "shadowsocks":
        outbound.update(type="shadowsocks", method=client_ss_method(cfg), password=cfg["password"])
    else:
        outbound.update({
            "type": "vless",
            "uuid": cfg["uuid"],
            "flow": REALITY_FLOW,
            "tls": {
                "enabled": True,
                "server_name": cfg["server_name"],
                "utls": {"enabled": True, "fingerprint": REALITY_FINGERPRINT},
                "reality": {"enabled": True, "public_key": cfg["public_key"], "short_id": cfg["short_id"]},
            },
        })
        transport = SINGBOX_TRANSPORTS.get(REALITY_NETWORK)
        if transport:
            outbound["transport"] = {"type": transport}
    return outbound


def singbox_config(rows, host: str | None = None) -> str:
    """sing-box 1.11+ profile: TUN + local mixed inbound, selector, direct."""
    # 同 clash_config：叠加节点不进 sing-box 订阅。
    outbounds = [singbox_outbound(row, host) for row in rows if row["protocol"] != "tsubasa"]
    tags = [item["tag"] for item in outbounds]
    config = {
        "log": {"level": "info"},
        "inbounds": [
            {"type": "tun", "tag": "tun-in", "address": ["172.19.0.1/30", "fdfe:dcba:9876::1/126"],
             "auto_route": True, "strict_route": True},
            {"type": "mixed", "tag": "mixed-in", "listen": "127.0.0.1", "listen_port": 2080},
        ],
        "outbounds": [
            {"type": "selector", "tag": SUB_GROUP, "outbounds": tags + ["direct"],
             "default": tags[0] if tags else "direct"},
            *outbounds,
            {"type": "direct", "tag": "direct"},
        ],
        "route": {
            "rules": [{"action": "sniff"}, {"protocol": "dns", "action": "hijack-dns"}],
            "final": SUB_GROUP,
            "auto_detect_interface": True,
        },
    }
    return json.dumps(config, ensure_ascii=False, indent=2) + "\n"


def subscription_userinfo(row) -> str:
    upload, download = traffic_totals(row)
    limit = traffic_limit_values(row)["traffic_limit_bytes"] or 0
    expire = int(row["expires_at"] or 0)
    return f"upload={upload}; download={download}; total={limit}; expire={expire}"


def subscription_body(rows, fmt: str, host: str | None = None) -> tuple[str, str]:
    if fmt == "clash":
        return clash_config(rows, host), "text/yaml; charset=utf-8"
    if fmt == "singbox":
        return singbox_config(rows, host), "application/json; charset=utf-8"
    links = "\n".join(link_for(row, host) for row in rows)
    return base64.b64encode(links.encode()).decode(), "text/plain; charset=utf-8"


def _client_ip(request: Request) -> str:
    # uvicorn's proxy_headers (trusted for the local gateway only) already
    # resolved X-Forwarded-For into request.client.
    return request.client.host if request.client else "unknown"


@app.api_route("/sub/{token}", methods=["GET", "HEAD"])
def subscription(token: str, request: Request):
    now = time.time()
    ip = _client_ip(request)
    with SUB_RATE_LOCK:
        limited = not _rate_hit(SUB_RATE, ip, SUB_RATE_LIMIT, now)
    if limited:
        return no_store(Response(status_code=429, headers={"Retry-After": "60"}))
    row = None
    if SUB_TOKEN_RE.fullmatch(token):
        with closing(connect_db()) as conn:
            row = conn.execute("SELECT * FROM nodes WHERE sub_token=?", (token,)).fetchone()
    if row is None or not secrets.compare_digest(str(row["sub_token"]).encode(), token.encode()):
        return no_store(Response(status_code=404))
    fmt = subscription_format(request)
    rows = [row] if subscription_active(row, int(now)) else []
    body, media_type = subscription_body(rows, fmt, advertised_host(request))
    ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "_", row["name"]).strip("_") or f"nodelite-{row['id']}"
    headers = {
        "Content-Disposition": (
            f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(row['name'], safe='')}"
        ),
        "profile-update-interval": "24",
        "subscription-userinfo": subscription_userinfo(row),
        "profile-title": "base64:" + base64.b64encode(row["name"].encode()).decode(),
    }
    return no_store(Response(body, media_type=media_type, headers=headers))
