"""演示收银台页面（单文件 HTML，无构建、无外部 CDN）。

## 为什么不用 React 页面

参赛演示要回答的是"这条链路能不能跑通"，而不是"再造一个后台"。这个页面
打开即用、断网可跑（同源请求本地服务），评委不用装依赖；同时它把三个关键
状态直接摊在屏幕上：订单状态、权益余量、回调审计——**页面返回不等于支付成功**
这件事，靠"权益那一栏没变"自己证明。

页面只调本机 API，不发任何外部请求；`provider=mock` 时才出现"模拟支付"按钮。
"""

from __future__ import annotations


def render() -> str:
    return """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>MoneyHelper × Vibe Pay 演示收银台</title>
<style>
  :root{
    --bg:#0b0e14;--panel:#141922;--line:#232b38;--text:#e7ecf3;
    --muted:#8b98ac;--accent:#ffd66b;--ok:#4ade80;--bad:#f87171;--info:#60a5fa;
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--text);
    font:14px/1.6 -apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
  a{color:var(--info);text-decoration:none}
  .wrap{max-width:1080px;margin:0 auto;padding:28px 20px 60px}
  .head{display:flex;align-items:center;gap:14px;flex-wrap:wrap;margin-bottom:6px}
  .logo{font-weight:800;letter-spacing:.5px;font-size:22px}
  .logo span{color:var(--accent)}
  .badge{padding:2px 10px;border:1px solid var(--line);border-radius:999px;
    color:var(--muted);font-size:12px}
  .sub{color:var(--muted);margin-bottom:24px}
  .grid{display:grid;grid-template-columns:1.1fr .9fr;gap:18px}
  @media (max-width:820px){.grid{grid-template-columns:1fr}}
  .card{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:18px}
  .card h2{margin:0 0 4px;font-size:15px;letter-spacing:.6px}
  .card p.tip{margin:0 0 14px;color:var(--muted);font-size:12.5px}
  .product{border-top:1px solid var(--line);padding:14px 0}
  .product:first-of-type{border-top:0}
  .prow{display:flex;justify-content:space-between;gap:10px;align-items:baseline}
  .pname{font-weight:600}
  .pmode{color:var(--muted);font-size:12px}
  .plans{display:grid;gap:8px;margin-top:10px}
  .plan{display:flex;justify-content:space-between;align-items:center;gap:10px;
    border:1px solid var(--line);border-radius:10px;padding:10px 12px;background:#10151d}
  .pmeta{font-size:12.5px;color:var(--muted)}
  .price{font-weight:700;color:var(--accent);white-space:nowrap}
  button{cursor:pointer;border:1px solid #3a4557;background:#1b2230;color:var(--text);
    padding:7px 13px;border-radius:9px;font-size:13px}
  button:hover{border-color:#55637a}
  button.primary{background:var(--accent);border-color:var(--accent);color:#171a1f;font-weight:700}
  button.ghost{background:transparent}
  button:disabled{opacity:.45;cursor:not-allowed}
  .row{display:flex;gap:8px;flex-wrap:wrap}
  .kv{display:grid;grid-template-columns:92px 1fr;gap:6px 10px;font-size:13px}
  .kv dt{color:var(--muted)}
  .kv dd{margin:0;word-break:break-all}
  .pill{display:inline-block;padding:1px 9px;border-radius:999px;font-size:12px;border:1px solid}
  .pill.pending{color:var(--accent);border-color:#4a3f1d}
  .pill.paid{color:var(--ok);border-color:#1f4a30}
  .pill.closed{color:var(--muted);border-color:var(--line)}
  .pill.refunded{color:var(--bad);border-color:#4a2525}
  .log{margin-top:10px;max-height:190px;overflow:auto;font-size:12.5px;color:var(--muted);
    border-top:1px solid var(--line);padding-top:10px}
  .log div{padding:2px 0}
  .log b{color:var(--text);font-weight:600}
  .empty{color:var(--muted);font-size:13px}
  .foot{margin-top:26px;color:var(--muted);font-size:12px}
  code{background:#10151d;padding:1px 5px;border-radius:5px;color:#c9d4e5}
</style>
</head>
<body>
<div class="wrap">
  <div class="head">
    <div class="logo">MoneyHelper <span>× Vibe Pay</span></div>
    <span class="badge" id="provider">加载中…</span>
    <span class="badge">本地优先 · 账本不出本机</span>
  </div>
  <div class="sub">演示收银台：下单 → 支付 → 权益到账 → 核销 → 下载离线授权。数据全部在本机 SQLite 里。</div>

  <div class="grid">
    <div class="card">
      <h2>可购买的商品</h2>
      <p class="tip">价格与额度由后端 <code>pay_plans</code> 配置；页面不写死任何数字。</p>
      <div id="products"><div class="empty">加载中…</div></div>
    </div>

    <div class="card">
      <h2>当前订单</h2>
      <p class="tip">页面返回不等于支付成功——以"权益余量"是否变化为准。</p>
      <div id="order"><div class="empty">还没有订单</div></div>
      <h2 style="margin-top:18px">权益</h2>
      <div id="entitlements"><div class="empty">暂无权益</div></div>
    </div>
  </div>

  <div class="card" style="margin-top:18px">
    <h2>回调审计</h2>
    <p class="tip">每条异步通知都留痕：签名是否通过、是否入账、失败原因。</p>
    <div id="notifies" class="log"><div class="empty">暂无回调</div></div>
  </div>

  <div class="foot">
    演示模式只在 <code>MONEYHELPER_PAY_PROVIDER=mock</code> 时出现"模拟支付"。真实接入走
    <code>alipay.trade.page.pay</code> + 异步通知验签，页面同样只多一个跳转。
  </div>
</div>

<script>
const $ = (id) => document.getElementById(id);
const money = (cents) => "¥" + (cents / 100).toFixed(2);
let state = { products: [], currentOrder: null, config: null, entitlements: [] };

async function api(path, opts) {
  const res = await fetch(path, Object.assign({ headers: { "Content-Type": "application/json" } }, opts || {}));
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch (_) { data = { raw: text }; }
  if (!res.ok) throw new Error((data && (data.detail || data.error)) || ("HTTP " + res.status));
  return data;
}

function grantLabel(plan) {
  const t = plan.grant_type;
  if (t === "times") return plan.grant_amount + " 次";
  if (t === "points") return plan.grant_amount + " 积分";
  if (t === "days") return plan.grant_days + " 天";
  return "长期使用";
}

// 后端枚举是给程序和测试看的（one_time / paid / ai_bookkeeping），
// 演示页是给人看的，这里只做显示层映射，不改变任何接口语义。
function modeLabel(mode) {
  return ({ one_time: "一次性买断", times: "次数包", points: "积分包" })[mode] || mode;
}
function statusLabel(status) {
  return ({ pending: "待支付", paid: "已支付", closed: "已关闭", refunded: "已退款" })[status] || status;
}
function grantTypeLabel(grantType) {
  return ({ times: "次数包", points: "积分包", days: "按天授权", forever: "长期授权" })[grantType] || grantType;
}
function productName(code) {
  const p = (state.products || []).find((x) => x.code === code);
  return (p && p.name) || code;
}

function renderProvider() {
  const c = state.config || {};
  const el = $("provider");
  if (c.provider === "mock") { el.textContent = "演示模式（不触网）"; return; }
  if (c.provider === "alipay" && c.configured) { el.textContent = "支付宝 · 已配置"; return; }
  el.textContent = "未配置商户：" + ((c.missing && c.missing.join("、")) || "见 README");
}

function renderProducts() {
  const box = $("products");
  if (!state.products.length) { box.innerHTML = '<div class="empty">没有可售商品</div>'; return; }
  box.innerHTML = state.products.map((p) => `
    <div class="product">
      <div class="prow"><div><div class="pname">${p.name}</div>
        <div class="pmode">${p.note || ""}</div></div>
        <div class="pmode">${modeLabel(p.mode)}</div></div>
      <div class="plans">
        ${(p.plans || []).map((plan) => `
          <div class="plan">
            <div><div>${plan.name}</div><div class="pmeta">${grantLabel(plan)}</div></div>
            <div class="row">
              <div class="price">${money(plan.price_cents)}</div>
              <button class="primary" onclick="buy('${p.code}','${plan.code}')">购买</button>
            </div>
          </div>`).join("")}
      </div>
    </div>`).join("");
}

function renderOrder() {
  const box = $("order");
  const o = state.currentOrder;
  if (!o) { box.innerHTML = '<div class="empty">还没有订单</div>'; return; }
  const canMock = state.config && state.config.provider === "mock" && o.status === "pending";
  const licensed = o.status === "paid";
  box.innerHTML = `
    <dl class="kv">
      <dt>订单号</dt><dd>${o.out_trade_no}</dd>
      <dt>商品</dt><dd>${o.subject}</dd>
      <dt>金额</dt><dd>${money(o.amount_cents)}</dd>
      <dt>状态</dt><dd><span class="pill ${o.status}">${statusLabel(o.status)}</span></dd>
    </dl>
    <div class="row" style="margin-top:12px">
      ${canMock ? '<button class="primary" onclick="mockPay()">模拟支付成功</button>' : ""}
      ${licensed ? '<button onclick="downloadLicense()">下载离线授权</button>' : ""}
      ${licensed ? '<button class="ghost" onclick="consume()">核销 1 次（幂等）</button>' : ""}
      <button class="ghost" onclick="refresh()">刷新状态</button>
    </div>`;
}

function renderEntitlements() {
  const box = $("entitlements");
  const items = state.entitlements || [];
  if (!items.length) { box.innerHTML = '<div class="empty">暂无权益</div>'; return; }
  box.innerHTML = items.map((e) => `
    <div class="plan" style="margin-bottom:8px">
      <div><div>${productName(e.product_code)}</div>
        <div class="pmeta">${grantTypeLabel(e.grant_type)} · ${e.expires_at ? ("到期 " + e.expires_at.replace("T", " ")) : "无到期时间"}</div></div>
      <div class="price">${e.grant_type === "times" || e.grant_type === "points" ? (e.remaining + " / " + e.total) : statusLabel(e.status)}</div>
    </div>`).join("");
}

async function refresh() {
  const data = await api("/api/pay/overview");
  state.config = data.config;
  state.products = data.products || [];
  state.entitlements = data.entitlements || [];
  // 首屏把最近一笔订单直接摊出来：评委打开页面就先看到"已支付 + 已发权益"的事实，
  // 而不是一个需要自己点出来的空面板。
  if (!state.currentOrder && (data.orders || []).length) state.currentOrder = data.orders[0];
  if (state.currentOrder) {
    const fresh = (data.orders || []).find((o) => o.out_trade_no === state.currentOrder.out_trade_no);
    if (fresh) state.currentOrder = fresh;
  }
  renderProvider(); renderProducts(); renderOrder(); renderEntitlements();
  const log = $("notifies");
  log.innerHTML = (data.notifies || []).length
    ? data.notifies.map((n) => `<div><b>${n.received_at.replace("T", " ")}</b> ${n.out_trade_no} ·
        签名${n.signature_ok ? "通过" : "失败"} · ${n.handled ? "已入账" : "未入账"} · ${n.reason || "-"}</div>`).join("")
    : '<div class="empty">暂无回调</div>';
}

async function buy(product_code, plan_code) {
  try {
    const res = await api("/api/pay/orders", {
      method: "POST",
      body: JSON.stringify({ product_code, plan_code, channel: "web" }),
    });
    state.currentOrder = res.order;
    state.payUrl = res.pay_url;
    renderOrder();
    if (res.mock) { $("order").insertAdjacentHTML("beforeend",
      '<div class="pmeta" style="margin-top:8px">演示模式：点"模拟支付成功"等价于用户完成付款。</div>'); }
    else { window.open(res.pay_url, "_blank"); }
  } catch (e) { alert("下单失败：" + e.message); }
}

async function mockPay() {
  if (!state.currentOrder) return;
  try {
    await api("/api/pay/mock/" + state.currentOrder.out_trade_no + "/confirm", { method: "POST" });
    await refresh();
  } catch (e) { alert("模拟支付失败：" + e.message); }
}

async function consume() {
  if (!state.currentOrder) return;
  try {
    const res = await api("/api/pay/consume", {
      method: "POST",
      body: JSON.stringify({ product_code: state.currentOrder.product_code, units: 1, idem_key: "demo-" + Date.now() }),
    });
    await refresh();
    alert("核销结果：" + (res.ok ? ("成功，剩余 " + res.remaining) : ("失败，" + res.reason)));
  } catch (e) { alert("核销失败：" + e.message); }
}

async function downloadLicense() {
  if (!state.currentOrder) return;
  const res = await fetch("/api/pay/license/" + state.currentOrder.out_trade_no);
  const text = await res.text();
  const blob = new Blob([text], { type: "application/json" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "moneyhelper-" + state.currentOrder.out_trade_no + ".license.json";
  a.click();
  URL.revokeObjectURL(a.href);
}

refresh().catch((e) => { $("provider").textContent = "加载失败：" + e.message; });
</script>
</body>
</html>
"""
