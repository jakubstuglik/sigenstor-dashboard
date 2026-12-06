#!/usr/bin/env python3
"""Playwright check of Maintenance page + Force Run after incremental agg / log fixes."""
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


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1400, "height": 900})
        page.goto(BASE, wait_until="domcontentloaded", timeout=20000)
        page.wait_for_timeout(1500)
        body = page.inner_text("body")
        assert "Internal Server Error" not in body, "ISE on dashboard"
        page.screenshot(path=str(SHOT / "maint_opt_dashboard.png"), full_page=True)

        ensure_drawer_open(page, 1400)
        click_nav(page, "maintenance")
        page.wait_for_timeout(1200)
        body = page.inner_text("body")
        assert "Internal Server Error" not in body
        assert "Maintenance" in body
        page.screenshot(path=str(SHOT / "maint_opt_before_force.png"), full_page=True)

        page.locator("button", has_text="Force Run Now").first.click(timeout=5000)
        try:
            page.get_by_text("Aggregation completed", exact=False).first.wait_for(state="visible", timeout=10000)
        except Exception:
            page.wait_for_timeout(2000)
        body = page.inner_text("body")
        assert "Internal Server Error" not in body
        assert "Force run failed" not in body
        page.screenshot(path=str(SHOT / "maint_opt_after_force.png"), full_page=True)
        print("BODY_SNIP", body[:1500].replace("\n", " | "))
        browser.close()
    print("PLAYWRIGHT_OK")


if __name__ == "__main__":
    main()
