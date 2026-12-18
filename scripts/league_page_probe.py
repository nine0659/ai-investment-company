"""운영 /league 화면 점검(읽기 전용) — 실제 브라우저로 열어 콘솔 오류·실패 요청·API 응답 시간을 출력한다."""
import os
import time

from playwright.sync_api import sync_playwright

BASE = os.getenv("BASE_URL", "https://ai-investment-company.onrender.com")
PW = os.getenv("WEB_PASSWORD", "")

with sync_playwright() as p:
    b = p.chromium.launch()
    ctx = b.new_context(http_credentials={"username": "user", "password": PW},
                        viewport={"width": 390, "height": 844},
                        user_agent="Mozilla/5.0 (Linux; Android 14; SM-S921N) AppleWebKit/537.36 (KHTML, like Gecko) "
                                   "SamsungBrowser/26.0 Chrome/122.0.0.0 Mobile Safari/537.36")
    pg = ctx.new_page()
    logs = []
    pg.on("console", lambda m: logs.append(f"console.{m.type}: {m.text[:300]}"))
    pg.on("pageerror", lambda e: logs.append(f"pageerror: {str(e)[:300]}"))
    pg.on("requestfailed", lambda r: logs.append(f"requestfailed: {r.url[:120]} {r.failure}"))
    pg.on("response", lambda r: logs.append(f"response {r.status} {r.url[:120]}") if ("/api/" in r.url or r.status >= 400 or "cdn" in r.url or "unpkg" in r.url) else None)
    t0 = time.time()
    pg.goto(BASE + "/league", wait_until="domcontentloaded", timeout=90000)
    for sec in (5, 15, 35):
        pg.wait_for_timeout(max(0, sec * 1000 - int((time.time() - t0) * 1000)))
        body = pg.inner_text("body")[:300].replace("\n", " | ")
        print(f"[{sec}s] 화면: {body}")
    print("alpine 로드:", pg.evaluate("typeof window.Alpine"), "· app():", pg.evaluate("typeof window.app"))
    t1 = time.time()
    st = pg.evaluate("fetch('/api/league',{credentials:'same-origin'}).then(r=>r.status+' '+r.headers.get('content-length')).catch(e=>'ERR '+e)")
    print(f"API 직접 호출: {st} ({time.time() - t1:.1f}s)")
    for l in logs[:40]:
        print(l)
    b.close()
