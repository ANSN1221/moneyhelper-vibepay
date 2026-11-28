# 收款与变现：Vibe Pay 接入说明

这份文档说明 moneyhelper 里新增的收款模块（`backend/app/pay/`）做了什么、怎么跑、
边界在哪。它对应支付宝 AI 支付开放平台 **Vibe Pay｜基础收款能力**，
不是智能收款套件（套件由合作平台托管商品与订单，本项目自带账本，走基础能力更合适）。

<p align="center">
  <img src="screenshots-pay/pay-demo.png" width="100%" alt="演示收银台：商品、订单状态、权益余量与回调审计" />
</p>

## 一、要解决的问题

moneyhelper 的核心承诺是 **数据不出本机**：无账号、无遥测、无云端往返，账本躺在
本地 SQLite 里。而在线收款必然联网——下单、回调、权益查询都在云端。如果直接把
"支付成功"和"解锁功能"嵌在一起，用户会问：**你说不上传，那我的账本传到哪儿去了？**

这个模块的答案是把两件事拆开：

| 联网的部分 | 永远不联网的部分 |
| --- | --- |
| 下单、支付、回调验签、签发授权文件 | 账本、凭证、报表、附件 |

签名出来的授权文件（license）里只有"买过什么、还剩多少、什么时候到期"，**没有任何
账本数据**。客户端用内置公钥离线校验，断网也能启动；云端拿不到你的账本，本机也不
依赖云端的实时可用性。

## 二、跑起来（30 秒演示，不触网）

```bash
# 1. 演示模式：不连支付宝，用本地收银台模拟付款
export MONEYHELPER_PAY_PROVIDER=mock

# 2. 启动
scripts/dev.sh --prod          # 或 docker compose up -d

# 3. 打开收银台
open http://localhost:8787/pay-demo
```

页面上点「购买」→「模拟支付成功」→ 权益到账 →「下载离线授权」→「核销 1 次」。
三次点击就能看到完整链路：订单状态从 `pending` 变 `paid`，权益从 0 变 20，
核销后变 19，重复点核销不会再扣（幂等）。

应用内同一套能力还有正式入口：左侧导航「账务」分组下的**收款**页（`frontend/src/components/PayPage.tsx`），
与 `/pay-demo` 共用同一组 `/api/pay/*` 接口，功能一致——商品与档位、订单状态、离线授权、核销、回调审计。

<p align="center">
  <img src="screenshots-pay/pay-center.png" width="100%" alt="应用内收款页：可售商品与档位、当前订单、权益余量、回调审计" />
</p>

## 三、接真实商户

在支付宝开放平台开通「电脑网站支付」，拿到应用私钥与支付宝公钥，然后：

```bash
export MONEYHELPER_PAY_PROVIDER=alipay
export MONEYHELPER_PAY_APP_ID=2021xxxxxxxxxxxx
export MONEYHELPER_PAY_PRIVATE_KEY_PATH=/secure/app_private_key.pem
export MONEYHELPER_PAY_ALIPAY_PUBLIC_KEY_PATH=/secure/alipay_public_key.pem
export MONEYHELPER_PAY_NOTIFY_URL=https://your-domain.com/api/pay/notify
export MONEYHELPER_PAY_RETURN_URL=https://your-domain.com/pay-demo
```

| 变量 | 作用 | 缺了会怎样 |
| --- | --- | --- |
| `MONEYHELPER_PAY_PROVIDER` | `alipay` / `mock` | 默认 `alipay`，没配商户号时是 `unconfigured` |
| `MONEYHELPER_PAY_APP_ID` | 应用 ID | 下单报 409 并列出缺项 |
| `MONEYHELPER_PAY_PRIVATE_KEY(_PATH)` | 应用私钥（PEM 或裸 base64） | 无法签名 |
| `MONEYHELPER_PAY_ALIPAY_PUBLIC_KEY(_PATH)` | 支付宝公钥 | 回调一律验签失败（宁可失败也不放行） |
| `MONEYHELPER_PAY_NOTIFY_URL` | 异步通知地址，必须公网可达 | 支付宝推不进来，权益只能在轮询时补 |
| `MONEYHELPER_PAY_GATEWAY` | 网关；沙箱用 `openapi-sandbox.dl.alipaydev.com` | 默认生产网关 |
| `MONEYHELPER_PAY_LICENSE_KEY_PATH` | 授权文件签名私钥路径 | 默认生成在数据目录 `pay_license_ed25519.pem` |

私钥**只从环境变量或文件读**，永远不写进 `settings` 表——settings 会跟着"偏好备份"
导出，私钥一旦进去就会随备份文件流出去。

## 四、接口

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| GET | `/api/pay/overview` | 当前用户 | 配置状态 + 商品 + 最近订单 + 权益 + 回调审计 |
| GET | `/api/pay/config` | 实例管理员 | 商户配置视图（密钥只回"有没有配"） |
| POST | `/api/pay/products` | 实例管理员 | 新建/更新商品 |
| POST | `/api/pay/plans` | 实例管理员 | 新建/更新档位（次数/积分/时长/买断） |
| POST | `/api/pay/orders` | 当前用户 | 下单，返回 `pay_url`（真实模式是支付宝链接） |
| GET | `/api/pay/orders/{out_trade_no}` | 当前用户 | 查订单与它发放的权益 |
| POST | `/api/pay/notify` | **匿名** | 支付宝异步通知，只回纯文本 `success`/`failure` |
| POST | `/api/pay/mock/{out_trade_no}/confirm` | 当前用户 | 仅 mock 模式；其他模式返回 403 |
| GET | `/api/pay/entitlements` | 当前用户 | 权益列表与可用余量 |
| POST | `/api/pay/consume` | 当前用户 | 核销，必须带 `idem_key`（幂等） |
| GET | `/api/pay/license/{out_trade_no}` | 当前用户 | 为已支付订单签发离线授权 |
| POST | `/api/pay/license/verify` | 当前用户 | 校验一张授权文件 |
| GET | `/api/pay/license/public-key` | 当前用户 | 分发校验公钥 |
| POST | `/api/pay/orders/{out_trade_no}/refund` | 实例管理员 | **只改本地台账**，资金退款需商家后台操作 |

一次完整链路：

```
POST /api/pay/orders        {product_code, plan_code}   → order + pay_url
用户付款 → 支付宝 POST /api/pay/notify（验签 → 核对金额 → 入账 + 发权益）
GET  /api/pay/orders/{no}                               → status=paid + entitlement
POST /api/pay/consume       {product_code, units, idem_key}
GET  /api/pay/license/{no}                              → license.json（离线校验用）
```

## 五、四个不能省的校验

1. **验签**：`sign` 与 `sign_type` 不参与待签名串；没有支付宝公钥时一律回 `failure`，
   宁可让支付宝重试，也不默认放行。
2. **核对商户号**：回调里的 `app_id` 与本地配置不一致就拒绝——别的应用的合法回调推到
   你的域名上，签名是"真的"，但不是你的钱。
3. **核对金额（在事务内）**：先锁、再读订单、再比金额、再写。金额不符只记审计、
   不入账、不发权益。
4. **幂等**：订单状态机 `pending → paid/closed/refunded` + `out_trade_no` 唯一键 +
   回调 `dedup_key` 唯一 + 核销 `idem_key` 唯一。回调重放 8 次也只发一份权益。

## 六、有意没做的部分

| 没做 | 原因 | 现在的行为 |
| --- | --- | --- |
| 自动退款 | 写错就是直接资金损失，需要人工确认 | `/refund` 只标记台账、收回权益，并明确提示去商家后台 |
| 移动端 App 支付 | Vibe Pay 基础能力按端接入，App 需要另一套 SDK | 接口留了 `channel` 字段，未接 |
| 订阅自动续费 | 连续订阅属于 Token Pay / 套件的能力范围 | 时长包到期即失效，不自动扣款 |
| 发票 | 属于商家后台能力 | 未做 |

## 七、测试

```bash
cd backend
pytest tests/test_pay.py -q
```

覆盖 24 个用例：待签名串规范化、金额严格解析（拒收 `1.234`/`1e3`）、RSA2 往返与篡改、
伪造/串商户/未成功状态的回调、回调重放只发一份权益、金额不符不入账、核销幂等、
授权文件改一个字节即失效。
