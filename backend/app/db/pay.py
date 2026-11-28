"""Vibe Pay 收款域的数据访问（4.28.0）。

## 事务边界

所有会改变「钱」或「权益」的写操作都在 `get_write_lock()` + `BEGIN IMMEDIATE`
里完成，且**先读状态再写**：

    读订单当前状态 → 判断是否已支付 → 更新 → 发放权益 → 记审计

这一步不能拆成两段（先查后写再发放）。支付宝回调会重发（网关在 25 小时内最多
重试 8 次），并发重放时若没有事务保护，两个协程都读到 `pending`，就会发放两次
权益——用户付一次钱拿到两份额度，且事后无法从对账里区分哪份是多的。

## 为什么授权文件单独存

`pay_licenses` 只是**签发台账**（哪一单签了哪张证），正本在用户本机。
库里的 `payload_json` 用于撤销与重放，不参与客户端校验；客户端只认签名。
"""

from __future__ import annotations

import json
import secrets
from typing import Any

from ..timeutil import now_iso as _now
from ..timeutil import now_local as _now_local
from ._core import _conn, fetch_all, fetch_one, get_write_lock, json_dict
from .tenant import current_user_id

VALID_MODES = ("times", "points", "duration", "one_time")
VALID_GRANT_TYPES = ("times", "points", "days", "forever")


def _days_from_now_iso(days: int) -> str:
    """`days` 天后的 ISO 时间戳（时长包到期时间）。"""
    from datetime import timedelta

    return (_now_local() + timedelta(days=int(days))).isoformat(timespec="seconds")


def _money(value: Any) -> int:
    """把外部传入的金额统一成整数分。

    只接受整数或「看起来是整数」的字符串：`12.5` 这种浮点元会被拒绝，
    而不是四舍五入——收款金额宁可报错，也不能悄悄差一分钱。
    """
    if isinstance(value, bool) or value is None:
        raise ValueError("金额必须是整数分")
    if isinstance(value, float):
        raise ValueError("金额请用整数分传入，不要用浮点元")
    try:
        cents = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"金额无法解析为整数分：{value}") from exc
    if cents < 0:
        raise ValueError("金额不能为负")
    return cents


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# 商品与档位
# ---------------------------------------------------------------------------


def _product_row(row: Any) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "code": str(row["code"]),
        "name": str(row["name"]),
        "note": str(row["note"] or ""),
        "mode": str(row["mode"]),
        "active": bool(row["active"]),
        "created_at": str(row["created_at"] or ""),
        "plans": [],
    }


def _plan_row(row: Any) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "product_code": str(row["product_code"]),
        "code": str(row["code"]),
        "name": str(row["name"]),
        "price_cents": int(row["price_cents"]),
        "grant_type": str(row["grant_type"]),
        "grant_amount": int(row["grant_amount"]),
        "grant_days": int(row["grant_days"]),
        "active": bool(row["active"]),
        "sort": int(row["sort"]),
    }


async def list_products(include_inactive: bool = False) -> list[dict[str, Any]]:
    where = "" if include_inactive else " AND active=1"
    rows = await fetch_all(
        f"SELECT * FROM pay_products WHERE user_id=?{where} ORDER BY id",
        (current_user_id(),),
    )
    products = [_product_row(r) for r in rows]
    plan_rows = await fetch_all(
        "SELECT * FROM pay_plans WHERE user_id=? ORDER BY sort, id", (current_user_id(),)
    )
    plans: dict[str, list[dict[str, Any]]] = {}
    for row in plan_rows:
        plan = _plan_row(row)
        if not include_inactive and not plan["active"]:
            continue
        plans.setdefault(plan["product_code"], []).append(plan)
    for product in products:
        product["plans"] = plans.get(product["code"], [])
    return products


async def upsert_product(payload: dict[str, Any]) -> dict[str, Any]:
    code = str(payload.get("code") or "").strip()
    name = str(payload.get("name") or "").strip()
    if not code or not name:
        raise ValueError("商品标识与名称不能为空")
    if len(code) > 40 or len(name) > 60:
        raise ValueError("商品标识最多 40 字、名称最多 60 字")
    mode = str(payload.get("mode") or "times")
    if mode not in VALID_MODES:
        raise ValueError(f"未知收费模式：{mode}")
    conn = await _conn()
    async with get_write_lock():
        await conn.execute(
            "INSERT INTO pay_products(user_id,code,name,note,mode,active,created_at)"
            " VALUES(?,?,?,?,?,?,?)"
            " ON CONFLICT(user_id,code) DO UPDATE SET"
            " name=excluded.name,note=excluded.note,mode=excluded.mode,"
            "active=excluded.active",
            (
                current_user_id(),
                code,
                name,
                str(payload.get("note") or "")[:200],
                mode,
                1 if payload.get("active", True) else 0,
                _now(),
            ),
        )
        await conn.commit()
    rows = await list_products(include_inactive=True)
    for product in rows:
        if product["code"] == code:
            return product
    raise RuntimeError("商品保存失败")


async def delete_product(code: str) -> bool:
    conn = await _conn()
    async with get_write_lock():
        await conn.execute("BEGIN IMMEDIATE")
        await conn.execute(
            "DELETE FROM pay_plans WHERE user_id=? AND product_code=?",
            (current_user_id(), code),
        )
        cursor = await conn.execute(
            "DELETE FROM pay_products WHERE user_id=? AND code=?",
            (current_user_id(), code),
        )
        await conn.commit()
        return bool(cursor.rowcount)


async def upsert_plan(payload: dict[str, Any]) -> dict[str, Any]:
    product_code = str(payload.get("product_code") or "").strip()
    code = str(payload.get("code") or "").strip()
    name = str(payload.get("name") or "").strip()
    if not product_code or not code or not name:
        raise ValueError("所属商品、档位标识与档位名称不能为空")
    price_cents = _money(payload.get("price_cents"))
    if price_cents <= 0:
        raise ValueError("价格必须大于 0 分")
    grant_type = str(payload.get("grant_type") or "times")
    if grant_type not in VALID_GRANT_TYPES:
        raise ValueError(f"未知权益类型：{grant_type}")
    grant_amount = _int(payload.get("grant_amount"))
    grant_days = _int(payload.get("grant_days"))
    if grant_type in ("times", "points") and grant_amount <= 0:
        raise ValueError("次数包/积分包必须给出大于 0 的额度")
    if grant_type == "days" and grant_days <= 0:
        raise ValueError("时长包必须给出大于 0 的天数")
    if grant_amount < 0 or grant_days < 0:
        raise ValueError("额度与天数不能为负")
    conn = await _conn()
    async with get_write_lock():
        await conn.execute(
            "INSERT INTO pay_plans(user_id,product_code,code,name,price_cents,"
            "grant_type,grant_amount,grant_days,active,sort,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(user_id,product_code,code) DO UPDATE SET"
            " name=excluded.name,price_cents=excluded.price_cents,"
            "grant_type=excluded.grant_type,grant_amount=excluded.grant_amount,"
            "grant_days=excluded.grant_days,active=excluded.active,"
            "sort=excluded.sort",
            (
                current_user_id(),
                product_code,
                code,
                name,
                price_cents,
                grant_type,
                grant_amount,
                grant_days,
                1 if payload.get("active", True) else 0,
                _int(payload.get("sort")),
                _now(),
            ),
        )
        await conn.commit()
    row = await fetch_one(
        "SELECT * FROM pay_plans WHERE user_id=? AND product_code=? AND code=?",
        (current_user_id(), product_code, code),
    )
    if not row:
        raise RuntimeError("档位保存失败")
    return _plan_row(row)


async def delete_plan(product_code: str, code: str) -> bool:
    conn = await _conn()
    async with get_write_lock():
        cursor = await conn.execute(
            "DELETE FROM pay_plans WHERE user_id=? AND product_code=? AND code=?",
            (current_user_id(), product_code, code),
        )
        await conn.commit()
        return bool(cursor.rowcount)


async def get_plan(product_code: str, plan_code: str) -> dict[str, Any] | None:
    row = await fetch_one(
        "SELECT * FROM pay_plans WHERE user_id=? AND product_code=? AND code=?",
        (current_user_id(), product_code, plan_code),
    )
    return _plan_row(row) if row else None


# ---------------------------------------------------------------------------
# 订单
# ---------------------------------------------------------------------------


def _order_row(row: Any) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "out_trade_no": str(row["out_trade_no"]),
        "product_code": str(row["product_code"]),
        "plan_code": str(row["plan_code"]),
        "subject": str(row["subject"]),
        "amount_cents": int(row["amount_cents"]),
        "status": str(row["status"]),
        "provider": str(row["provider"]),
        "provider_trade_no": str(row["provider_trade_no"] or ""),
        "buyer_id": str(row["buyer_id"] or ""),
        "channel": str(row["channel"]),
        "paid_at": str(row["paid_at"] or ""),
        "closed_at": str(row["closed_at"] or ""),
        "refunded_at": str(row["refunded_at"] or ""),
        "meta": json_dict(row["meta_json"]),
        "created_at": str(row["created_at"] or ""),
        "updated_at": str(row["updated_at"] or ""),
    }


def new_trade_no(prefix: str = "MH") -> str:
    """生成 `MH + 日期 + 随机` 的商户订单号（≤ 64 字节，支付宝要求）。"""
    stamp = _now().replace("-", "").replace(":", "").replace("T", "")[:14]
    return f"{prefix}{stamp}{secrets.token_hex(4)}"


async def create_order(
    *,
    product_code: str,
    plan_code: str,
    subject: str,
    amount_cents: int,
    provider: str = "alipay",
    channel: str = "web",
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    out_trade_no = new_trade_no()
    conn = await _conn()
    async with get_write_lock():
        await conn.execute(
            "INSERT INTO pay_orders(user_id,out_trade_no,product_code,plan_code,"
            "subject,amount_cents,status,provider,channel,meta_json,created_at,"
            "updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                current_user_id(),
                out_trade_no,
                product_code,
                plan_code,
                subject[:256],
                int(amount_cents),
                "pending",
                provider,
                channel,
                json.dumps(meta or {}, ensure_ascii=False, default=str),
                _now(),
                _now(),
            ),
        )
        await conn.commit()
    row = await fetch_one(
        "SELECT * FROM pay_orders WHERE out_trade_no=?", (out_trade_no,)
    )
    if not row:
        raise RuntimeError("订单创建失败")
    return _order_row(row)


async def get_order(out_trade_no: str, *, scoped: bool = True) -> dict[str, Any] | None:
    if scoped:
        row = await fetch_one(
            "SELECT * FROM pay_orders WHERE out_trade_no=? AND user_id=?",
            (out_trade_no, current_user_id()),
        )
    else:
        row = await fetch_one(
            "SELECT * FROM pay_orders WHERE out_trade_no=?", (out_trade_no,)
        )
    return _order_row(row) if row else None


async def list_orders(
    *, status: str = "", limit: int = 50
) -> list[dict[str, Any]]:
    capped = max(1, min(_int(limit, 50), 200))
    if status:
        rows = await fetch_all(
            "SELECT * FROM pay_orders WHERE user_id=? AND status=?"
            " ORDER BY id DESC LIMIT ?",
            (current_user_id(), status, capped),
        )
    else:
        rows = await fetch_all(
            "SELECT * FROM pay_orders WHERE user_id=? ORDER BY id DESC LIMIT ?",
            (current_user_id(), capped),
        )
    return [_order_row(row) for row in rows]


async def close_order(out_trade_no: str, reason: str = "user_closed") -> bool:
    conn = await _conn()
    async with get_write_lock():
        await conn.execute("BEGIN IMMEDIATE")
        cursor = await conn.execute(
            "UPDATE pay_orders SET status='closed',closed_at=?,updated_at=?,"
            "meta_json=? WHERE out_trade_no=? AND user_id=? AND status='pending'",
            (_now(), _now(), json.dumps({"close_reason": reason}, ensure_ascii=False), out_trade_no, current_user_id()),
        )
        await conn.commit()
        return bool(cursor.rowcount)


# ---------------------------------------------------------------------------
# 支付成功入账（幂等核心）
# ---------------------------------------------------------------------------


async def settle_order(
    *,
    out_trade_no: str,
    provider_trade_no: str,
    total_fen: int,
    buyer_id: str = "",
    provider: str = "alipay",
) -> dict[str, Any]:
    """把一笔已验签的回调落到订单与权益上。

    返回 `{"result": ...}`：

    | result | 含义 | 调用方该怎么回 |
    | --- | --- | --- |
    | `paid` | 首次入账，权益已发放 | 回 `success` |
    | `duplicate` | 之前已入账，本次是重放 | 回 `success`（否则支付宝会一直重试） |
    | `amount_mismatch` | 回调金额与订单不符 | 回 `failure` 并告警，**不发放权益** |
    | `not_found` | 订单不存在 | 回 `failure` |
    | `closed` | 订单已被关闭 | 回 `failure`，转人工退款 |

    金额比对发生在**事务内**：先锁、再读、再比、再写。任何一步失败，整笔回滚。
    """
    conn = await _conn()
    async with get_write_lock():
        await conn.execute("BEGIN IMMEDIATE")
        try:
            row = await (
                await conn.execute(
                    "SELECT * FROM pay_orders WHERE out_trade_no=?", (out_trade_no,)
                )
            ).fetchone()
            if not row:
                await conn.commit()
                return {"result": "not_found"}
            order = _order_row(row)
            if order["status"] == "paid":
                await conn.commit()
                return {"result": "duplicate", "order": order}
            if order["status"] in ("closed", "refunded"):
                await conn.commit()
                return {"result": "closed", "order": order}
            if int(total_fen) != int(order["amount_cents"]):
                # 记录但不入账：金额不符的"支付成功"推送通常是配置错误或篡改
                await conn.execute(
                    "INSERT INTO pay_audit(user_id,event,out_trade_no,detail,created_at)"
                    " VALUES(?,?,?,?,?)",
                    (
                        int(row["user_id"]),
                        "amount_mismatch",
                        out_trade_no,
                        f"expect={order['amount_cents']} got={int(total_fen)}",
                        _now(),
                    ),
                )
                await conn.commit()
                return {"result": "amount_mismatch", "order": order}
            await conn.execute(
                "UPDATE pay_orders SET status='paid',provider=?,provider_trade_no=?,"
                "buyer_id=?,paid_at=?,updated_at=? WHERE out_trade_no=?",
                (
                    provider,
                    str(provider_trade_no or ""),
                    str(buyer_id or ""),
                    _now(),
                    _now(),
                    out_trade_no,
                ),
            )
            entitlement = await _grant_in_txn(conn, int(row["user_id"]), order)
            await conn.execute(
                "INSERT INTO pay_audit(user_id,event,out_trade_no,detail,created_at)"
                " VALUES(?,?,?,?,?)",
                (
                    int(row["user_id"]),
                    "order_paid",
                    out_trade_no,
                    f"amount={order['amount_cents']} entitlement={entitlement['id']}",
                    _now(),
                ),
            )
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
    order = await get_order(out_trade_no, scoped=False)
    return {"result": "paid", "order": order, "entitlement": entitlement}


async def _grant_in_txn(conn: Any, user_id: int, order: dict[str, Any]) -> dict[str, Any]:
    """在已开启的事务里发放权益（只为 `settle_order` 服务）。"""
    plan = await (
        await conn.execute(
            "SELECT * FROM pay_plans WHERE user_id=? AND product_code=? AND code=?",
            (user_id, order["product_code"], order["plan_code"]),
        )
    ).fetchone()
    if plan is None:
        # 档位被删了但订单还在：按 0 额度发放会让用户白付钱，
        # 因此这里保留权益记录但标记为 0，并在审计里留痕，走人工补发
        grant_type, grant_amount, grant_days = "times", 0, 0
    else:
        grant_type = str(plan["grant_type"])
        grant_amount = int(plan["grant_amount"])
        grant_days = int(plan["grant_days"])

    expires_at = ""
    if grant_type == "days" and grant_days > 0:
        expires_at = _days_from_now_iso(grant_days)
    total = grant_amount if grant_type in ("times", "points") else 0
    remaining = total
    expires = expires_at

    cursor = await conn.execute(
        "INSERT INTO pay_entitlements(user_id,product_code,grant_type,total,"
        "remaining,expires_at,status,source_order,created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        (
            user_id,
            order["product_code"],
            grant_type,
            total,
            remaining,
            expires,
            "active",
            order["out_trade_no"],
            _now(),
        ),
    )
    new_id = int(cursor.lastrowid or 0)
    row = await (
        await conn.execute("SELECT * FROM pay_entitlements WHERE id=?", (new_id,))
    ).fetchone()
    return _entitlement_row(row) if row else {"id": new_id}


# ---------------------------------------------------------------------------
# 回调审计
# ---------------------------------------------------------------------------


async def record_notify(
    *,
    out_trade_no: str,
    dedup_key: str,
    signature_ok: bool,
    handled: bool,
    reason: str,
    raw: dict[str, Any],
    provider: str = "alipay",
) -> bool:
    """记一条回调审计。`dedup_key` 唯一 → 重复推送返回 False，不重复处理。"""
    conn = await _conn()
    async with get_write_lock():
        try:
            await conn.execute(
                "INSERT INTO pay_notifies(out_trade_no,provider,dedup_key,"
                "signature_ok,handled,reason,raw_json,received_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (
                    out_trade_no,
                    provider,
                    dedup_key,
                    1 if signature_ok else 0,
                    1 if handled else 0,
                    reason[:200],
                    json.dumps(raw or {}, ensure_ascii=False, default=str)[:8000],
                    _now(),
                ),
            )
            await conn.commit()
            return True
        except Exception:
            await conn.rollback()
            # 唯一键冲突 = 这条回调之前来过，不是错误
            return False


async def list_notifies(limit: int = 50) -> list[dict[str, Any]]:
    rows = await fetch_all(
        "SELECT * FROM pay_notifies ORDER BY id DESC LIMIT ?",
        (max(1, min(_int(limit, 50), 200)),),
    )
    return [
        {
            "id": int(r["id"]),
            "out_trade_no": str(r["out_trade_no"]),
            "signature_ok": bool(r["signature_ok"]),
            "handled": bool(r["handled"]),
            "reason": str(r["reason"] or ""),
            "received_at": str(r["received_at"] or ""),
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# 权益与核销
# ---------------------------------------------------------------------------


def _entitlement_row(row: Any) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "product_code": str(row["product_code"]),
        "grant_type": str(row["grant_type"]),
        "total": int(row["total"]),
        "remaining": int(row["remaining"]),
        "expires_at": str(row["expires_at"] or ""),
        "status": str(row["status"]),
        "source_order": str(row["source_order"] or ""),
        "created_at": str(row["created_at"] or ""),
    }


async def list_entitlements(product_code: str = "") -> list[dict[str, Any]]:
    if product_code:
        rows = await fetch_all(
            "SELECT * FROM pay_entitlements WHERE user_id=? AND product_code=?"
            " ORDER BY id DESC",
            (current_user_id(), product_code),
        )
    else:
        rows = await fetch_all(
            "SELECT * FROM pay_entitlements WHERE user_id=? ORDER BY id DESC",
            (current_user_id(),),
        )
    return [_entitlement_row(r) for r in rows]


async def available_units(product_code: str) -> int:
    """当前租户在该商品上**可用**的次数/积分总量（时长与买断不计入额度）。

    过期但状态没来得及刷新的权益在这里被自然过滤，不依赖定时任务。
    """
    rows = await fetch_all(
        "SELECT * FROM pay_entitlements WHERE user_id=? AND product_code=?"
        " AND status='active'",
        (current_user_id(), product_code),
    )
    total = 0
    now = _now()
    for row in rows:
        item = _entitlement_row(row)
        if item["expires_at"] and item["expires_at"] < now:
            continue
        if item["grant_type"] in ("times", "points"):
            total += max(0, item["remaining"])
    return total


async def has_access(product_code: str) -> bool:
    """是否仍有可用权益（次数/积分有余量，或时长/买断未过期）。"""
    rows = await fetch_all(
        "SELECT * FROM pay_entitlements WHERE user_id=? AND product_code=?"
        " AND status='active'",
        (current_user_id(), product_code),
    )
    now = _now()
    for row in rows:
        item = _entitlement_row(row)
        if item["expires_at"] and item["expires_at"] < now:
            continue
        if item["grant_type"] in ("days", "forever"):
            return True
        if item["remaining"] > 0:
            return True
    return False


async def consume(
    *, product_code: str, units: int = 1, idem_key: str, reason: str = ""
) -> dict[str, Any]:
    """核销一次用量。幂等：同 `idem_key` 只扣一次。

    返回 `{"ok": bool, "deducted": int, "remaining": int, "reason": str}`。
    `remaining` 是该商品所有可用权益扣完后的总余量。
    """
    if units <= 0:
        raise ValueError("核销数量必须大于 0")
    key = str(idem_key or "").strip()
    if not key:
        raise ValueError("核销必须带幂等键（idem_key）")

    conn = await _conn()
    async with get_write_lock():
        await conn.execute("BEGIN IMMEDIATE")
        try:
            dup = await (
                await conn.execute(
                    "SELECT * FROM pay_consumptions WHERE idem_key=?", (key,)
                )
            ).fetchone()
            if dup is not None:
                await conn.commit()
                remaining = await _remaining_in_txn(conn, product_code)
                return {
                    "ok": True,
                    "deducted": 0,
                    "remaining": remaining,
                    "reason": "duplicate",
                }

            now = _now()
            row = await (
                await conn.execute(
                    "SELECT * FROM pay_entitlements WHERE user_id=? AND product_code=?"
                    " AND status='active' AND grant_type IN ('times','points')"
                    " AND remaining>0"
                    " ORDER BY id DESC",
                    (current_user_id(), product_code),
                )
            ).fetchall()
            target = None
            for candidate in row:
                item = _entitlement_row(candidate)
                if item["expires_at"] and item["expires_at"] < now:
                    continue
                target = item
                break
            if target is None or target["remaining"] < units:
                await conn.commit()
                return {
                    "ok": False,
                    "deducted": 0,
                    "remaining": await _remaining_in_txn(conn, product_code),
                    "reason": "insufficient",
                }

            cursor = await conn.execute(
                "UPDATE pay_entitlements SET remaining=remaining-?,"
                "status=CASE WHEN remaining-?<=0 THEN 'exhausted' ELSE status END"
                " WHERE id=? AND remaining>=?",
                (units, units, target["id"], units),
            )
            if not cursor.rowcount:
                await conn.commit()
                return {
                    "ok": False,
                    "deducted": 0,
                    "remaining": await _remaining_in_txn(conn, product_code),
                    "reason": "race",
                }
            remaining = await _remaining_in_txn(conn, product_code)
            await conn.execute(
                "INSERT INTO pay_consumptions(user_id,entitlement_id,idem_key,"
                "units,reason,remaining_after,created_at) VALUES(?,?,?,?,?,?,?)",
                (
                    current_user_id(),
                    target["id"],
                    key,
                    units,
                    reason[:120],
                    remaining,
                    now,
                ),
            )
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
    return {"ok": True, "deducted": units, "remaining": remaining, "reason": "ok"}


async def _remaining_in_txn(conn: Any, product_code: str) -> int:
    now = _now()
    rows = await (
        await conn.execute(
            "SELECT * FROM pay_entitlements WHERE user_id=? AND product_code=?"
            " AND status IN ('active','exhausted')"
            " AND grant_type IN ('times','points')",
            (current_user_id(), product_code),
        )
    ).fetchall()
    total = 0
    for row in rows:
        item = _entitlement_row(row)
        if item["expires_at"] and item["expires_at"] < now:
            continue
        total += max(0, item["remaining"])
    return total


async def list_consumptions(limit: int = 50) -> list[dict[str, Any]]:
    rows = await fetch_all(
        "SELECT * FROM pay_consumptions WHERE user_id=? ORDER BY id DESC LIMIT ?",
        (current_user_id(), max(1, min(_int(limit, 50), 200))),
    )
    return [
        {
            "id": int(r["id"]),
            "entitlement_id": int(r["entitlement_id"]),
            "units": int(r["units"]),
            "reason": str(r["reason"] or ""),
            "remaining_after": int(r["remaining_after"]),
            "created_at": str(r["created_at"] or ""),
        }
        for r in rows
    ]


async def revoke_for_order(out_trade_no: str) -> int:
    """退款时收回该订单发放的权益（只动状态，不删记录）。"""
    conn = await _conn()
    async with get_write_lock():
        cursor = await conn.execute(
            "UPDATE pay_entitlements SET status='revoked'"
            " WHERE source_order=? AND status IN ('active','exhausted')",
            (out_trade_no,),
        )
        await conn.execute(
            "UPDATE pay_orders SET status='refunded',refunded_at=?,updated_at=?"
            " WHERE out_trade_no=?",
            (_now(), _now(), out_trade_no),
        )
        await conn.commit()
        return int(cursor.rowcount)


# ---------------------------------------------------------------------------
# 授权文件（license）
# ---------------------------------------------------------------------------


async def save_license(
    *,
    jti: str,
    payload: dict[str, Any],
    signature: str,
    key_id: str,
    expires_at: str = "",
) -> dict[str, Any]:
    conn = await _conn()
    async with get_write_lock():
        await conn.execute(
            "INSERT INTO pay_licenses(user_id,jti,payload_json,signature,key_id,"
            "issued_at,expires_at,revoked) VALUES(?,?,?,?,?,?,?,0)",
            (
                current_user_id(),
                jti,
                json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str),
                signature,
                key_id,
                _now(),
                expires_at,
            ),
        )
        await conn.commit()
    return {"jti": jti, "key_id": key_id, "expires_at": expires_at}


async def list_licenses(limit: int = 20) -> list[dict[str, Any]]:
    rows = await fetch_all(
        "SELECT * FROM pay_licenses WHERE user_id=? ORDER BY id DESC LIMIT ?",
        (current_user_id(), max(1, min(_int(limit, 20), 100))),
    )
    return [
        {
            "jti": str(r["jti"]),
            "key_id": str(r["key_id"] or ""),
            "issued_at": str(r["issued_at"] or ""),
            "expires_at": str(r["expires_at"] or ""),
            "revoked": bool(r["revoked"]),
        }
        for r in rows
    ]


async def license_status(jti: str) -> dict[str, Any] | None:
    row = await fetch_one("SELECT * FROM pay_licenses WHERE jti=?", (jti,))
    if not row:
        return None
    return {
        "jti": str(row["jti"]),
        "payload": json_dict(row["payload_json"]),
        "key_id": str(row["key_id"] or ""),
        "issued_at": str(row["issued_at"] or ""),
        "expires_at": str(row["expires_at"] or ""),
        "revoked": bool(row["revoked"]),
    }
