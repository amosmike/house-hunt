# Chester house hunt

Tracks houses in Chester on Rightmove, to buy and to rent, gives each one a score out of 100, and emails the new ones every Saturday.

| | Buy | Rent |
|---|---|---|
| Max price | £500,000 | £1,300 a month |
| Must have | garden and parking, freehold | garden |
| Left out | leasehold, retirement, shared ownership, auctions | house shares, student lets, retirement, short lets |

Houses only (detached, semi-detached, terraced). All of this is in [config.yaml](config.yaml).

## What you get

- **A weekly email** (Saturday morning): new listings best score first, price drops, the best ones still available, and anything on your shortlist that has gone.
- **`data/buy.csv` and `data/rent.csv`**: every listing ever tracked, ranked, with its link, price per m², score breakdown and the reasons behind it. GitHub shows these as searchable tables.
- **`data/properties.db`**: the SQLite database behind it, with price history and score history for each listing.
- **`reports/`**: a copy of each email.

The scrape runs every day so that price drops, days on the market and listings that vanish are caught; only the email is weekly.

## How the score works

**Buying**

| Part | Weight | What it measures |
|---|---|---|
| Area | 30% | Your 0-10 rating for the area, from `config.yaml` |
| Value | 30% | Price per m² against the median for that area (or all of Chester when the area has fewer than 5 comparables). 25% cheaper scores full marks, 25% dearer scores zero. With no floor area listed it falls back to price against other homes with the same bedrooms, at reduced weight |
| Haggle room | 25% | How likely a low offer lands: time on the market, reductions, "offers over" against "offers in region of", no chain, probate, needs work, priced well above similar homes |
| LISA | 15% | Full marks at or under £450,000. Above it, marks fall with how far the price has to come down to get under the cap |

Each listing also gets a **low offer to try**: between 1% and 10% under asking, scaled by the haggle score. It is a rule of thumb, not a valuation.

A flood in the last five years loses 5 points, cash buyers only loses 30.

Anything Rightmove marks as leasehold or share of freehold is dropped. A few listings do not state the tenure at all: those stay in, flagged "Tenure not stated: check it is freehold", and are dropped later if the tenure turns up as something else.

**Renting**: area 50%, rent against other homes with the same number of bedrooms 40%, parking and pets 10%.

### The LISA cap

A Lifetime ISA can only go towards a first home bought for £450,000 or less, and it is the price you pay that counts, not the asking price. So a house listed at £470,000 is still in play if you can get it for £450,000: the email says how much has to come off and whether that looks plausible. Check the current rules on gov.uk before relying on this; the cap is `lisa_price_cap` in `config.yaml`.

## Making it yours

- **Area ratings** are a first guess. Edit the `areas` list in `config.yaml`: change a rating, move a centre, add an area. A listing goes to the area named in its address, otherwise to the nearest centre within `radius_km`, otherwise to "Other" (rated 5).
- **Weights** are under `buy.weights` and `rent.weights`. Each set must add up to 1.
- **Your verdicts** go in `notes.csv`, one line per listing. The id is the number at the end of the Rightmove link.

  ```csv
  id,status,note
  96759195,shortlist,viewing booked Saturday
  88662252,rejected,on a main road
  ```

  `rejected` hides it from the emails and the ranking. `shortlist` and `viewed` star it and tell you when it goes.

After changing the config or notes, `python -m house_hunt rescore` re-rates everything without fetching.

## Running it

```sh
uv venv && uv pip install -r requirements.txt pytest

.venv/bin/python -u -m house_hunt scrape      # fetch, score, rank, write the CSVs
.venv/bin/python -m house_hunt email --dry-run   # write the email to reports/ without sending
.venv/bin/python -m house_hunt rescore        # re-score after editing config.yaml or notes.csv
.venv/bin/python -m pytest -q
```

The first scrape reads every property page (about 240), which takes around ten minutes. After that it only reads new listings and ones whose price changed.

## Setting up the schedule on GitHub

The workflow in `.github/workflows/scrape.yml` scrapes daily, emails on Saturdays and commits the data back. It needs three repository secrets (Settings → Secrets and variables → Actions):

| Secret | Value |
|---|---|
| `SMTP_USER` | the Gmail address the email is sent from |
| `SMTP_PASSWORD` | a Gmail app password for it (Google account → Security → 2-Step Verification → App passwords) |
| `EMAIL_TO` | who gets it; separate several addresses with commas |

For a mail provider other than Gmail, also set the repository variables `SMTP_HOST` and `SMTP_PORT`.

To send a test email: Actions → scrape → Run workflow → tick "Send the email after this run".

## Things to know

- Rightmove's terms do not allow automated access. This reads about 15 search pages a day plus new listings, slowly, for personal use, but Rightmove may block it or change its pages. If that happens the workflow fails and GitHub emails you. Keep the repo private.
- GitHub's servers may be blocked where a home connection is not. If the workflow fails on the search step from day one, run it from a laptop instead.
- Floor area is only on some listings, so price per m² is missing for the rest.
- Rightmove's garden and parking filters rely on what the agent ticked, so the odd listing slips through or is missed.
- A listing that disappears is marked `removed` with a reason where Rightmove gives one (`sold_stc`, `let_agreed`, `withdrawn`). It stays in the database as a comparable for 180 days.

## Still to do

- Add the three email secrets above, then send a test email from the Actions tab. A preview built from the first scrape is in `reports/2026-12-29.html`; it has not been sent.
- Confirm the daily workflow runs on GitHub. Rightmove may block GitHub's servers; the first scrape (29 Dec 2026) was run from a laptop.
- Not yet tried for real: sending an email, and the price-drop and removed-listing paths (these are unit-tested only).
- The area ratings in `config.yaml` are a first guess and need your own numbers.
