---
name: vegan-route-finder
description: "Find genuinely good vegan restaurants near any location, with travel time routing, opening-hour awareness, and review analysis. City or countryside — works anywhere OpenStreetMap has data."
version: 1.0.0
author: Hermes Agent
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [vegan, restaurants, food, travel, routing, maps, osm]
    requires_toolsets: [terminal]
---

# Vegan Route Finder

Find genuinely vegan-friendly restaurants near any location, with smart routing that accounts for:
- Your **current location** (address, city, village, lat/lon)
- **What time** you'll eat
- **Where you're heading next** (train station, hotel, event)
- **Travel mode** (walking, driving, cycling)

Works anywhere OpenStreetMap has data — cities, suburbs, and countryside.

## How It Works

The script uses three free APIs (no keys required):

| Data | Source | What it provides |
|------|--------|-----------------|
| 🗺️ Geocoding | OpenStreetMap / Nominatim | Turns "6 Napiershall St, Glasgow" into lat/lon |
| 🥬 Restaurant search | Overpass API | Finds restaurants tagged `diet:vegan=yes/only` |
| 🚶 Routing | OSRM | Walking/driving/cycling times between points |

**Upgrade path**: Pass `--places-api-key` with a Google Places API key to also fetch and analyse actual Google reviews for vegan quality scoring. Note: there's no free tier for Places API anymore — see the "Getting a Google API Key" section below for current pricing options.

## Usage

```bash
# Basic: find vegan restaurants near an address
python3 vegan_route_finder.py "6 Napiershall Street, Glasgow"

# With time constraints and a destination
python3 vegan_route_finder.py "Tuscany, Italy" \
  --time "19:00" \
  --mode driving \
  --radius 20000

# Full: location + schedule + destination + human-readable output
python3 vegan_route_finder.py "6 Napiershall Street, Glasgow" \
  --time "14:00" \
  --destination "Glasgow Central Station" \
  --depart-by "15:30" \
  --mode walking \
  --radius 5000 \
  --limit 10 \
  --human

# With Google Places API key for review analysis
python3 vegan_route_finder.py "6 Napiershall Street, Glasgow" \
  --time "14:00" \
  --destination "Glasgow Central Station" \
  --places-api-key "YOUR_GOOGLE_API_KEY" \
  --human

# Broader search (catches restaurants without explicit vegan tag)
python3 vegan_route_finder.py "Small Village, Cornwall" \
  --radius 10000 \
  --broad \
  --human
```

## Options

| Flag | Default | Description |
|------|---------|-------------|
| `location` | required | Your location (address, city, place name) |
| `--time` | now | When you'll eat, e.g. `14:00` or `19:30` |
| `--destination` | — | Where you're heading after (e.g. `Glasgow Central Station`) |
| `--depart-by` | — | Latest time to leave the restaurant |
| `--mode` | `walking` | Travel mode: `walking`, `driving`, `cycling`, `transit` |
| `--radius` | 5000 | Search radius in metres (increase for countryside) |
| `--limit` | 15 | Max restaurants to show |
| `--places-api-key` | — | Google Places API key for real review analysis |
| `--day` | today | Override day (e.g. `Monday`) for checking hours |
| `--broad` | false | Also search restaurants without explicit `diet:vegan=yes` tag |
| `--human` | false | Print human-readable summary instead of JSON |

## Scoring Logic

Results are ranked by a composite score that considers:

| Signal | Weight | Why |
|--------|--------|-----|
| ✅ Open at your time | High | No point recommending closed places |
| 🌱 Vegan level | High | "Fully vegan" > "Has vegan options" |
| 🚫 Chain penalty | Negative | Pret, Subway, etc. have vegan options but aren't destinations |
| 🏁 Distance to destination | High | Important for tight schedules |
| 📏 Distance from start | Medium | Closer is better but secondary to destination routing |
| 🍛 Cuisine type | Medium | Indian/Sri Lankan/Italian naturally more vegan-friendly |
| ⭐ Google rating | Low-Medium | Only available with API key |
| 📝 Review analysis | High | Only available with API key — scores vegan keyword mentions, recency, praise |

## Getting a Google API Key (Optional Upgrade)

For review analysis, you'll need a Google Places API key. **Note: there's no longer a free tier** — Google replaced the old $200/month credit model with subscription plans.

Options:

| Option | Cost | What you get |
|--------|------|-------------|
| 🆓 **Maps Demo Key** | Free | Limited prototyping — no credit card needed |
| 💰 **Pay-as-you-go** | Per-call billing | No recurring credit, but only pay for what you use |
| 📦 **Places subscription** | $100/mo | 50,000 calls/month, predictable pricing |

New customers get a **$300 one-time trial credit** to start.

Set one up:
1. Go to https://console.cloud.google.com/
2. Create a project (or use existing)
3. Enable **Places API** (text search + details)
4. Create credentials → API key
5. Optionally restrict the key to "Places API" only

For personal use, the **$100/mo subscription** or **pay-as-you-go** is manageable if you're making regular calls — but for occasional use, the free OSM-based approach (no key needed) already works well for cities.

## Script Path

`~/.hermes/skills/vegan-route-finder/scripts/vegan_route_finder.py`

## Verification

```bash
python3 ~/.hermes/skills/vegan-route-finder/scripts/vegan_route_finder.py \
  "London, UK" --time "12:00" --radius 2000 --limit 3 --human
```

## Pitfalls & Caveats

- **OSM data can be stale** — a restaurant tagged `diet:vegan=yes` may have closed or changed hands. The Google Places API upgrade helps verify current status.
- **Opening hours parsing** is basic — handles most common OSM formats but may miss complex rules.
- **Countryside coverage** — increase `--radius` significantly (10-30km) and use `--broad` or `--mode driving` for rural areas.
- **The script has no Google Places dependency** — without the API key, it relies entirely on OSM tags, which means it finds places that *declare* vegan options, not places that *actually have good* vegan options. The API key is strongly recommended for trip quality.
- **OSRM walking times can be inflated in pedestrian-optimised areas** — use `--mode driving` for realistic countryside estimates.