#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在六只脚 / 两步路 上按关键词搜「彭阳—吴起」这一线的徒步轨迹。

流程：
  1. 弹出 Chromium（持久化 profile，登录态复用 .cache/liuzhijiao-profile）
  2. 同时打开 六只脚 和 两步路，等你自己登录（最多 --login-timeout 秒）
  3. 对每个关键词，用站点自己的搜索框搜一遍，把结果页 HTML 和全部链接名存下来
  4. 结果落在 .cache/route-search/，清单记 logs/route-search-*.log

脚本只读：不点赞、不评论、不改东西。登录密码不经过脚本。

用法：
    python tools/route_track_search.py --keywords 彭阳,三岔,河连湾,洪德,铁角城,张湾子,吴起
    python tools/route_track_search.py --login-timeout 900
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
PROFILE = ROOT / ".cache" / "liuzhijiao-profile"
OUTDIR = ROOT / ".cache" / "route-search"
LOGDIR = ROOT / "logs"

SITES = {
    "6jiao": {
        "name": "六只脚",
        "url": "https://www.foooooot.com/",
        "trip_re": re.compile(r"/trip/(\d+)"),
        "logged_hint": ("退出", "/home/trip"),
    },
    "2bulu": {
        "name": "两步路",
        "url": "https://www.2bulu.com/",
        "trip_re": re.compile(r"/track/t-?(\d+)"),
        "logged_hint": ("退出", "/user/"),
    },
}

DEFAULT_KEYWORDS = [
    "彭阳", "白杨城", "镇原 三岔", "马渠", "河连湾", "洪德",
    "铁角城", "老爷山", "张湾子", "铁边城", "吴起", "头道川",
    "彭阳 吴起", "环县 吴起",
]

_log_file = None


def log(msg: str) -> None:
    line = f"[{datetime.now():%H:%M:%S}] {msg}"
    print(line, flush=True)
    if _log_file:
        _log_file.write(line + "\n")
        _log_file.flush()


def login_state(page, hints) -> bool:
    try:
        html = page.content()
    except Exception:
        return False
    return any(h in html for h in hints)


def find_search_box(page):
    """在页面上找一个像搜索框的输入框。"""
    candidates = [
        "input[name*=keyword i]",
        "input[name*=q i]",
        "input[type=search]",
        "input[placeholder*='搜索']",
        "input[placeholder*='关键字']",
        "input[class*=search i][type=text]",
        "input[type=text]",
    ]
    for sel in candidates:
        try:
            loc = page.locator(sel).first
            if loc.count() and loc.is_visible():
                return loc
        except Exception:
            continue
    return None


def do_search(page, keyword: str) -> str:
    """六只脚支持直接拼 URL：/search/trip/<类型>/<地域>/<页>/<筛选>/<排序>/?keyword="""
    from urllib.parse import quote

    url = "https://www.foooooot.com/search/trip/all/1/all/default/descent/?keyword=" + quote(keyword)
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    time.sleep(2)
    return page.url


def dump_page(page, site_key: str, keyword: str, outdir: Path) -> None:
    slug = re.sub(r"[^\w\u4e00-\u9fff]+", "_", keyword)
    d = outdir / site_key
    d.mkdir(parents=True, exist_ok=True)
    try:
        html = page.content()
    except Exception as e:
        log(f"  取 HTML 失败：{e}")
        html = ""
    (d / f"{slug}.html").write_text(html, encoding="utf-8")
    try:
        anchors = page.eval_on_selector_all(
            "a",
            "els => els.map(e => ({href: e.href || '', text: (e.innerText || '').trim().slice(0, 80)}))",
        )
    except Exception:
        anchors = []
    (d / f"{slug}.json").write_text(
        json.dumps({"url": page.url, "keyword": keyword, "anchors": anchors}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    log(f"  存 {site_key}/{slug}.html（{len(html)} 字符，{len(anchors)} 个链接）")


STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['zh-CN', 'zh', 'en']});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
window.chrome = window.chrome || {runtime: {}};
const origQuery = window.navigator.permissions && window.navigator.permissions.query;
if (origQuery) {
  window.navigator.permissions.query = (params) =>
    params && params.name === 'notifications'
      ? Promise.resolve({state: Notification.permission})
      : origQuery(params);
}
"""


def launch_ctx(p, profile: str):
    """优先用本机真 Chrome/Edge，退到自带 Chromium；都带上反检测脚本。"""
    common = dict(
        headless=False,
        no_viewport=True,
        ignore_default_args=["--enable-automation"],
        args=[
            "--start-maximized",
            "--disable-blink-features=AutomationControlled",
            "--disable-infobars",
            "--no-default-browser-check",
            "--no-first-run",
        ],
    )
    last_err = None
    for channel in ("chrome", "msedge", None):
        try:
            ctx = p.chromium.launch_persistent_context(profile, channel=channel, **common)
            log(f"浏览器通道：{channel or 'bundled chromium'}")
            ctx.add_init_script(STEALTH_JS)
            return ctx
        except Exception as e:  # 通道没装就换下一个
            last_err = e
            log(f"通道 {channel or 'bundled'} 启动失败：{e}")
    raise last_err


def probe_6jiao(ctx, keyword: str) -> bool:
    """用一次搜索请求探登录态：被弹到 /accounts/login/ 就是没登录。"""
    from urllib.parse import quote

    page = ctx.new_page()
    try:
        url = "https://www.foooooot.com/search/trip/all/1/all/default/descent/?keyword=" + quote(keyword)
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        return "/accounts/login" not in page.url
    except Exception:
        return False
    finally:
        page.close()


def main() -> int:
    global _log_file
    ap = argparse.ArgumentParser()
    ap.add_argument("--keywords", default=",".join(DEFAULT_KEYWORDS))
    ap.add_argument("--sites", default=",".join(SITES.keys()), help="6jiao,2bulu")
    ap.add_argument("--login-timeout", type=int, default=900)
    ap.add_argument("--profile", default=str(PROFILE))
    ap.add_argument("--outdir", default=str(OUTDIR))
    args = ap.parse_args()

    keywords = [k.strip() for k in args.keywords.split(",") if k.strip()]
    wanted = {s.strip() for s in args.sites.split(",") if s.strip()}
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    LOGDIR.mkdir(parents=True, exist_ok=True)
    _log_file = open(LOGDIR / f"route-search-{datetime.now():%Y%m%d-%H%M%S}.log", "w", encoding="utf-8")

    log(f"关键词 {len(keywords)} 个：{'、'.join(keywords)}")
    with sync_playwright() as p:
        ctx = launch_ctx(p, args.profile)
        pages = {}
        for key, site in SITES.items():
            if key not in wanted:
                continue
            page = ctx.new_page()
            page.goto(site["url"], wait_until="domcontentloaded", timeout=60000)
            pages[key] = page
            log(f"打开 {site['name']}：{site['url']}")

        log("请在弹出的浏览器里登录 六只脚 和 两步路；两边都登录后脚本自动继续。")
        deadline = time.time() + args.login_timeout
        last_note = 0
        while time.time() < deadline:
            states = {k: login_state(pages[k], SITES[k]["logged_hint"]) for k in pages}
            if not states.get("6jiao") and "6jiao" in pages:
                states["6jiao"] = probe_6jiao(ctx, keywords[0])
            if all(states.values()):
                log("站点都检测到登录态，继续。")
                break
            if time.time() - last_note > 30:
                log("等待登录… " + " ".join(f"{SITES[k]['name']}={v}" for k, v in states.items()))
                last_note = time.time()
            time.sleep(5)
        else:
            log("登录等待超时，按未登录状态继续（结果可能不全）。")

        for key in pages:
            site = SITES[key]
            page = pages[key]
            log(f"==== {site['name']} ====")
            for kw in keywords:
                try:
                    url = do_search(page, kw)
                    log(f"[{site['name']}] 搜「{kw}」-> {url}")
                    dump_page(page, key, kw, outdir)
                except Exception as e:
                    log(f"[{site['name']}] 搜「{kw}」出错：{e}")
                time.sleep(2)

        log("完成，关闭浏览器。")
        ctx.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
