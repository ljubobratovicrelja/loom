# Linear Pipeline

![screenshot](media/screenshot.png)

The simplest pipeline pattern: A → B → C.

```
generate_data → compute_stats → format_report
                    ↓
             render_report_html
```

## What It Does

1. **generate_data**: Creates a CSV with random sensor readings (timestamp, temperature, humidity)
2. **compute_stats**: Calculates min, max, mean for each column
3. **format_report**: Converts stats to a human-readable text report
4. **render_report_html**: Writes a self-contained HTML report (inline CSS and JS)

Double-click the `report.html` data node in `loom-ui` to see it rendered as a
web page in the preview window (use the **Code** button to inspect its source).

## Run It

```bash
# Full pipeline
loom pipeline.yml

# Check the outputs
cat output/readings.csv      # Raw generated data
cat output/stats.json        # Computed statistics
cat output/report.txt        # Final report
cat output/report.html       # Self-contained HTML report

# Run just one step
loom pipeline.yml --step compute_stats

# Open in editor
loom-ui pipeline.yml
```

## Files

- `pipeline.yml` — Pipeline configuration
- `tasks/generate_data.py` — Generates synthetic sensor data
- `tasks/compute_stats.py` — Computes statistics from CSV
- `tasks/format_report.py` — Formats stats as text report
- `tasks/render_report_html.py` — Renders stats as a self-contained HTML report
- `output/` — Generated output directory
