/** 收款中心（Vibe Pay）。
 *
 * 页面只做四件事：选档位下单、看订单状态、下载离线授权、核销。
 * 所有金额与权益都以后端返回为准——前端不复制一份价格表，
 * 避免"界面显示 9.9、下单却是 19.9"这类最难查的错账。
 */

import { useCallback, useEffect, useState } from "react";
import {
  AlertTriangle,
  BadgeCheck,
  Download,
  Loader2,
  Receipt,
  RefreshCw,
  ShoppingCart,
  Wallet,
} from "lucide-react";
import { api, apiBlob, saveBlob } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { cn } from "@/lib/utils";

interface Plan {
  code: string;
  name: string;
  price_cents: number;
  grant_type: string;
  grant_amount: number;
  grant_days: number;
}

interface Product {
  code: string;
  name: string;
  note: string;
  mode: string;
  plans: Plan[];
}

interface Order {
  out_trade_no: string;
  subject: string;
  amount_cents: number;
  status: "pending" | "paid" | "closed" | "refunded";
  product_code: string;
  plan_code: string;
}

interface Entitlement {
  id: number;
  product_code: string;
  grant_type: string;
  total: number;
  remaining: number;
  expires_at: string;
  status: string;
}

interface Notify {
  out_trade_no: string;
  received_at: string;
  signature_ok: boolean;
  handled: boolean;
  reason: string;
}

interface Overview {
  config: { provider: string; configured: boolean; missing: string[] };
  products: Product[];
  orders: Order[];
  entitlements: Entitlement[];
  notifies: Notify[];
}

const money = (cents: number) => `¥${(cents / 100).toFixed(2)}`;

const STATUS_STYLE: Record<string, string> = {
  pending: "border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-300",
  paid: "border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300",
  closed: "border-border bg-muted text-muted-foreground",
  refunded: "border-rose-500/30 bg-rose-500/10 text-rose-700 dark:text-rose-300",
};

function grantLabel(
  plan: Plan,
  t: (key: string, vars?: Record<string, string | number>) => string,
) {
  if (plan.grant_type === "times") return t("pay.grantTimes", { n: plan.grant_amount });
  if (plan.grant_type === "points") return t("pay.grantPoints", { n: plan.grant_amount });
  if (plan.grant_type === "days") return t("pay.grantDays", { n: plan.grant_days });
  return t("pay.grantForever");
}

export function PayPage() {
  const { t } = useI18n();
  const [data, setData] = useState<Overview | null>(null);
  const [order, setOrder] = useState<Order | null>(null);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");

  const refresh = useCallback(async () => {
    try {
      const res = await api<Overview>("/api/pay/overview");
      setData(res);
      setOrder((prev) => {
        if (!prev) return res.orders[0] ?? null;
        return res.orders.find((o) => o.out_trade_no === prev.out_trade_no) ?? prev;
      });
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const buy = async (product: Product, plan: Plan) => {
    setBusy(`buy:${plan.code}`);
    setError("");
    try {
      const res = await api<{ order: Order; pay_url?: string; mock?: boolean }>(
        "/api/pay/orders",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ product_code: product.code, plan_code: plan.code }),
        },
      );
      setOrder(res.order);
      if (!res.mock && res.pay_url) window.open(res.pay_url, "_blank", "noopener");
      await refresh();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy("");
    }
  };

  const mockPay = async () => {
    if (!order) return;
    setBusy("mock");
    try {
      await api(`/api/pay/mock/${order.out_trade_no}/confirm`, { method: "POST" });
      await refresh();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy("");
    }
  };

  const consume = async () => {
    if (!order) return;
    setBusy("consume");
    try {
      await api("/api/pay/consume", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          product_code: order.product_code,
          units: 1,
          idem_key: `ui-${Date.now()}`,
        }),
      });
      await refresh();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy("");
    }
  };

  const downloadLicense = async () => {
    if (!order) return;
    setBusy("license");
    try {
      const blob = await apiBlob(`/api/pay/license/${order.out_trade_no}`);
      saveBlob(blob, `moneyhelper-${order.out_trade_no}.license.json`);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy("");
    }
  };

  const providerLabel = () => {
    const cfg = data?.config;
    if (!cfg) return t("app.preparing");
    if (cfg.provider === "mock") return t("pay.providerMock");
    if (cfg.provider === "alipay" && cfg.configured) return t("pay.providerAlipay");
    return t("pay.providerNone");
  };

  // 商品/状态/权益这三处原来直接吐后端枚举（one_time、paid、ai_bookkeeping），
  // 用户看到的应是"一次性买断""已支付""AI 记账次数包"。code 仍作为兜底。
  const modeLabel = (mode: string) => {
    if (mode === "one_time") return t("pay.modeOnce");
    if (mode === "times") return t("pay.modeTimes");
    if (mode === "points") return t("pay.modePoints");
    return mode;
  };

  const statusLabel = (status: string) => {
    if (status === "pending") return t("pay.statusPending");
    if (status === "paid") return t("pay.statusPaid");
    if (status === "closed") return t("pay.statusClosed");
    if (status === "refunded") return t("pay.statusRefunded");
    return status;
  };

  const productName = (code: string) =>
    data?.products.find((p) => p.code === code)?.name ?? code;

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-2">
        <Receipt className="h-4 w-4 text-primary" />
        <h2 className="text-[15px] font-semibold">{t("pay.title")}</h2>
        <Badge variant="outline" className="text-[11px]">{providerLabel()}</Badge>
        <Badge variant="outline" className="text-[11px]">{t("pay.localFirst")}</Badge>
        <Button
          size="sm"
          variant="ghost"
          className="ml-auto"
          onClick={() => void refresh()}
        >
          <RefreshCw className="mr-1 h-3.5 w-3.5" />
          {t("pay.refresh")}
        </Button>
      </div>
      <p className="text-[12.5px] text-muted-foreground">{t("pay.subtitle")}</p>

      {data?.config.missing?.length ? (
        <Card className="flex items-start gap-2 border-amber-500/30 bg-amber-500/5 p-3">
          <AlertTriangle className="mt-0.5 h-4 w-4 text-amber-600" />
          <div className="text-[12.5px]">
            <div className="font-medium">{t("pay.configMissing")}</div>
            <div className="text-muted-foreground">{data.config.missing.join("、")}</div>
          </div>
        </Card>
      ) : null}

      {error ? (
        <Card className="border-rose-500/30 bg-rose-500/5 p-3 text-[12.5px] text-rose-700 dark:text-rose-300">
          {error}
        </Card>
      ) : null}

      <div className="grid gap-4 @3xl:grid-cols-[1.05fr_0.95fr]">
        <Card className="p-4">
          <div className="mb-2 flex items-center gap-2">
            <ShoppingCart className="h-3.5 w-3.5" />
            <h3 className="text-[13px] font-semibold">{t("pay.products")}</h3>
          </div>
          <p className="mb-3 text-[11.5px] text-muted-foreground">{t("pay.productsHint")}</p>
          {(data?.products ?? []).length === 0 ? (
            <div className="py-6 text-center text-[12.5px] text-muted-foreground">
              {t("pay.noProducts")}
            </div>
          ) : (
            <div className="space-y-4">
              {(data?.products ?? []).map((p) => (
                <div key={p.code}>
                  <div className="flex items-baseline justify-between gap-2">
                    <div className="text-[13px] font-medium">{p.name}</div>
                    <div className="text-[11px] text-muted-foreground">{modeLabel(p.mode)}</div>
                  </div>
                  {p.note ? (
                    <div className="text-[11.5px] text-muted-foreground">{p.note}</div>
                  ) : null}
                  <div className="mt-2 space-y-1.5">
                    {p.plans.map((plan) => (
                      <div
                        key={plan.code}
                        className="flex items-center justify-between gap-3 rounded-lg border border-border/70 bg-muted/30 px-3 py-2"
                      >
                        <div>
                          <div className="text-[12.5px]">{plan.name}</div>
                          <div className="text-[11px] text-muted-foreground">
                            {grantLabel(plan, t)}
                          </div>
                        </div>
                        <div className="flex items-center gap-2">
                          <span className="text-[13px] font-semibold tabular-nums">
                            {money(plan.price_cents)}
                          </span>
                          <Button
                            size="sm"
                            onClick={() => void buy(p, plan)}
                            disabled={busy === `buy:${plan.code}`}
                          >
                            {busy === `buy:${plan.code}` ? (
                              <Loader2 className="h-3.5 w-3.5 animate-spin" />
                            ) : (
                              t("pay.buy")
                            )}
                          </Button>
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              ))}
            </div>
          )}
        </Card>

        <Card className="p-4">
          <div className="mb-2 flex items-center gap-2">
            <Wallet className="h-3.5 w-3.5" />
            <h3 className="text-[13px] font-semibold">{t("pay.orders")}</h3>
          </div>
          <p className="mb-3 text-[11.5px] text-muted-foreground">{t("pay.orderHint")}</p>
          {!order ? (
            <div className="py-6 text-center text-[12.5px] text-muted-foreground">
              {t("pay.noOrders")}
            </div>
          ) : (
            <div className="space-y-2">
              <div className="grid grid-cols-[86px_1fr] gap-y-1.5 text-[12.5px]">
                <span className="text-muted-foreground">{t("pay.orderNo")}</span>
                <span className="break-all tabular-nums">{order.out_trade_no}</span>
                <span className="text-muted-foreground">{t("pay.amount")}</span>
                <span className="tabular-nums">{money(order.amount_cents)}</span>
                <span className="text-muted-foreground">{t("pay.status")}</span>
                <span>
                  <span
                    title={order.status}
                    className={cn(
                      "inline-block rounded-full border px-2 py-[1px] text-[11px]",
                      STATUS_STYLE[order.status] ?? STATUS_STYLE.closed,
                    )}
                  >
                    {statusLabel(order.status)}
                  </span>
                </span>
              </div>
              <div className="flex flex-wrap gap-2 pt-1">
                {data?.config.provider === "mock" && order.status === "pending" ? (
                  <Button size="sm" onClick={() => void mockPay()} disabled={busy === "mock"}>
                    {t("pay.mockPay")}
                  </Button>
                ) : null}
                {order.status === "paid" ? (
                  <>
                    <Button
                      size="sm"
                      variant="outline"
                      onClick={() => void downloadLicense()}
                      disabled={busy === "license"}
                    >
                      <Download className="mr-1 h-3.5 w-3.5" />
                      {t("pay.downloadLicense")}
                    </Button>
                    <Button
                      size="sm"
                      variant="outline"
                      onClick={() => void consume()}
                      disabled={busy === "consume"}
                    >
                      {t("pay.consume")}
                    </Button>
                  </>
                ) : null}
              </div>
            </div>
          )}

          <div className="mt-5 border-t border-border/60 pt-3">
            <div className="mb-2 flex items-center gap-2">
              <BadgeCheck className="h-3.5 w-3.5" />
              <h3 className="text-[13px] font-semibold">{t("pay.entitlements")}</h3>
            </div>
            {(data?.entitlements ?? []).length === 0 ? (
              <div className="py-3 text-center text-[12px] text-muted-foreground">
                {t("pay.noEntitlements")}
              </div>
            ) : (
              <div className="space-y-1.5">
                {(data?.entitlements ?? []).map((e) => (
                  <div
                    key={e.id}
                    className="flex items-center justify-between rounded-lg border border-border/70 px-3 py-2 text-[12px]"
                  >
                    <div>
                      <div>{productName(e.product_code)}</div>
                      <div className="text-[11px] text-muted-foreground">
                        {e.expires_at
                          ? t("pay.expiresAt", { at: e.expires_at.slice(0, 10) })
                          : t("pay.noExpiry")}
                      </div>
                    </div>
                    <div className="font-semibold tabular-nums">
                      {e.grant_type === "times" || e.grant_type === "points"
                        ? `${e.remaining} / ${e.total}`
                        : e.status}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        </Card>
      </div>

      <Card className="p-4">
        <h3 className="mb-1 text-[13px] font-semibold">{t("pay.notifies")}</h3>
        <p className="mb-2 text-[11.5px] text-muted-foreground">{t("pay.notifyHint")}</p>
        {(data?.notifies ?? []).length === 0 ? (
          <div className="py-3 text-center text-[12px] text-muted-foreground">
            {t("pay.noNotifies")}
          </div>
        ) : (
          <div className="space-y-1 text-[11.5px] text-muted-foreground">
            {(data?.notifies ?? []).map((n, i) => (
              <div key={`${n.out_trade_no}-${i}`} className="flex flex-wrap gap-x-2">
                <span className="tabular-nums">{n.received_at.slice(0, 19).replace("T", " ")}</span>
                <span className="text-foreground">{n.out_trade_no}</span>
                <span>{n.signature_ok ? t("pay.sigOk") : t("pay.sigBad")}</span>
                <span>{n.handled ? t("pay.handled") : t("pay.notHandled")}</span>
                <span>{n.reason}</span>
              </div>
            ))}
          </div>
        )}
      </Card>

      <p className="text-[11.5px] text-muted-foreground">{t("pay.footHint")}</p>
    </div>
  );
}
