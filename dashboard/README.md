# Dashboard

One page, five tabs: houses to buy, farms and houses with land, houses to rent, sold prices, and whether it is a good time to buy. The first three each have a map. It reads the seven CSVs in `data/`.

| File | What it is |
|---|---|
| `index.html` | The page: markup, styles and the scripts that draw it |
| `standalone.html` | A shell that lets the page run in any browser, with stand-ins for what a Claude artifact provides |
| `datasets.json` | The seven data sources, with the title and description each one carries |
| `build_basemap.py`, `basemap.csv` | The map's background, drawn once from OpenStreetMap (ODbL licence). Run the script again only if the search area moves |
| `build_walks.py`, `walks.csv` | The 20 and 30 minute walking areas round Chester station, drawn once from OpenStreetMap routing (Valhalla) |
| `vendor/d3.min.js` | The charting library (D3, ISC licence), inlined into the standalone build |

## Open it in a browser

```sh
python -m house_hunt dashboard
open reports/dashboard.html
```

That writes one self-contained file from the current `data/` folder: no server, no internet needed. The daily GitHub workflow builds it too and keeps it as a download named `dashboard` on each run (Actions, pick the latest run, Artifacts). It is not committed, because it would add two megabytes to the repo every day.

## Recreate it as a Claude artifact

`index.html` is written for Claude's dashboard artifact type ("Data"). Ask Claude, with this repo open:

> Create a dashboard artifact from `dashboard/index.html`: start from the Data type, upload the seven CSVs named in `dashboard/datasets.json` as attached files, create one dataset per entry with its title and description, and store `index.html` as the page.

To refresh an existing one, ask Claude to re-upload the seven CSVs and point each dataset at its new file.

## Changing the page

Edit `index.html`, then rebuild the standalone file to check it in a browser. Two rules come from the artifact type and are worth keeping, so the same file works in both places:

- Words that never change live in the HTML. Scripts only fill elements marked `data-draw`.
- Every figure comes from one of the seven CSVs or from a `dash.calc` over them.

The maps have no tiles, because a Claude artifact cannot load them from another site. The page draws the rivers, roads, railways and labels itself from `data/map.csv`, with the houses on top.
