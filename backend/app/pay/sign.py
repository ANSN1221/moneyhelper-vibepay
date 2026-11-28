"""RSA2 签名/验签与金额解析（支付宝协议层的最小实现）。

## 为什么自己实现而不是引 SDK

`alipay-sdk-python` 会带进 `pycryptodome` 等重依赖，而这个仓库对发行体积敏感
（桌面 EXE 每个依赖都要用户下载）。签名只有三步——规范化、排序拼接、SHA256withRSA——
用 `cryptography`（本来就在依赖里，用于本机加密备份）实现足够，且**验签逻辑可读**：
收款链路的验签代码如果自己都看不懂，就不该让它碰钱。

## 两个容易错的地方

1. **待签名串不 URL 编码**：支付宝要求 `k=v&k=v` 原始值拼接后签名，
   只有拼进跳转 URL 时才 `quote_plus`。多编一次码 = 验签必失败。
2. **`sign_type` 与 `sign` 两个字段不参与签名**：回调验签时若把它们算进去，
   任何一次回调都验不过——这是最常见的"签名错误"来源。
"""

from __future__ import annotations

import base64
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

_SKIP_KEYS = ("sign", "sign_type")


def load_private_key(raw: str) -> rsa.RSAPrivateKey:
    for head in ("PRIVATE KEY", "RSA PRIVATE KEY"):
        text = (raw or "").strip()
        if text.startswith("-----BEGIN"):
            pem = text.replace("\\n", "\n")
        else:
            body = "".join(text.split())
            lines = [body[i : i + 64] for i in range(0, len(body), 64)]
            pem = f"-----BEGIN {head}-----\n" + "\n".join(lines) + f"\n-----END {head}-----\n"
        try:
            key = serialization.load_pem_private_key(pem.encode("utf-8"), password=None)
        except (ValueError, TypeError):
            continue
        if isinstance(key, rsa.RSAPrivateKey):
            return key
    raise ValueError("商户私钥格式无法识别（支持 PKCS#1/PKCS#8 PEM 或裸 base64）")


def load_public_key(raw: str) -> rsa.RSAPublicKey:
    for head in ("PUBLIC KEY", "RSA PUBLIC KEY"):
        text = (raw or "").strip()
        if text.startswith("-----BEGIN"):
            pem = text.replace("\\n", "\n")
        else:
            body = "".join(text.split())
            lines = [body[i : i + 64] for i in range(0, len(body), 64)]
            pem = f"-----BEGIN {head}-----\n" + "\n".join(lines) + f"\n-----END {head}-----\n"
        try:
            key = serialization.load_pem_public_key(pem.encode("utf-8"))
        except (ValueError, TypeError):
            continue
        if isinstance(key, rsa.RSAPublicKey):
            return key
    raise ValueError("支付宝公钥格式无法识别")


def canonical(params: dict[str, Any]) -> str:
    """支付宝待签名串：剔除 `sign`/`sign_type`/空值，按键名升序，`k=v` 用 `&` 连接。"""
    items = [
        (str(k), str(v))
        for k, v in params.items()
        if k not in _SKIP_KEYS and v is not None and str(v) != ""
    ]
    items.sort(key=lambda kv: kv[0])
    return "&".join(f"{k}={v}" for k, v in items)


def sign(content: str, private_key_raw: str) -> str:
    key = load_private_key(private_key_raw)
    signature = key.sign(content.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
    return base64.b64encode(signature).decode("ascii")


def verify(content: str, signature_b64: str, public_key_raw: str) -> bool:
    """验签。任何一步失败都返回 False，不把异常抛给 HTTP 层（回调要能回 `failure`）。"""
    try:
        key = load_public_key(public_key_raw)
        key.verify(
            base64.b64decode(signature_b64, validate=False),
            content.encode("utf-8"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        return True
    except Exception:  # noqa: BLE001 — 验签失败一律视为不可信
        return False


def parse_amount_fen(value: Any) -> int:
    """`"12.34"` → `1234`。只接受两位以内小数，拒收科学计数法与负数。

    金额解析必须严格：`float("12.34")` 再乘 100 在 12.34 这类值上会出现
    1233.9999999999998，`int()` 截断后少一分——收款差一分是要对账的。
    """
    text = str(value or "").strip()
    if not text:
        raise ValueError("金额为空")
    if text.startswith("-"):
        raise ValueError("金额不能为负")
    if "e" in text.lower():
        raise ValueError("金额格式不合法")
    if "." in text:
        whole, _, frac = text.partition(".")
        if len(frac) > 2:
            raise ValueError("金额最多两位小数")
        frac = (frac + "00")[:2]
    else:
        whole, frac = text, "00"
    if not whole.isdigit() or not frac.isdigit():
        raise ValueError("金额格式不合法")
    return int(whole) * 100 + int(frac)
