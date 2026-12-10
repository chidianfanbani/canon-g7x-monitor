# -*- coding: utf-8 -*-
"""
Canon G7 X Mark III 云端定时监控（GitHub Actions 单次执行版）
- 每次运行查询一次官网库存；任一规格有货则通过 Server酱 推送到微信
- 状态写入 state.json，配合 workflow 回提交，避免冷却期内重复推送
- 配置全部走环境变量，SendKey 存 GitHub Secrets，不写进代码
"""

import json
import os
import re
import smtplib
import sys
import time
from datetime import datetime, timezone, timedelta
from email.header import Header
from email.mime.text import MIMEText

import requests

try:
    from curl_cffi import requests as cffi_requests
except ImportError:
    cffi_requests = None

# ---------------- 环境变量配置（带默认值） ----------------
PRODUCT_HANDLE = os.environ.get("PRODUCT_HANDLE", "powershot-g7-x-mark-iii")
PRODUCT_URL = os.environ.get(
    "PRODUCT_URL", "https://store.hk.canon/products/powershot-g7-x-mark-iii")
PRODUCT_TITLE = os.environ.get("PRODUCT_TITLE", "Canon PowerShot G7 X Mark III")
GRAPHQL_URL = os.environ.get(
    "GRAPHQL_URL", "https://store.hk.canon/api/2024-10/graphql.json")
STOREFRONT_TOKEN = os.environ.get(
    "STOREFRONT_TOKEN", "1a302d3b583e201b06184a2499eeaba4")
SENDKEY = os.environ.get("SERVERCHAN_SENDKEY", "").strip()
# 同一到货状态下重复推送的冷却秒数，默认 30 分钟
COOLDOWN = int(os.environ.get("ALERT_COOLDOWN", "1800"))

# ---- 邮件（SMTP）配置，参数走 GitHub Secrets；留空则不发邮件 ----
MAIL_HOST = os.environ.get("MAIL_SMTP_HOST", "smtp.qq.com").strip()
MAIL_PORT = int(os.environ.get("MAIL_SMTP_PORT", "465"))
MAIL_USER = os.environ.get("MAIL_USER", "").strip()
MAIL_AUTH_CODE = os.environ.get("MAIL_AUTH_CODE", "").strip()
MAIL_TO = [x.strip() for x in os.environ.get("MAIL_TO", "").split(",") if x.strip()]
MAIL_FROM = (os.environ.get("MAIL_FROM", "").strip() or MAIL_USER)
# 手动触发时勾选测试模式：跳过库存判断，强制发一封测试邮件
TEST_MODE = os.environ.get("INPUT_TEST_MAIL", "").strip().lower() in ("1", "true", "yes", "on")

STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")

QUERY = """
{
  productByHandle(handle: "%(handle)s") {
    title
    availableForSale
    variants(first: 20) {
      edges { node {
        id title availableForSale sku
        price { amount currencyCode }
        lead: metafield(namespace: "custom", key: "preorder_lead_days") { value }
      } }
    }
  }
}
"""

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# 港币兑人民币汇率接口（主用 + 备用，均无需 key）
FX_SOURCES = [
    ("https://open.er-api.com/v6/latest/HKD", "open.er-api.com"),
    ("https://api.exchangerate-api.com/v4/latest/HKD", "exchangerate-api.com"),
]


def now_str():
    tz = timezone(timedelta(hours=8))
    return datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S")


def extract_color(title):
    """从变体标题括号里取配色（如「(銀色)」→「银色」），取不到返回原标题。"""
    m = re.search(r"[（(]([^（()）]+)[)）]", title or "")
    if not m:
        return title or "-"
    return m.group(1).replace("銀", "银")


def fetch_preorder_map(url, timeout=15):
    """解析商品页 canon-current-product-json，按变体 id 提取预售标记。

    返回 {variant_id: {"preorder": bool, "lead_days": "180"}}；
    页面被限流 / 解析失败时返回空 dict，不影响现货判断。
    用 curl_cffi 模拟 Chrome 指纹直连，避免裸 requests 被 Cloudflare 拦截；
    缺少 curl_cffi 时降级回 requests。
    """
    try:
        headers = {
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": url,
        }
        if cffi_requests is not None:
            r = cffi_requests.get(url, headers=headers, impersonate="chrome", timeout=timeout)
        else:
            r = requests.get(url, headers=headers, timeout=timeout)
        if r.status_code != 200:
            print(f"[诊断] 商品页抓取 HTTP {r.status_code}，预售标记不可用", flush=True)
            return {}
        html = r.text
        m = re.search(
            r'<script[^>]*id="canon-current-product-json"[^>]*>([\s\S]*?)</script>', html)
        if not m:
            print(f"[诊断] 商品页未匹配到预售 JSON（bytes={len(html)}）", flush=True)
            return {}
        data = json.loads(m.group(1).strip())
        result = {}
        for v in data.get("variants", []):
            vid = str(v.get("id") or "")
            if vid:
                result[vid] = {
                    "preorder": bool(v.get("is_preorder")),
                    "lead_days": str(v.get("preorder_lead_days") or ""),
                }
        print(f"[诊断] 商品页抓取 OK，变体数={len(result)}", flush=True)
        return result
    except Exception as e:
        print(f"[诊断] 商品页抓取异常: {type(e).__name__}: {e}", flush=True)
        return {}


def variant_tag(v):
    """返回 (图标, 状态文案)，三态：现货 / 预售 / 缺货。"""
    if v.get("available"):
        return "🟢", "有货"
    if v.get("preorder"):
        lead = v.get("lead_days") or "180"
        return "🔵", f"开放预售（约 {lead} 天后发货）"
    return "⚪", "缺货"


def alert_title(variants):
    """根据变体状态生成推送标题：优先现货，其次预售。"""
    if any(v.get("available") for v in variants):
        return f"【到货提醒】{PRODUCT_TITLE} 已上架可购买"
    if any(v.get("preorder") for v in variants):
        return f"【预售提醒】{PRODUCT_TITLE} 开放预订（预售）"
    return f"【提醒】{PRODUCT_TITLE}"


def fetch_stock():
    """返回 (是否有货, 规格列表, 错误信息)。偶发网络/接口抖动时 3 秒后重试一次。"""
    headers = {
        "User-Agent": UA,
        "Content-Type": "application/json",
        "X-Shopify-Storefront-Access-Token": STOREFRONT_TOKEN,
        "Accept": "application/json",
    }
    query = QUERY % {"handle": PRODUCT_HANDLE}
    last_err = "未知错误"
    # 预售状态来自商品页内嵌 JSON，独立抓取；失败不影响现货判断
    preorder_map = fetch_preorder_map(PRODUCT_URL)
    for attempt in range(2):
        try:
            r = requests.post(GRAPHQL_URL, headers=headers,
                              json={"query": query}, timeout=15)
            if r.status_code != 200:
                last_err = f"HTTP {r.status_code}: {r.text[:120]}"
            else:
                data = r.json()
                if data.get("errors"):
                    last_err = f"GraphQL 错误: {json.dumps(data['errors'], ensure_ascii=False)[:200]}"
                else:
                    product = (data.get("data") or {}).get("productByHandle")
                    if not product:
                        last_err = "页面未找到该商品（handle 可能已变更）"
                    else:
                        variants = []
                        for edge in product.get("variants", {}).get("edges", []):
                            n = edge["node"]
                            amount_str = n["price"]["amount"]
                            currency = n["price"]["currencyCode"]
                            try:
                                amount = float(amount_str)
                            except (TypeError, ValueError):
                                amount = None
                            vid = str(n.get("id") or "")
                            po = preorder_map.get(vid) or {}
                            available = bool(n["availableForSale"])
                            preorder = bool(po.get("preorder"))
                            gql_lead = (n.get("lead") or {}).get("value") or ""
                            lead_days = po.get("lead_days") or gql_lead or ""
                            variants.append({
                                "title": n["title"],
                                "color": extract_color(n["title"]),
                                "available": available,
                                "preorder": preorder,
                                "lead_days": lead_days,
                                "active": available or preorder,
                                "sku": n.get("sku") or "-",
                                "price": f"{amount_str} {currency}",
                                "amount": amount,
                                "currency": currency,
                            })
                        in_stock = (bool(product.get("availableForSale"))
                                    or any(v["active"] for v in variants))
                        return in_stock, variants, None
        except requests.RequestException as e:
            last_err = f"请求异常: {e}"
        if attempt == 0:
            time.sleep(3)
    return None, [], last_err


def fetch_fx_rate():
    """获取当天 HKD→CNY 汇率。返回 (汇率或 None, 说明文本)。失败时不影响主流程。"""
    from email.utils import parsedate_to_datetime
    for url, source in FX_SOURCES:
        try:
            r = requests.get(url, timeout=10)
            d = r.json()
            rate = (d.get("rates") or {}).get("CNY")
            if rate:
                rate = float(rate)
                updated = d.get("time_last_update_utc") or ""
                day = "当天"
                if updated:
                    try:
                        day = parsedate_to_datetime(updated).strftime("%Y-%m-%d")
                    except (TypeError, ValueError):
                        pass
                return rate, f"1 HKD ≈ {rate:.4f} CNY（来源 {source}，汇率更新于 {day}）"
        except Exception:
            continue
    return None, "汇率获取失败，人民币价格未折算"


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {"last_alert_ts": 0}


def save_state(state):
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def mail_configured():
    return bool(MAIL_USER and MAIL_AUTH_CODE and MAIL_TO)


def build_lines(in_stock, variants, fx_rate=None, fx_note=""):
    lines = [f"商品：{PRODUCT_TITLE}", f"链接：{PRODUCT_URL}", ""]
    if in_stock:
        any_avail = any(v.get("available") for v in variants)
        if any_avail:
            lines.append("✅ 检测到到货！以下规格当前可下单：")
        else:
            lines.append("🔵 检测到开放预订！以下规格接受预售（预付全款，交期较长）：")
        for v in variants:
            icon, mark = variant_tag(v)
            color = v.get("color") or "-"
            price_part = v["price"]
            if v.get("amount") and fx_rate and v.get("currency") == "HKD":
                cny = v["amount"] * fx_rate
                price_part += f"，约 ¥{cny:,.2f} 人民币"
            lines.append(f"- {icon} {color}｜{mark}（SKU {v['sku']}，{price_part}）")
    if fx_rate:
        lines.append(f"参考汇率：{fx_note}")
    lines.append("💳 支付提示：结账币种选港币（HKD）；本卡免货币转换费，万事达通道境外消费返 1%。")
    lines.append("账单按外币入账、还款日购汇还款，最终人民币金额以信用卡账单为准。")
    lines += ["", f"查询时间：{now_str()}",
              "（人民币为按当天汇率估算；本提醒由云端定时监控自动发送）"]
    return lines


def push_serverchan(in_stock, variants, fx_rate=None, fx_note=""):
    lines = build_lines(in_stock, variants, fx_rate, fx_note)
    desp = "\n".join(lines) + f"\n\n[👉 点击前往商品页下单]({PRODUCT_URL})"
    title = alert_title(variants)

    r = requests.post(f"https://sctapi.ftqq.com/{SENDKEY}.send",
                      data={"title": title, "desp": desp}, timeout=15)
    resp = r.json()
    if resp.get("code") != 0:
        raise RuntimeError(f"Server酱返回错误: {json.dumps(resp, ensure_ascii=False)[:200]}")


def send_email(in_stock, variants, fx_rate=None, fx_note="", subject_prefix=""):
    body = "\n".join(build_lines(in_stock, variants, fx_rate, fx_note))
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = Header(f"{subject_prefix}{alert_title(variants)}", "utf-8")
    msg["From"] = MAIL_FROM or MAIL_USER
    msg["To"] = ", ".join(MAIL_TO)

    server = smtplib.SMTP_SSL(MAIL_HOST, MAIL_PORT, timeout=20)
    try:
        server.login(MAIL_USER, MAIL_AUTH_CODE)
        server.sendmail(MAIL_FROM or MAIL_USER, MAIL_TO, msg.as_string())
    finally:
        try:
            server.quit()
        except Exception:
            pass


def main():
    # 测试模式：跳过库存与冷却判断，强制发一封测试邮件，用于验证云端 SMTP 是否可用
    if TEST_MODE:
        print("测试模式：跳过库存查询，直接发送测试邮件。")
        if not mail_configured():
            print("未配置邮件参数（MAIL_USER / MAIL_AUTH_CODE / MAIL_TO），无法测试。")
            sys.exit(1)
        fx_rate, fx_note = fetch_fx_rate()
        test_variants = [
            {"title": "PowerShot G7 X Mark III (銀色)", "available": False,
             "preorder": True, "lead_days": "180", "active": True,
             "sku": "3638C008AB02", "price": "6680.0 HKD",
             "amount": 6680.0, "currency": "HKD", "color": "银色"},
            {"title": "PowerShot G7 X Mark III (黑色)", "available": False,
             "preorder": True, "lead_days": "180", "active": True,
             "sku": "3637C008AB02", "price": "6680.0 HKD",
             "amount": 6680.0, "currency": "HKD", "color": "黑色"},
        ]
        try:
            send_email(True, test_variants, fx_rate, fx_note, subject_prefix="【测试】")
            print("📧 测试邮件已发送。")
        except Exception as e:
            print(f"测试邮件发送失败：{e}")
            sys.exit(1)
        return

    in_stock, variants, err = fetch_stock()
    if err:
        print(f"[{now_str()}] 查询失败：{err}")
        sys.exit(1)

    detail = "；".join(
        f"{v['title']}={variant_tag(v)[1]}" for v in variants)
    print(f"[{now_str()}] 状态：{'可下单' if in_stock else '缺货'}（{detail}）")

    if not in_stock:
        # 无论是否有货都落一次状态文件，保证 Actions 回提交步骤有文件可处理
        save_state(load_state())
        return

    state = load_state()
    last = float(state.get("last_alert_ts", 0))
    if time.time() - last < COOLDOWN:
        print("仍在提醒冷却期内，本次不重复推送。")
        return

    fx_rate, fx_note = fetch_fx_rate()
    if fx_rate:
        print(f"当日汇率：{fx_note}")
    else:
        print("汇率获取失败，本次不折算人民币价格。")

    # 微信推送（Server酱）
    if SENDKEY:
        try:
            push_serverchan(True, variants, fx_rate, fx_note)
            print("💬 已推送微信到货提醒（Server酱）。")
        except Exception as e:
            print(f"微信推送失败：{e}")
    else:
        print("未配置 SERVERCHAN_SENDKEY，跳过微信推送。")

    # 邮件推送（SMTP）；失败只记录，不影响微信与主流程
    if mail_configured():
        try:
            send_email(True, variants, fx_rate, fx_note)
            print("📧 已发送到货提醒邮件。")
        except Exception as e:
            print(f"邮件发送失败：{e}")
    else:
        print("未配置邮件参数，跳过邮件推送。")

    state["last_alert_ts"] = time.time()
    save_state(state)


if __name__ == "__main__":
    main()
