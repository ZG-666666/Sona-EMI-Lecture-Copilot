"""LectureLens 商业化鉴权、统一算力点数钱包、兑换码与爱发电（Afdian）自动支付模块。

核心设计原则：
1. 纯统一官方托管 API Key 计费：所有点数按「1 元 = 100 点」统一定价，内部采用千分点整数
   `MILLI_PER_POINT = 1000`（1 点 = 1000 毫点），彻底消灭浮点数精度漂移；
2. 反脆弱原子扣费状态机：`Reserve（预扣）-> Extend（续扣）-> Settle / Refund（实耗结算退差）`
   全部运行在 SQLite `BEGIN IMMEDIATE` 事务中，杜绝并发刷爆负数或流中断白扣费；
3. 严苛防刷与幂等：邮箱验证码防爆破、同 IP 24 小时新号赠送限额、兑换码滑窗限流、
   爱发电订单按实付金额与 `out_trade_no` 双重校验与幂等入账；
4. 所有异常在边界显式抛出对应状态码语义错误，绝不静默吞错。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import smtplib
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import aiohttp

# 1 点 = 1000 毫点（milli-points），确保整数绝对精确
MILLI_PER_POINT = 1000

# 新用户注册赠送 300 点（可完整体验 1 节 90 分钟全英专业课 + 15 页课件/拍照翻译，消除第 59:20 付费悬崖）
SIGNUP_BONUS_POINTS = 300
SIGNUP_BONUS_MP = SIGNUP_BONUS_POINTS * MILLI_PER_POINT

# 统一计费费率表（毫点）—— 单一数据源
BILLING_RATES_MP: dict[str, int] = {
    "live_audio_per_sec": 50,        # 3 点/分钟 = 0.05 点/秒 = 50 毫点/秒
    "live_audio_hold_chunk": 15_000, # 每次预扣上限 15 点（5 分钟缓冲）
    "live_audio_min_start": 3_000,   # 开播最低可用门槛 3 点；实际冻结 min(15点, 可用余额)
    "doc_page": 1_000,               # 整份课件精译：1 点/页
    "photo_translate": 2_000,        # 单页拍照/相册重排：2 点/张
    "word_lookup": 0,                # 点词查释义：0 点免费
}

# 充值套餐表（爱发电 & 线下对账统一 SKU；含早鸟 5 折价格锚点）
RECHARGE_SKUS: dict[str, dict[str, Any]] = {
    "tier_5": {
        "sku_id": "tier_5",
        "price_cny": "5.00",
        "original_price_cny": "10.00",
        "discount_badge": "内测 5 折",
        "points": 500,
        "bonus_points": 0,
        "label": "体验加油包 · 500 点",
        "desc": "≈ 2.8 小时",
    },
    "tier_12": {
        "sku_id": "tier_12",
        "price_cny": "12.00",
        "original_price_cny": "24.00",
        "discount_badge": "内测 5 折",
        "points": 1300,
        "bonus_points": 100,
        "label": "期中冲刺包 · 1,300 点（赠 100 点）",
        "desc": "≈ 7 小时",
    },
    "tier_20": {
        "sku_id": "tier_20",
        "price_cny": "20.00",
        "original_price_cny": "40.00",
        "discount_badge": "内测 5 折",
        "points": 2200,
        "bonus_points": 200,
        "label": "期末满绩包 · 2,200 点（赠 200 点）",
        "desc": "≈ 12 小时",
    },
}

_EMAIL_RX = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_REDEEM_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_ORDER_ID_RX = re.compile(r"(ord_[0-9a-f]{16})", re.IGNORECASE)


class AuthError(Exception):
    """身份认证失败（HTTP 401）。"""

    status_code = 401


class InsufficientPointsError(Exception):
    """算力点数不足（HTTP 402），携带当前余额与最低需求方便前端引导充值。"""

    status_code = 402

    def __init__(self, message: str, *, balance_points: float = 0.0, required_points: float = 0.0) -> None:
        super().__init__(message)
        self.balance_points = round(float(balance_points), 2)
        self.required_points = round(float(required_points), 2)


class RateLimitError(Exception):
    """频率受限或防爆破触发（HTTP 429）。"""

    status_code = 429


class BillingValidationError(Exception):
    """计费参数、兑换码或订单校验失败（HTTP 400）。"""

    status_code = 400


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(dt: datetime | None = None) -> str:
    return (dt or _utc_now()).isoformat(timespec="seconds")


def _sha256_hex(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def mp_to_points(mp: int) -> float:
    """将内部整数毫点转为对用户展示的点数（保留最多 2 位小数）。"""
    return round(int(mp) / float(MILLI_PER_POINT), 2)


def amount_cny_to_points(amount_str: str, sku_id: str = "") -> int:
    """根据实付金额（严格使用 Decimal）换算应入账点数，杜绝篡改跳转参数白嫖高档套餐。"""
    try:
        paid = Decimal(str(amount_str).strip())
    except (InvalidOperation, ValueError) as exc:
        raise BillingValidationError(f"非法支付金额: {amount_str}") from exc
    if paid <= Decimal("0"):
        raise BillingValidationError(f"支付金额必须大于 0: {amount_str}")

    if sku_id and sku_id in RECHARGE_SKUS:
        sku = RECHARGE_SKUS[sku_id]
        if paid == Decimal(str(sku["price_cny"])):
            return int(sku["points"])

    # 按实付金额匹配档位赠点；若用户改动了付款金额，严格按实付档位折算
    if paid >= Decimal("20.00"):
        return int((paid * Decimal("110")).to_integral_value())
    if paid == Decimal("12.00"):
        return 1300
    if paid >= Decimal("10.00"):
        return int((paid * Decimal("105")).to_integral_value())
    return int((paid * Decimal("100")).to_integral_value())


def compute_afdian_sign(token: str, params_json: str, ts: int, user_id: str) -> str:
    """计算爱发电开放平台签名：md5(token + params + params_json + ts + ts + user_id + user_id)。"""
    raw = f"{token}params{params_json}ts{int(ts)}user_id{user_id}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def normalize_redeem_code(raw: str) -> str:
    """清洗兑换码输入（去空格/横杠并转大写），提升手输容错率。"""
    return re.sub(r"[^A-Z0-9]", "", (raw or "").upper())


def generate_redeem_code_str(prefix: str = "LL") -> tuple[str, str]:
    """生成高熵随机兑换码，返回 (可读展示格式 LL-XXXX-XXXX-XXXX, 归一化纯串)。"""
    p = re.sub(r"[^A-Z0-9]", "", (prefix or "LL").upper())[:4] or "LL"
    body = "".join(secrets.choice(_REDEEM_ALPHABET) for _ in range(12))
    display = f"{p}-{body[0:4]}-{body[4:8]}-{body[8:12]}"
    return display, f"{p}{body}"


class BillingManager:
    """SQLite 事务型鉴权、钱包与订单结算引擎（与 LectureStorage 共享同一数据库文件）。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=10000;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id TEXT PRIMARY KEY,
                    email TEXT NOT NULL UNIQUE,
                    balance_mp INTEGER NOT NULL DEFAULT 0,
                    signup_ip TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS auth_otps (
                    email TEXT PRIMARY KEY,
                    code_hash TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    sent_at REAL NOT NULL,
                    client_ip TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS auth_tokens (
                    token_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(user_id)
                );
                CREATE INDEX IF NOT EXISTS idx_tokens_user ON auth_tokens(user_id);

                CREATE TABLE IF NOT EXISTS otp_send_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    client_ip TEXT NOT NULL,
                    sent_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_otp_ip_ts ON otp_send_events(client_ip, sent_at);

                CREATE TABLE IF NOT EXISTS credit_reservations (
                    req_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    scene TEXT NOT NULL,
                    hold_mp INTEGER NOT NULL,
                    settled_mp INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(user_id)
                );
                CREATE INDEX IF NOT EXISTS idx_res_status_ts ON credit_reservations(status, created_at);

                CREATE TABLE IF NOT EXISTS credit_ledger (
                    tx_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    delta_mp INTEGER NOT NULL,
                    balance_after_mp INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    meta_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(user_id)
                );
                CREATE INDEX IF NOT EXISTS idx_ledger_user ON credit_ledger(user_id, created_at);

                CREATE TABLE IF NOT EXISTS payment_orders (
                    order_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    sku_id TEXT NOT NULL,
                    amount_cny TEXT NOT NULL,
                    points INTEGER NOT NULL,
                    channel TEXT NOT NULL DEFAULT 'afdian',
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    external_trade_no TEXT UNIQUE,
                    created_at TEXT NOT NULL,
                    paid_at TEXT NOT NULL DEFAULT '',
                    FOREIGN KEY (user_id) REFERENCES users(user_id)
                );
                CREATE INDEX IF NOT EXISTS idx_orders_user ON payment_orders(user_id, created_at);

                CREATE TABLE IF NOT EXISTS redeem_codes (
                    code_norm TEXT PRIMARY KEY,
                    code_display TEXT NOT NULL,
                    points INTEGER NOT NULL,
                    price_cny REAL NOT NULL DEFAULT 0.0,
                    batch_tag TEXT NOT NULL DEFAULT 'manual',
                    status TEXT NOT NULL DEFAULT 'UNUSED',
                    used_by TEXT NOT NULL DEFAULT '',
                    used_at TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS redeem_failures (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    actor_key TEXT NOT NULL,
                    failed_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_redeem_fail_ts ON redeem_failures(actor_key, failed_at);

                CREATE TABLE IF NOT EXISTS translation_jobs (
                    entitlement_key TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    doc_id TEXT NOT NULL,
                    page_num INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    req_id TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audio_runs (
                    run_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    user_id TEXT NOT NULL DEFAULT '',
                    base_sec REAL NOT NULL DEFAULT 0.0,
                    effective_sec REAL NOT NULL DEFAULT 0.0,
                    last_seq INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'ACTIVE',
                    reservation_id TEXT NOT NULL DEFAULT '',
                    receipt_json TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_audio_runs_session ON audio_runs(session_id, status);

                CREATE TABLE IF NOT EXISTS audio_chunks_dedup (
                    run_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    start_sample INTEGER NOT NULL,
                    sample_count INTEGER NOT NULL,
                    PRIMARY KEY (run_id, seq)
                );
                """
            )

    # ---------- 邮箱验证码登录与会话 Token ----------

    def issue_otp(self, email: str, *, client_ip: str = "", cooldown_sec: int = 45) -> str:
        """签发 6 位数字邮箱验证码（10 分钟有效，含重发冷却与同 IP 频控）。"""
        clean_email = (email or "").strip().lower()
        if not _EMAIL_RX.match(clean_email):
            raise BillingValidationError("邮箱格式不正确，请检查后重试")

        now = time.time()
        ip = (client_ip or "unknown").strip()[:64]
        code = f"{secrets.randbelow(900000) + 100000}"
        code_hash = _sha256_hex(f"{clean_email}:{code}")

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute("SELECT sent_at FROM auth_otps WHERE email = ?", (clean_email,)).fetchone()
            if row and cooldown_sec > 0 and (now - float(row["sent_at"])) < cooldown_sec:
                remain = int(cooldown_sec - (now - float(row["sent_at"]))) + 1
                raise RateLimitError(f"验证码发送太频繁，请 {remain} 秒后再试")

            hour_ago = now - 3600.0
            conn.execute("DELETE FROM otp_send_events WHERE sent_at < ?", (hour_ago,))
            ip_cnt = conn.execute(
                "SELECT COUNT(*) AS cnt FROM otp_send_events WHERE client_ip = ? AND sent_at >= ?",
                (ip, hour_ago),
            ).fetchone()["cnt"]
            if ip != "unknown" and int(ip_cnt) >= 15:
                raise RateLimitError("当前网络请求验证码次数过多，请稍后再试")

            conn.execute(
                """
                INSERT INTO auth_otps (email, code_hash, expires_at, attempts, sent_at, client_ip)
                VALUES (?, ?, ?, 0, ?, ?)
                ON CONFLICT(email) DO UPDATE SET
                    code_hash = excluded.code_hash,
                    expires_at = excluded.expires_at,
                    attempts = 0,
                    sent_at = excluded.sent_at,
                    client_ip = excluded.client_ip
                """,
                (clean_email, code_hash, now + 600.0, now, ip),
            )
            conn.execute("INSERT INTO otp_send_events (client_ip, sent_at) VALUES (?, ?)", (ip, now))
            conn.commit()
            return code
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    async def send_otp_email(self, email: str, code: str, *, env: dict[str, str] | None = None) -> dict[str, Any]:
        """发送验证码邮件；未配置 SMTP 时诚实返回测试提示通道状态。"""
        cfg = env or {}
        smtp_host = (os.getenv("SMTP_HOST") or cfg.get("SMTP_HOST") or "").strip()
        smtp_user = (os.getenv("SMTP_USER") or cfg.get("SMTP_USER") or "").strip()
        smtp_pass = (os.getenv("SMTP_PASS") or cfg.get("SMTP_PASS") or "").strip()
        smtp_port = int(os.getenv("SMTP_PORT") or cfg.get("SMTP_PORT") or "465")
        dev_echo = (os.getenv("AUTH_DEV_ECHO_OTP") or cfg.get("AUTH_DEV_ECHO_OTP") or "1").strip() != "0"

        if not (smtp_host and smtp_user and smtp_pass):
            payload: dict[str, Any] = {
                "ok": True,
                "delivery": "dev_preview",
                "message": "服务器尚未配置真实发信邮箱（SMTP），当前直接展示体验验证码。",
            }
            if dev_echo:
                payload["dev_otp_hint"] = code
            return payload

        def _send_sync() -> None:
            msg = EmailMessage()
            msg["Subject"] = f"LectureLens 登录验证码：{code}"
            msg["From"] = smtp_user
            msg["To"] = email
            msg.set_content(
                f"你的 LectureLens 登录验证码是：{code}\n\n"
                "10 分钟内有效，请勿泄露给他人。如非本人操作请忽略本邮件。"
            )
            with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=12) as server:
                server.login(smtp_user, smtp_pass)
                server.send_message(msg)

        await asyncio.to_thread(_send_sync)
        return {"ok": True, "delivery": "smtp", "message": "验证码已发送至你的邮箱，请注意查收。"}

    def verify_otp_and_login(
        self,
        email: str,
        code: str,
        *,
        client_ip: str = "",
        ip_daily_bonus_cap: int = 3,
    ) -> dict[str, Any]:
        """校验邮箱验证码并签发 30 天登录 Token；首次注册按同 IP 限额赠送 180 点。"""
        clean_email = (email or "").strip().lower()
        clean_code = (code or "").strip()
        if not _EMAIL_RX.match(clean_email):
            raise BillingValidationError("邮箱格式不正确")
        if not clean_code:
            raise BillingValidationError("请输入 6 位验证码")

        now = time.time()
        ip = (client_ip or "unknown").strip()[:64]
        expected_hash = _sha256_hex(f"{clean_email}:{clean_code}")

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            otp_row = conn.execute("SELECT * FROM auth_otps WHERE email = ?", (clean_email,)).fetchone()
            if not otp_row:
                raise AuthError("请先获取邮箱验证码")
            if int(otp_row["attempts"]) >= 5:
                raise RateLimitError("验证码连续输错次数过多，请重新获取")
            if now > float(otp_row["expires_at"]):
                raise AuthError("验证码已过期，请重新获取")

            if not hmac.compare_digest(str(otp_row["code_hash"]), expected_hash):
                conn.execute(
                    "UPDATE auth_otps SET attempts = attempts + 1 WHERE email = ?",
                    (clean_email,),
                )
                conn.commit()
                raise AuthError("验证码不正确，请重新输入")

            # 验证通过立即作废验证码防重放
            conn.execute("DELETE FROM auth_otps WHERE email = ?", (clean_email,))

            user_row = conn.execute("SELECT * FROM users WHERE email = ?", (clean_email,)).fetchone()
            is_new = False
            bonus_mp = 0
            bonus_note = ""

            if user_row is None:
                is_new = True
                uid = f"u_{uuid.uuid4().hex[:12]}"
                created_iso = _utc_iso()
                # 防羊毛：同 IP 24 小时内最多前 ip_daily_bonus_cap 个新注册账号领免费体验点
                if ip != "unknown" and ip_daily_bonus_cap > 0:
                    day_ago_iso = _utc_iso(_utc_now() - timedelta(hours=24))
                    ip_signups = conn.execute(
                        "SELECT COUNT(*) AS cnt FROM users WHERE signup_ip = ? AND created_at >= ?",
                        (ip, day_ago_iso),
                    ).fetchone()["cnt"]
                    eligible = int(ip_signups) < ip_daily_bonus_cap
                else:
                    eligible = True

                bonus_mp = SIGNUP_BONUS_MP if eligible else 0
                conn.execute(
                    "INSERT INTO users (user_id, email, balance_mp, signup_ip, created_at) VALUES (?, ?, ?, ?, ?)",
                    (uid, clean_email, bonus_mp, ip, created_iso),
                )
                if bonus_mp > 0:
                    conn.execute(
                        """
                        INSERT INTO credit_ledger
                        (tx_id, user_id, delta_mp, balance_after_mp, kind, title, meta_json, created_at)
                        VALUES (?, ?, ?, ?, 'signup_bonus', '新用户注册赠送体验点数', ?, ?)
                        """,
                        (f"signup_{uid}", uid, bonus_mp, bonus_mp, json.dumps({"ip": ip}), created_iso),
                    )
                else:
                    bonus_note = "同一网络今日新领体验额度已达上限，本次未赠送初始点数，可直接使用兑换码或充值。"
                balance_mp = bonus_mp
            else:
                uid = str(user_row["user_id"])
                balance_mp = int(user_row["balance_mp"])

            raw_token = f"ll_tok_{secrets.token_hex(24)}"
            token_hash = _sha256_hex(raw_token)
            conn.execute(
                "INSERT INTO auth_tokens (token_hash, user_id, expires_at, created_at) VALUES (?, ?, ?, ?)",
                (token_hash, uid, now + 30 * 86400.0, _utc_iso()),
            )
            conn.commit()
            return {
                "token": raw_token,
                "is_new_user": is_new,
                "bonus_points": mp_to_points(bonus_mp) if is_new else 0.0,
                "bonus_note": bonus_note,
                "user": {
                    "user_id": uid,
                    "email": clean_email,
                    "balance_points": mp_to_points(balance_mp),
                },
            }
        except Exception:
            if isinstance(conn, sqlite3.Connection):
                try:
                    if conn.in_transaction:
                        conn.rollback()
                except Exception:
                    pass
            raise
        finally:
            conn.close()

    def _wallet_buckets_conn(self, conn: sqlite3.Connection, user_id: str, available_mp: int) -> dict[str, Any]:
        """计算三桶账本视图：可用（available）、进行中未结冻结（held）及预计可听秒数。"""
        held_row = conn.execute(
            "SELECT COALESCE(SUM(hold_mp), 0) AS tot FROM credit_reservations WHERE user_id = ? AND status = 'PENDING'",
            (user_id,),
        ).fetchone()
        held_mp = int(held_row["tot"] or 0) if held_row else 0
        active_row = conn.execute(
            "SELECT COALESCE(SUM(effective_sec), 0.0) AS sec FROM audio_runs WHERE user_id = ? AND status = 'ACTIVE'",
            (user_id,),
        ).fetchone()
        active_used_mp = int(round(float(active_row["sec"] or 0.0) * BILLING_RATES_MP["live_audio_per_sec"])) if active_row else 0
        unused_held_mp = max(0, held_mp - active_used_mp)
        total_usable_mp = max(0, int(available_mp) + unused_held_mp)
        playable_seconds = total_usable_mp // BILLING_RATES_MP["live_audio_per_sec"]
        return {
            "available_mp": int(available_mp),
            "available_points": mp_to_points(int(available_mp)),
            "held_mp": held_mp,
            "held_points": mp_to_points(held_mp),
            "unused_held_mp": unused_held_mp,
            "unused_held_points": mp_to_points(unused_held_mp),
            "total_usable_mp": total_usable_mp,
            "total_usable_points": mp_to_points(total_usable_mp),
            "playable_seconds": int(playable_seconds),
        }

    def get_wallet_buckets(self, user_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            u_row = conn.execute("SELECT balance_mp FROM users WHERE user_id = ?", (user_id,)).fetchone()
            avail = int(u_row["balance_mp"]) if u_row else 0
            return self._wallet_buckets_conn(conn, user_id, avail)

    def authenticate_token(self, raw_token: str) -> dict[str, Any] | None:
        """校验 Bearer Token 并返回最新用户与三桶余额信息，过期或无效返回 None。"""
        tok = (raw_token or "").strip()
        if not tok:
            return None
        tok_hash = _sha256_hex(tok)
        now = time.time()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT u.user_id, u.email, u.balance_mp, t.expires_at
                FROM auth_tokens t
                JOIN users u ON t.user_id = u.user_id
                WHERE t.token_hash = ?
                """,
                (tok_hash,),
            ).fetchone()
            if not row:
                return None
            if now > float(row["expires_at"]):
                conn.execute("DELETE FROM auth_tokens WHERE token_hash = ?", (tok_hash,))
                return None
            uid = str(row["user_id"])
            avail_mp = int(row["balance_mp"])
            buckets = self._wallet_buckets_conn(conn, uid, avail_mp)
            return {
                "user_id": uid,
                "email": str(row["email"]),
                "balance_mp": avail_mp,
                "balance_points": mp_to_points(avail_mp),
                "held_points": buckets["held_points"],
                "total_usable_points": buckets["total_usable_points"],
                "playable_seconds": buckets["playable_seconds"],
                "wallet": buckets,
            }

    def revoke_token(self, raw_token: str) -> bool:
        tok = (raw_token or "").strip()
        if not tok:
            return False
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM auth_tokens WHERE token_hash = ?", (_sha256_hex(tok),))
            return cur.rowcount > 0

    def get_user(self, user_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            if not row:
                return None
            avail_mp = int(row["balance_mp"])
            buckets = self._wallet_buckets_conn(conn, str(row["user_id"]), avail_mp)
            return {
                "user_id": str(row["user_id"]),
                "email": str(row["email"]),
                "balance_mp": avail_mp,
                "balance_points": mp_to_points(avail_mp),
                "held_points": buckets["held_points"],
                "total_usable_points": buckets["total_usable_points"],
                "playable_seconds": buckets["playable_seconds"],
                "wallet": buckets,
                "created_at": str(row["created_at"]),
            }

    def admin_grant_points(self, email: str, points: float, reason: str = "管理员手动赠点") -> dict[str, Any]:
        """给指定邮箱（不存在则自动建号）直接加点，方便线下测试与客服补单。"""
        clean_email = (email or "").strip().lower()
        if not _EMAIL_RX.match(clean_email):
            raise BillingValidationError("邮箱格式不正确")
        delta_mp = int(round(float(points) * MILLI_PER_POINT))
        if delta_mp <= 0:
            raise BillingValidationError("赠送点数必须大于 0")

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute("SELECT * FROM users WHERE email = ?", (clean_email,)).fetchone()
            if row is None:
                uid = f"u_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    "INSERT INTO users (user_id, email, balance_mp, signup_ip, created_at) VALUES (?, ?, 0, 'admin', ?)",
                    (uid, clean_email, _utc_iso()),
                )
                cur_bal = 0
            else:
                uid = str(row["user_id"])
                cur_bal = int(row["balance_mp"])

            new_bal = cur_bal + delta_mp
            conn.execute("UPDATE users SET balance_mp = ? WHERE user_id = ?", (new_bal, uid))
            tx_id = f"grant_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO credit_ledger (tx_id, user_id, delta_mp, balance_after_mp, kind, title, meta_json, created_at)
                VALUES (?, ?, ?, ?, 'admin_grant', ?, '{}', ?)
                """,
                (tx_id, uid, delta_mp, new_bal, reason[:80], _utc_iso()),
            )
            conn.commit()
            return {"user_id": uid, "email": clean_email, "granted_points": mp_to_points(delta_mp), "balance_points": mp_to_points(new_bal)}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ---------- 原子预扣 -> 续扣 -> 实耗结算 / 退款 ----------

    def reserve_points(
        self,
        user_id: str,
        *,
        scene: str,
        hold_mp: int,
        min_hold_mp: int | None = None,
        req_id: str | None = None,
    ) -> dict[str, Any]:
        """在调用大模型/语音流之前原子冻结余额；余额不足直接抛出 402。

        若设置 min_hold_mp（例如实时听课），当用户余额 >= min_hold_mp 但 < hold_mp 时，
        允许按用户剩余全额起步，防止剩 5 点却无法开播的糟糕体验。
        """
        want_mp = max(0, int(hold_mp))
        floor_mp = want_mp if min_hold_mp is None else max(0, int(min_hold_mp))
        rid = req_id or f"res_{uuid.uuid4().hex[:16]}"
        if want_mp == 0:
            return {"req_id": rid, "hold_mp": 0, "balance_points": mp_to_points((self.get_user(user_id) or {}).get("balance_mp", 0))}

        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            user_row = conn.execute("SELECT balance_mp FROM users WHERE user_id = ?", (user_id,)).fetchone()
            if not user_row:
                raise AuthError("用户不存在，请重新登录")
            bal_mp = int(user_row["balance_mp"])

            actual_hold = want_mp if bal_mp >= want_mp else (bal_mp if bal_mp >= floor_mp else -1)
            if actual_hold < 0:
                raise InsufficientPointsError(
                    f"算力点数不足：当前剩 {mp_to_points(bal_mp)} 点，本操作至少需要 {mp_to_points(floor_mp)} 点，请先充值或使用兑换码。",
                    balance_points=mp_to_points(bal_mp),
                    required_points=mp_to_points(floor_mp),
                )

            cur = conn.execute(
                "UPDATE users SET balance_mp = balance_mp - ? WHERE user_id = ? AND balance_mp >= ?",
                (actual_hold, user_id, actual_hold),
            )
            if cur.rowcount == 0:
                raise InsufficientPointsError(
                    "并发扣点冲突，当前点数不足",
                    balance_points=mp_to_points(bal_mp),
                    required_points=mp_to_points(floor_mp),
                )
            new_bal = bal_mp - actual_hold
            conn.execute(
                """
                INSERT INTO credit_reservations (req_id, user_id, scene, hold_mp, settled_mp, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, 0, 'PENDING', ?, ?)
                """,
                (rid, user_id, scene, actual_hold, now, now),
            )
            conn.commit()
            return {"req_id": rid, "hold_mp": actual_hold, "balance_mp": new_bal, "balance_points": mp_to_points(new_bal)}
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def extend_reservation(self, req_id: str, extra_hold_mp: int) -> dict[str, Any]:
        """长课堂录音期间继续向钱包追加预扣点；余额不足时返回 insufficient=True 通知优雅收尾。"""
        extra = max(0, int(extra_hold_mp))
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            res_row = conn.execute("SELECT * FROM credit_reservations WHERE req_id = ?", (req_id,)).fetchone()
            if not res_row or res_row["status"] != "PENDING":
                raise BillingValidationError(f"预扣单 {req_id} 不存在或已结束")
            uid = str(res_row["user_id"])
            user_row = conn.execute("SELECT balance_mp FROM users WHERE user_id = ?", (uid,)).fetchone()
            bal_mp = int(user_row["balance_mp"]) if user_row else 0
            grant = min(extra, bal_mp)
            if grant <= 0:
                conn.rollback()
                return {"ok": False, "hold_mp": int(res_row["hold_mp"]), "balance_points": mp_to_points(bal_mp)}

            conn.execute("UPDATE users SET balance_mp = balance_mp - ? WHERE user_id = ?", (grant, uid))
            new_hold = int(res_row["hold_mp"]) + grant
            conn.execute(
                "UPDATE credit_reservations SET hold_mp = ?, updated_at = ? WHERE req_id = ?",
                (new_hold, time.time(), req_id),
            )
            conn.commit()
            return {"ok": True, "hold_mp": new_hold, "balance_points": mp_to_points(bal_mp - grant)}
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def settle_reservation(
        self,
        req_id: str,
        *,
        actual_mp: int,
        kind: str,
        title: str,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """按实际耗用量结算预扣单：多退（自动加回余额）少补（不超过可用余额），并写入不可变流水表。"""
        want_actual = max(0, int(actual_mp))
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            res_row = conn.execute("SELECT * FROM credit_reservations WHERE req_id = ?", (req_id,)).fetchone()
            if not res_row:
                raise BillingValidationError(f"预扣单 {req_id} 不存在")
            uid = str(res_row["user_id"])
            if res_row["status"] != "PENDING":
                user_row = conn.execute("SELECT balance_mp FROM users WHERE user_id = ?", (uid,)).fetchone()
                bal_mp = int(user_row["balance_mp"]) if user_row else 0
                return {
                    "req_id": req_id,
                    "status": str(res_row["status"]),
                    "charged_points": mp_to_points(int(res_row["settled_mp"])),
                    "balance_points": mp_to_points(bal_mp),
                    "idempotent": True,
                }

            hold_mp = int(res_row["hold_mp"])
            user_row = conn.execute("SELECT balance_mp FROM users WHERE user_id = ?", (uid,)).fetchone()
            bal_mp = int(user_row["balance_mp"]) if user_row else 0

            if want_actual <= hold_mp:
                refund_mp = hold_mp - want_actual
                settled_mp = want_actual
                new_bal = bal_mp + refund_mp
                if refund_mp > 0:
                    conn.execute("UPDATE users SET balance_mp = balance_mp + ? WHERE user_id = ?", (refund_mp, uid))
            else:
                # 实际超出预扣部分：从当前余款补扣（但不允许扣成负数）
                extra_need = want_actual - hold_mp
                extra_take = min(extra_need, bal_mp)
                settled_mp = hold_mp + extra_take
                new_bal = bal_mp - extra_take
                if extra_take > 0:
                    conn.execute("UPDATE users SET balance_mp = balance_mp - ? WHERE user_id = ?", (extra_take, uid))

            conn.execute(
                "UPDATE credit_reservations SET settled_mp = ?, status = 'SETTLED', updated_at = ? WHERE req_id = ?",
                (settled_mp, time.time(), req_id),
            )
            if settled_mp > 0:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO credit_ledger
                    (tx_id, user_id, delta_mp, balance_after_mp, kind, title, meta_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"settle_{req_id}",
                        uid,
                        -settled_mp,
                        new_bal,
                        kind,
                        title[:80],
                        json.dumps(meta or {}, ensure_ascii=False),
                        _utc_iso(),
                    ),
                )
            conn.commit()
            return {
                "req_id": req_id,
                "status": "SETTLED",
                "charged_points": mp_to_points(settled_mp),
                "balance_points": mp_to_points(new_bal),
                "idempotent": False,
            }
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def refund_reservation(self, req_id: str, reason: str = "") -> dict[str, Any]:
        """上游报错或未产生结果时，100% 全额退回冻结点数。"""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            res_row = conn.execute("SELECT * FROM credit_reservations WHERE req_id = ?", (req_id,)).fetchone()
            if not res_row:
                return {"req_id": req_id, "status": "MISSING", "refunded_points": 0.0}
            uid = str(res_row["user_id"])
            if res_row["status"] != "PENDING":
                user_row = conn.execute("SELECT balance_mp FROM users WHERE user_id = ?", (uid,)).fetchone()
                return {
                    "req_id": req_id,
                    "status": str(res_row["status"]),
                    "refunded_points": 0.0,
                    "balance_points": mp_to_points(int(user_row["balance_mp"]) if user_row else 0),
                }

            hold_mp = int(res_row["hold_mp"])
            if hold_mp > 0:
                conn.execute("UPDATE users SET balance_mp = balance_mp + ? WHERE user_id = ?", (hold_mp, uid))
            conn.execute(
                "UPDATE credit_reservations SET settled_mp = 0, status = 'REFUNDED', updated_at = ? WHERE req_id = ?",
                (time.time(), req_id),
            )
            user_row = conn.execute("SELECT balance_mp FROM users WHERE user_id = ?", (uid,)).fetchone()
            new_bal = int(user_row["balance_mp"]) if user_row else 0
            conn.commit()
            return {
                "req_id": req_id,
                "status": "REFUNDED",
                "reason": reason,
                "refunded_points": mp_to_points(hold_mp),
                "balance_points": mp_to_points(new_bal),
            }
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def sweep_stale_reservations(self, max_age_sec: float = 7200.0) -> int:
        """回收超过 max_age_sec 仍处于 PENDING 的僵尸冻结单（防止异常断电丢点）。"""
        cutoff = time.time() - float(max_age_sec)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT req_id FROM credit_reservations WHERE status = 'PENDING' AND updated_at < ?",
                (cutoff,),
            ).fetchall()
        count = 0
        for r in rows:
            self.refund_reservation(str(r["req_id"]), reason="stale_cleanup")
            count += 1
        return count

    # ---------- 兑换码生成与原子核销 ----------

    def create_redeem_codes(
        self,
        *,
        points: int,
        count: int,
        price_cny: float = 0.0,
        batch_tag: str = "manual",
        prefix: str = "LL",
    ) -> list[dict[str, Any]]:
        """批量生成高熵单次有效兑换码，写入数据库供售卖/发卡核销。"""
        pts = int(points)
        cnt = int(count)
        if pts <= 0 or cnt <= 0 or cnt > 500:
            raise BillingValidationError("点数与生成数量须合法（数量 1-500）")

        created_iso = _utc_iso()
        items: list[dict[str, Any]] = []
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            while len(items) < cnt:
                display, norm = generate_redeem_code_str(prefix)
                exists = conn.execute("SELECT 1 FROM redeem_codes WHERE code_norm = ?", (norm,)).fetchone()
                if exists:
                    continue
                conn.execute(
                    """
                    INSERT INTO redeem_codes (code_norm, code_display, points, price_cny, batch_tag, status, created_at)
                    VALUES (?, ?, ?, ?, ?, 'UNUSED', ?)
                    """,
                    (norm, display, pts, round(float(price_cny), 2), batch_tag[:40], created_iso),
                )
                items.append({"code": display, "code_norm": norm, "points": pts, "price_cny": round(float(price_cny), 2), "batch_tag": batch_tag})
            conn.commit()
            return items
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def redeem_code(self, user_id: str, raw_code: str, *, client_ip: str = "") -> dict[str, Any]:
        """核销兑换码：滑窗防爆破 + 原子 UNUSED -> USED 检查，秒级到账。"""
        norm = normalize_redeem_code(raw_code)
        if len(norm) < 8:
            raise BillingValidationError("兑换码格式不正确，请核对后重输")

        now = time.time()
        actor = f"{user_id}:{(client_ip or 'unknown')[:40]}"
        window_start = now - 900.0

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute("DELETE FROM redeem_failures WHERE failed_at < ?", (window_start,))
            fail_cnt = conn.execute(
                "SELECT COUNT(*) AS cnt FROM redeem_failures WHERE actor_key = ? AND failed_at >= ?",
                (actor, window_start),
            ).fetchone()["cnt"]
            if int(fail_cnt) >= 8:
                raise RateLimitError("兑换码连续输错次数过多，请 15 分钟后再试")

            code_row = conn.execute("SELECT * FROM redeem_codes WHERE code_norm = ?", (norm,)).fetchone()
            if not code_row:
                conn.execute("INSERT INTO redeem_failures (actor_key, failed_at) VALUES (?, ?)", (actor, now))
                conn.commit()
                raise BillingValidationError("兑换码无效，请检查是否输错字母或数字")
            if code_row["status"] != "UNUSED":
                conn.execute("INSERT INTO redeem_failures (actor_key, failed_at) VALUES (?, ?)", (actor, now))
                conn.commit()
                raise BillingValidationError("该兑换码已被核销使用过，无法重复充值")

            pts = int(code_row["points"])
            delta_mp = pts * MILLI_PER_POINT
            used_iso = _utc_iso()
            cur = conn.execute(
                "UPDATE redeem_codes SET status = 'USED', used_by = ?, used_at = ? WHERE code_norm = ? AND status = 'UNUSED'",
                (user_id, used_iso, norm),
            )
            if cur.rowcount == 0:
                raise BillingValidationError("该兑换码已被抢先核销")

            conn.execute("UPDATE users SET balance_mp = balance_mp + ? WHERE user_id = ?", (delta_mp, user_id))
            bal_mp = int(conn.execute("SELECT balance_mp FROM users WHERE user_id = ?", (user_id,)).fetchone()["balance_mp"])
            conn.execute(
                """
                INSERT INTO credit_ledger (tx_id, user_id, delta_mp, balance_after_mp, kind, title, meta_json, created_at)
                VALUES (?, ?, ?, ?, 'redeem', ?, ?, ?)
                """,
                (
                    f"redeem_{norm}",
                    user_id,
                    delta_mp,
                    bal_mp,
                    f"兑换码充值 +{pts} 点",
                    json.dumps({"code_display": code_row["code_display"]}, ensure_ascii=False),
                    used_iso,
                ),
            )
            conn.commit()
            return {
                "ok": True,
                "points_added": pts,
                "balance_points": mp_to_points(bal_mp),
                "code": str(code_row["code_display"]),
            }
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    # ---------- 爱发电订单创建、Webhook 回调与主动查单兜底 ----------

    def create_payment_order(self, user_id: str, sku_id: str, *, channel: str = "afdian") -> dict[str, Any]:
        """创建本地待支付订单，返回唯一 `order_id`（透传给爱发电 custom_order_id）。"""
        if sku_id not in RECHARGE_SKUS:
            raise BillingValidationError(f"无效充值套餐: {sku_id}")
        sku = RECHARGE_SKUS[sku_id]
        oid = f"ord_{uuid.uuid4().hex[:16]}"
        created = _utc_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO payment_orders (order_id, user_id, sku_id, amount_cny, points, channel, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?)
                """,
                (oid, user_id, sku_id, str(sku["price_cny"]), int(sku["points"]), channel, created),
            )
        return {
            "order_id": oid,
            "sku": sku,
            "amount_cny": str(sku["price_cny"]),
            "points": int(sku["points"]),
            "status": "PENDING",
        }

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM payment_orders WHERE order_id = ?", (order_id,)).fetchone()
            return dict(row) if row else None

    def get_user_orders(self, user_id: str, limit: int = 20) -> list[dict[str, Any]]:
        """列出用户的充值订单（含待支付订单，支持重开 P5 继续查单）。"""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT order_id, sku_id, amount_cny, points, channel, status, external_trade_no, created_at, paid_at
                FROM payment_orders
                WHERE user_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (user_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    # ---------- 课件页级并发权益锁 & 音频录制 Run 去重结算 ----------

    def acquire_translation_entitlement(
        self,
        user_id: str,
        doc_id: str,
        page_num: int,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """原子争夺同一用户同一课件同一页的翻译权益锁，彻底杜绝自动翻页/单页/批量并发扣两次钱。"""
        uid = (user_id or "anon").strip() or "anon"
        key = f"{uid}:{doc_id}:{int(page_num)}"
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute("SELECT * FROM translation_jobs WHERE entitlement_key = ?", (key,)).fetchone()
            if row:
                st = str(row["status"])
                age = now - float(row["updated_at"] or 0.0)
                if st == "DONE" and not force:
                    conn.rollback()
                    return {"action": "cached", "entitlement_key": key}
                if st == "IN_FLIGHT" and age < 90.0:
                    conn.rollback()
                    return {"action": "wait", "entitlement_key": key, "req_id": str(row["req_id"] or "")}
                conn.execute(
                    "UPDATE translation_jobs SET status = 'IN_FLIGHT', req_id = '', updated_at = ? WHERE entitlement_key = ?",
                    (now, key),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO translation_jobs (entitlement_key, user_id, doc_id, page_num, status, req_id, updated_at)
                    VALUES (?, ?, ?, ?, 'IN_FLIGHT', '', ?)
                    """,
                    (key, uid, doc_id, int(page_num), now),
                )
            conn.commit()
            return {"action": "proceed", "entitlement_key": key}
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def finish_translation_entitlement(self, entitlement_key: str, *, status: str, req_id: str = "") -> None:
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            if status in ("DONE", "READY"):
                conn.execute(
                    "UPDATE translation_jobs SET status = 'DONE', req_id = ?, updated_at = ? WHERE entitlement_key = ?",
                    (req_id, now, entitlement_key),
                )
            else:
                conn.execute("DELETE FROM translation_jobs WHERE entitlement_key = ?", (entitlement_key,))
            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def start_or_resume_audio_run(
        self,
        run_id: str,
        *,
        session_id: str,
        user_id: str,
        base_sec: float = 0.0,
        reservation_id: str = "",
    ) -> dict[str, Any]:
        """创建全新录制 run 或在断网重连时安全复用原 ACTIVE run。"""
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute("SELECT * FROM audio_runs WHERE run_id = ?", (run_id,)).fetchone()
            if row:
                if row["status"] == "STOPPED":
                    raise BillingValidationError(f"录制任务 {run_id} 已封账结束，请创建新 run")
                conn.execute("UPDATE audio_runs SET updated_at = ? WHERE run_id = ?", (now, run_id))
                conn.commit()
                return {**dict(row), "reconnected": True}

            conn.execute(
                """
                INSERT INTO audio_runs
                (run_id, session_id, user_id, base_sec, effective_sec, last_seq, status, reservation_id, receipt_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, 0.0, 0, 'ACTIVE', ?, '', ?, ?)
                """,
                (run_id, session_id, user_id or "", float(base_sec), reservation_id or "", now, now),
            )
            conn.commit()
            return {
                "run_id": run_id,
                "session_id": session_id,
                "user_id": user_id or "",
                "base_sec": float(base_sec),
                "effective_sec": 0.0,
                "last_seq": 0,
                "status": "ACTIVE",
                "reservation_id": reservation_id or "",
                "reconnected": False,
            }
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def get_audio_run(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM audio_runs WHERE run_id = ?", (run_id,)).fetchone()
            return dict(row) if row else None

    def record_audio_chunk_dedup(
        self,
        run_id: str,
        *,
        seq: int,
        start_sample: int,
        sample_count: int,
    ) -> tuple[bool, float]:
        """记录音频采样区间并严格按 `(run_id, seq)` 与样本重叠去重，防止重连双扣。"""
        if sample_count <= 0:
            run = self.get_audio_run(run_id)
            return False, float(run["effective_sec"]) if run else 0.0

        end_sample = int(start_sample) + int(sample_count)
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            run_row = conn.execute("SELECT status, effective_sec, last_seq FROM audio_runs WHERE run_id = ?", (run_id,)).fetchone()
            if not run_row:
                conn.rollback()
                return False, 0.0
            cur_eff = float(run_row["effective_sec"] or 0.0)
            if run_row["status"] != "ACTIVE":
                conn.rollback()
                return False, cur_eff

            dup = conn.execute(
                """
                SELECT 1 FROM audio_chunks_dedup
                WHERE run_id = ? AND (seq = ? OR (start_sample < ? AND (start_sample + sample_count) > ?))
                LIMIT 1
                """,
                (run_id, int(seq), end_sample, int(start_sample)),
            ).fetchone()
            if dup:
                conn.commit()
                return False, cur_eff

            conn.execute(
                "INSERT INTO audio_chunks_dedup (run_id, seq, start_sample, sample_count) VALUES (?, ?, ?, ?)",
                (run_id, int(seq), int(start_sample), int(sample_count)),
            )
            new_eff = round(cur_eff + float(sample_count) / 16000.0, 4)
            new_seq = max(int(run_row["last_seq"] or 0), int(seq))
            conn.execute(
                "UPDATE audio_runs SET effective_sec = ?, last_seq = ?, updated_at = ? WHERE run_id = ?",
                (new_eff, new_seq, now, run_id),
            )
            conn.commit()
            return True, new_eff
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def finalize_audio_run(self, run_id: str, *, receipt: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """幂等封账录制 run：重复 stop 原样返回已保存的收据，绝不重复建历史或二次结算。"""
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute("SELECT * FROM audio_runs WHERE run_id = ?", (run_id,)).fetchone()
            if not row:
                conn.commit()
                return receipt
            if row["status"] == "STOPPED" and row["receipt_json"]:
                saved = json.loads(row["receipt_json"])
                conn.commit()
                return {**saved, "idempotent": True}
            if receipt is None:
                conn.commit()
                return None
            conn.execute(
                "UPDATE audio_runs SET status = 'STOPPED', receipt_json = ?, updated_at = ? WHERE run_id = ?",
                (json.dumps(receipt, ensure_ascii=False), now, run_id),
            )
            conn.commit()
            return receipt
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def fulfill_afdian_order(
        self,
        *,
        out_trade_no: str,
        total_amount: str,
        status: int,
        custom_order_id: str = "",
        remark: str = "",
    ) -> dict[str, Any]:
        """核销爱发电已付款订单并幂等加点。

        严防：
        1. 重复推送 Webhook 导致双倍加点（`tx_id` 与 `external_trade_no` 双重唯一索引保护）；
        2. 付款金额低于套餐标价（按实际付款金额安全折算点数，绝不白嫖）。
        """
        trade_no = (out_trade_no or "").strip()
        if not trade_no:
            raise BillingValidationError("缺少爱发电订单号 out_trade_no")
        if int(status) != 2:
            return {"handled": False, "reason": f"订单状态非已付款 (status={status})", "out_trade_no": trade_no}

        candidate_oid = (custom_order_id or "").strip()
        if not candidate_oid and remark:
            m = _ORDER_ID_RX.search(remark)
            if m:
                candidate_oid = m.group(1)

        if not candidate_oid:
            return {"handled": False, "reason": "未附带本系统订单号 custom_order_id，跳过自动加点", "out_trade_no": trade_no}

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            dup_row = conn.execute("SELECT * FROM payment_orders WHERE external_trade_no = ?", (trade_no,)).fetchone()
            if dup_row:
                u_row = conn.execute("SELECT balance_mp FROM users WHERE user_id = ?", (dup_row["user_id"],)).fetchone()
                return {
                    "handled": True,
                    "idempotent": True,
                    "order_id": str(dup_row["order_id"]),
                    "out_trade_no": trade_no,
                    "points_added": int(dup_row["points"]),
                    "balance_points": mp_to_points(int(u_row["balance_mp"]) if u_row else 0),
                }

            order_row = conn.execute("SELECT * FROM payment_orders WHERE order_id = ?", (candidate_oid,)).fetchone()
            if not order_row:
                conn.rollback()
                return {"handled": False, "reason": f"未找到本地订单 {candidate_oid}", "out_trade_no": trade_no}

            if order_row["status"] == "PAID":
                u_row = conn.execute("SELECT balance_mp FROM users WHERE user_id = ?", (order_row["user_id"],)).fetchone()
                return {
                    "handled": True,
                    "idempotent": True,
                    "order_id": candidate_oid,
                    "out_trade_no": trade_no,
                    "points_added": int(order_row["points"]),
                    "balance_points": mp_to_points(int(u_row["balance_mp"]) if u_row else 0),
                }

            pts = amount_cny_to_points(str(total_amount), str(order_row["sku_id"]))
            delta_mp = pts * MILLI_PER_POINT
            uid = str(order_row["user_id"])
            paid_iso = _utc_iso()

            conn.execute(
                """
                UPDATE payment_orders
                SET status = 'PAID', external_trade_no = ?, amount_cny = ?, points = ?, paid_at = ?
                WHERE order_id = ? AND status = 'PENDING'
                """,
                (trade_no, str(total_amount), pts, paid_iso, candidate_oid),
            )
            conn.execute("UPDATE users SET balance_mp = balance_mp + ? WHERE user_id = ?", (delta_mp, uid))
            bal_mp = int(conn.execute("SELECT balance_mp FROM users WHERE user_id = ?", (uid,)).fetchone()["balance_mp"])
            conn.execute(
                """
                INSERT INTO credit_ledger (tx_id, user_id, delta_mp, balance_after_mp, kind, title, meta_json, created_at)
                VALUES (?, ?, ?, ?, 'recharge_afdian', ?, ?, ?)
                """,
                (
                    f"afdian_{trade_no}",
                    uid,
                    delta_mp,
                    bal_mp,
                    f"微信/支付宝充值 +{pts} 点（¥{total_amount}）",
                    json.dumps({"order_id": candidate_oid, "out_trade_no": trade_no, "amount_cny": str(total_amount)}, ensure_ascii=False),
                    paid_iso,
                ),
            )
            conn.commit()
            return {
                "handled": True,
                "idempotent": False,
                "order_id": candidate_oid,
                "out_trade_no": trade_no,
                "user_id": uid,
                "points_added": pts,
                "balance_points": mp_to_points(bal_mp),
            }
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    async def query_afdian_orders(
        self,
        *,
        user_id: str,
        api_token: str,
        out_trade_no: str = "",
        page: int = 1,
        http_session: aiohttp.ClientSession | None = None,
    ) -> list[dict[str, Any]]:
        """主动调用爱发电开放平台 `query-order` 接口对账（用于防止 Webhook 偶发丢包）。"""
        uid = (user_id or "").strip()
        tok = (api_token or "").strip()
        if not uid or not tok:
            raise BillingValidationError("尚未在 .env 配置 AFDIAN_USER_ID 与 AFDIAN_API_TOKEN，无法主动查单")

        params_obj: dict[str, Any] = {"page": int(page)}
        if out_trade_no:
            params_obj["out_trade_no"] = out_trade_no.strip()
        params_json = json.dumps(params_obj, separators=(",", ":"), ensure_ascii=False)
        ts = int(time.time())
        sign = compute_afdian_sign(tok, params_json, ts, uid)
        body = {"user_id": uid, "params": params_json, "ts": ts, "sign": sign}

        owns_session = http_session is None
        sess = http_session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12), trust_env=False)
        last_err: Exception | None = None
        try:
            for endpoint in ("https://ifdian.net/api/open/query-order", "https://afdian.com/api/open/query-order"):
                try:
                    async with sess.post(endpoint, json=body) as resp:
                        text = await resp.text()
                        if resp.status >= 400:
                            last_err = RuntimeError(f"爱发电查单返回 HTTP {resp.status}: {text[:160]}")
                            continue
                        data = json.loads(text)
                        if int(data.get("ec", 0)) != 200:
                            raise RuntimeError(f"爱发电查单失败 (ec={data.get('ec')}): {data.get('em', '')}")
                        return list((data.get("data") or {}).get("list") or [])
                except Exception as exc:
                    last_err = exc
            raise RuntimeError(f"爱发电查单请求失败: {last_err}")
        finally:
            if owns_session and not sess.closed:
                await sess.close()

    # ---------- 流水查询与经营汇总 ----------

    def get_user_ledger(self, user_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT tx_id, delta_mp, balance_after_mp, kind, title, meta_json, created_at
                FROM credit_ledger
                WHERE user_id = ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (user_id, limit),
            ).fetchall()
        out = []
        for r in rows:
            out.append(
                {
                    "tx_id": str(r["tx_id"]),
                    "delta_points": mp_to_points(int(r["delta_mp"])),
                    "balance_after_points": mp_to_points(int(r["balance_after_mp"])),
                    "kind": str(r["kind"]),
                    "title": str(r["title"]),
                    "meta": json.loads(r["meta_json"] or "{}"),
                    "created_at": str(r["created_at"]),
                }
            )
        return out

    def get_billing_summary(self) -> dict[str, Any]:
        """汇总注册用户、真实付费订单数、总营收与兑换码消耗（用于 Track H 商业证明）。"""
        with self._connect() as conn:
            user_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()["cnt"]
            paid_rows = conn.execute("SELECT amount_cny, user_id FROM payment_orders WHERE status = 'PAID'").fetchall()
            redeem_used = conn.execute("SELECT COUNT(*) AS cnt, COALESCE(SUM(price_cny), 0) AS rev FROM redeem_codes WHERE status = 'USED'").fetchone()
            redeem_total = conn.execute("SELECT COUNT(*) AS cnt FROM redeem_codes").fetchone()["cnt"]
            spent_mp = conn.execute("SELECT COALESCE(SUM(-delta_mp), 0) AS tot FROM credit_ledger WHERE delta_mp < 0").fetchone()["tot"]

        afdian_rev = sum((Decimal(str(r["amount_cny"])) for r in paid_rows), Decimal("0.00"))
        paying_users = len({str(r["user_id"]) for r in paid_rows})
        return {
            "registered_users": int(user_cnt),
            "paying_users_afdian": paying_users,
            "paid_orders_afdian": len(paid_rows),
            "afdian_revenue_cny": float(afdian_rev),
            "redeem_codes_total": int(redeem_total),
            "redeem_codes_used": int(redeem_used["cnt"]),
            "redeem_face_value_cny": round(float(redeem_used["rev"] or 0.0), 2),
            "total_points_consumed": mp_to_points(int(spent_mp or 0)),
        }
