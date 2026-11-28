"""支付宝网页支付与异步通知（协议层）。

## 只实现 Vibe Pay 基础收款能力需要的两个动作

1. `alipay.trade.page.pay` —— 生成跳转链接（电脑网站支付，PC 应用的标准形态）；
2. 异步通知验签 —— 判断"这条支付成功推送是不是支付宝发的"。

## 回调为什么必须当成不可信输入

`notify_url` 是公网地址，任何人可以 POST。没有验签的实现会把伪造请求当成支付成功，
用户不花钱拿到权益。因此这里的顺序是固定的：

    验签 → 核对 app_id（防串商户）→ 核对金额（在 db 层事务内）→ 发放权益

任何一步不通过都只记审计、不回 `success`。回 `success` 等于告诉支付宝"别重试了"，
在不确定时必须回 `failure`，让它在 25 小时内继续重推。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote_plus, urlencode

from . import sign
from .config import PayConfig

CST = timezone(timedelta(hours=8))
PAID_STATUS = ("TRADE_SUCCESS", "TRADE_FINISHED")


@dataclass(frozen=True)
class NotifyCheck:
    ok: bool
    reason: str
    out_trade_no: str = ""
    trade_no: str = ""
    total_fen: int = 0
    buyer_id: str = ""
    trade_status: str = ""
    app_id: str = ""


def _timestamp() -> str:
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")


def yuan_text(cents: int) -> str:
    """整数分 → 支付宝要求的 `12.34` 文本。"""
    value = int(cents)
    return f"{value // 100}.{value % 100:02d}"


def build_page_pay_url(
    cfg: PayConfig,
    *,
    out_trade_no: str,
    subject: str,
    amount_cents: int,
    return_url: str = "",
    timeout_minutes: int = 30,
) -> str:
    """生成电脑网站支付跳转链接（含 RSA2 签名）。"""
    if not cfg.configured:
        raise ValueError("收款未配置：" + "、".join(cfg.missing()))
    biz = {
        "out_trade_no": out_trade_no,
        "product_code": "FAST_INSTANT_TRADE_PAY",
        "total_amount": yuan_text(amount_cents),
        "subject": subject[:256],
        "timeout_express": f"{max(1, int(timeout_minutes))}m",
    }
    params: dict[str, Any] = {
        "app_id": cfg.app_id,
        "method": "alipay.trade.page.pay",
        "format": "JSON",
        "charset": "utf-8",
        "sign_type": "RSA2",
        "timestamp": _timestamp(),
        "version": "1.0",
        "notify_url": cfg.notify_url,
        "biz_content": json.dumps(biz, ensure_ascii=False, separators=(",", ":")),
    }
    if return_url or cfg.return_url:
        params["return_url"] = return_url or cfg.return_url
    params["sign"] = sign.sign(sign.canonical(params), cfg.private_key)
    query = urlencode({k: str(v) for k, v in params.items()}, quote_via=quote_plus)
    return f"{cfg.gateway}?{query}"


def check_notify(params: dict[str, Any], cfg: PayConfig) -> NotifyCheck:
    """校验一条异步通知。顺序：参数完整 → 验签 → 商户号 → 交易状态 → 金额。"""
    out_trade_no = str(params.get("out_trade_no") or "")
    trade_no = str(params.get("trade_no") or "")
    trade_status = str(params.get("trade_status") or "")
    notify_app_id = str(params.get("app_id") or "")

    if not out_trade_no or not trade_no:
        return NotifyCheck(ok=False, reason="缺少 out_trade_no/trade_no")
    if str(params.get("sign_type") or "") != "RSA2":
        return NotifyCheck(ok=False, reason="sign_type 不是 RSA2")
    signature = str(params.get("sign") or "")
    if not signature:
        return NotifyCheck(ok=False, reason="缺少签名")
    if not cfg.alipay_public_key:
        # 没配公钥时无法验签：宁可回 failure 让支付宝重试，也不能默认放行
        return NotifyCheck(ok=False, reason="未配置支付宝公钥，无法验签")

    content = sign.canonical(params)
    if not sign.verify(content, signature, cfg.alipay_public_key):
        return NotifyCheck(ok=False, reason="签名校验失败")
    if notify_app_id and cfg.app_id and notify_app_id != cfg.app_id:
        # 串商户：别的应用的合法回调推到我们这里，不能认
        return NotifyCheck(ok=False, reason="app_id 不匹配")
    if trade_status not in PAID_STATUS:
        return NotifyCheck(
            ok=False, reason=f"交易状态 {trade_status or '空'} 不是成功状态"
        )
    try:
        total_fen = sign.parse_amount_fen(params.get("total_amount"))
    except ValueError as exc:
        return NotifyCheck(ok=False, reason=f"金额解析失败：{exc}")
    return NotifyCheck(
        ok=True,
        reason="ok",
        out_trade_no=out_trade_no,
        trade_no=trade_no,
        total_fen=total_fen,
        buyer_id=str(params.get("buyer_id") or ""),
        trade_status=trade_status,
        app_id=notify_app_id,
    )
