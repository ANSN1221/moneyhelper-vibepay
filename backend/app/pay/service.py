"""收款业务编排：下单 → 回调入账 → 核销 → 签发授权。

这一层只做**顺序**和**决策**，不写 SQL、不算签名。三条边界：

- 不信任回调（一律先 `check_notify`）；
- mock 支付只在显式配置下存在，且只能确认**自己的**订单；
- 每一次入账都要能在 `pay_notifies` / `pay_audit` 里查到来源。
"""

from __future__ import annotations

import secrets
from typing import Any

from .. import db
from . import alipay
from . import license as license_mod
from .config import load_config

NOTIFY_SUCCESS = "success"
NOTIFY_FAIL = "failure"


class PayError(Exception):
    """可直接展示给用户的收款错误（路由层映射 400/409）。"""

    def __init__(self, message: str, *, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


async def create_purchase(
    *,
    product_code: str,
    plan_code: str,
    channel: str = "web",
    return_url: str = "",
) -> dict[str, Any]:
    cfg = await load_config()
    plan = await db.pay_get_plan(product_code, plan_code)
    if plan is None:
        raise PayError("商品档位不存在", status=404)
    if not plan["active"]:
        raise PayError("该档位已下架", status=409)

    products = await db.pay_list_products(include_inactive=True)
    product = next((p for p in products if p["code"] == product_code), None)
    if product is None or not product["active"]:
        raise PayError("商品不存在或已下架", status=404)

    subject = f"{product['name']} · {plan['name']}"
    order = await db.pay_create_order(
        product_code=product_code,
        plan_code=plan_code,
        subject=subject,
        amount_cents=int(plan["price_cents"]),
        provider=cfg.provider,
        channel=channel,
        meta={"return_url": return_url} if return_url else {},
    )

    payload: dict[str, Any] = {
        "order": order,
        "product": product,
        "plan": plan,
        "provider": cfg.provider,
        "configured": cfg.configured,
        "missing": cfg.missing(),
    }
    if cfg.provider == "mock":
        # 演示模式：链接指向本地收银台，不触网
        payload["pay_url"] = f"/pay-demo?order={order['out_trade_no']}"
        payload["mock"] = True
        return payload
    if not cfg.configured:
        # 订单已建但没配置商户：保留 pending 便于配置后重试，同时明确告诉前端缺什么
        raise PayError("收款未配置：" + "、".join(cfg.missing()), status=409)
    try:
        payload["pay_url"] = alipay.build_page_pay_url(
            cfg,
            out_trade_no=order["out_trade_no"],
            subject=subject,
            amount_cents=int(order["amount_cents"]),
            return_url=return_url,
        )
    except ValueError as exc:
        raise PayError(f"生成支付链接失败：{exc}", status=409) from exc
    payload["mock"] = False
    return payload


async def handle_notify(params: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """处理一条支付宝异步通知，返回 `(回给支付宝的文本, 处理明细)`。"""
    cfg = await load_config()
    check = alipay.check_notify(params, cfg)
    dedup_key = f"{check.trade_no or params.get('trade_no', '')}:{check.trade_status}"
    if not check.ok:
        await db.pay_record_notify(
            out_trade_no=check.out_trade_no,
            dedup_key=dedup_key or secrets.token_hex(8),
            signature_ok=False,
            handled=False,
            reason=check.reason,
            raw=params,
        )
        return NOTIFY_FAIL, {"reason": check.reason, "result": "rejected"}

    settled = await db.pay_settle_order(
        out_trade_no=check.out_trade_no,
        provider_trade_no=check.trade_no,
        total_fen=check.total_fen,
        buyer_id=check.buyer_id,
        provider="alipay",
    )
    result = str(settled.get("result"))
    handled = result in ("paid", "duplicate")
    await db.pay_record_notify(
        out_trade_no=check.out_trade_no,
        dedup_key=dedup_key,
        signature_ok=True,
        handled=handled,
        reason=result,
        raw=params,
        provider="alipay",
    )
    # `duplicate` 也必须回 success：否则支付宝会一直重推同一笔
    text = NOTIFY_SUCCESS if handled else NOTIFY_FAIL
    return text, {"result": result, "order": settled.get("order")}


async def mock_confirm(out_trade_no: str) -> dict[str, Any]:
    """演示模式下手动确认支付（等价于用户在收银台点了"付款成功"）。"""
    cfg = await load_config()
    if cfg.provider != "mock":
        # 非 mock 环境暴露这个接口 = 免费领权益，因此直接拒绝
        raise PayError("当前不是演示模式，拒绝模拟支付", status=403)
    order = await db.pay_get_order(out_trade_no)
    if order is None:
        raise PayError("订单不存在", status=404)
    if order["status"] == "paid":
        return {"result": "duplicate", "order": order}
    settled = await db.pay_settle_order(
        out_trade_no=out_trade_no,
        provider_trade_no="MOCK" + secrets.token_hex(6).upper(),
        total_fen=int(order["amount_cents"]),
        buyer_id="mock-buyer",
        provider="mock",
    )
    await db.pay_record_notify(
        out_trade_no=out_trade_no,
        dedup_key=f"mock:{out_trade_no}:{settled.get('result')}",
        signature_ok=True,
        handled=True,
        reason="mock_confirm",
        raw={"out_trade_no": out_trade_no, "provider": "mock"},
        provider="mock",
    )
    return settled


async def consume_units(
    *, product_code: str, units: int = 1, idem_key: str = "", reason: str = ""
) -> dict[str, Any]:
    key = idem_key or f"auto-{secrets.token_hex(8)}"
    return await db.pay_consume(
        product_code=product_code, units=units, idem_key=key, reason=reason
    )


async def entitlement_summary(product_code: str = "") -> dict[str, Any]:
    items = await db.pay_list_entitlements(product_code)
    summary = {
        "items": items,
        "available": await db.pay_available_units(product_code) if product_code else 0,
        "has_access": await db.pay_has_access(product_code) if product_code else False,
    }
    return summary


async def issue_license_for_order(
    out_trade_no: str, *, valid_days: int = 365
) -> dict[str, Any]:
    """为一笔已支付订单签发离线授权文件。"""
    cfg = await load_config()
    order = await db.pay_get_order(out_trade_no)
    if order is None:
        raise PayError("订单不存在", status=404)
    if order["status"] != "paid":
        raise PayError("订单尚未支付，不能签发授权", status=409)
    plan = await db.pay_get_plan(order["product_code"], order["plan_code"])
    doc = license_mod.issue_license(
        {
            "sub": str(order["buyer_id"] or "local"),
            "order": out_trade_no,
            "product": order["product_code"],
            "plan": order["plan_code"],
            "grant_type": (plan or {}).get("grant_type", "times"),
            "grant_amount": int((plan or {}).get("grant_amount", 0) or 0),
            "grant_days": int((plan or {}).get("grant_days", 0) or 0),
            "paid_at": order["paid_at"],
        },
        key_path=cfg.license_key_path,
        valid_days=valid_days,
    )
    payload = doc["payload"]
    await db.pay_save_license(
        jti=str(payload["jti"]),
        payload=payload,
        signature=str(doc["signature"]),
        key_id=str(doc["key_id"]),
        expires_at=str(payload.get("expires_at") or ""),
    )
    return doc
