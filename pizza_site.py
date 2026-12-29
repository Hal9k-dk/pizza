#!/usr/bin/env python3
"""
Pure-Python model of the skalborgpizza.dk ordering site.

No browser is needed for any of the logic here:

* the menu page is server-rendered HTML,
* the item dialog is fetched from ``show_item_details.php`` (returns a form),
* the toppings list is fetched from ``load_toppings.php`` (returns checkboxes),
* adding an item is a POST of that form to ``process_cart.php``.

:class:`PizzaSite` talks to those endpoints with plain HTTP while the helper
functions parse the HTML fragments into the same shapes that the Playwright
code in :mod:`place_orders` sees in the DOM.  Both programs share the matching
rules below so they can never drift apart.
"""

import csv
import os
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from io import StringIO
from urllib.parse import urlsplit, urlunsplit

import requests
from dotenv import find_dotenv, load_dotenv

# ---------------------------------------------------------------------------
# Minimal HTML tree (stdlib only)
# ---------------------------------------------------------------------------

_VOID_TAGS = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}


@dataclass
class _Node:
    """A tiny DOM node: tag, attributes and children (nodes or strings)."""

    tag: str
    attrs: dict = field(default_factory=dict)
    parent: "_Node | None" = None
    children: list = field(default_factory=list)

    def iter(self):
        """Yield every descendant node in document order."""
        for child in self.children:
            if isinstance(child, _Node):
                yield child
                yield from child.iter()

    def text(self) -> str:
        return "".join(
            child if isinstance(child, str) else child.text() for child in self.children
        )

    def classes(self) -> list[str]:
        return (self.attrs.get("class") or "").split()

    def find_all(self, tag=None, class_=None, **attrs):
        for node in self.iter():
            if tag is not None and node.tag != tag:
                continue
            if class_ is not None and class_ not in node.classes():
                continue
            if any(node.attrs.get(k.replace("_", "-")) != v for k, v in attrs.items()):
                continue
            yield node

    def find(self, tag=None, class_=None, **attrs):
        return next(self.find_all(tag, class_, **attrs), None)


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("#root")
        self._stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, dict(attrs), self._stack[-1])
        self._stack[-1].children.append(node)
        if tag not in _VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self._stack[-1].children.append(_Node(tag, dict(attrs), self._stack[-1]))

    def handle_endtag(self, tag):
        # Tolerate the site's sloppy nesting: close the nearest matching tag
        # and ignore end tags that were never opened.
        for i in range(len(self._stack) - 1, 0, -1):
            if self._stack[i].tag == tag:
                del self._stack[i:]
                return

    def handle_data(self, data):
        self._stack[-1].children.append(data)


def parse_html(html: str) -> _Node:
    """Parse ``html`` into a :class:`_Node` tree (comments are dropped)."""
    builder = _TreeBuilder()
    builder.feed(html)
    builder.close()
    return builder.root


def clean_text(text: str) -> str:
    """Collapse whitespace (including ``&nbsp;``) and strip."""
    return " ".join(text.split())


# ---------------------------------------------------------------------------
# Menu lookup (spreadsheet Menu sheet + website menu)
# ---------------------------------------------------------------------------

_MENU_KEY_RE = re.compile(r"^(\d+)([A-Za-z]?)$")


def normalize_menu_key(key: str) -> str:
    """Canonicalise a menu number so lookups are case-insensitive.

    The website mixes cases for suffix letters (it lists ``"75a. Durum Kebab
    Kylling & Bacon"`` while the spreadsheet says ``75A``), so compare
    ``"75a"`` and ``"75A"`` as the same key.
    """
    key = key.strip()
    m = _MENU_KEY_RE.match(key)
    if m:
        return m.group(1) + m.group(2).upper()
    return key


def normalize_item_name(name: str) -> str:
    """Strip number prefix, punctuation, and whitespace for fuzzy matching."""
    name = re.sub(r"^\d+[A-Za-z]?\.\s*", "", name)  # "71. Durum Kebab" → "Durum Kebab"
    name = re.sub(r"\s*[-–]\s*Nyhed!?$", "", name, flags=re.IGNORECASE)  # drop " - Nyhed!"
    name = re.sub(r"[()]", "", name)  # "Chili Burger (Hot)" → "Chili Burger Hot"
    name = re.sub(r"\s+", " ", name).strip().lower()
    return name


def build_menu_index(entries) -> tuple[dict, dict, dict]:
    """Index website menu ``entries`` into the lookup maps used everywhere.

    ``entries`` is an iterable of ``{"item_id", "full_name", "description"}``
    dicts in page order.  Returns ``(menu, item_id_index, name_index)`` as
    documented in :func:`place_orders.scrape_menu`.
    """
    menu: dict[str, dict] = {}
    item_id_index: dict[str, dict] = {}
    name_index: dict[str, list[dict]] = {}

    for item in entries:
        item_id = item["item_id"]
        full_name = item["full_name"]
        entry = {"item_id": item_id, "select_prefix": None, "name": full_name}

        # Always index by the raw item_id as a fallback — this handles
        # spreadsheets that use the internal item_id (e.g. "86") instead
        # of the menu number (e.g. "76").  Kept in a separate dict to
        # avoid collisions with menu numbers (e.g. item_id=4 is "Cocio"
        # while menu number "4" is "Capricciosa").
        item_id_index[item_id] = entry

        # --- numbered items: "3. Pepperoni", "12A. Freyas Pizza", …
        # Also match lowercase suffixes like "75a."
        nm = re.match(r"^(\d+[A-Za-z]?)\.\s+", full_name)
        if nm:
            # Canonicalise the key so "75a" and "75A" resolve to the same item
            menu[normalize_menu_key(nm.group(1))] = entry
        else:
            # --- named items without a number prefix (Børnepizza X, Pommes Frites, …)
            menu[full_name] = entry

        # --- name-based index for cross-referencing with the spreadsheet ---
        name_index.setdefault(normalize_item_name(full_name), []).append(entry)

        # Check description for numbered variants like "Valg: 131. Lille, 132. Stor"
        for vm in re.finditer(r"(\d+)\.\s+(\S+)", item.get("description") or ""):
            variant_num = vm.group(1)
            menu[normalize_menu_key(variant_num)] = {
                "item_id": item_id,
                "select_prefix": variant_num,  # match option text that starts with this
                "name": full_name,
            }

    return menu, item_id_index, name_index


def parse_menu_html(html: str) -> tuple[dict, dict, dict]:
    """Scrape the server-rendered menu page into ``(menu, item_id_index, name_index)``.

    Mirrors :func:`place_orders.scrape_menu`, which reads the same elements from
    the live DOM.
    """
    entries = []
    for li in parse_html(html).find_all("li"):
        onclick = li.attrs.get("onclick") or ""
        if "showItemDetails" not in onclick:
            continue
        m = re.search(r"showItemDetails\((\d+)\)", onclick)
        if not m:
            continue
        names = [clean_text(el.text()) for el in li.find_all(class_="itemname")]
        names = [name for name in names if name]
        if not names:
            continue
        desc_el = li.find(class_="itemdescription")
        entries.append(
            {
                "item_id": m.group(1),
                "full_name": names[-1],  # last .itemname is the actual pizza name
                "description": desc_el.text() if desc_el is not None else "",
            }
        )

    return build_menu_index(entries)


def normalize_menu_url(pizza_url: str) -> str:
    """
    Turn the configured pizza URL into the actual menu page URL.

    Users tend to paste either the site root, the real menu URL, or some other
    ordering/landing page path copied from the browser. The automation only
    works on the legacy menu page, so normalize everything to /menukort at the
    site root.
    """
    parsed = urlsplit(pizza_url.strip())
    base_path = parsed.path.rstrip("/")

    if base_path.endswith("/menukort"):
        menu_path = base_path
    else:
        menu_path = "/menukort"

    return urlunsplit((parsed.scheme, parsed.netloc, menu_path, "", ""))


def _discover_sheet_gid(sheet_url: str, sheet_name: str) -> str | None:
    """Resolve a Google Sheets tab name to its gid.

    The gid is not available via the public CSV export, but it is embedded in
    the editor page's bootstrap JSON.  This parser looks for the
    ``[n,0,"<gid>",[{"1":[[0,0,"<name>"]]`` sequence that Google Sheets emits
    for each worksheet.

    Returns ``None`` if the sheet cannot be found (e.g. the spreadsheet is
    private or the tab was renamed).
    """
    sheet_id = sheet_url.split("/d/")[1].split("/")[0]
    try:
        resp = requests.get(
            f"https://docs.google.com/spreadsheets/d/{sheet_id}/",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=15,
        )
        resp.raise_for_status()
    except Exception:
        return None

    # The tab name and gid appear adjacent in the bootstrap data, with the
    # JSON quotes backslash-escaped in the HTML source.
    pattern = re.compile(
        r'\[\d+,0,\\"(\d+)\\",\[\{\\"1\\":\[\[0,0,\\"' + re.escape(sheet_name) + r'\\"\]'
    )
    match = pattern.search(resp.text)
    return match.group(1) if match else None


def load_spreadsheet_menu(sheet_url: str | None = None) -> dict[str, dict]:
    """Load the "Menu" sheet from the order spreadsheet.

    Returns a dict keyed by the identifier used in the Bestilling sheet's
    "Nr" column (just the number / code before the first `` - ``):

        {
          "86": {"name": "Kebab Sandwich", "fuldkorn_flag": False, "price": "70",
                 "price_fuldkorn": "75"},
          "71": {"name": "Durum Kebab",    "fuldkorn_flag": False, "price": "70"},
          ...
        }
    """
    # Derive the spreadsheet ID from the ORDER_SHEET_URL.
    if sheet_url is None:
        load_dotenv(find_dotenv(usecwd=True))
        sheet_url = os.getenv("ORDER_SHEET_URL", "")
    sheet_id = sheet_url.split("/d/")[1].split("/")[0]

    gid = os.getenv("MENU_SHEET_GID") or _discover_sheet_gid(sheet_url, "Menu")
    if not gid:
        raise RuntimeError(
            "Could not determine the gid of the 'Menu' sheet. "
            "Set MENU_SHEET_GID in .env or make sure the spreadsheet is public."
        )

    csv_url = (
        f"https://docs.google.com/spreadsheets/d/{sheet_id}/export"
        f"?format=csv&gid={gid}"
    )

    resp = requests.get(csv_url, timeout=15)
    resp.raise_for_status()
    csv_text = resp.content.decode("utf-8")

    menu: dict[str, dict] = {}
    reader = csv.reader(StringIO(csv_text))
    rows = list(reader)

    for row in rows:
        if not row or len(row) < 5:
            continue
        nr = row[0].strip()
        name = row[1].strip() if len(row) > 1 else ""
        fuldkorn_raw = row[2].strip() if len(row) > 2 else ""
        # Col D is the display name, col E is the price
        price = row[4].strip() if len(row) > 4 else ""

        if not nr or not name:
            continue
        # Skip the "0 / zero" placeholder row
        if nr in ("0", "zero"):
            continue
        # Skip rows that look like variant lines (e.g. "129 (10 stk)")
        if "(" in nr and nr[0].isdigit():
            continue

        fuldkorn_flag = fuldkorn_raw.upper() == "TRUE"
        entry = {"name": name, "fuldkorn_flag": fuldkorn_flag, "price": price}

        if nr not in menu:
            # First entry for this key (always the non-Fuldkorn variant)
            menu[nr] = entry
        elif fuldkorn_flag and not menu[nr].get("fuldkorn_flag"):
            # If the first entry wasn't Fuldkorn, store the Fuldkorn price
            menu[nr]["price_fuldkorn"] = price

    return menu


def resolve_order_target(
    order: dict,
    menu: dict,
    item_id_index: dict,
    name_index: dict,
    ss_by_key: dict,
) -> tuple[dict | None, str | None, str | None]:
    """Resolve an order row to a website menu entry and variant selector.

    Returns ``(entry, select_prefix, reason)``.  When ``entry`` is ``None``,
    ``reason`` explains why the order could not be resolved.

    ``Nr`` formats handled:

    * ``"9 - Rose"`` / ``"12A - Freyas Pizza"`` /
      ``"Børnepizza 5 - Børnepizza 5"`` / ``"132 - Pommes Frites Stor"``
    * ``"71 - Durum Kebab - Fuldkorn"`` (third segment overrides variant)
    """
    nr = order.get("Nr", "")
    nr_parts = nr.split(" - ")
    key = nr_parts[0].strip()
    menu_key = normalize_menu_key(key)
    nr_variant = nr_parts[2].strip() if len(nr_parts) > 2 else None
    order_name = nr_parts[1].strip() if len(nr_parts) > 1 else ""

    entry = None

    # Website items whose name matches the name written in the order
    order_name_matches = (
        name_index.get(normalize_item_name(order_name), []) if order_name else []
    )

    # Does the spreadsheet Menu know about this key?
    ss_item = ss_by_key.get(menu_key)

    if ss_item is not None:
        # --- Spreadsheet-driven lookup: find the website item by
        #     matching the canonical name from the Menu sheet ---
        ss_name_norm = normalize_item_name(ss_item["name"])
        name_matches = name_index.get(ss_name_norm, [])
        if len(name_matches) == 1:
            entry = name_matches[0]
        elif len(name_matches) > 1:
            # Multiple matches — prefer the one whose menu number
            # matches the spreadsheet key.
            for candidate in name_matches:
                if menu.get(menu_key) is candidate:
                    entry = candidate
                    break
            if entry is None:
                entry = name_matches[0]

        # Fallback: if name matching didn't work, try direct menu lookup
        # (handles variant numbers like "131" and spelling mismatches like
        # "Nansy" vs "Nancy" on the website).  Deliberately NOT using
        # item_id_index here — that would create false positives.
        if entry is None:
            entry = menu.get(menu_key)
    else:
        # --- Website-driven lookup (key not in spreadsheet Menu) ---
        entry = menu.get(menu_key)
        if entry is None and len(order_name_matches) == 1:
            entry = order_name_matches[0]
        if entry is None:
            # Fall back to raw website item_id (some spreadsheets use the
            # internal site ID instead of the menu number).
            entry = item_id_index.get(key)

    if entry is None:
        if ss_item is not None:
            return (
                None,
                None,
                f"'{ss_item['name']}' (key {key!r}) is in the spreadsheet "
                f"Menu but NOT on the website",
            )
        if len(order_name_matches) > 1:
            candidates = ", ".join(e["name"] for e in order_name_matches)
            return (
                None,
                None,
                f"{key!r} ({order_name!r}) is ambiguous on the website: "
                f"{candidates}",
            )
        return None, None, f"item {key!r} not found in menu"

    select_prefix = nr_variant
    if select_prefix is None and ss_item is not None:
        if ss_item.get("fuldkorn_flag"):
            select_prefix = "Fuldkorn"
    if select_prefix is None:
        select_prefix = entry["select_prefix"]

    return entry, select_prefix, None


# ---------------------------------------------------------------------------
# Item dialog / toppings fragments
# ---------------------------------------------------------------------------


@dataclass
class Control:
    """A form control as the browser would submit it.

    ``kind`` is ``"field"`` (hidden input / text input / textarea),
    ``"select"``, ``"checkbox"`` or ``"radio"``.
    """

    kind: str
    name: str
    value: str
    label: str = ""
    options: list[tuple[str, str]] = field(default_factory=list)
    checked: bool = False


@dataclass
class ItemForm:
    """Controls of an item dialog plus where the toppings block sits."""

    controls: list[Control]
    toppings_at: int


def _control_from_node(node: _Node) -> Control | None:
    if "disabled" in node.attrs:
        return None
    name = node.attrs.get("name")
    if not name:
        return None

    if node.tag == "input":
        input_type = (node.attrs.get("type") or "text").strip().lower()
        if input_type in {"button", "submit", "reset", "image", "file"}:
            return None
        if input_type in {"checkbox", "radio"}:
            return Control(
                kind=input_type,
                name=name,
                value=node.attrs.get("value", "on"),
                label=_control_label(node),
                checked="checked" in node.attrs,
            )
        return Control(kind="field", name=name, value=node.attrs.get("value", ""))

    if node.tag == "textarea":
        return Control(kind="field", name=name, value=node.text())

    if node.tag == "select":
        option_nodes = list(node.find_all("option"))
        options = [
            (opt.attrs.get("value", clean_text(opt.text())), clean_text(opt.text()))
            for opt in option_nodes
        ]
        if not options:
            return None
        # A dropdown without an explicit selection submits its first option.
        selected = next((opt for opt in option_nodes if "selected" in opt.attrs), None)
        value = selected.attrs.get("value", "") if selected is not None else options[0][0]
        return Control(kind="select", name=name, value=value, options=options)

    return None


def _control_label(node: _Node) -> str:
    """Return the ``.poptext`` of the checkbox's enclosing ``<label>``."""
    label = node.parent
    while label is not None and label.tag != "label":
        label = label.parent
    if label is None:
        return ""
    text_el = label.find(class_="poptext")
    return clean_text(text_el.text()) if text_el is not None else ""


def parse_controls(root: _Node) -> list[Control]:
    """Extract form controls from ``root`` in document order."""
    controls = []
    for node in root.iter():
        control = _control_from_node(node)
        if control is not None:
            controls.append(control)
    return controls


def parse_item_form(html: str) -> ItemForm:
    """Parse the ``show_item_details.php`` response for one item.

    ``toppings_at`` is the position in :attr:`ItemForm.controls` where the
    ``#divToppings`` block sits, i.e. where the toppings' checkboxes belong in
    the submitted form (that is where the browser puts them).
    """
    root = parse_html(html)
    form_node = root.find(id="formItmDetailPOPUP")
    if form_node is None:
        raise ValueError("item dialog has no formItmDetailPOPUP form")

    controls: list[Control] = []
    toppings_at: int | None = None
    for node in form_node.iter():
        if node.attrs.get("id") == "divToppings":
            if toppings_at is None:
                toppings_at = len(controls)
            continue
        control = _control_from_node(node)
        if control is not None:
            controls.append(control)

    return ItemForm(
        controls=controls,
        toppings_at=len(controls) if toppings_at is None else toppings_at,
    )


def parse_toppings(html: str) -> tuple[list[Control], int | None]:
    """Parse the ``load_toppings.php`` response.

    Returns ``(controls, extra_attr_limit)``; ``extra_attr_limit`` is the
    maximum number of extra toppings the site accepts per item.
    """
    controls = parse_controls(parse_html(html))
    limit_match = re.search(r"extra_attr_limit\s*=\s*(\d+)", html)
    limit = int(limit_match.group(1)) if limit_match else None
    return controls, limit


def pick_variant(
    options: list[tuple[str, str]], select_prefix: str | None
) -> tuple[str, str, bool]:
    """Choose the ``<select>`` option for a variant/size selector.

    ``options`` is a list of ``(value, label)`` pairs.  Returns
    ``(value, label, fell_back)`` where ``fell_back`` is true when
    ``select_prefix`` matched nothing and the first option was used instead.

    select_prefix matching:
      - None          → pick the first option whose text starts with "alm" (normal size)
      - "132"         → numbered variant: pick option whose text starts with "132"
      - "Fuldkorn"    → named variant: startswith tried first, then case-insensitive
                        contains (matches "Alm. Fuldkorn - 75.00")
    """
    if select_prefix is None:
        value, label = next(
            (opt for opt in options if opt[1].lower().startswith("alm")), options[0]
        )
        return value, label, False

    match = next((opt for opt in options if opt[1].startswith(select_prefix)), None)
    if match is None:
        # Fall back to case-insensitive contains (named variants like "Fuldkorn")
        match = next(
            (opt for opt in options if select_prefix.lower() in opt[1].lower()), None
        )
    if match is None:
        return options[0][0], options[0][1], True
    return match[0], match[1], False


def match_modifications(
    toppings: list[Control], mods: list[str]
) -> tuple[list[tuple[str, str, str]], list[str]]:
    """Match comma-separated modification keywords to topping checkboxes.

    ``mods`` must be lowercased, stripped keywords.  A keyword matches a
    checkbox when every one of its words appears in the checkbox label
    (case-insensitive).

    Returns ``(matched, unmatched)`` where ``matched`` holds
    ``(mod, label, control_name)`` tuples in checkbox order and ``unmatched``
    lists the keywords that hit no checkbox.
    """
    matched: list[tuple[str, str, str]] = []
    for control in toppings:
        label_lower = control.label.lower()
        for mod in mods:
            if all(word in label_lower for word in mod.split()):
                matched.append((mod, control.label, control.name))
                break
    matched_mods = {mod for mod, _, _ in matched}
    unmatched = [mod for mod in mods if mod not in matched_mods]
    return matched, unmatched


# ---------------------------------------------------------------------------
# HTTP client
# ---------------------------------------------------------------------------

AJAX_PATH = "/view/combined-theme-1/includes/ajax/"
_PICKUP_ORDER_TYPE = "2"
_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
)


class PizzaSite:
    """Session against the pizza site's AJAX endpoints (no browser needed)."""

    def __init__(self, pizza_url: str, timeout: int = 30) -> None:
        self._configured_menu_url = normalize_menu_url(pizza_url)
        self.menu_url = self._configured_menu_url
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": _USER_AGENT})
        self._menu_html: str | None = None
        self._pickup_ready = False
        self._item_cache: dict[str, ItemForm] = {}
        self._toppings_cache: dict[tuple[str, str], tuple[list[Control], int | None]] = {}

    # -- session setup ----------------------------------------------------

    def login(self, email: str, password: str) -> None:
        """Log in with the given credentials (throws on failure)."""
        self._ensure_menu_page()

        page = self.session.get(self._url("/login-opret"), timeout=self.timeout)
        page.raise_for_status()

        resp = self.session.post(
            self._url("/kunde-login"),
            data={"username": email, "password": password},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        if "/login-opret" in resp.url:
            raise RuntimeError("Login failed (still on the login page)")
        if "/menukort" in resp.url:
            self._menu_html = resp.text

    def menu_html(self) -> str:
        """Return the menu page HTML, with pickup selected for this session."""
        html = self._ensure_menu_page()
        self._ensure_pickup()
        return html

    def _url(self, path: str) -> str:
        """Build an absolute URL on the site's canonical host."""
        parts = urlsplit(self.menu_url)
        return f"{parts.scheme}://{parts.netloc}{path}"

    def _ensure_menu_page(self) -> str:
        """GET the menu page once, following any redirect to the real host."""
        if self._menu_html is None:
            resp = self.session.get(self._configured_menu_url, timeout=self.timeout)
            resp.raise_for_status()
            # The bare domain redirects to www., and the session cookie is
            # bound to that host, so all later requests must use it too.
            self.menu_url = normalize_menu_url(resp.url)
            self._menu_html = resp.text
        return self._menu_html

    def _ensure_pickup(self) -> None:
        """Select 'Afhentning' (pickup), which the AJAX endpoints require."""
        if self._pickup_ready:
            return
        self._ensure_menu_page()
        resp = self.session.post(
            self._url(AJAX_PATH + "isCartItemsValidForOrderType.php"),
            data={"order_type": _PICKUP_ORDER_TYPE},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        if resp.text.strip() != "TRUE":
            raise RuntimeError(
                f"Could not select pickup: site answered {resp.text.strip()!r}"
            )

        resp = self.session.get(
            self._url(f"/assets/js/order-type-set.php?setOrderType={_PICKUP_ORDER_TYPE}"),
            timeout=self.timeout,
        )
        resp.raise_for_status()
        self._pickup_ready = True

    # -- AJAX endpoints ---------------------------------------------------

    def _post_ajax(self, endpoint: str, data: dict) -> str:
        self._ensure_pickup()
        resp = self.session.post(
            self._url(AJAX_PATH + endpoint),
            data=data,
            headers={"Referer": self.menu_url, "X-Requested-With": "XMLHttpRequest"},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.text

    def item_form(self, item_id: str) -> ItemForm:
        """Fetch and parse the item dialog for ``item_id``."""
        if item_id not in self._item_cache:
            body = self._post_ajax("show_item_details.php", {"proId": item_id}).strip()
            if body == "out_of_stock":
                raise RuntimeError("item is out of stock")
            if body == "no_order_type":
                raise RuntimeError("site did not accept the pickup order type")
            if "formItmDetailPOPUP" not in body:
                raise RuntimeError(
                    f"unexpected response from show_item_details.php: {body[:60]!r}"
                )
            self._item_cache[item_id] = parse_item_form(body)
        return self._item_cache[item_id]

    def toppings(self, item_id: str, child_product_id: str) -> tuple[list[Control], int | None]:
        """Fetch and parse the toppings for an item variant."""
        key = (item_id, child_product_id)
        if key not in self._toppings_cache:
            body = self._post_ajax(
                "load_toppings.php",
                {"proId": item_id, "childProductId": child_product_id},
            )
            self._toppings_cache[key] = parse_toppings(body)
        return self._toppings_cache[key]
