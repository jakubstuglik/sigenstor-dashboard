#!/usr/bin/env python3
"""Verify dashboard live refresh and that every sidebar view actually switches."""
import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from nav_helpers import click_nav, ensure_drawer_open  # noqa: E402

BASE = os.environ.get("BASE_URL", f"http://localhost:{os.environ.get('PORT', '8081')}")
SHOT = ROOT / "screenshots"
SHOT.mkdir(exist_ok=True)


def assert_no_ise(page, where: str):
    body = page.inner_text("body")
    assert "Internal Server Error" not in body, f"ISE on {where}"
    return body


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1400, "height": 900})
        page.goto(BASE, wait_until="domcontentloaded", timeout=20000)
        page.wait_for_timeout(1500)
        body = assert_no_ise(page, "dashboard")
        assert "Real-time Dashboard" in body
        before = page.locator("text=Last update:").first.inner_text()
        assert before != "Last update: —", "dashboard last-update never populated"
        after = before
        for _ in range(8):
            page.wait_for_timeout(2000)
            after = page.locator("text=Last update:").first.inner_text()
            if after != before:
                break
        print("LAST_UPDATE", before, "->", after)
        assert after != before, f"dashboard last-update stuck at {before!r} (live timer not firing)"
        page.screenshot(path=str(SHOT / "navfix_dashboard.png"), full_page=True)

        ensure_drawer_open(page, 1400)
        for name, marker in [
            ("charts", "Historical Charts"),
            ("summary", "Energy Summaries"),
            ("raw", "Raw Measurements"),
            ("maintenance", "Maintenance"),
            ("settings", "Settings"),
            ("dashboard", "Real-time Dashboard"),
        ]:
            click_nav(page, name)
            page.wait_for_timeout(1200)
            body = assert_no_ise(page, name)
            assert marker in body, f"nav to {name} did not show {marker!r}; got {body[:400]!r}"
            page.screenshot(path=str(SHOT / f"navfix_{name}.png"), full_page=True)
            print("NAV_OK", name)

        # mobile: starts collapsed, opens via hamburger, switches to charts, auto-closes
        page.set_viewport_size({"width": 390, "height": 844})
        page.goto(BASE, wait_until="domcontentloaded", timeout=20000)
        page.wait_for_timeout(1200)
        drawer_open = page.evaluate("""() => {
            const d = document.querySelector('.q-drawer');
            if (!d) return false;
            const s = window.getComputedStyle(d);
            if (s.display === 'none' || s.visibility === 'hidden') return false;
            const r = d.getBoundingClientRect();
            return r.width > 50 && r.right > 20;
        }""")
        assert not drawer_open, "mobile drawer should start collapsed on initial load"
        ensure_drawer_open(page, 390)
        click_nav(page, "charts")
        page.wait_for_timeout(1200)
        body = assert_no_ise(page, "mobile-charts")
        assert "Historical Charts" in body
        page.screenshot(path=str(SHOT / "navfix_mobile_charts.png"), full_page=True)
        browser.close()
    print("PLAYWRIGHT_NAV_REFRESH_OK")


if __name__ == "__main__":
    main()
