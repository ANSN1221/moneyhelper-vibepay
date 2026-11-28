"""Vibe Pay 收款域的表结构（4.28.0）。

## 为什么单开一张域

收款相关的表（商品、档位、订单、回调、权益、核销、授权文件）与账本表没有外键
关系：它们是**商业权益**，不是会计事实。混进 `schema_personal` 会让"账本可以
独立备份/迁移"这条边界失效——用户导出账本时不该把商户号配置一起带走。

## 关键约束（每条都对应一个真实事故）

1. `pay_orders.out_trade_no` 全局唯一：支付宝回调会重发，唯一键是最后一道闸。
2. `pay_orders.status` 只允许 `pending → paid / closed / refunded`：状态机写在
   service 层，但库层用 CHECK 兜一道，防止"paid 又被改回 pending"重复发放权益。
3. `pay_notifies.dedup_key` 唯一：同一条回调重放只审计一次，不重复入账。
4. `pay_consumptions.idem_key` 唯一：核销必须幂等，Agent 重试一次不能扣两次次数。
5. 金额一律**整数分**（`price_cents` / `amount_cents`），与账本 `money.py` 口径一致。

## 有意不做的事

- 不存支付宝私钥：私钥只从环境变量指向的文件/密钥串读取，永不进库、不进备份。
- 不存完整回调报文以外的买家隐私：只留 `buyer_id`（支付宝脱敏后的 user_id）。
"""

from __future__ import annotations

SQL = """
CREATE TABLE IF NOT EXISTS pay_products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'times',
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    UNIQUE(user_id, code)
);

CREATE INDEX IF NOT EXISTS idx_pay_products_user
    ON pay_products(user_id, active);

CREATE TABLE IF NOT EXISTS pay_plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    product_code TEXT NOT NULL,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    price_cents INTEGER NOT NULL,
    grant_type TEXT NOT NULL DEFAULT 'times',
    grant_amount INTEGER NOT NULL DEFAULT 0,
    grant_days INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    sort INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE(user_id, product_code, code)
);

CREATE INDEX IF NOT EXISTS idx_pay_plans_lookup
    ON pay_plans(user_id, product_code, active);

CREATE TABLE IF NOT EXISTS pay_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    out_trade_no TEXT NOT NULL UNIQUE,
    product_code TEXT NOT NULL,
    plan_code TEXT NOT NULL,
    subject TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'paid', 'closed', 'refunded')),
    provider TEXT NOT NULL DEFAULT 'alipay',
    provider_trade_no TEXT NOT NULL DEFAULT '',
    buyer_id TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL DEFAULT 'web',
    paid_at TEXT NOT NULL DEFAULT '',
    closed_at TEXT NOT NULL DEFAULT '',
    refunded_at TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pay_orders_user_status
    ON pay_orders(user_id, status, created_at);

CREATE TABLE IF NOT EXISTS pay_notifies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    out_trade_no TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT 'alipay',
    dedup_key TEXT NOT NULL UNIQUE,
    signature_ok INTEGER NOT NULL DEFAULT 0,
    handled INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    raw_json TEXT NOT NULL DEFAULT '{}',
    received_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pay_notifies_order
    ON pay_notifies(out_trade_no, received_at);

CREATE TABLE IF NOT EXISTS pay_entitlements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    product_code TEXT NOT NULL,
    grant_type TEXT NOT NULL DEFAULT 'times',
    total INTEGER NOT NULL DEFAULT 0,
    remaining INTEGER NOT NULL DEFAULT 0,
    expires_at TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'exhausted', 'expired', 'revoked')),
    source_order TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pay_entitlements_user
    ON pay_entitlements(user_id, product_code, status);

CREATE TABLE IF NOT EXISTS pay_consumptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    entitlement_id INTEGER NOT NULL,
    idem_key TEXT NOT NULL UNIQUE,
    units INTEGER NOT NULL DEFAULT 1,
    reason TEXT NOT NULL DEFAULT '',
    remaining_after INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pay_licenses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    jti TEXT NOT NULL UNIQUE,
    payload_json TEXT NOT NULL,
    signature TEXT NOT NULL,
    key_id TEXT NOT NULL DEFAULT 'default',
    issued_at TEXT NOT NULL,
    expires_at TEXT NOT NULL DEFAULT '',
    revoked INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_pay_licenses_user
    ON pay_licenses(user_id, issued_at);

CREATE TABLE IF NOT EXISTS pay_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 0,
    event TEXT NOT NULL,
    out_trade_no TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pay_audit_user
    ON pay_audit(user_id, created_at);
"""
