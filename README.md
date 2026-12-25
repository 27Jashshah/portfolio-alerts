# Portfolio alerts

Pushes to your phone through Pushover when:

- **a holding moves 10% in a day**, up or down, against the previous close (pre-market and
  after-hours included for US names). It pushes again only at each further 5 points
  (15%, 20%, ...) or if the direction flips;
- **the hourly Claude news task flags something important.** That task writes a row into the
  Notion database "Alert hub"; this script delivers it;
- the GitHub token that cron-job.org uses is about to expire, the holdings list has gone
  stale, or the price feed has been down for a while.

It never places orders and it holds no portfolio data: holdings and state live in Notion,
secrets live in GitHub.

```
cron-job.org ──POST──▶ GitHub Actions (alerts.yml) ──▶ alerts.py
                                                        ├─ Notion "Alert hub": HOLDINGS, STATE, Pending rows
                                                        ├─ Yahoo Finance chart feed: prices
                                                        └─ Pushover: your phone
Claude hourly task ──▶ Notion "Alert hub" (keeps HOLDINGS current, adds news rows)
```

## Setup (once)

### 1. Pushover
1. Install the Pushover app and create an account.
2. On pushover.net, your **User Key** is on the dashboard.
3. "Create an Application/API Token", name it e.g. `Portfolio alerts`. Copy the **API Token**.

### 2. Notion
1. notion.so/profile/integrations → **New integration** → type Internal → copy the secret.
2. Open the **Alert hub** database → `•••` → **Connections** → add that integration.
3. The database id is `43d089181e8981dbb219d19d1b35fb49`.

### 3. GitHub
1. Create a repository and push these files to `main`.
2. Settings → Secrets and variables → Actions → **Secrets**:

   | Secret | Value |
   |---|---|
   | `PUSHOVER_APP_TOKEN` | the API Token from step 1.3 |
   | `PUSHOVER_USER_KEY` | the User Key from step 1.2 |
   | `NOTION_TOKEN` | the integration secret from step 2.1 |
   | `NOTION_DB_ID` | `43d089181e8981dbb219d19d1b35fb49` |

3. Private repository only: under **Variables** add `LOG_DETAIL` = `1` so run logs name the
   tickers. Leave it out of a public repository, where logs are public.

### 4. Test
Actions → **alerts** → Run workflow → mode **selftest**. The log should show four `OK` lines
and your phone should get "Portfolio alerts: test". Each `FAIL` line says what to fix.
If the Notion line fails with a message about data sources, add one more secret,
`NOTION_DATA_SOURCE_ID` = `43d08918-1e89-81e3-a3b3-000b9a449006`.

### 5. cron-job.org
Same recipe as LMAM and R2F.

1. GitHub → Settings → Developer settings → Fine-grained tokens → new token, **only this
   repository**, permission **Actions: Read and write**. Put today's date in
   `config.json` as `pat_created` (and `pat_lifetime_days` if not 90): the script then
   reminds you a week before it expires.
2. Create the job:
   - URL `https://api.github.com/repos/27Jashshah/<repo>/actions/workflows/alerts.yml/dispatches`
   - Method `POST`, body `{"ref":"main"}`
   - Headers
     ```
     Authorization: Bearer <token>
     Accept: application/vnd.github+json
     X-GitHub-Api-Version: 2022-11-28
     Content-Type: application/json
     ```
   - Schedule: see below. "Test run" should answer 204.

## How often to run it

A run takes about 15 seconds, but GitHub bills every run in a **private** repository as one
full minute, and a free account gets 2,000 minutes a month. Public repositories are free.

| Schedule (UK time, Mon–Fri) | Runs a month | Private repo |
|---|---|---|
| Every minute, 08:00–01:00 | about 22,000 | no: public repo only |
| Every 5 minutes, 08:00–01:00 | about 4,400 | no |
| Every 5 minutes, 14:30–21:00 (US regular hours) | about 1,700 | yes |
| Every 10 minutes, 09:00–22:00 | about 1,700 | yes |

Nothing in this repository or its logs identifies the portfolio (as long as `LOG_DETAIL`
is unset), so making it public to get every-minute checks is safe. The US window that
matters is 09:00–01:00 UK (pre-market to after-hours); London funds trade 08:00–16:30.
Outside those hours a run only delivers outbox rows.

## Settings (`config.json`)

| Key | Default | Meaning |
|---|---|---|
| `move_pct` | 10 | first alert at this % move against the previous close |
| `step_pct` | 5 | alert again at each further step |
| `confirm_bars` | 2 | one-minute prices in a row that must agree before alerting |
| `outbox_max_age_hours` | 3 | a Pending row older than this is marked Expired instead of sent |
| `holdings_stale_days` | 4 | warn if HOLDINGS has not been refreshed for this long |
| `feed_fail_runs` | 30 | warn after this many runs in a row without any price |
| `link_template` | Yahoo quote page | where a tap on a move alert goes |
| `pat_created`, `pat_lifetime_days`, `pat_warn_days` | "", 90, 7 | token expiry reminder |

## Sending your own push
Add a row to Alert hub: **Name** = title, **Body** = text, **Status** = Pending,
optionally **Priority** = high and a **Link**. The next run delivers it.

## Holdings
The HOLDINGS row is a comma-separated list of Yahoo symbols (`AMD`, `MOG-A`, `VUAG.L`).
The hourly Claude task rewrites it from IBKR whenever your positions change and stamps it
with `#synced <date>` once a day (entries starting with `#` are ignored). You can also edit
it by hand.

## Tests
```
python3 -m unittest discover -s tests -v
python3 alerts.py --mode dry-run      # needs the four secrets in the environment; prints, sends nothing
```

## Known limits
- Prices come from Yahoo Finance's public chart feed, which is unofficial. If it blocks or
  rate-limits the runner, the script backs off for 10 minutes and, after 30 empty runs,
  pushes "Price feed is down".
- A move is measured against the previous regular close, so an after-hours earnings jump
  counts on the day it happens and again the next morning only if it reaches a new step.
- Exchange holidays are not modelled; the feed simply returns no new price.
- News alerts arrive at most hourly (the Claude task) plus one cron interval.
