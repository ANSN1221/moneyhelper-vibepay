"""离线授权文件（license）：解决「本地优先」与「在线收款」的正面冲突。

## 冲突在哪

moneyhelper 的卖点是数据不出本机（无账号、无遥测、无云端往返）。而在线收款
必然要联网：下单、回调、权益查询都在云端。两者放在同一套流程里，用户会问
"你说不上传，那我把账本传哪儿了？"

## 怎么解

**只把"授权"这一件事送上网，账本永远不出去。**

    云端：下单 → 支付 → 签名一张 license（只含订单号、商品、额度、有效期）
    本机：落盘 license 文件 → 用内置公钥离线校验 → 放行高级功能

- license 里没有任何账本数据，只有"这台机器买过什么、还剩多少"；
- 校验用 Ed25519 公钥，**离线可验**，断网也能启动；
- 私钥只在收款服务端，公钥可以随便发——所以"校验通过"这件事本身不需要信任服务端。

## 为什么不签整份账本

签账本要读账本，也就意味着要把账本内容（哪怕哈希）交给签名进程；一旦签名进程
被换掉，就等于给了它一个读取全部财务数据的通道。授权文件不碰账本，边界更干净。
"""

from __future__ import annotations

import base64
import json
import os
import secrets
from datetime import timedelta
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from ..timeutil import now_iso, now_local

ALG = "Ed25519"
KEY_ID = "mh-license-v1"
VERSION = 1


def _load_key(path: str) -> ed25519.Ed25519PrivateKey:
    """读取签名私钥；不存在则生成一份（仅本机收款服务使用）。"""
    if path and os.path.exists(path):
        with open(path, "rb") as fh:
            key = serialization.load_pem_private_key(fh.read(), password=None)
        if isinstance(key, ed25519.Ed25519PrivateKey):
            return key
        raise ValueError("授权的签名私钥类型不是 Ed25519")
    key = ed25519.Ed25519PrivateKey.generate()
    if path:
        directory = os.path.dirname(os.path.abspath(path))
        if directory:
            os.makedirs(directory, exist_ok=True)
        pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        with open(path, "wb") as fh:
            fh.write(pem)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass  # Windows 上不生效，不阻断签发
    return key


def public_key_pem(path: str) -> str:
    """签发密钥对应的公钥（PEM）。可随客户端分发，不保密。"""
    key = _load_key(path).public_key()
    return key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")


def _canonical(payload: dict[str, Any]) -> bytes:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def issue_license(
    payload: dict[str, Any],
    *,
    key_path: str,
    valid_days: int = 365,
) -> dict[str, Any]:
    """签发一张授权。`payload` 由调用方保证只含授权事实（不含账本数据）。"""
    body = dict(payload or {})
    body.setdefault("jti", secrets.token_hex(16))
    body.setdefault("issued_at", now_iso())
    if valid_days > 0:
        body.setdefault(
            "expires_at",
            (now_local() + timedelta(days=int(valid_days))).isoformat(
                timespec="seconds"
            ),
        )
    else:
        body.setdefault("expires_at", "")
    key = _load_key(key_path)
    signature = key.sign(_canonical(body))
    return {
        "version": VERSION,
        "alg": ALG,
        "key_id": KEY_ID,
        "payload": body,
        "signature": base64.b64encode(signature).decode("ascii"),
    }


def verify_license(doc: dict[str, Any], public_key: str) -> dict[str, Any]:
    """离线校验一张授权。返回 `{"ok": bool, "reason": str, "payload": {...}}`。

    校验三件事：结构合法 → 签名正确 → 未过期。撤销状态只有联网查得到，
    因此客户端应把"撤销"当成软约束（本地验签通过即放行，联网时再同步黑名单）。
    """
    if not isinstance(doc, dict):
        return {"ok": False, "reason": "授权文件不是对象", "payload": {}}
    if doc.get("alg") != ALG:
        return {"ok": False, "reason": "算法不支持", "payload": {}}
    payload = doc.get("payload") or {}
    if not isinstance(payload, dict):
        return {"ok": False, "reason": "payload 结构不合法", "payload": {}}
    signature = str(doc.get("signature") or "")
    if not signature:
        return {"ok": False, "reason": "缺少签名", "payload": payload}
    try:
        key = serialization.load_pem_public_key(public_key.encode("utf-8"))
        key.verify(base64.b64decode(signature, validate=False), _canonical(payload))
    except Exception:  # noqa: BLE001 — 验签失败一律不可信
        return {"ok": False, "reason": "签名校验失败", "payload": payload}
    expires_at = str(payload.get("expires_at") or "")
    if expires_at and expires_at < now_iso():
        return {"ok": False, "reason": "授权已过期", "payload": payload}
    return {"ok": True, "reason": "ok", "payload": payload}
