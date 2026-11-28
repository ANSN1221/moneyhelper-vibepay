"""收款配置：商户参数解析。

## 三条硬规则

1. **私钥只从环境变量或文件读**，绝不写进 `settings` 表。`settings` 会随
   "偏好备份"一起导出，私钥一旦进去就会跟着备份文件跑到别处。
2. **默认不收款**。没配 `app_id` / 私钥时 `provider` 就是 `unconfigured`，
   下单接口返回 409 并说明缺哪一项——而不是拿假链接骗用户点。
3. **mock 必须显式打开**（`MONEYHELPER_PAY_PROVIDER=mock`）。默认是 `alipay`，
   防止部署到线上时"忘关开关"变成免费领权益。

## 为什么配置不全部走 settings

`app_id`、`gateway`、`notify_url`、`return_url` 是**部署事实**，不是用户偏好：
同一台机器换了买家账号就得改，写进 settings 会让"切商户"变成点鼠标。因此这四个
走环境变量，settings 只做兜底（方便本机演示时在界面上填）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from .. import db
from ..db import data_dir

DEFAULT_GATEWAY = "https://openapi.alipay.com/gateway.do"
SANDBOX_GATEWAY = "https://openapi-sandbox.dl.alipaydev.com/gateway.do"


@dataclass(frozen=True)
class PayConfig:
    provider: str
    app_id: str
    gateway: str
    notify_url: str
    return_url: str
    private_key: str
    alipay_public_key: str
    sandbox: bool
    license_key_path: str

    @property
    def configured(self) -> bool:
        """能否真实发起支付（mock 不需要商户参数）。"""
        if self.provider == "mock":
            return True
        return bool(self.app_id and self.private_key and self.gateway)

    def missing(self) -> list[str]:
        if self.provider == "mock":
            return []
        need = []
        if not self.app_id:
            need.append("MONEYHELPER_PAY_APP_ID")
        if not self.private_key:
            need.append("MONEYHELPER_PAY_PRIVATE_KEY(_PATH)")
        if not self.gateway:
            need.append("MONEYHELPER_PAY_GATEWAY")
        return need


def _env(name: str) -> str:
    return os.getenv(name, "").strip()


def _read_secret(inline_env: str, path_env: str) -> str:
    """密钥串优先，其次读文件；读不到就是空串（不抛异常，交给 `missing()` 报）。"""
    inline = _env(inline_env)
    if inline:
        return inline
    path = _env(path_env)
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


async def load_config() -> PayConfig:
    """环境变量优先，`settings` 表兜底（仅非敏感项）。"""
    settings: dict[str, str] = {}
    try:
        settings = await db.get_settings()
    except Exception:  # noqa: BLE001 — 读设置失败不该让收款模块整体不可用
        settings = {}

    provider = (_env("MONEYHELPER_PAY_PROVIDER") or settings.get("pay_provider") or "alipay").lower()
    if provider not in ("alipay", "mock", "unconfigured"):
        provider = "alipay"
    sandbox = provider == "alipay" and (
        (_env("MONEYHELPER_PAY_SANDBOX") or settings.get("pay_sandbox") or "0")
        in ("1", "true", "yes")
    )
    gateway = _env("MONEYHELPER_PAY_GATEWAY") or settings.get("pay_gateway") or (
        SANDBOX_GATEWAY if sandbox else DEFAULT_GATEWAY
    )
    app_id = _env("MONEYHELPER_PAY_APP_ID") or settings.get("pay_app_id") or ""
    notify_url = _env("MONEYHELPER_PAY_NOTIFY_URL") or settings.get("pay_notify_url") or ""
    return_url = _env("MONEYHELPER_PAY_RETURN_URL") or settings.get("pay_return_url") or ""
    private_key = _read_secret(
        "MONEYHELPER_PAY_PRIVATE_KEY", "MONEYHELPER_PAY_PRIVATE_KEY_PATH"
    )
    alipay_public_key = _read_secret(
        "MONEYHELPER_PAY_ALIPAY_PUBLIC_KEY", "MONEYHELPER_PAY_ALIPAY_PUBLIC_KEY_PATH"
    )
    return PayConfig(
        provider=provider if (provider == "mock" or app_id) else "unconfigured",
        app_id=app_id,
        gateway=gateway,
        notify_url=notify_url,
        return_url=return_url,
        private_key=private_key,
        alipay_public_key=alipay_public_key,
        sandbox=sandbox,
        license_key_path=_env("MONEYHELPER_PAY_LICENSE_KEY_PATH")
        or str(data_dir() / "pay_license_ed25519.pem"),
    )


def public_settings(cfg: PayConfig) -> dict[str, object]:
    """可以给前端看的配置视图：密钥只回传"有没有配"，不回传内容。"""
    return {
        "provider": cfg.provider,
        "configured": cfg.configured,
        "missing": cfg.missing(),
        "sandbox": cfg.sandbox,
        "app_id": cfg.app_id,
        "gateway": cfg.gateway,
        "notify_url": cfg.notify_url,
        "return_url": cfg.return_url,
        "has_private_key": bool(cfg.private_key),
        "has_alipay_public_key": bool(cfg.alipay_public_key),
        "license_key_path": cfg.license_key_path,
    }
