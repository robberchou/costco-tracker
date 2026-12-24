# -*- coding: utf-8 -*-
"""
Costco Taiwan 商品資訊檢查
讀取 urls.txt，每行一個商品網址，輸出 costco_result.csv
"""

import csv
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

BASE_DIR = Path(__file__).resolve().parent
INPUT_FILE = BASE_DIR / "urls.txt"
OUTPUT_FILE = BASE_DIR / "costco_result.csv"

TZ_UTC8 = timezone(timedelta(hours=8))
FIELDNAMES = [
    "品名",
    "是否有商品折扣",
    "是否缺貨",
    "網址",
    "抓取日期(UTC+8)",
]

HEADLESS = True          # 若網站擋住機器人，可改成 False
PAGE_TIMEOUT = 60000
WAIT_AFTER_LOAD = 2500

OUT_OF_STOCK_PATTERN = re.compile(
    r"(缺貨|售完|已售罄|暫無庫存|補貨中|已下架|無法購買)"
)
DISCOUNT_TEXT_PATTERN = re.compile(r"(原價|特價|折價|省下|折抵)")
BUTTON_STOCK_PATTERN = re.compile(
    r"(缺貨|售完|已售罄|到貨通知|加入購物車|暫無庫存)"
)


def read_urls():
    if not INPUT_FILE.exists():
        raise FileNotFoundError(f"找不到網址清單：{INPUT_FILE}")

    urls = []
    for line in INPUT_FILE.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            urls.append(line)
    return urls


def clean_text(value):
    return re.sub(r"\s+", " ", value or "").strip()


def get_product_info(page, url):
    page.goto(url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT)

    # 等待商品主體載入；網站若載入較慢，仍會繼續嘗試讀取
    try:
        page.locator("h1").first.wait_for(state="visible", timeout=20000)
    except PlaywrightTimeoutError:
        pass

    page.wait_for_timeout(WAIT_AFTER_LOAD)

    data = page.evaluate("""() => {
        const visible = el => {
            if (!el) return false;
            const s = getComputedStyle(el);
            const r = el.getBoundingClientRect();
            return s.display !== 'none' && s.visibility !== 'hidden' &&
                   r.width > 0 && r.height > 0;
        };
        const txt = el => (el?.innerText || el?.textContent || '')
            .replace(/\\s+/g, ' ').trim();

        const h1 = document.querySelector('h1');
        let root = null;

        // 從商品標題往上找商品主區塊，避免把「您可能會喜歡」的商品算進來
        if (h1) {
            let el = h1;
            for (let i = 0; el && i < 9; i++, el = el.parentElement) {
                const t = txt(el);
                if (t.length > 80 && t.length < 12000 &&
                    (t.includes('加入購物車') ||
                     t.includes('缺貨') ||
                     t.includes('到貨通知') ||
                     t.includes('售完') ||
                     t.includes('已售罄'))) {
                    root = el;
                    break;
                }
            }
        }
        if (!root) root = document.querySelector('main') || document.body;

        const title = txt(h1) ||
            document.querySelector('meta[property="og:title"]')?.content ||
            document.title || '';

        const rootText = txt(root);
        const bodyText = txt(document.body).slice(0, 12000);

        // 擷取商品主區塊中價格附近的元素與折扣標示
        const priceNodes = [...root.querySelectorAll(
            '[class*="price"], [class*="Price"], del, s, strike, [class*="discount"], [class*="Discount"]'
        )].filter(visible).map(el => ({
            text: txt(el),
            tag: el.tagName,
            cls: String(el.className || '')
        }));

        const buttons = [...root.querySelectorAll('button, [role="button"], input[type="submit"]')]
            .filter(visible).map(el => ({
                text: txt(el) || el.value || el.getAttribute('aria-label') || '',
                disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true'
            }));

        return {
            title,
            rootText,
            bodyText,
            priceNodes,
            buttons,
            pageTitle: document.title
        };
    }""")

    name = clean_text(data.get("title"))
    if not name:
        name = clean_text(data.get("pageTitle"))

    main_text = clean_text(data.get("rootText"))
    price_nodes = data.get("priceNodes", [])
    buttons = data.get("buttons", [])

    # 折扣判斷：以商品主區塊為範圍，避免誤判頁面下方推薦商品的促銷標籤
    discount = "無折扣"
    discount_words = ("限時特價", "優惠特價", "商品折扣", "折扣")
    has_discount_badge = any(word in main_text for word in discount_words)

    has_old_price = any(
        item.get("tag", "").lower() in ("del", "s", "strike")
        and re.search(r"\d", item.get("text", ""))
        for item in price_nodes
    )

    price_text = " ".join(clean_text(item.get("text", "")) for item in price_nodes)
    has_price_discount = bool(DISCOUNT_TEXT_PATTERN.search(price_text))

    if has_discount_badge or has_old_price or has_price_discount:
        discount = "商品折扣"

    # 只看購買相關按鈕，避免受頁首/搜尋列/推薦區干擾
    cart_buttons = [
        x for x in buttons
        if BUTTON_STOCK_PATTERN.search(clean_text(x.get("text", "")))
    ]

    has_active_add_cart = any(
        ("加入購物車" in clean_text(x.get("text", ""))) and not x.get("disabled")
        for x in cart_buttons
    )
    has_explicit_out_button = any(
        OUT_OF_STOCK_PATTERN.search(clean_text(x.get("text", "")))
        or ("到貨通知" in clean_text(x.get("text", "")))
        for x in cart_buttons
    )
    has_disabled_cart_btn = any(
        x.get("disabled") and BUTTON_STOCK_PATTERN.search(clean_text(x.get("text", "")))
        for x in cart_buttons
    )

    # 僅在主區塊檢查缺貨字樣，排除整頁 bodyText 推薦區誤判
    has_main_out_text = bool(OUT_OF_STOCK_PATTERN.search(main_text))

    # 判斷順序：有明確可點的「加入購物車」且無缺貨按鈕 -> 無缺貨；否則再判缺貨
    if has_active_add_cart and not has_explicit_out_button:
        stock = "無缺貨"
    elif has_explicit_out_button or has_disabled_cart_btn or has_main_out_text:
        stock = "缺貨"
    else:
        stock = "無法判斷"

    fetched_at = datetime.now(TZ_UTC8).strftime("%Y-%m-%d %H:%M:%S")

    return {
        "品名": name,
        "是否有商品折扣": discount,
        "是否缺貨": stock,
        "網址": url,
        "抓取日期(UTC+8)": fetched_at,
    }


def main():
    urls = read_urls()
    if not urls:
        print("urls.txt 沒有網址，程式結束。")
        return

    results = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=HEADLESS)
        context = browser.new_context(
            locale="zh-TW",
            timezone_id="Asia/Taipei",
            viewport={"width": 1440, "height": 1000},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            )
        )
        page = context.new_page()

        for index, url in enumerate(urls, start=1):
            print(f"[{index}/{len(urls)}] 查詢：{url}")
            try:
                result = get_product_info(page, url)
                results.append(result)
                print(
                    f"  品名：{result['品名']}\n"
                    f"  折扣：{result['是否有商品折扣']}\n"
                    f"  庫存：{result['是否缺貨']}\n"
                    f"  抓取日期(UTC+8)：{result['抓取日期(UTC+8)']}"
                )
            except Exception as exc:
                fetched_at = datetime.now(TZ_UTC8).strftime("%Y-%m-%d %H:%M:%S")
                print(f"  查詢失敗：{exc}")
                results.append({
                    "品名": "查詢失敗",
                    "是否有商品折扣": "無法判斷",
                    "是否缺貨": "無法判斷",
                    "網址": url,
                    "抓取日期(UTC+8)": fetched_at,
                })
            time.sleep(2)  # 降低連續請求頻率

        browser.close()

    with OUTPUT_FILE.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES)
        writer.writeheader()
        writer.writerows(results)

    print(f"\n完成！共處理 {len(results)} 項商品。")
    print(f"CSV 檔案：{OUTPUT_FILE}")


if __name__ == "__main__":
    main()
