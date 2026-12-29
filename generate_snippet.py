#!/usr/bin/env python3
"""Generate a browser-side JavaScript snippet that recreates the order in a cart.

The generated snippet uses the pizza site's own AJAX endpoints and runs in the
user's browser, so no session cookie needs to be transferred from the headless
generator browser.
"""

import argparse
import json
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path
from string import Template

from dotenv import find_dotenv, load_dotenv
from playwright.sync_api import Page, sync_playwright

from extract_orders import extract_orders
from place_orders import (
    apply_modifications,
    choose_pickup,
    dismiss_cookie_banners,
    load_spreadsheet_menu,
    login,
    normalize_menu_key,
    open_working_menu_page,
    resolve_order_target,
    scrape_menu,
    select_variant,
    wait_for_menu_ready,
)

ITEM_FORM_JS = """
() => {
    const form = document.querySelector('#formItmDetailPOPUP');
    if (!form) return null;
    const data = {};
    for (const [key, value] of new FormData(form).entries()) {
        data[key] = String(value);
    }
    return data;
}
"""

CLOSE_MODAL_JS = """
() => {
    try {
        if (typeof colorBoxClose === 'function') {
            colorBoxClose();
            return;
        }
    } catch (e) {}
    try {
        if (typeof $ !== 'undefined' && $.colorbox) $.colorbox.close();
    } catch (e) {}
}
"""

TOPPINGS_OVERRIDE_JS = """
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
"""

SNIPPET_TEMPLATE = Template("""(async () => {
  const ajax = location.origin + '/view/combined-theme-1/includes/ajax/';
  const post = (endpoint, data) => fetch(ajax + endpoint, {
    method: 'POST',
    credentials: 'same-origin',
    headers: {'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8'},
    body: new URLSearchParams(data).toString()
  });

  const items = [
$entries
  ];

  let r = await post('isCartItemsValidForOrderType.php', {order_type: '2'});
  if ((await r.text()).trim() !== 'TRUE') throw new Error('Could not select pickup');

  r = await fetch(location.origin + '/assets/js/order-type-set.php?setOrderType=2', {
    credentials: 'same-origin'
  });
  if (!r.ok) throw new Error('Could not set pickup order type: ' + r.status);

  for (const item of items) {
    r = await post('process_cart.php', item);
    if (!r.ok) throw new Error('process_cart failed: ' + r.status);
  }

  location.reload();
})();""")


def _log(message: str) -> None:
    print(message, file=sys.stderr)


def _comment_safe(text: str) -> str:
    return " ".join(text.split())


def render_snippet(items: list[tuple[str, dict]]) -> str:
    """Render the browser-side snippet for ``(label, form_fields)`` pairs."""
    entries = ",\n".join(
        "    // "
        + _comment_safe(label)
        + "\n    "
        + json.dumps(fields, ensure_ascii=False)
        for label, fields in items
    )
    return SNIPPET_TEMPLATE.substitute(entries=entries) + "\n"


def _close_item_modal(page: Page) -> None:
    page.evaluate(CLOSE_MODAL_JS)
    try:
        page.wait_for_selector("#cboxOverlay", state="hidden", timeout=3000)
    except Exception:
        pass


def _open_item_form(page: Page, item_id: str) -> None:
    page.evaluate(
        """
        () => {
            const el = document.querySelector('#product_id');
            if (el) el.value = '';
        }
        """
    )
    page.click(f"li[onclick='showItemDetails({item_id})']", timeout=5000)
    page.wait_for_function(
        f"() => document.querySelector('#product_id')?.value === '{item_id}'",
        timeout=10000,
    )


def generate_snippet(
    orders: list[dict],
    pizza_url: str,
    email: str | None = None,
    password: str | None = None,
    headless: bool = True,
    sheet_url: str | None = None,
) -> tuple[str, list[dict], list[str]]:
    """Resolve orders on the live menu and return a browser snippet.

    Returns ``(snippet, problems, warnings)``.  ``problems`` contains orders
    that could not be resolved; ``warnings`` contains modifications that had no
    matching topping checkbox.
    """
    manifest: list[tuple[str, dict]] = []
    problems: list[dict] = []
    warnings: list[str] = []

    # Reuse the shared browser helpers, which are written for an interactive
    # CLI and print progress to stdout.  Keep stdout clean for the snippet.
    with redirect_stdout(sys.stderr):
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=headless,
                args=["--disable-blink-features=AutomationControlled"],
            )
            context = browser.new_context(
                viewport={"width": 1440, "height": 960},
                user_agent=(
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
                ),
                locale="da-DK",
            )
            try:
                page = context.new_page()
                page.add_init_script(
                    """
                    Object.defineProperty(navigator, 'webdriver', {
                        get: () => undefined,
                    });
                    """
                )

                if email and password:
                    login(page, email, password)

                open_working_menu_page(page, pizza_url, allow_manual=False)
                dismiss_cookie_banners(page)
                wait_for_menu_ready(page)
                page.evaluate("$.fx.off = true;")
                choose_pickup(page)
                dismiss_cookie_banners(page)
                wait_for_menu_ready(page)
                page.evaluate(TOPPINGS_OVERRIDE_JS)

                try:
                    ss_menu = load_spreadsheet_menu(sheet_url)
                    _log(f"✓ Spreadsheet Menu loaded: {len(ss_menu)} items")
                except Exception as e:
                    _log(f"⚠ Could not load spreadsheet Menu: {e}")
                    ss_menu = {}

                menu, item_id_index, name_index = scrape_menu(page)
                _log(
                    f"✓ Website menu scraped: {len(menu)} entries "
                    f"(+ {len(item_id_index)} by item_id, "
                    f"{len(name_index)} by name)"
                )

                ss_by_key = {normalize_menu_key(k): v for k, v in ss_menu.items()}

                for idx, order in enumerate(orders, 1):
                    navn = order.get("Navn", "?")
                    nr = order.get("Nr", "")
                    mods = order.get("Tilbehør") or ""
                    label = f"{navn}: {nr}" + (f" [{mods}]" if mods else "")
                    _log(f"[{idx}/{len(orders)}] {label}")

                    entry, select_prefix, reason = resolve_order_target(
                        order, menu, item_id_index, name_index, ss_by_key
                    )
                    if entry is None:
                        reason = reason or "item not found in menu"
                        _log(f"    ✗ {reason}")
                        problems.append({"navn": navn, "nr": nr, "reason": reason})
                        continue

                    item_id = entry["item_id"]
                    try:
                        _open_item_form(page, item_id)
                        select_variant(page, select_prefix)
                        unmatched = apply_modifications(page, mods)

                        fields = page.evaluate(ITEM_FORM_JS)
                        if not fields:
                            raise RuntimeError("item form did not contain any fields")
                        for required in ("product_id", "spacial_itm", "qty_txtbox"):
                            if required not in fields:
                                raise RuntimeError(
                                    f"item form is missing required field {required!r}"
                                )

                        manifest.append((label, fields))
                        _log(
                            "    ✓ captured form: "
                            f"product_id={fields['product_id']} "
                            f"spacial_itm={fields['spacial_itm']}"
                        )
                        if unmatched:
                            warnings.append(
                                f"{navn}: no topping found for "
                                f"{', '.join(repr(m) for m in unmatched)} ({nr})"
                            )
                    except Exception as e:
                        _log(f"    ✗ FAILED: {e}")
                        problems.append({"navn": navn, "nr": nr, "reason": str(e)})
                    finally:
                        _close_item_modal(page)
            finally:
                context.close()
                browser.close()

    return render_snippet(manifest), problems, warnings


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generate JavaScript that recreates the spreadsheet order in a browser cart"
    )
    parser.add_argument(
        "--pizza-url",
        "-p",
        help="Pizza place URL (default: PIZZA_PLACE or https://skalborgpizza.dk/)",
    )
    parser.add_argument("--sheet-url", "-s", help="Google Sheets URL (overrides .env)")
    parser.add_argument("--email", "-e", help="Login email (overrides PIZZA_EMAIL in .env)")
    parser.add_argument("--password", help="Login password (overrides PIZZA_PASSWORD in .env)")
    parser.add_argument(
        "--output",
        "-o",
        help="Write snippet to this file instead of stdout",
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="Show the browser window while resolving items",
    )

    args = parser.parse_args()

    load_dotenv(find_dotenv(usecwd=True))
    pizza_url = args.pizza_url or os.getenv("PIZZA_PLACE") or "https://skalborgpizza.dk/"

    email = args.email or os.getenv("PIZZA_EMAIL")
    password = args.password or os.getenv("PIZZA_PASSWORD")

    print("Fetching orders from Google Spreadsheet…", file=sys.stderr)
    orders = extract_orders(url=args.sheet_url, output_format=None)
    if not orders:
        print("No orders found.", file=sys.stderr)
        sys.exit(1)

    print(f"Found {len(orders)} orders:", file=sys.stderr)
    for order in orders:
        mods = f"  [{order['Tilbehør']}]" if order.get("Tilbehør") else ""
        print(f"  {order['Navn']}: {order['Nr']}{mods}", file=sys.stderr)
    print(file=sys.stderr)

    snippet, problems, warnings = generate_snippet(
        orders,
        pizza_url,
        email=email,
        password=password,
        headless=not args.headed,
        sheet_url=args.sheet_url,
    )

    if args.output:
        Path(args.output).write_text(snippet, encoding="utf-8")
        print(f"✓ Snippet written to {args.output}", file=sys.stderr)
    else:
        print(snippet, end="")

    if problems:
        print(f"⚠ {len(problems)} of {len(orders)} order(s) were not resolved:", file=sys.stderr)
        for problem in problems:
            print(
                f"    ✗ {problem['navn']}: {problem['nr']} — {problem['reason']}",
                file=sys.stderr,
            )
    else:
        print(f"✓ All {len(orders)} orders resolved.", file=sys.stderr)

    if warnings:
        print("Warnings:", file=sys.stderr)
        for warning in warnings:
            print(f"    ⚠ {warning}", file=sys.stderr)

    if problems:
        sys.exit(1)


if __name__ == "__main__":
    main()
