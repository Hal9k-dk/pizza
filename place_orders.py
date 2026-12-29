#!/usr/bin/env python3
"""
Automate placing pizza orders on skalborgpizza.dk based on the Google Spreadsheet order list.
Opens a visible browser, fills in all items, then leaves it open for the user to complete checkout.
"""

import argparse
import os
import re
import sys
import time

from dotenv import find_dotenv, load_dotenv
from playwright.sync_api import Page, sync_playwright

from extract_orders import extract_orders
from pizza_site import (
    Control,
    build_menu_index,
    load_spreadsheet_menu,
    match_modifications,
    normalize_menu_key,
    normalize_menu_url,
    pick_variant,
    resolve_order_target,
)

# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------


def login(page: Page, email: str, password: str) -> None:
    """Log in to the pizza site with the given credentials.

    Navigates to the login page, fills in the email and password fields,
    submits the form, and waits until the navigation back to the main site
    (indicating a successful login).
    """
    print("Logging in…")
    page.goto("https://www.skalborgpizza.dk/login-opret", wait_until="domcontentloaded", timeout=30000)
    dismiss_cookie_banners(page)
    page.wait_for_selector("#username", timeout=10000)

    page.fill("#username", email)
    page.fill("#password", password)
    page.click("input.btn_login[value='LOGIND']")

    # Wait for the login form to disappear — successful login redirects away
    # from /login-opret to the main page (or /menukort).
    try:
        page.wait_for_function(
            "() => !window.location.pathname.includes('/login-opret')",
            timeout=15000,
        )
    except Exception as e:
        # Check for error messages on the login page
        error_el = page.query_selector("span.msghide")
        if error_el:
            error_text = error_el.inner_text().strip()
            if error_text:
                print(f"    ✗ Login failed: {error_text}")
            else:
                print("    ✗ Login failed (unknown reason)")
        else:
            print(f"    ✗ Login failed or timed out: {e}")
        raise RuntimeError("Login failed") from e

    print("✓ Logged in successfully\n")


# ---------------------------------------------------------------------------
# Menu scraping
# ---------------------------------------------------------------------------


def scrape_menu(page: Page) -> tuple[dict, dict, dict]:
    """
    Build lookup maps from the website menu page.

    The DOM elements are read here; the indexing rules live in
    :func:`pizza_site.build_menu_index` so that the browser flow and the
    HTTP-only snippet generator resolve items identically.

    Returns ``(menu, item_id_index, name_index)`` as documented in
    :func:`pizza_site.build_menu_index`.
    """
    entries = []
    for item in page.query_selector_all("li[onclick*='showItemDetails']"):
        onclick = item.get_attribute("onclick") or ""
        m = re.search(r'showItemDetails\((\d+)\)', onclick)
        if not m:
            continue

        names = [
            el.inner_text().strip()
            for el in item.query_selector_all(".itemname")
            if el.inner_text().strip()
        ]
        if not names:
            continue

        desc_el = item.query_selector(".itemdescription")
        entries.append(
            {
                "item_id": m.group(1),
                "full_name": names[-1],  # last .itemname is the actual pizza name
                "description": desc_el.inner_text() if desc_el else "",
            }
        )

    return build_menu_index(entries)


# ---------------------------------------------------------------------------
# Helpers for the item detail modal
# ---------------------------------------------------------------------------

def select_variant(page: Page, select_prefix: str | None) -> None:
    """Select the right size/variant in the <select id='spacial_itm'>.

    show_item_details.php already triggers showItemToppings() for the default
    variant via an inline <script>, so we only call select_option() when a
    *different* variant is needed — calling it unnecessarily would fire
    showItemToppings() a second time and overwrite any checkboxes we already
    ticked.  Either way we wait for checkboxes to appear in #divToppings.

    The variant matching rules live in :func:`pizza_site.pick_variant`.
    """
    select = page.query_selector("#spacial_itm")
    if select:
        options = [
            (opt.get_attribute("value"), opt.inner_text().strip())
            for opt in select.query_selector_all("option")
        ]
        if options:
            value, _label, fell_back = pick_variant(options, select_prefix)
            if fell_back:
                print(f"    ⚠ variant '{select_prefix}' not found; using first option")
            current_value = select.evaluate("el => el.value")
            if current_value != value:
                # Only switch if needed — avoids a redundant showItemToppings call
                select.select_option(value=value)

    # Wait for toppings to finish loading (triggered either by show_item_details.php
    # inline script or by the select_option onchange above).
    # Use _toppingsDone flag (set by our showItemToppings override) so this works
    # for items with no toppings too (which never get any checkboxes).
    page.wait_for_function("() => window._toppingsDone === true", timeout=8000)


def apply_modifications(page: Page, mods_text: str) -> list[str]:
    """
    Tick the extra-topping checkboxes that match the comma-separated
    modifications string from the spreadsheet (e.g. "chili, hvidløg").
    Uses case-insensitive keyword matching.

    Must be called AFTER select_variant(), since toppings are loaded
    dynamically via showItemToppings() when the variant select changes.
    The matching rules live in :func:`pizza_site.match_modifications`.

    Returns the list of requested modifications that had no matching
    checkbox (empty when everything was applied).
    """
    if not mods_text:
        return []

    mods = [m.strip().lower() for m in mods_text.split(",") if m.strip()]
    if not mods:
        return []

    # Wait for toppings to be present
    try:
        page.wait_for_function(
            "() => document.querySelectorAll('#cboxLoadedContent input[type=checkbox]').length > 0",
            timeout=5000
        )
    except Exception:
        print("    ⚠ no checkboxes appeared — skipping modifications")
        return mods

    # Read the checkboxes (name + label) out of the modal, match in Python,
    # then tick the winners by name — avoids stale element handles.
    toppings = page.evaluate(
        """
        () => Array.from(
            document.querySelectorAll('#cboxLoadedContent input[type=checkbox]')
        ).map(cb => ({
            name: cb.name,
            label: cb.closest('label')
                ?.querySelector('.poptext')
                ?.innerText
                ?.trim() ?? '',
        }))
        """
    )
    matched, unmatched = match_modifications(
        [Control(kind="checkbox", name=t["name"], value="on", label=t["label"]) for t in toppings],
        mods,
    )

    names = [name for _mod, _label, name in matched]
    if names:
        page.evaluate(
            """
            (names) => {
                const wanted = new Set(names);
                for (const cb of document.querySelectorAll(
                    '#cboxLoadedContent input[type=checkbox]'
                )) {
                    if (wanted.has(cb.name) && !cb.checked) {
                        cb.checked = true;
                        cb.dispatchEvent(new Event('change', { bubbles: true }));
                    }
                }
            }
            """,
            names,
        )

    for _mod, label, _name in matched:
        print(f"    ✓ modification: {label!r}")
    for mod in unmatched:
        print(f"    ⚠ no checkbox found for modification: {mod!r}")
    return unmatched


# ---------------------------------------------------------------------------
# Cart verification
# ---------------------------------------------------------------------------

_CART_STATE_JS = r"""
() => {
    const qtyEl = document.querySelector('#itmTypeQty');
    const totalEl = document.querySelector('#totalPrice');
    if (!qtyEl || !totalEl) return null;

    // Each cart line renders "<qty> × <name>", so summing the leading
    // quantities gives the number of items actually in the cart.
    let units = 0;
    for (const el of document.querySelectorAll('#orderList .cartitem .itemname')) {
        const m = (el.textContent || '').trim().match(/^(\d+)\s*×/);
        units += m ? parseInt(m[1], 10) : 1;
    }

    return {
        units: units,
        types: parseInt(qtyEl.textContent.trim() || '0', 10),
        total: totalEl.textContent.trim(),
    };
}
"""


def read_cart(page: Page) -> dict | None:
    """Read the cart summary from the sidebar.

    Returns ``{"units": int, "types": int, "total": str}`` or ``None`` when the
    cart widgets are not present on the page.
    """
    try:
        return page.evaluate(_CART_STATE_JS)
    except Exception:
        return None


def add_to_cart(page: Page, timeout_ms: int = 8000) -> dict | None:
    """Click the Tilføj (add to cart) button and confirm the item really landed.

    The overlay only tells us the AJAX call finished; the cart sidebar is
    refreshed by a separate request, so poll it until the item shows up.
    Raises if nothing changed, so a silently rejected item can no longer be
    reported as "✓ Added to cart".
    """
    before = read_cart(page)
    page.click("input[value='Tilføj']")
    # With $.fx.off=true the overlay disappears as soon as the AJAX completes.
    page.wait_for_selector("#cboxOverlay", state="hidden", timeout=10000)

    if before is None:
        return None  # cart sidebar unavailable — cannot verify

    deadline = time.monotonic() + (timeout_ms / 1000)
    after = before
    while time.monotonic() < deadline:
        after = read_cart(page) or before
        if after["units"] > before["units"] or after["total"] != before["total"]:
            return after
        time.sleep(0.2)

    raise RuntimeError(
        "item did not show up in the cart "
        f"(cart still {after['units']} item(s), {after['total']})"
    )


def _pickup_selected_js() -> str:
    """Return JS that checks whether the 'Afhentning' order type is selected.

    Must match the *button* itself (exact text "Afhentning" and the
    ``orderTypeBtnSelected`` class), not the cart/delivery containers that
    merely list both "Udbringning" and "Afhentning".
    """
    return """
        () => Array.from(document.querySelectorAll('a, button, span, div, input, select'))
            .some(el => (el.innerText || el.value || '').trim() === 'Afhentning'
                && el.classList
                && el.classList.contains('orderTypeBtnSelected'))
    """


def is_pickup_selected(page: Page) -> bool:
    """Whether the current page has 'Afhentning' selected."""
    return bool(page.evaluate(_pickup_selected_js()))


def wait_for_menu_ready(page: Page) -> None:
    """Wait until the actual menu page is interactive."""
    page.wait_for_function(
        """
        () => {
            const items = document.querySelectorAll("li[onclick*='showItemDetails']");
            const controls = Array.from(document.querySelectorAll('a, button, span, div, input[type=button], input[type=submit]'));
            const pickupSelected = controls.some(el => (el.innerText || el.value || '').trim() === 'Afhentning'
                && el.classList && el.classList.contains('orderTypeBtnSelected'));
            const pickupAvailable = controls.some(el => (el.innerText || el.value || '').trim() === 'Afhentning');
            return items.length > 0
                && typeof window.showItemDetails === 'function'
                && (pickupSelected || pickupAvailable);
        }
        """,
        timeout=20000,
    )


def choose_pickup(page: Page) -> None:
    """Ensure Afhentning is selected and the delivery/pickup colorbox is dismissed."""
    # Check whether the delivery/pickup colorbox is still open — this is the
    # modal that asks "Udbringning eller hent selv?".  If it's still visible
    # with the Afhentning button inside it, we MUST click that button to
    # actually select pickup and close the colorbox.  The old "already_pickup"
    # check matched the button text *inside* the still-open dialog, causing a
    # false positive that left the overlay blocking all menu interaction.
    colorbox_visible = page.evaluate(
        """
        () => {
            const overlay = document.querySelector('#cboxOverlay');
            const colorbox = document.querySelector('#colorbox');
            return {
                overlay_display: overlay ? window.getComputedStyle(overlay).display : 'missing',
                colorbox_display: colorbox ? window.getComputedStyle(colorbox).display : 'missing',
            };
        }
        """
    )
    dialog_is_open = (
        colorbox_visible.get("overlay_display") != "none"
        and colorbox_visible.get("colorbox_display") != "none"
    )

    if not dialog_is_open:
        # Colorbox is already closed — check if Afhentning is selected on the page
        if is_pickup_selected(page):
            print("✓ 'Afhentning' already selected")
            return

    # Colorbox with the delivery/pickup dialog is still open (or Afhentning
    # wasn't selected yet) — click the Afhentning button inside it.
    pickup_popup_button = "#colorbox input[value='Afhentning']"
    pickup_page_link_candidates = [
        "a[onclick='changemenucard(2);']",
        "a:has-text('Afhentning')",
        "button:has-text('Afhentning')",
        "input[type=button][value='Afhentning']",
        "input[type=submit][value='Afhentning']",
    ]

    if page.locator(pickup_popup_button).count():
        page.click(pickup_popup_button, timeout=5000)
    else:
        clicked = False
        for selector in pickup_page_link_candidates:
            try:
                locator = page.locator(selector).first
                if locator.count() and locator.is_visible(timeout=1000):
                    locator.click(timeout=5000)
                    clicked = True
                    break
            except Exception:
                continue
        if not clicked:
            raise RuntimeError("Could not find an Afhentning control on the menu page")

    # With $.fx.off=true the colorbox should close instantly, but if the
    # overlay still lingers (e.g. the site JS closed the content but not the
    # overlay), forcibly remove it so it doesn't block further interactions.
    try:
        page.wait_for_selector("#cboxOverlay", state="hidden", timeout=8000)
    except Exception:
        print("    ⚠ overlay still visible after pickup selection — forcibly removing it")
        page.evaluate("""
            () => {
                const overlay = document.querySelector('#cboxOverlay');
                if (overlay) overlay.style.display = 'none';
                const colorbox = document.querySelector('#colorbox');
                if (colorbox) colorbox.style.display = 'none';
            }
        """)

    # Verify Afhentning actually became selected.  changemenucard() reloads
    # the page after setting the order type, so this waits for the new page
    # state to settle before confirming.
    try:
        page.wait_for_function(_pickup_selected_js(), timeout=15000)
    except Exception as e:
        raise RuntimeError(
            "Clicked 'Afhentning' but it did not become selected"
        ) from e


def debug_cookie_controls(page: Page) -> None:
    """Print visible cookie-related controls so we can debug the exact banner behavior."""
    frames = [page.main_frame] + list(page.frames)
    seen = set()

    for frame in frames:
        try:
            controls = frame.evaluate(
                """
                () => {
                    const nodes = Array.from(document.querySelectorAll('button, a, input[type=button], input[type=submit]'));
                    return nodes
                        .map((el, idx) => {
                            const text = (el.innerText || el.value || '').trim();
                            const attrs = [
                                el.id ? `#${el.id}` : '',
                                el.className ? `.${String(el.className).trim().replace(/\\s+/g, '.')}` : '',
                                el.getAttribute('aria-label') || '',
                                el.getAttribute('title') || '',
                            ].filter(Boolean).join(' ');
                            const visible = !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
                            return { idx, text, attrs, visible };
                        })
                        .filter(x => x.visible)
                        .filter(x => {
                            const hay = `${x.text} ${x.attrs}`.toLowerCase();
                            return hay.includes('cookie')
                                || hay.includes('accept')
                                || hay.includes('accepter')
                                || hay.includes('tillad')
                                || hay.includes('consent')
                                || hay.includes('privacy')
                                || hay.includes('indstillinger')
                                || hay.includes('settings');
                        })
                        .slice(0, 20);
                }
                """
            )
        except Exception:
            continue

        for control in controls:
            key = (frame.url, control["text"], control["attrs"])
            if key in seen:
                continue
            seen.add(key)
            frame_name = "main-frame" if frame == page.main_frame else f"frame:{frame.url}"
            print(
                f"COOKIE DEBUG [{frame_name}] text={control['text']!r} attrs={control['attrs']!r}"
            )


def dismiss_cookie_banner(page: Page) -> bool:
    """Dismiss only explicit accept-all cookie banners; avoid broad clicks that open settings."""
    selectors = [
        "#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll",
        "#CybotCookiebotDialogBodyButtonAccept",
        "button#onetrust-accept-btn-handler",
        "button:has-text('Jeg accepterer')",
        "button.cc-nb-okagree",
        "button:has-text('Accepter alle')",
        "button:has-text('Accept all')",
        "button:has-text('Tillad alle')",
        "input[type=button][value='Jeg accepterer']",
        "input[type=button][value='Accepter alle']",
        "input[type=button][value='Accept all']",
        "input[type=button][value='Tillad alle']",
    ]

    debug_cookie_controls(page)

    frames = [page.main_frame] + list(page.frames)
    for frame in frames:
        for selector in selectors:
            try:
                locator = frame.locator(selector).first
                if locator.count() and locator.is_visible(timeout=1000):
                    label = (locator.inner_text(timeout=1000) or "").strip() if 'input[' not in selector else selector
                    frame_name = "main-frame" if frame == page.main_frame else frame.url
                    print(f"COOKIE DEBUG clicking {selector!r} on {frame_name}: {label!r}")
                    locator.click(timeout=3000)
                    time.sleep(1)
                    return True
            except Exception:
                continue

    return False


def dismiss_cookie_banners(page: Page, attempts: int = 2) -> int:
    """Dismiss cookie banners a couple of times in case the site shows a second real consent layer."""
    dismissed = 0
    for _ in range(attempts):
        if page.is_closed():
            break
        if not dismiss_cookie_banner(page):
            break
        dismissed += 1
        try:
            page.wait_for_load_state("domcontentloaded", timeout=3000)
        except Exception:
            pass
        time.sleep(1)
    return dismissed


def wait_for_real_site(page: Page, timeout_ms: int = 120000) -> bool:
    """
    Wait through the anti-bot/front-page interstitial until the actual site loads.

    Returns True once the interstitial is gone, False if it never clears within
    the timeout.
    """
    deadline = time.monotonic() + (timeout_ms / 1000)
    while time.monotonic() < deadline:
        if page.is_closed():
            raise RuntimeError("Browser page was closed while waiting for the site to load")

        try:
            body_text = (page.locator("body").inner_text(timeout=3000) or "").strip()
        except Exception:
            time.sleep(1)
            continue

        interstitial = (
            "Please wait while your request is being verified" in body_text
            or "One moment, please" in body_text
        )
        if not interstitial:
            try:
                page.wait_for_load_state("domcontentloaded", timeout=5000)
            except Exception:
                pass
            time.sleep(1.5)
            return True

        time.sleep(1)

    return False


def prompt_manual_site_ready(page: Page) -> None:
    """Let the user manually clear the verification/front page in the visible browser."""
    print()
    print("⚠ The site is still showing its verification/front page.")
    print("  Please use the opened browser window to complete any manual step needed")
    print("  until the real menu page is visible, then press Enter here to continue.")
    print("  If needed, navigate the browser to the menu page manually.")
    input()
    if page.is_closed():
        raise RuntimeError("Browser page was closed before the real menu page became available")


def open_working_menu_page(page: Page, pizza_url: str, allow_manual: bool = True) -> None:
    """
    Open the pizza site robustly.

    The configured URL may land on a front page/interstitial first, and the real
    ordering UI may only become available after a delay/reload or after manually
    navigating to /menukort.

    When ``allow_manual`` is false, a stubborn verification page raises instead
    of waiting for interactive input.
    """
    def handle_verification() -> None:
        if allow_manual:
            prompt_manual_site_ready(page)
        else:
            raise RuntimeError(
                "The site is still showing its verification page; "
                "retry with --headed to complete it manually"
            )

    menu_url = normalize_menu_url(pizza_url)
    candidates = []
    for url in [pizza_url.strip(), menu_url]:
        if url and url not in candidates:
            candidates.append(url)

    def menu_ready() -> bool:
        if page.is_closed():
            return False
        try:
            return page.evaluate(
                """
                () => {
                    const items = document.querySelectorAll("li[onclick*='showItemDetails']");
                    const controls = Array.from(document.querySelectorAll('a, button, span, div, input[type=button], input[type=submit]'));
                    const pickupSelected = controls.some(el => (el.innerText || el.value || '').trim() === 'Afhentning'
                        && el.classList && el.classList.contains('orderTypeBtnSelected'));
                    const pickupAvailable = controls.some(el => (el.innerText || el.value || '').trim() === 'Afhentning');
                    return items.length > 0
                        && typeof window.showItemDetails === 'function'
                        && (pickupSelected || pickupAvailable);
                }
                """
            )
        except Exception:
            return False

    for url in candidates:
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        dismiss_cookie_banners(page)
        if not wait_for_real_site(page):
            handle_verification()
        dismiss_cookie_banners(page)

        for _ in range(3):
            try:
                page.wait_for_load_state("networkidle", timeout=10000)
            except Exception:
                pass

            dismiss_cookie_banners(page)

            if menu_ready():
                return

            if "/menukort" not in page.url.rstrip("/"):
                page.goto(menu_url, wait_until="domcontentloaded", timeout=60000)
                dismiss_cookie_banners(page)
                if not wait_for_real_site(page, timeout_ms=30000):
                    handle_verification()
                dismiss_cookie_banners(page)
            else:
                time.sleep(2)
                dismiss_cookie_banners(page)

            if menu_ready():
                return

    raise RuntimeError(
        "Configured pizza URL did not open the expected menu page. "
        f"Opened: {page.url}"
    )


# ---------------------------------------------------------------------------
# Main ordering flow
# ---------------------------------------------------------------------------


def place_orders(orders: list[dict], pizza_url: str,
                 email: str | None = None, password: str | None = None) -> int:
    """Add every order to the cart, then wait for the user to check out.

    Returns the number of orders that could NOT be added (0 = all good).
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=False,
            args=[
                "--disable-blink-features=AutomationControlled",
            ],
        )
        context = browser.new_context(
            viewport={"width": 1440, "height": 960},
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
            ),
            locale="da-DK",
        )
        page = context.new_page()
        page.add_init_script(
            """
            Object.defineProperty(navigator, 'webdriver', {
                get: () => undefined,
            });
            """
        )

        # Login first if credentials are provided
        if email and password:
            login(page, email, password)

        open_working_menu_page(page, pizza_url)

        # 1. Dismiss cookie consent if present
        cookie_dismissals = dismiss_cookie_banners(page)
        if cookie_dismissals:
            print(f"✓ Dismissed cookie banner {cookie_dismissals} time(s)")

        wait_for_menu_ready(page)

        # 1.5. Kill jQuery animations early — this makes the colorbox close
        # animation instant when we click "Afhentning" below.  We must also
        # re-apply this AFTER choose_pickup because clicking Afhentning resets
        # the page's JavaScript context (losing $.fx.off and our overrides).
        page.evaluate("$.fx.off = true;")

        # 2. Dismiss the "Udbringning eller hent selv?" chooser — choose Afhentning
        choose_pickup(page)
        cookie_dismissals = dismiss_cookie_banners(page)
        if cookie_dismissals:
            print(f"✓ Dismissed cookie banner {cookie_dismissals} time(s) after pickup selection")
        else:
            print("COOKIE DEBUG no explicit accept-all cookie button found after pickup selection")
        wait_for_menu_ready(page)
        print("✓ Selected 'Afhentning' (pickup)\n")

        # Re-apply $.fx.off and showItemToppings override — the choose_pickup
        # click resets the page's JavaScript context, so we must re-install.
        page.evaluate("""
            () => {
                $.fx.off = true;
                window._toppingXHR = null;
                window._toppingsDone = false;
                window.showItemToppings = function(proId, childProductId) {
                    if (window._toppingXHR) {
                        window._toppingXHR.abort();
                        window._toppingXHR = null;
                    }
                    window._toppingsDone = false;
                    const loader = '<div class="popupshow" style="margin:0 auto;text-align:center">'
                                 + '<img src="assets/images/loader/loader-2_food.gif" '
                                 + 'style="margin:0;height:200px"/></div>';
                    jQuery('#divToppings').html(loader);
                    colorboxResize(true);
                    window._toppingXHR = jQuery.post(
                        'view/combined-theme-1/includes/ajax/load_toppings.php',
                        { proId: proId, childProductId: childProductId },
                        function(data) {
                            window._toppingXHR = null;
                            window._toppingsDone = true;
                            jQuery('#divToppings').html(data);
                            colorboxResize(true);
                            calculateRuntimePrice();
                        }
                    ).fail(function() {
                        window._toppingXHR = null;
                        window._toppingsDone = true;
                    });
                };
            }
        """)

        # 3. Load the spreadsheet Menu sheet (authoritative item list)
        try:
            ss_menu = load_spreadsheet_menu()
            print(f"✓ Spreadsheet Menu loaded: {len(ss_menu)} items\n")
        except Exception as e:
            print(f"⚠ Could not load spreadsheet Menu: {e}")
            ss_menu = {}

        # 4. Scrape the website menu
        menu, item_id_index, name_index = scrape_menu(page)
        print(f"✓ Website menu scraped: {len(menu)} entries "
              f"(+ {len(item_id_index)} by item_id, "
              f"{len(name_index)} by name)\n")

        # 5. Process each order
        added: list[dict] = []      # orders that made it into the cart
        problems: list[dict] = []   # orders that did NOT make it into the cart
        warnings: list[str] = []    # modifications that could not be applied

        # Case-insensitive index over the spreadsheet Menu keys ("75a" → "75A")
        ss_by_key = {normalize_menu_key(k): v for k, v in ss_menu.items()}

        for idx, order in enumerate(orders, 1):
            navn   = order.get("Navn", "?")
            nr     = order.get("Nr", "")
            mods   = order.get("Tilbehør") or ""
            price  = order.get("Pris (tekst)", "")

            def skip(reason: str) -> None:
                print(f"    ✗ {reason} — skipping\n")
                problems.append({"navn": navn, "nr": nr, "reason": reason})

            print(f"[{idx}/{len(orders)}] {navn}: {nr}  {price}")
            if mods:
                print(f"    modifications: {mods}")

            # --- Resolve the item ----------------------------------------
            entry, select_prefix, reason = resolve_order_target(
                order, menu, item_id_index, name_index, ss_by_key
            )
            if entry is None:
                skip(reason or "item not found in menu")
                continue

            item_id = entry["item_id"]

            # --- Open item detail modal ------------------------------------
            item_start = time.monotonic()
            try:
                # Clear #product_id first so wait_for_function below cannot resolve
                # with stale content left over from the previous modal (same item_id
                # would otherwise match immediately before show_item_details.php responds).
                page.evaluate(
                    """
                    () => {
                        const el = document.querySelector('#product_id');
                        if (el) el.value = '';
                    }
                    """
                )
                page.click(f"li[onclick='showItemDetails({item_id})']", timeout=5000)
                # Now wait for show_item_details.php to respond and populate fresh content.
                page.wait_for_function(
                    f"() => document.querySelector('#product_id')?.value === '{item_id}'",
                    timeout=10000
                )

                # --- Select variant (size) ------------------------------------
                select_variant(page, select_prefix)

                # --- Tick modification checkboxes ----------------------------
                unmatched = apply_modifications(page, mods)

                # --- Add to cart ---------------------------------------------
                cart = add_to_cart(page)
                elapsed = time.monotonic() - item_start
                cart_note = ""
                if cart is not None:
                    cart_note = f" — cart now {cart['units']} item(s), {cart['total']}"
                print(f"    ✓ Added to cart ({elapsed:.1f}s){cart_note}\n")
                if unmatched:
                    warnings.append(
                        f"{navn}: no topping found for "
                        f"{', '.join(repr(m) for m in unmatched)} ({nr})"
                    )
                added.append({"navn": navn, "nr": nr})
            except Exception as e:
                elapsed = time.monotonic() - item_start
                print(f"    ✗ FAILED after {elapsed:.1f}s: {e}")
                problems.append({"navn": navn, "nr": nr, "reason": str(e)})
                # Force-close any open colorbox overlay so subsequent items can proceed
                page.evaluate("""
                    () => {
                        try { if (typeof $ !== 'undefined' && $.colorbox) $.colorbox.close(); } catch(e) {}
                        const el = document.querySelector('#cboxOverlay');
                        if (el) el.style.display = 'none';
                        const cb = document.querySelector('#colorbox');
                        if (cb) cb.style.display = 'none';
                    }
                """)
                continue

        # --- Summary -----------------------------------------------------
        cart = read_cart(page)
        print("=" * 60)
        if problems:
            print(f"⚠ {len(added)} of {len(orders)} orders were added to the cart — "
                  f"{len(problems)} NOT added:")
            for problem in problems:
                print(f"    ✗ {problem['navn']}: {problem['nr']} — {problem['reason']}")
            print("  Add the missing item(s) manually in the browser.")
        else:
            print(f"✓ All {len(orders)} orders added to cart.")
        if cart is not None:
            print(f"  Cart holds {cart['units']} item(s) — {cart['total']}")
        if warnings:
            print("  Warnings:")
            for w in warnings:
                print(f"    ⚠ {w}")
        print("  The browser is open — complete and submit the order.")
        print("  Press Enter here when done to close the browser.")
        print("=" * 60)
        try:
            input()
        except EOFError:
            print("No interactive stdin available; closing browser.")
        context.close()
        browser.close()

    # Number of orders that never made it into the cart
    return len(problems)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Place pizza orders on skalborgpizza.dk"
    )
    parser.add_argument("--pizza-url", "-p", default="https://skalborgpizza.dk/", help="Pizza place URL (default: https://skalborgpizza.dk/)")
    parser.add_argument("--sheet-url", "-s", help="Google Sheets URL (overrides .env)")
    parser.add_argument("--email", "-e", help="Login email (overrides PIZZA_EMAIL in .env)")
    parser.add_argument("--password", help="Login password (overrides PIZZA_PASSWORD in .env)")
    parser.add_argument("--quiet", "-q", action="store_true", help="Suppress order summary output")

    args = parser.parse_args()

    load_dotenv(find_dotenv(usecwd=True))
    pizza_url = args.pizza_url or os.getenv("PIZZA_PLACE")
    if not pizza_url:
        print("✗ PIZZA_PLACE not set in .env and --pizza-url not provided")
        sys.exit(1)

    email = args.email or os.getenv("PIZZA_EMAIL")
    password = args.password or os.getenv("PIZZA_PASSWORD")

    print("Fetching orders from Google Spreadsheet…")
    orders = extract_orders(url=args.sheet_url, output_format=None)  # silent, returns list
    if not orders:
        print("No orders found.")
        sys.exit(1)

    if not args.quiet:
        print(f"Found {len(orders)} orders:\n")
        for o in orders:
            mods = f"  [{o['Tilbehør']}]" if o.get("Tilbehør") else ""
            print(f"  {o['Navn']}: {o['Nr']}{mods}")
        print()

    missing = place_orders(orders, pizza_url, email=email, password=password)
    if missing:
        print(f"\n✗ {missing} of {len(orders)} order(s) were not added to the cart.")
        sys.exit(1)


if __name__ == "__main__":
    main()
