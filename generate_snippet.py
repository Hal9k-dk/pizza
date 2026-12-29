#!/usr/bin/env python3
"""Generate a browser-side JavaScript snippet that recreates the order in a cart.

Resolving the orders needs no browser: the menu page is server-rendered and the
item dialog is a plain AJAX endpoint, so this script reads both with HTTP
requests (see :mod:`pizza_site`).  The generated snippet then uses the pizza
site's own AJAX endpoints and runs in the user's browser, so no session cookie
needs to be transferred from the generator.
"""

import argparse
import json
import os
import string
import sys
from pathlib import Path
from string import Template

from dotenv import find_dotenv, load_dotenv

from extract_orders import extract_orders
from pizza_site import (
    ItemForm,
    PizzaSite,
    load_spreadsheet_menu,
    match_modifications,
    normalize_menu_key,
    parse_menu_html,
    pick_variant,
    resolve_order_target,
)

#: The <select> that picks the size / variant of an item.
VARIANT_FIELD = "spacial_itm"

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


_JS_IDENT_CHARS = set(string.ascii_letters + string.digits + "_$")


def _js_tokens(source: str) -> list[tuple[str, str]]:
    """Split ``source`` into ``(kind, text)`` tokens.

    ``kind`` is ``"code"``, ``"string"``, ``"comment"`` or ``"space"``.  String
    literals are kept verbatim so that minifying never touches their contents.
    """
    tokens: list[tuple[str, str]] = []
    buf: list[str] = []

    def flush_code() -> None:
        if buf:
            tokens.append(("code", "".join(buf)))
            buf.clear()

    i, n = 0, len(source)
    while i < n:
        ch = source[i]
        if ch in "'\"`":
            flush_code()
            j = i + 1
            while j < n:
                if source[j] == "\\":
                    j += 2
                    continue
                if source[j] == ch:
                    j += 1
                    break
                j += 1
            tokens.append(("string", source[i:j]))
            i = j
        elif source.startswith("//", i):
            flush_code()
            j = source.find("\n", i)
            j = n if j == -1 else j
            tokens.append(("comment", source[i:j]))
            i = j
        elif source.startswith("/*", i):
            flush_code()
            j = source.find("*/", i + 2)
            j = n if j == -1 else j + 2
            tokens.append(("comment", source[i:j]))
            i = j
        elif ch.isspace():
            flush_code()
            j = i
            while j < n and source[j].isspace():
                j += 1
            tokens.append(("space", source[i:j]))
            i = j
        else:
            buf.append(ch)
            i += 1
    flush_code()
    return tokens


def _js_needs_space(previous: str, following: str) -> bool:
    """Whether two JS tokens would merge if written without a space."""
    if not previous or not following:
        return False
    a, b = previous[-1], following[0]
    if a in _JS_IDENT_CHARS and b in _JS_IDENT_CHARS:
        return True
    # "+ +" / "- -" must not become "++" / "--"
    return a in "+-" and b == a


def _minify_js(source: str) -> str:
    """Strip comments and insignificant whitespace, yielding a single line."""
    tokens = [t for t in _js_tokens(source) if t[0] != "comment"]
    out: list[str] = []
    for index, (kind, text) in enumerate(tokens):
        if kind != "space":
            out.append(text)
            continue
        previous = out[-1] if out else ""
        following = next((t[1] for t in tokens[index + 1 :] if t[0] != "space"), "")
        if _js_needs_space(previous, following):
            out.append(" ")
    return "".join(out).strip()


#: Banners bracketing the snippet in the output.  They are JS comments, so a
#: copy-paste that includes them still runs in the DevTools console.
SNIPPET_BEGIN = "// ===== generate-snippet: BEGIN (paste into the DevTools console) ====="
SNIPPET_END = "// ===== generate-snippet: END ====="


def render_snippet(items: list[tuple[str, dict]], pretty: bool = False) -> str:
    """Render the browser-side snippet for ``(label, form_fields)`` pairs.

    The snippet is minified to a single line by default; pass ``pretty=True``
    for the readable version with an item comment per order.
    """
    if pretty:
        entries = ",\n".join(
            "    // "
            + _comment_safe(label)
            + "\n    "
            + json.dumps(fields, ensure_ascii=False)
            for label, fields in items
        )
        body = SNIPPET_TEMPLATE.substitute(entries=entries)
    else:
        entries = ",".join(
            json.dumps(fields, ensure_ascii=False, separators=(",", ":"))
            for _label, fields in items
        )
        body = _minify_js(SNIPPET_TEMPLATE.substitute(entries=entries))

    return f"{SNIPPET_BEGIN}\n{body}\n{SNIPPET_END}\n"


def _form_fields(
    form: ItemForm,
    variant_value: str | None,
    topping_fields: dict[str, str],
) -> dict[str, str]:
    """Build the fields the browser posts to ``process_cart.php``.

    Mirrors ``new FormData(document.querySelector('#formItmDetailPOPUP'))``:
    the form's controls in document order, with the toppings' checkboxes where
    the ``#divToppings`` block sits and only checked checkboxes included.
    """
    fields: dict[str, str] = {}

    for index, control in enumerate(form.controls):
        if index == form.toppings_at:
            fields.update(topping_fields)
        if control.kind == "select" and control.name == VARIANT_FIELD and variant_value:
            fields[control.name] = variant_value
        elif control.kind in ("checkbox", "radio"):
            if control.checked:
                fields[control.name] = control.value
        else:
            fields[control.name] = control.value

    if form.toppings_at >= len(form.controls):
        fields.update(topping_fields)

    return fields


def _resolve_item(
    site: PizzaSite,
    item_id: str,
    select_prefix: str | None,
    mods_text: str,
) -> tuple[dict[str, str], list[str], list[str]]:
    """Resolve one order row into ``process_cart.php`` fields.

    Returns ``(fields, warnings, unmatched_mods)``.  Raises when the item cannot
    be resolved.
    """
    warnings: list[str] = []
    form = site.item_form(item_id)

    select = next(
        (c for c in form.controls if c.kind == "select" and c.name == VARIANT_FIELD),
        None,
    )
    variant_value = None
    if select is not None and select.options:
        variant_value, label, fell_back = pick_variant(select.options, select_prefix)
        if fell_back:
            warnings.append(f"variant {select_prefix!r} not found; using {label!r}")

    toppings, limit = site.toppings(item_id, variant_value or "0")
    checkboxes = [c for c in toppings if c.kind in ("checkbox", "radio")]

    mods = [m.strip().lower() for m in mods_text.split(",") if m.strip()]
    matched, unmatched = match_modifications(checkboxes, mods)

    chosen = {name for _mod, _label, name in matched}
    topping_fields = {
        control.name: control.value
        for control in toppings
        if control.kind in ("checkbox", "radio") and control.name in chosen
    }
    # Non-checkbox controls in the toppings block are always submitted.
    topping_fields.update(
        {row.name: row.value for row in toppings if row.kind in ("field", "select")}
    )

    for _mod, mod_label, _name in matched:
        _log(f"    ✓ modification: {mod_label!r}")
    if limit is not None and len(chosen) > limit:
        warnings.append(f"{len(chosen)} toppings chosen but the site allows only {limit}")

    fields = _form_fields(form, variant_value, topping_fields)

    # Items without a size selector (e.g. burgers) simply have no spacial_itm.
    for required in ("product_id", "qty_txtbox"):
        if required not in fields:
            raise RuntimeError(f"item form is missing required field {required!r}")

    return fields, warnings, unmatched


def generate_snippet(
    orders: list[dict],
    pizza_url: str,
    email: str | None = None,
    password: str | None = None,
    sheet_url: str | None = None,
    pretty: bool = False,
) -> tuple[str, list[dict], list[str]]:
    """Resolve orders on the live menu and return a browser snippet.

    Returns ``(snippet, problems, warnings)``.  ``problems`` contains orders
    that could not be resolved; ``warnings`` contains modifications that had no
    matching topping checkbox.  The snippet is minified unless ``pretty`` is
    true.
    """
    manifest: list[tuple[str, dict]] = []
    problems: list[dict] = []
    warnings: list[str] = []

    site = PizzaSite(pizza_url)

    if email and password:
        _log("Logging in…")
        site.login(email, password)
        _log("✓ Logged in successfully")

    menu_html = site.menu_html()  # also selects pickup for the session

    try:
        ss_menu = load_spreadsheet_menu(sheet_url)
        _log(f"✓ Spreadsheet Menu loaded: {len(ss_menu)} items")
    except Exception as e:
        _log(f"⚠ Could not load spreadsheet Menu: {e}")
        ss_menu = {}

    menu, item_id_index, name_index = parse_menu_html(menu_html)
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

        try:
            fields, item_warnings, unmatched = _resolve_item(
                site, entry["item_id"], select_prefix, mods
            )
            manifest.append((label, fields))
            variant = f" spacial_itm={fields[VARIANT_FIELD]}" if VARIANT_FIELD in fields else ""
            _log(f"    ✓ captured form: product_id={fields['product_id']}{variant}")
            warnings.extend(f"{navn}: {warning} ({nr})" for warning in item_warnings)
            if unmatched:
                warnings.append(
                    f"{navn}: no topping found for "
                    f"{', '.join(repr(m) for m in unmatched)} ({nr})"
                )
        except Exception as e:
            _log(f"    ✗ FAILED: {e}")
            problems.append({"navn": navn, "nr": nr, "reason": str(e)})

    return render_snippet(manifest, pretty=pretty), problems, warnings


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
        "--pretty",
        action="store_true",
        help="Emit the readable, indented snippet (with one comment per order) "
        "instead of the minified single line",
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
        sheet_url=args.sheet_url,
        pretty=args.pretty,
    )

    if args.output:
        Path(args.output).write_text(snippet, encoding="utf-8")
        print(f"✓ Snippet written to {args.output}", file=sys.stderr)
    else:
        print()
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
