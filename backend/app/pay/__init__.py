"""Vibe Pay 收款模块。

对外只暴露三层，调用方（路由 / 前端 / MCP）不需要知道支付宝的报文细节：

- `config`   读配置：商户参数只从环境变量与 `settings` 表来，私钥永不入库；
- `alipay`   协议层：RSA2 签名/验签、网页支付链接、异步通知解析；
- `service`  业务层：下单、入账、核销、签发授权文件。
"""

from __future__ import annotations

from .config import PayConfig, load_config
from .license import issue_license, verify_license
from .service import (
    consume_units,
    create_purchase,
    entitlement_summary,
    handle_notify,
    mock_confirm,
)

__all__ = [
    "PayConfig",
    "consume_units",
    "create_purchase",
    "entitlement_summary",
    "handle_notify",
    "issue_license",
    "load_config",
    "mock_confirm",
    "verify_license",
]
