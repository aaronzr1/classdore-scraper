# Classdore Scraper

Scrapes course information from Vanderbilt University's course catalog and uploads it to Redis.

The active term is **Spring 2027 (`termCode=1080`)**, configured in `pipeline_config.py`. Listing discovery explicitly requests that term; detail refreshes reject an empty or different-term baseline. Uploads reject wrong-term records, preserve existing Spring 2027 records when individual detail requests fail, and remove course keys for other terms. No database flush is used.

## File Structure

- `scraper.py` - Entry point with CLI arguments
    - calls `listings.py` - Keyword-based scraping to discover course listings
    - calls `details.py` - Scrapes detailed info for each discovered course
- `upload_to_redis.py` - Uploads scraped data to Redis with search indexing
- `.github/workflows/scrape.yml` - GitHub Actions workflow that wraps it all together

## Usage

```bash
# Scrape both listings and course details
python scraper.py

# Only scrape listings
python scraper.py -l

# Only scrape course details from discovered listings
python scraper.py -d

# Adjust concurrency and batch size
python scraper.py -c 8 -b 500
```

## Scheduling (GitHub Actions)

GitHub Actions schedules `.github/workflows/scrape.yml` from `main`. Each run checks out `data-pipeline` and syncs code from `main`, preserving the latest committed `data/`:

- **Daily full scrape** at **3:30 AM America/Chicago** — discovers Spring 2027 listings, replaces the saved listing set after successful discovery, then refreshes details. Empty, wrong-term, or failed discovery preserves the previous listing file and fails the run. The timezone follows Central daylight/standard time automatically (08:30 UTC in summer, 09:30 UTC in winter).
- **Hourly delta scrape** at **minute 17** — refreshes details for all known listings, without repeating listing discovery. This uses the listing set saved by the latest successful full scrape.

Runs are serialized so scrapes do not overlap or overwrite each other's data. Waiting runs are queued, including the daily full scrape. GitHub can delay scheduled runs; the triggering cron expression determines the scrape mode regardless of the actual start time. There is no additional random delay.

Manual runs perform a full scrape by default; select `details_only` for a delta run. `skip_scrape`, `skip_upload`, and `skip_commit` independently disable those steps. Reserve full runs for the overnight window when possible to minimize traffic.

After scraping, the workflow uploads results to Redis and commits `data/` to the `data-pipeline` branch.

Redis uploads skip unchanged courses by default, write each changed course once in batches of at most 100, and retry memory-limit rejections with bounded delays so the search index can reclaim garbage. The compressed serving snapshot is replaced atomically; an upload failure leaves the previous snapshot available. For a future term rollover, update the term code, year, and season together in `pipeline_config.py`, then complete a full scrape before resuming delta runs; changing only the term codes on old course IDs is not a valid migration.

Dependencies are installed into `.venv` with `uv`. To run the workflow regression tests locally:

```bash
uv venv
uv pip install --python .venv/bin/python -r requirements-dev.txt
.venv/bin/python -m unittest discover -s tests -v
```

## Data Files

The scraper generates two JSON files (stored on the `data-pipeline` branch):

- `data/course_listings.json` - Basic course listing info (class number, term code, keyword)
- `data/data.json` - Full course details (enrollment, schedule, instructors, etc.)

## Known Limitations

- Courses matching `*999` are skipped because 7999, 8999, and 9999 each return 300+ results, which overflow the paginator. These are mostly PhD dissertation research courses.
