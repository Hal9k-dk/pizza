# Pizza Order Automation

Two scripts for automating group pizza orders at Hal9k:

1. **`extract-orders`** — pulls the order list from a public Google Spreadsheet
2. **`place-orders`** — opens a browser and automatically adds every item to the cart on skalborgpizza.dk

## How it works

Orders are collected in a Google Spreadsheet. `extract-orders` downloads it (no API key needed — it uses the public CSV export endpoint) and filters out metadata rows, leaving only the actual orders.

`place-orders` then reads those orders and drives a Playwright browser through the pizza site: scraping the menu, opening each item, selecting the right size/variant, ticking any modification checkboxes, and adding it to the cart. When all items are in, the browser is left open for you to review and submit the order.

## Setup

### 1. Install dependencies

```bash
uv sync
```

Then install the Playwright browser:

```bash
uv run playwright install chromium
```

### 2. Configure `.env`

```
ORDER_SHEET_URL=https://docs.google.com/spreadsheets/d/YOUR_SHEET_ID/edit
PIZZA_PLACE=https://skalborgpizza.dk
```

The spreadsheet must be publicly readable (no credentials are used).

## Usage

### Extract orders

Print a summary to the terminal:

```bash
extract-orders
```

Save as JSON or CSV:

```bash
extract-orders --format json --output orders.json
extract-orders --format csv  --output orders.csv
```

Override the spreadsheet URL without editing `.env`:

```bash
extract-orders --url https://docs.google.com/spreadsheets/d/YOUR_SHEET_ID/edit
```

### Place orders

```bash
place-orders
```

This will:

1. Fetch the current order list from the spreadsheet
2. Open a visible Chromium browser on the pizza site
3. Accept the cookie banner and select pickup (Afhentning)
4. Add every order to the cart, including modifications
5. Verify in the cart sidebar that each item really landed, and report the ones
   it could not place (with the reason)
6. Leave the browser open — review the cart and submit the order yourself, then press Enter to close the browser

Item numbers are matched case-insensitively (`75a` on the site = `75A` in the
spreadsheet), and items the `Menu` sheet doesn't list are resolved by the name
written in the `Nr` column. If any order cannot be added, the summary lists it
and `place-orders` exits with a non-zero status.

The configured `PIZZA_PLACE` may be either the site root (for example
`https://skalborgpizza.dk`) or the direct menu URL. The script normalizes it to
`/menukort` automatically.

### Optional login

If you want the script to log in before placing orders, set these in `.env`:

```
PIZZA_EMAIL=your@email.dk
PIZZA_PASSWORD=yourpassword
```

Or pass them on the command line:

```bash
place-orders --email your@email.dk --password yourpassword
```

When both email and password are provided, the script logs in on
`/login-opret` before navigating to the menu. If neither is provided
(or only one is), login is skipped entirely and the script works as
it always has.

### Generate a browser snippet

`generate-snippet` is a headless alternative to `place-orders`. It resolves the
orders against the live menu and prints a JavaScript snippet that adds the same
items to the cart in your own browser session:

```bash
generate-snippet --output snippet.js
```

It needs no browser: the menu page is server-rendered HTML and the item dialog
is a plain AJAX endpoint, so the generator reads both with HTTP requests (see
`pizza_site.py`). Only `place-orders` drives a real browser.

The snippet is minified to a single line by default and is printed between
`// ===== generate-snippet: BEGIN … =====` and `// ===== generate-snippet: END
=====` banners, so everything between them can be copied straight into the
console (the banners are JavaScript comments and do not need to be removed).
Pass `--pretty` to get the readable, indented version with one comment per
order:

```bash
generate-snippet --pretty
```

Paste the generated JavaScript into the DevTools console on
`https://www.skalborgpizza.dk/menukort` with an empty cart. The snippet selects
pickup, adds the resolved items (including variants and modifications), and
reloads the page so you can review and submit the order. No session cookies are
transferred between the generator and your browser.

## Spreadsheet format

The script expects a sheet with a header row containing at least these columns:

| Column | Description |
|---|---|
| `Navn` | Customer name |
| `Nr` | Pizza number and name (e.g. `9 - Rose`, `12A - Freyas Pizza`) |
| `Tilbehør` | Comma-separated modifications (e.g. `chili, hvidløg`) |
| `Pris` | Price in kr. |
| `Betalt` | `TRUE`/`FALSE` payment status |

## Project structure

```
pizza/
├── extract_orders.py    # Spreadsheet extraction
├── place_orders.py      # Browser automation
├── generate_snippet.py  # Headless JS snippet generator
├── pizza_site.py        # Menu/item parsing + HTTP client (shared, no browser)
├── pyproject.toml       # Project config and dependencies
├── .env                 # ORDER_SHEET_URL and PIZZA_PLACE (not committed)
└── uv.lock              # Locked dependencies
```
