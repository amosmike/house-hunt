# Chester house hunt

Tracks houses in Chester on Rightmove, to buy and to rent, gives each one a score out of 100, and emails the new ones every Saturday.

| | Buy | Rent |
|---|---|---|
| Max price | set in `.env` | set in `.env` |
| Must have | garden and parking, freehold | garden |
| On foot | 35 minutes or less to Chester station (`max_walk` in `config.yaml`) | no limit |
| Noise | no high road or railway noise (`max_noise` in `config.yaml`) | not checked |
| Flood risk | low or very low (`max_flood_risk` in `config.yaml`) | not checked |
| Left out | leasehold, retirement, shared ownership, auctions, sold with tenants | house shares, student lets, retirement, short lets |

Houses only (detached, semi-detached, terraced). The budget, search location, area ratings and preferences are private and live in `.env`; the rest is in [config.yaml](config.yaml).

## What you get

- **A weekly email** (Saturday morning): a read on whether it is a good time to buy, then new listings best score first, each with a recommended offer, farms and houses with land, price drops, the best ones still available, and anything on your shortlist that has gone.
- **`data/buy.csv` and `data/rent.csv`**: every listing ever tracked, ranked, with its link, price per m², score breakdown and the reasons behind it. GitHub shows these as searchable tables.
- **`data/land.csv`**: farms, and houses with room to grow food and keep a few hens, up to about 10 miles out. See "Farms and land" below.
- **`data/market.csv`** and **`data/market_series.csv`**: whether conditions favour buyers, and the mortgage-rate and price history behind it.
- **`data/schools.csv`**: every state primary and secondary nearby, where it is, its results and its latest Ofsted outcome. See "Schools" below.
- **`data/map.csv`**: what the dashboard's map draws behind the houses: rivers, roads and place names from OpenStreetMap, how far you can walk from the station, the school catchments and the schools.
- **`data/sold.csv`**: two years of actual sale prices in Chester from HM Land Registry.
- **`data/properties.db`**: the SQLite database behind it, with price history and score history for each listing.
- **`reports/`**: a copy of each email.
- **A dashboard**: run `python -m house_hunt dashboard` and open `reports/dashboard.html`. It has the ranked lists, a tab for farms and land, filters (including the sweet spot, starred), maps, sold prices and the market read. See [dashboard/README.md](dashboard/README.md) for how to recreate it as a Claude artifact.

The scrape runs every day so that price drops, days on the market and listings that vanish are caught; only the email is weekly.

## How the score works

**Buying**

| Part | Weight | What it measures |
|---|---|---|
| Sweet spot | 25% | How close it is to the house type and bedrooms you would like (`PREFER_TYPE` and `PREFER_BEDROOMS` in `.env`): half for each. `PREFER_TYPE` can list several types, which count the same. `PREFER_BEDROOMS` is a minimum, with half marks for one bedroom short. A house the agent calls "two/three bedroom" counts as a two. Nothing is dropped for missing it |
| Area | 15.5% | Your 0-10 rating for the area, from `.env` |
| Value | 15.5% | The price against what similar homes ask. See below |
| Condition | 15% | The state it is in, 0-10, judged from the listing photos. See below |
| Space | 8% | Floor area: nothing at 60 m², full marks from 120 m² (`space` in `config.yaml`) |
| Leverage | 8% | How strong your hand is: time on the market, reductions, "offers over" against "offers in region of", no chain, probate, needs work, priced well above similar homes |
| Schools | 7% | Results of the schools whose catchments it is in. One with no results yet counts as average |
| LISA | 6% | Full marks at or under £450,000. Above it, marks fall with how far the price has to come down to get under the cap |

Change any of these under `weights` in `config.yaml`, then run `python -m house_hunt rescore`.

### Value

Price per m² is a poor guide on its own: bigger houses cost less per m², and a terrace costs less than a semi the same size. So each house is compared with what a house of its size, type, condition and area usually asks, worked out by a ridge regression over every house on the market or seen in the last 180 days. A house never helps to set its own figure. 20% cheaper than usual scores full marks, 20% dearer scores zero.

Tested on 167 houses in January 2027, each priced from the others, it was 7.6% out on a typical house, against 12.4% for the median price per m² in the area, which it replaced. With no floor area on the listing or its floor plan, the size is guessed from the bedrooms and the comparison counts for 60% as much. With fewer than 40 houses to learn from it falls back to medians.

It compares asking prices, so it finds houses that are cheap for the market, not a market that is dear.

### Condition

Claude looks at each house's photos and scores the kitchen, bathroom, decor and exterior from 0 to 10, with a one-line reason. 10 is brand new, 8 is ready to move into, 6 is sound but ageing, 4 is dated throughout, 2 needs ripping out. The code turns those into one score (30/25/25/20%), leaving out any part no photo shows.

It counts in three ways. It is 15% of the score. A house below 5 also loses 10 points for each point under, so a good area and a low price cannot carry a wreck to the top (`run_down` in `config.yaml`). And the price is compared with houses in the same state, so a run-down house no longer looks like a bargain. Each house also shows a rough cost of work, £80 per m² for each point below 8. That figure is a guess: change `repair_per_sqm` in `config.yaml`.

Photos flatter a house and cannot show damp, wiring, the boiler or the roof, so treat it as a way to sort the list, not a survey. A house that has not been rated yet counts as 5 and says so. Each house is rated once, and again only if its photos change; the tracker notices that when it re-reads the page after a price change. Rentals are not rated.

### The offer

Each house to buy gets a recommended **offer**, which can be under, at or over the asking price, with the reasons spelled out:

> Offer £284,000, 5.3% under asking. Pulls it down: homes typically go about 3.5% under asking; on the market 224 days; already reduced (30 Sep 2026); needs work. Pulls it up: 20% cheaper than similar homes.

It is built from three parts:

1. **What homes typically go for against asking.** 3.5% under to begin with (`typical_discount`). Once ten tracked houses have a sale price from Land Registry, the tracker's own figure replaces it.
2. **Value.** A house that is cheap for its size moves the offer up by as much as 4 points, because someone else will pay asking; a dear one moves it down by as much.
3. **Leverage.** A long time on the market, reductions, no chain and similar move it down; a brand-new listing, "offers over" or a fixed price move it up.

The result is held between 12% under and 5% over asking. If it lands just above the £450,000 LISA cap it is set at the cap, since a few thousand pounds is never worth losing the LISA. It is a rule of thumb, not a valuation: check it against the sold prices on the street before you use it.

### What the listing gives away

- **Sold with tenants in, or split into flats**: dropped, because it is priced for landlords (`exclude_tenanted` in `config.yaml`). "Vacant possession" keeps it in.
- **On-street or permit parking only**: 8 points off (`street_parking_points`), because Rightmove's parking box is ticked for these too. If the listing says nothing about parking, it says to check.
- **A flood in the last five years** loses 5 points, **cash buyers only** loses 30.
- **Flagged, no points off**: for sale for over a year, a loft room, sold as seen.
- **A floor area under 20 m² a bedroom** is checked against the floor plan, which wins if the two differ.

Anything Rightmove marks as leasehold or share of freehold is dropped. A few listings do not state the tenure at all: those stay in, flagged "Tenure not stated: check it is freehold", and are dropped later if the tenure turns up as something else.

### Farms and land

A second search looks up to 10 miles further out for houses whose listing mentions an acre, a paddock, a smallholding, a farmhouse, stables, an orchard, an allotment or chickens, within the same budget. It includes bungalows, barns and cottages, and does not insist on the garden and parking boxes being ticked. Bare plots are left out. Auctions are kept, unlike in the main search, and labelled: they get no suggested offer, because an auction price is only a guide.

Those words also turn up in street names, so Claude reads each listing along with its photos and scores the land from 0 to 10: 6 is a large garden with space for vegetable beds and a hen run, 8 is around half an acre, 10 is two acres or more. Where the listing states the acreage, the code caps the score to match it. Anything scoring 6 or more goes on the list, including houses from the main search. A house is not on the list until it has been rated.

The list has its own score: land 45%, closeness to Chester 20%, condition 15%, house type and bedrooms 10%, LISA 10%. Prices are not compared with similar homes, because land makes each one different, so the offer rests on leverage alone. Change any of this under `land` in `config.yaml`.

Before counting on hens or crops, check the deeds and the council: covenants can ban poultry, some farmhouses can only be lived in by farm workers, and anyone keeping even one hen has to register it.

**Renting**: area 50%, rent against other homes with the same number of bedrooms 40%, parking and pets 10%.

### Schools

Each house for sale shows the primary and secondary whose catchments it is in, with a figure out of 10 for each and one for the pair. 7 means better results than 70% of England's primaries or secondaries. The pair is 7% of the score; one with no results yet counts as average.

- **Catchments** are the council's own map, matched to the house's position. Where two overlap, both schools are shown and the better one counts, unless it is a church school, which may put churchgoers ahead of the catchment. A house within about 50 metres of a boundary says so, because Rightmove's pin is not exact.
- **Results** are the average of the last three years from the Department for Education: pupils reaching the expected standard in reading, writing and maths at 11, and grade 5 or above in English and maths at GCSE.
- **Ofsted** is the newest inspection, in words. It is not turned into a number, because Ofsted stopped giving schools one overall grade in 2024.

- **Positions**, for marking schools on the maps, come from OpenStreetMap, matched by school number, or from the postcode for the few it lacks. Schools with no catchment on the council's map, such as the Catholic ones, are marked too but never counted for a house. Private schools are left out: Ofsted's list does not cover them.

Results reflect a school's intake as well as its teaching, and living in a catchment gives priority, not a place. Before relying on one, check the address with the council: catchments change, and its map lags behind. Schools it does not show yet go under `schools: not_on_map` in `config.yaml` as a rough circle; Kings Moat, opened in September 2026, is the only one so far. Houses in Wales, Wirral and Halton have no catchment here.

It is all refreshed monthly into `data/schools.csv` and `data/catchments.json`; `python -m house_hunt schools` does it straight away.

### Flood risk, noise and travel

Each house for sale also shows what is around it. None of this changes the score.

- **Flood risk** is the Environment Agency's: very low, low, medium or high, for rivers and the sea and for surface water (heavy rain that the drains cannot take). The list shows the worse of the two. High is more than a 1 in 30 chance in a year, medium 1 in 100 to 1 in 30, low 1 in 1,000 to 1 in 100.
- **Noise** is Defra's map of road and railway noise, in decibels averaged over day, evening and night. Low is under 53, the World Health Organization's guideline for roads; high is 60 or more. Aircraft are not included, and the railway map is from 2017 and starts at 55.
- **Travel** is the time by car and on foot to the places under `travel` in `config.yaml`, from OpenStreetMap routing, with no allowance for traffic. Houses to buy that are too long a walk from one of them can be left out with `max_walk`, now 35 minutes from Chester station. They are still scored behind the scenes, so that prices are compared across the whole city and changing the limit brings them straight back. Farms and rentals have no limit, and a new house is shown until its walk has been looked up. Add your own places there, but the repo's data shows the times, so anyone could work out roughly where a place is.

Houses for sale above `max_flood_risk` or `max_noise`, farms included, are left out of the lists but still used to compare prices. One that has not been checked is shown.

Flood risk and noise are read in a 30 metre circle round Rightmove's pin, which is often in the road or a few doors off. A medium or high risk from a river within 60 metres is noted. Before relying on either, [check the exact address on GOV.UK](https://www.gov.uk/check-long-term-flood-risk). Both maps stop at the Welsh border: houses in Wales say "not checked" and are left blank.

Each house is looked up once, in the daily scrape, and again only if its pin moves. `python -m house_hunt surroundings` does any that are missing. The map services turn away rapid requests, so a full run over hundreds of houses takes about 20 minutes.

### Floor areas

About half the listings give no floor area. For those, Claude reads the figure printed on the floor plan, and the code converts and adds it up. Nothing is estimated from room sizes: if no area is printed, or the plans do not cover every floor, the house stays without one. Garages and outbuildings in the total are taken off when their size is printed; if not, the total is not used. The reasons under the house say when its size came from a plan. The listing's own figure always wins. It runs with the condition rating, one short Claude call for each plan, read once.

### Sold prices

Actual sale prices come from HM Land Registry's open Price Paid Data (Chester, CH1 to CH4, last two years, refreshed weekly). They are used two ways:

- **Reference points on each listing to buy**: what has sold on the same street, and how the asking price compares with the median sold price for the same house type in the same area. Land Registry records no floor area, so these are for your judgement and do not move the score.
- **What tracked houses went for**: when a listing leaves Rightmove it is marked `removed` (with `sold_stc` where Rightmove says so). Once the sale reaches Land Registry, usually three to six months later, the price is matched back and shown in the email and in `buy.csv` as `sold_price`. Rightmove hides house numbers, so the match is on postcode, house type, date and a price near asking; `sold_match` says how sure it is.

Over time the gap between asking and sold on tracked houses shows how much really comes off in Chester, which is a better guide than the rule of thumb behind "low offer to try".

`python -m house_hunt sold` refreshes the sold prices straight away.

### Is it a good time to buy?

Nothing predicts house prices, so this does not try to. It reads whether today's conditions help a buyer, from nine indicators:

| Indicator | Source | Good for buyers when |
|---|---|---|
| 2-year fixed mortgage rate (90% loan) | Bank of England average quoted rate | down 0.15 points or more in three months |
| Monthly repayment, 5-year fix, Bank Rate | Bank of England | shown for context |
| Local house prices, year on year | UK House Price Index, Cheshire West and Chester | up 1% or less (bad when up 5% or more) |
| Listings that have cut their price | this tracker | 35% or more (bad at 20% or fewer) |
| Typical time on the market | this tracker | 60 days or more (bad at 30 or fewer) |
| Houses for sale against four weeks ago | this tracker, after four weeks | up 5% or more |
| Sold price against asking | tracked houses matched to Land Registry, after five sales | 4% or more under asking |

Two or more net signs in a buyer's favour reads "lean in a buyer's favour", two or more against reads "lean against buyers", otherwise "mixed". The thresholds are rules of thumb. The read is at the top of the weekly email and in `data/market.csv`; the rate and price history is in `data/market_series.csv`. The loan size and term for the repayment are under `market.mortgage` in `config.yaml`.

`python -m house_hunt market` refreshes the rates and price index straight away.

### The LISA cap

A Lifetime ISA can only go towards a first home bought for £450,000 or less, and it is the price you pay that counts, not the asking price. So a house listed at £470,000 is still in play if you can get it for £450,000: the email says how much has to come off and whether that looks plausible. Check the current rules on gov.uk before relying on this; the cap is `lisa_price_cap` in `config.yaml`.

## Making it yours

- **Private settings** are in `.env`, which git ignores. Copy `.env.example` to `.env` and fill it in: budget, search location, preferred house type and bedrooms, area ratings.
- **Area ratings** are a first guess. Change a rating under `AREA_RATINGS` in `.env`; move a centre or add an area in `config.yaml`. A listing on one of an area's `streets` goes there (for streets agents label inconsistently), otherwise it goes to the area named in its address, otherwise to the nearest centre within `radius_km`, otherwise to "Other" (rated 5).
- **Weights** are under `buy.weights` and `rent.weights`. Each set must add up to 1.
- **Your verdicts** go in `notes.csv`, one line per listing. The id is the number at the end of the Rightmove link.

  ```csv
  id,status,note
  96759195,shortlist,viewing booked Saturday
  88662252,rejected,on a main road
  ```

  `rejected` hides it from the emails and the ranking. `shortlist` and `viewed` star it and tell you when it goes.

After changing `.env`, the config or notes, `python -m house_hunt rescore` re-rates everything without fetching.

## Running it

```sh
uv venv && uv pip install -r requirements.txt pytest

.venv/bin/python -u -m house_hunt scrape      # fetch, score, rank, write the CSVs
.venv/bin/python -u -m house_hunt condition   # rate new houses from their photos (--dry-run to count, --limit 20 to cap, --only land)
.venv/bin/python -m house_hunt email --dry-run   # write the email to reports/ without sending
.venv/bin/python -m house_hunt rescore        # re-score after editing .env, config.yaml or notes.csv
.venv/bin/python -m house_hunt dashboard      # build reports/dashboard.html
.venv/bin/python -m house_hunt sold           # refresh Land Registry sold prices now
.venv/bin/python -m house_hunt schools        # refresh catchments, school results and Ofsted now
.venv/bin/python -m house_hunt surroundings   # flood risk, noise and travel times for houses without them
.venv/bin/python -m house_hunt market         # refresh mortgage rates and the price index now
.venv/bin/python -m pytest -q
```

The first scrape reads every property page (about 240), which takes around ten minutes. After that it only reads new listings and ones whose price changed.

## Setting up the schedule on GitHub

The workflow in `.github/workflows/scrape.yml` scrapes daily, emails on Saturdays and commits the data back.

It needs one repository secret (Settings → Secrets and variables → Actions): `HOUSE_HUNT_ENV`, holding the whole contents of your `.env`. Without it the run stops before scraping. Update the secret whenever you change `.env`.

To rate condition it also needs `CLAUDE_CODE_OAUTH_TOKEN`, a token from running `claude setup-token`, which uses a Claude subscription rather than an API key. Without it the run still works, and new houses stay unrated. If the token stops working, the day's data is still saved but the run is marked as failed, so GitHub emails you; `python -m house_hunt condition --check` tests the login. Each run rates up to 60 houses.

Two Claude scheduled tasks read the committed data and send the weekly emails through Gmail on Saturdays (UK time): "Chester house hunt email" at 9:41, with the sweet spot houses to buy, and "Chester rentals email" at 9:52. Without the secrets below, the workflow only saves its own version of the email to `reports/`.

To have GitHub send the email instead, turn off the Claude tasks, or you will get both, and add three repository secrets (Settings → Secrets and variables → Actions):

| Secret | Value |
|---|---|
| `SMTP_USER` | the Gmail address the email is sent from |
| `SMTP_PASSWORD` | a Gmail app password for it (Google account → Security → 2-Step Verification → App passwords) |
| `EMAIL_TO` | who gets it; separate several addresses with commas |

For a mail provider other than Gmail, also set the repository variables `SMTP_HOST` and `SMTP_PORT`.

To send a test email: Actions → scrape → Run workflow → tick "Send the email after this run".

## Things to know

- Rightmove's terms do not allow automated access. This reads about 30 search pages a day plus new listings, slowly, for personal use, but Rightmove may block it or change its pages. If that happens the workflow fails and GitHub emails you. Keep the repo private.
- GitHub's servers may be blocked where a home connection is not. If the workflow fails on the search step from day one, run it from a laptop instead.
- Floor area is only on some listings, so price per m² is missing for the rest.
- Rightmove's garden and parking filters rely on what the agent ticked, so the odd listing slips through or is missed.
- A listing that disappears is marked `removed` with a reason where Rightmove gives one (`sold_stc`, `let_agreed`, `withdrawn`). It stays in the database as a comparable for 180 days.

## Still to do

- Optional: add the three email secrets above if GitHub should send the email instead of Claude. A preview built from the first scrape is in `reports/2026-12-29.html`; it has not been sent.
- Confirm the daily workflow runs on GitHub. Rightmove may block GitHub's servers; the first scrape (29 Dec 2026) was run from a laptop.
- Not yet tried for real: sending an email, and the price-drop and removed-listing paths (these are unit-tested only).
- The area ratings in `.env` are a first guess and need your own numbers.
