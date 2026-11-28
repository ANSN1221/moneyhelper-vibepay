"""Vibe Pay 收款 API。

## 权限分层（这是本模块最重要的设计）

| 端点 | 谁能调 | 为什么 |
| --- | --- | --- |
| 商品/档位配置、退款标记、商户配置读取 | 实例管理员 | 决定"卖什么、多少钱"，属于经营决策 |
| 下单、查自己的订单、查自己的权益、核销 | 当前用户（本机模式即租户 0） | 买家视角，不能看到别人的订单 |
| `POST /api/pay/notify` | **匿名** | 支付宝服务器直连，没有用户身份；只能靠验签 |

## 回调为什么单独放行

`notify_url` 必须公网可达且不能要求登录，否则支付宝推不进来。放行的代价是
这个端点会收到任意伪造请求——所以它**只做验签 + 入账**，不回传任何订单内容，
失败一律返回纯文本 `failure`。

## 一个刻意保留的"半成品"

`/refund` 只改本地台账（标记 refunded + 收回权益），**不调用支付宝退款接口**：
真实的资金退还需要商家号权限与人工确认，自动退款一旦写错就是直接资金损失。
响应里会明确写"本地已标记，资金请在商家后台操作"，避免把记账当退款。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from .. import db
from ..auth_guard import get_current_user, require_instance_admin
from ..logging_utils import get_logger
from ..pay import service
from ..pay.config import load_config, public_settings
from ..pay.license import public_key_pem, verify_license

router = APIRouter()
log = get_logger(__name__)


def _bad(exc: service.PayError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=str(exc))


# ---------------------------------------------------------------------------
# 商户配置与商品配置（实例管理员）
# ---------------------------------------------------------------------------


@router.get("/api/pay/config")
async def pay_config(_: Any = Depends(require_instance_admin)) -> dict[str, Any]:
    cfg = await load_config()
    return public_settings(cfg)


@router.get("/api/pay/overview")
async def pay_overview(user: Any = Depends(get_current_user)) -> dict[str, Any]:
    """一次拿全：配置状态 + 商品 + 最近订单 + 权益 + 回调审计。

    给前端和演示页共用，避免首屏打 5 个请求。
    """
    cfg = await load_config()
    products = await db.pay_list_products()
    if not products:
        products = await seed_default_catalog()
    return {
        "config": public_settings(cfg),
        "products": products,
        "orders": await db.pay_list_orders(limit=10),
        "entitlements": await db.pay_list_entitlements(),
        "notifies": await db.pay_list_notifies(limit=10),
        "consumptions": await db.pay_list_consumptions(limit=10),
        "user": (user or {}).get("username", "local"),
    }


@router.post("/api/pay/products")
async def pay_upsert_product(
    payload: dict[str, Any], _: Any = Depends(require_instance_admin)
) -> dict[str, Any]:
    try:
        return {"product": await db.pay_upsert_product(payload)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/api/pay/products/{code}")
async def pay_delete_product(
    code: str, _: Any = Depends(require_instance_admin)
) -> dict[str, Any]:
    return {"deleted": await db.pay_delete_product(code)}


@router.post("/api/pay/plans")
async def pay_upsert_plan(
    payload: dict[str, Any], _: Any = Depends(require_instance_admin)
) -> dict[str, Any]:
    try:
        return {"plan": await db.pay_upsert_plan(payload)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/api/pay/plans/{product_code}/{code}")
async def pay_delete_plan(
    product_code: str, code: str, _: Any = Depends(require_instance_admin)
) -> dict[str, Any]:
    return {"deleted": await db.pay_delete_plan(product_code, code)}


# ---------------------------------------------------------------------------
# 购买
# ---------------------------------------------------------------------------


@router.post("/api/pay/orders")
async def pay_create_order(payload: dict[str, Any]) -> dict[str, Any]:
    product_code = str(payload.get("product_code") or "").strip()
    plan_code = str(payload.get("plan_code") or "").strip()
    if not product_code or not plan_code:
        raise HTTPException(status_code=400, detail="product_code 与 plan_code 必填")
    try:
        return await service.create_purchase(
            product_code=product_code,
            plan_code=plan_code,
            channel=str(payload.get("channel") or "web")[:16],
            return_url=str(payload.get("return_url") or "")[:512],
        )
    except service.PayError as exc:
        raise _bad(exc) from exc


@router.get("/api/pay/orders")
async def pay_list_orders(status: str = "", limit: int = 50) -> dict[str, Any]:
    return {"items": await db.pay_list_orders(status=status, limit=limit)}


@router.get("/api/pay/orders/{out_trade_no}")
async def pay_get_order(out_trade_no: str) -> dict[str, Any]:
    order = await db.pay_get_order(out_trade_no)
    if order is None:
        raise HTTPException(status_code=404, detail="订单不存在")
    entitlement = None
    if order["status"] == "paid":
        rows = await db.pay_list_entitlements(order["product_code"])
        entitlement = next(
            (e for e in rows if e["source_order"] == out_trade_no), None
        )
    return {"order": order, "entitlement": entitlement}


@router.post("/api/pay/orders/{out_trade_no}/close")
async def pay_close_order(out_trade_no: str) -> dict[str, Any]:
    closed = await db.pay_close_order(out_trade_no)
    return {"closed": closed}


@router.post("/api/pay/orders/{out_trade_no}/refund")
async def pay_refund_order(
    out_trade_no: str, _: Any = Depends(require_instance_admin)
) -> dict[str, Any]:
    revoked = await db.pay_revoke_for_order(out_trade_no)
    return {
        "revoked_entitlements": revoked,
        "local_only": True,
        "note": "本地台账已标记退款并收回权益；资金退款请在支付宝商家后台操作",
    }


# ---------------------------------------------------------------------------
# 支付宝异步通知（匿名，只能靠验签）
# ---------------------------------------------------------------------------


@router.post("/api/pay/notify")
async def pay_notify(request: Request) -> PlainTextResponse:
    """支付宝服务器回调。无论成败都只回纯文本，不回 JSON、不回订单内容。"""
    try:
        form = dict((await request.form()).items())
    except Exception:  # noqa: BLE001 — 非法报文按失败处理
        return PlainTextResponse("failure", status_code=200)
    text, detail = await service.handle_notify(form)
    if text != service.NOTIFY_SUCCESS:
        # 生产里最常见的"支付失败"其实是回调验签不过，日志要能直接看到原因
        log.info("pay notify rejected: %s", detail.get("reason"))
    return PlainTextResponse(text, status_code=200)


@router.get("/api/pay/notify")
async def pay_notify_hint() -> PlainTextResponse:
    """有人用浏览器打开回调地址时给一句人话，避免误认为接口坏了。"""
    return PlainTextResponse("该地址仅供支付宝服务器调用，人工访问无意义。")


# ---------------------------------------------------------------------------
# 演示模式
# ---------------------------------------------------------------------------


@router.post("/api/pay/mock/{out_trade_no}/confirm")
async def pay_mock_confirm(out_trade_no: str) -> dict[str, Any]:
    try:
        return await service.mock_confirm(out_trade_no)
    except service.PayError as exc:
        raise _bad(exc) from exc


# ---------------------------------------------------------------------------
# 权益
# ---------------------------------------------------------------------------


@router.get("/api/pay/entitlements")
async def pay_entitlements(product_code: str = "") -> dict[str, Any]:
    return await service.entitlement_summary(product_code)


@router.post("/api/pay/consume")
async def pay_consume(payload: dict[str, Any]) -> dict[str, Any]:
    product_code = str(payload.get("product_code") or "").strip()
    if not product_code:
        raise HTTPException(status_code=400, detail="product_code 必填")
    try:
        units = int(payload.get("units") or 1)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="units 必须是整数") from exc
    try:
        return await db.pay_consume(
            product_code=product_code,
            units=units,
            idem_key=str(payload.get("idem_key") or ""),
            reason=str(payload.get("reason") or "")[:120],
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# 授权文件
# ---------------------------------------------------------------------------


@router.get("/api/pay/license/public-key")
async def pay_license_public_key() -> dict[str, Any]:
    cfg = await load_config()
    return {"alg": "Ed25519", "public_key": public_key_pem(cfg.license_key_path)}


@router.get("/api/pay/license/{out_trade_no}")
async def pay_issue_license(out_trade_no: str) -> JSONResponse:
    try:
        doc = await service.issue_license_for_order(out_trade_no)
    except service.PayError as exc:
        raise _bad(exc) from exc
    return JSONResponse(
        doc,
        headers={
            "Content-Disposition": f'attachment; filename="moneyhelper-{out_trade_no}.license.json"'
        },
    )


@router.post("/api/pay/license/verify")
async def pay_verify_license(payload: dict[str, Any]) -> dict[str, Any]:
    cfg = await load_config()
    return verify_license(payload, public_key_pem(cfg.license_key_path))


# ---------------------------------------------------------------------------
# 演示收银台
# ---------------------------------------------------------------------------


@router.get("/pay-demo", response_class=HTMLResponse, include_in_schema=False)
async def pay_demo_page() -> HTMLResponse:
    from ..pay.demo_page import render

    return HTMLResponse(render())


@router.get("/api/pay/health")
async def pay_health() -> dict[str, Any]:
    cfg = await load_config()
    return {
        "provider": cfg.provider,
        "configured": cfg.configured,
        "missing": cfg.missing(),
        "license_public_key": bool(public_key_pem(cfg.license_key_path)),
    }


async def seed_default_catalog() -> list[dict[str, Any]]:
    """首次打开时给一份可跑完的示例商品（只种一次，不覆盖用户配置）。

    价格与额度都是演示值，与 Vibe Pay 文档里的示意档位一致：次数包 / 时长包 / 买断。
    """
    if await db.pay_list_products(include_inactive=True):
        return await db.pay_list_products()
    catalog = [
        {
            "code": "moneyhelper_pro",
            "name": "MoneyHelper 专业版",
            "note": "一句话记账、对账、结账全部解锁",
            "mode": "one_time",
            "plans": [
                {
                    "code": "pro_lifetime",
                    "name": "买断 · 长期使用",
                    "price_cents": 3990,
                    "grant_type": "forever",
                },
                {
                    "code": "pro_month",
                    "name": "月享包 · 30 天",
                    "price_cents": 990,
                    "grant_type": "days",
                    "grant_days": 30,
                },
            ],
        },
        {
            "code": "ai_bookkeeping",
            "name": "AI 记账次数包",
            "note": "让 Agent 帮你把一句话拆成分录",
            "mode": "times",
            "plans": [
                {
                    "code": "times_20",
                    "name": "标准包 · 20 次",
                    "price_cents": 990,
                    "grant_type": "times",
                    "grant_amount": 20,
                },
                {
                    "code": "times_50",
                    "name": "进阶包 · 50 次",
                    "price_cents": 1990,
                    "grant_type": "times",
                    "grant_amount": 50,
                },
            ],
        },
    ]
    for product in catalog:
        await db.pay_upsert_product(
            {
                "code": product["code"],
                "name": product["name"],
                "note": product["note"],
                "mode": product["mode"],
            }
        )
        for index, plan in enumerate(product["plans"]):
            await db.pay_upsert_plan({**plan, "product_code": product["code"], "sort": index})
    return await db.pay_list_products()
