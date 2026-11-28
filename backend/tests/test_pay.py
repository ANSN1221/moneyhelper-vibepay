"""Vibe Pay 收款：签名、回调、幂等核销、离线授权。

测试只覆盖**会亏钱或会造假**的路径，不测 UI：

1. 待签名串规范化（摆动 `sign`/空值就会验签失败）
2. 金额严格解析（差一分钱就是对账事故）
3. RSA2 往返 + 篡改必须失败
4. 伪造/串商户/未成功状态的回调一律拒绝
5. 回调重放：只发一份权益
6. 金额不符：不入账
7. 核销幂等：同 key 不重复扣
8. 授权文件：改一个字节就验不过
"""

from __future__ import annotations

import base64
import json

import pytest
from app.pay import alipay, sign
from app.pay import license as license_mod
from app.pay.config import PayConfig
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa


@pytest.fixture(scope="module")
def rsa_pair() -> tuple[str, str]:
    """测试专用商户密钥对（PEM 私钥 / PEM 公钥）。"""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    public_pem = key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    return private_pem, public_pem


def _cfg(private_pem: str, public_pem: str, provider: str = "alipay") -> PayConfig:
    return PayConfig(
        provider=provider,
        app_id="2021000000000001",
        gateway="https://openapi.alipay.com/gateway.do",
        notify_url="https://example.com/api/pay/notify",
        return_url="",
        private_key=private_pem,
        alipay_public_key=public_pem,
        sandbox=False,
        license_key_path="",
    )


def _signed_notify(private_pem: str, **overrides: str) -> dict[str, str]:
    params: dict[str, str] = {
        "app_id": "2021000000000001",
        "out_trade_no": "MH20261128000001",
        "trade_no": "2026112822001400001",
        "trade_status": "TRADE_SUCCESS",
        "total_amount": "19.90",
        "buyer_id": "2088100000000001",
        "notify_time": "2026-11-28 20:00:00",
        "charset": "utf-8",
        "version": "1.0",
        "sign_type": "RSA2",
    }
    params.update(overrides)
    params["sign"] = sign.sign(sign.canonical(params), private_pem)
    return params


# ---------------------------------------------------------------------------
# 协议层
# ---------------------------------------------------------------------------


def test_canonical_drops_sign_and_empty():
    content = sign.canonical(
        {
            "b": "2",
            "a": "1",
            "sign": "xxx",
            "sign_type": "RSA2",
            "empty": "",
            "none": None,
        }
    )
    assert content == "a=1&b=2"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("19.90", 1990),
        ("19.9", 1990),
        ("19", 1900),
        ("0.01", 1),
        ("100.00", 10000),
    ],
)
def test_parse_amount_fen(text, expected):
    assert sign.parse_amount_fen(text) == expected


@pytest.mark.parametrize("text", ["-1", "1e3", "1.234", "abc", "", None])
def test_parse_amount_rejects_bad_values(text):
    with pytest.raises(ValueError):
        sign.parse_amount_fen(text)


def test_rsa_sign_verify_roundtrip(rsa_pair):
    private_pem, public_pem = rsa_pair
    content = "a=1&b=2"
    signature = sign.sign(content, private_pem)
    assert sign.verify(content, signature, public_pem) is True
    assert sign.verify(content + "&c=3", signature, public_pem) is False


def test_notify_accepts_valid_and_rejects_tampered(rsa_pair):
    private_pem, public_pem = rsa_pair
    cfg = _cfg(private_pem, public_pem)
    params = _signed_notify(private_pem)
    check = alipay.check_notify(params, cfg)
    assert check.ok
    assert check.total_fen == 1990

    # 改金额但沿用旧签名 → 必须失败
    tampered = dict(params)
    tampered["total_amount"] = "0.01"
    assert alipay.check_notify(tampered, cfg).ok is False


def test_notify_rejects_other_merchant_and_unpaid_status(rsa_pair):
    private_pem, public_pem = rsa_pair
    cfg = _cfg(private_pem, public_pem)
    other = _signed_notify(private_pem, app_id="2021999999999999")
    assert alipay.check_notify(other, cfg).ok is False

    waiting = _signed_notify(private_pem, trade_status="WAIT_BUYER_PAY")
    assert alipay.check_notify(waiting, cfg).ok is False


def test_page_pay_url_is_signed(rsa_pair):
    private_pem, public_pem = rsa_pair
    cfg = _cfg(private_pem, public_pem)
    url = alipay.build_page_pay_url(
        cfg, out_trade_no="MH1", subject="测试商品", amount_cents=990
    )
    assert url.startswith(cfg.gateway)
    assert "sign_type=RSA2" in url
    assert "sign=" in url
    assert "alipay.trade.page.pay" in url
    # 金额必须是 9.90 文本，不能是 9.9 或 990
    assert "total_amount%22%3A%229.90%22" in url


# ---------------------------------------------------------------------------
# 业务链路（演示模式）
# ---------------------------------------------------------------------------


@pytest.fixture
async def mock_cfg(monkeypatch, tmp_path):
    monkeypatch.setenv("MONEYHELPER_PAY_PROVIDER", "mock")
    monkeypatch.setenv("MONEYHELPER_PAY_LICENSE_KEY_PATH", str(tmp_path / "lic.pem"))
    yield


async def test_mock_purchase_grants_once(client, mock_cfg):
    await client.get("/api/pay/overview")  # 首次访问种入示例商品
    created = await client.post(
        "/api/pay/orders",
        json={"product_code": "ai_bookkeeping", "plan_code": "times_20"},
    )
    assert created.status_code == 200, created.text
    order = created.json()["order"]
    assert order["status"] == "pending"
    assert order["amount_cents"] == 990

    paid = await client.post(f"/api/pay/mock/{order['out_trade_no']}/confirm")
    assert paid.status_code == 200, paid.text
    assert paid.json()["result"] == "paid"

    # 重放：仍回 duplicate，且权益不叠加
    again = await client.post(f"/api/pay/mock/{order['out_trade_no']}/confirm")
    assert again.json()["result"] == "duplicate"
    ents = (await client.get("/api/pay/entitlements?product_code=ai_bookkeeping")).json()
    assert len(ents["items"]) == 1
    assert ents["available"] == 20


async def test_mock_confirm_blocked_when_not_mock(client, monkeypatch, tmp_path):
    monkeypatch.setenv("MONEYHELPER_PAY_PROVIDER", "alipay")
    monkeypatch.setenv("MONEYHELPER_PAY_LICENSE_KEY_PATH", str(tmp_path / "lic.pem"))
    await client.get("/api/pay/overview")
    created = await client.post(
        "/api/pay/orders",
        json={"product_code": "ai_bookkeeping", "plan_code": "times_20"},
    )
    assert created.status_code == 409  # 未配置商户：明确报缺什么
    order_no = (await client.get("/api/pay/orders")).json()["items"][0]["out_trade_no"]
    resp = await client.post(f"/api/pay/mock/{order_no}/confirm")
    assert resp.status_code == 403


async def test_amount_mismatch_does_not_grant(client, mock_cfg):
    await client.get("/api/pay/overview")
    created = await client.post(
        "/api/pay/orders",
        json={"product_code": "ai_bookkeeping", "plan_code": "times_20"},
    )
    order = created.json()["order"]
    from app import db

    settled = await db.pay_settle_order(
        out_trade_no=order["out_trade_no"],
        provider_trade_no="T1",
        total_fen=1,
        buyer_id="x",
        provider="mock",
    )
    assert settled["result"] == "amount_mismatch"
    assert await db.pay_list_entitlements() == []
    assert (await db.pay_get_order(order["out_trade_no"]))["status"] == "pending"


async def test_consume_is_idempotent(client, mock_cfg):
    await client.get("/api/pay/overview")
    created = await client.post(
        "/api/pay/orders",
        json={"product_code": "ai_bookkeeping", "plan_code": "times_20"},
    )
    order = created.json()["order"]
    await client.post(f"/api/pay/mock/{order['out_trade_no']}/confirm")

    body = {"product_code": "ai_bookkeeping", "units": 3, "idem_key": "run-1"}
    first = (await client.post("/api/pay/consume", json=body)).json()
    assert first["ok"] and first["deducted"] == 3 and first["remaining"] == 17

    second = (await client.post("/api/pay/consume", json=body)).json()
    assert second["ok"] and second["deducted"] == 0 and second["remaining"] == 17

    # 余额不足：拒绝而不是扣成负数
    big = (
        await client.post(
            "/api/pay/consume",
            json={"product_code": "ai_bookkeeping", "units": 99, "idem_key": "run-2"},
        )
    ).json()
    assert big["ok"] is False and big["reason"] == "insufficient"


async def test_license_issue_and_verify(client, mock_cfg):
    await client.get("/api/pay/overview")
    created = await client.post(
        "/api/pay/orders",
        json={"product_code": "ai_bookkeeping", "plan_code": "times_20"},
    )
    order = created.json()["order"]
    await client.post(f"/api/pay/mock/{order['out_trade_no']}/confirm")

    doc = (await client.get(f"/api/pay/license/{order['out_trade_no']}")).json()
    key = (await client.get("/api/pay/license/public-key")).json()["public_key"]
    ok = await client.post("/api/pay/license/verify", json=doc)
    assert ok.json()["ok"] is True

    # 改 payload 里的额度 → 签名失效
    tampered = json.loads(json.dumps(doc))
    tampered["payload"]["grant_amount"] = 9999
    bad = await client.post("/api/pay/license/verify", json=tampered)
    assert bad.json()["ok"] is False

    assert license_mod.verify_license(doc, key)["ok"] is True


def test_license_local_verify_with_public_key_only(tmp_path):
    """离线校验：只给公钥，不给私钥，也能验通过——这就是"本机可验"的前提。"""
    doc = license_mod.issue_license(
        {"order": "MH1", "product": "pro", "grant_amount": 20},
        key_path=str(tmp_path / "k.pem"),
        valid_days=30,
    )
    pub = license_mod.public_key_pem(str(tmp_path / "k.pem"))
    assert license_mod.verify_license(doc, pub)["ok"] is True

    expired = dict(doc)
    payload = dict(doc["payload"])
    payload["expires_at"] = "2000-01-01T00:00:00+08:00"
    expired["payload"] = payload
    assert license_mod.verify_license(expired, pub)["ok"] is False


async def test_notify_endpoint_with_real_signature(client, monkeypatch, tmp_path, rsa_pair):
    """回调端点：合法签名 → success 且入账；伪造签名 → failure 且不入账。"""
    private_pem, public_pem = rsa_pair
    monkeypatch.setenv("MONEYHELPER_PAY_PROVIDER", "alipay")
    monkeypatch.setenv("MONEYHELPER_PAY_APP_ID", "2021000000000001")
    monkeypatch.setenv("MONEYHELPER_PAY_PRIVATE_KEY", private_pem)
    monkeypatch.setenv("MONEYHELPER_PAY_ALIPAY_PUBLIC_KEY", public_pem)
    monkeypatch.setenv("MONEYHELPER_PAY_LICENSE_KEY_PATH", str(tmp_path / "lic.pem"))
    monkeypatch.setenv("MONEYHELPER_PAY_GATEWAY", "https://openapi.alipay.com/gateway.do")

    await client.get("/api/pay/overview")
    created = await client.post(
        "/api/pay/orders",
        json={"product_code": "ai_bookkeeping", "plan_code": "times_20"},
    )
    assert created.status_code == 200, created.text
    order = created.json()["order"]

    good = _signed_notify(
        private_pem,
        out_trade_no=order["out_trade_no"],
        total_amount="9.90",
    )
    resp = await client.post("/api/pay/notify", data=good)
    assert resp.status_code == 200
    assert resp.text == "success"
    ents = (await client.get("/api/pay/entitlements?product_code=ai_bookkeeping")).json()
    assert ents["available"] == 20

    forged = dict(good)
    forged["sign"] = base64.b64encode(b"broken").decode("ascii")
    resp2 = await client.post("/api/pay/notify", data=forged)
    assert resp2.text == "failure"
    assert (await client.get("/api/pay/entitlements?product_code=ai_bookkeeping")).json()[
        "available"
    ] == 20


async def test_demo_page_renders(client):
    page = await client.get("/pay-demo")
    assert page.status_code == 200
    assert "演示收银台" in page.text
    assert "/api/pay/orders" in page.text
