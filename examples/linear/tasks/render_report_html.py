#!/usr/bin/env python3
"""Render a self-contained HTML report from statistics.

Builds a standalone HTML page (inline CSS and JS, no external assets) from the
stats JSON, so it renders directly in the Loom UI preview window.

---
inputs:
  stats:
    type: json
    description: JSON file with per-column statistics
outputs:
  --output:
    type: txt
    description: Self-contained HTML report
---
"""

import argparse
import html
import json
from datetime import datetime
from string import Template

PAGE_TEMPLATE = Template(
    """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sensor Data Summary</title>
<style>
  :root {
    --bg: #f8fafc;
    --card: #ffffff;
    --text: #0f172a;
    --muted: #64748b;
    --accent: #0d9488;
    --border: #e2e8f0;
  }
  html.contrast {
    --bg: #0f172a;
    --card: #1e293b;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --accent: #2dd4bf;
    --border: #334155;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    padding: 32px;
    font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
    background: var(--bg);
    color: var(--text);
    transition: background 0.2s, color 0.2s;
  }
  header { display: flex; align-items: baseline; justify-content: space-between; gap: 16px; }
  h1 { margin: 0; font-size: 1.5rem; }
  .generated { color: var(--muted); font-size: 0.85rem; }
  button {
    font: inherit;
    font-size: 0.85rem;
    padding: 6px 12px;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: var(--card);
    color: var(--text);
    cursor: pointer;
  }
  .grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
    gap: 16px;
    margin-top: 24px;
  }
  .card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 16px;
    box-shadow: 0 1px 2px rgba(0, 0, 0, 0.05);
  }
  .card h2 { margin: 0 0 12px; font-size: 1rem; text-transform: capitalize; color: var(--accent); }
  dl { display: grid; grid-template-columns: auto 1fr; gap: 6px 12px; margin: 0; }
  dt { color: var(--muted); font-size: 0.85rem; }
  dd { margin: 0; text-align: right; font-variant-numeric: tabular-nums; font-weight: 600; }
</style>
</head>
<body>
  <header>
    <div>
      <h1>Sensor Data Summary</h1>
      <div class="generated">Generated: $generated</div>
    </div>
    <button id="toggle-contrast" type="button">High contrast</button>
  </header>
  <section class="grid">
$cards
  </section>
<script>
  const button = document.getElementById('toggle-contrast')
  button.addEventListener('click', () => {
    const on = document.documentElement.classList.toggle('contrast')
    button.textContent = on ? 'Normal theme' : 'High contrast'
  })
</script>
</body>
</html>
"""
)

CARD_TEMPLATE = Template(
    """    <article class="card">
      <h2>$column</h2>
      <dl>$rows
      </dl>
    </article>"""
)

ROW_TEMPLATE = Template(
    """        <dt>$label</dt>
        <dd>$value</dd>"""
)


def render_card(column: str, data: dict) -> str:
    """Render one statistics card as HTML."""
    labels = [
        ("Samples", "count"),
        ("Min", "min"),
        ("Max", "max"),
        ("Mean", "mean"),
        ("Std Dev", "std"),
    ]
    rows = "\n".join(
        ROW_TEMPLATE.substitute(label=label, value=html.escape(str(data.get(key, "—"))))
        for label, key in labels
    )
    return CARD_TEMPLATE.substitute(column=html.escape(column), rows=rows)


def render_page(stats: dict) -> str:
    """Render the full HTML report page."""
    cards = "\n".join(render_card(column, data) for column, data in stats.items())
    return PAGE_TEMPLATE.substitute(
        generated=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        cards=cards,
    )


def main():
    parser = argparse.ArgumentParser(description="Render stats as an HTML report")
    parser.add_argument("stats", help="Input JSON stats path")
    parser.add_argument("-o", "--output", required=True, help="Output HTML path")
    args = parser.parse_args()

    with open(args.stats) as f:
        stats = json.load(f)

    with open(args.output, "w") as f:
        f.write(render_page(stats))

    print(f"HTML report written -> {args.output}")


if __name__ == "__main__":
    main()
