# DiscordbotRDFX
Weekly Viral Reels → Discord

A free GitHub Actions bot. Every Sunday at 09:00 UK time it scrapes Instagram reels via Apify, keeps the
outliers, reads the on-screen text from each cover frame, and posts the top 10 to a Discord channel
as content ideas.

How it works

	1. 	Scrapes reels for the hashtags and accounts in config.json (capped at max_posts_total, default 300).
	2. 	Filters: posted in the last 7 days, reels only, views ≥ floor, likes/views ≥ 3%, not already in sent.json.
	3. 	Looks up follower counts for the survivors and ranks by outlier score = views ÷ followers.
	4. 	Reads the text on the cover frame (Claude vision if ANTHROPIC_API_KEY is set, otherwise easyocr, falling back to the caption). Keeps hooks under 25 words.
	5. 	If fewer than 10 pass, the views floor steps down 100K → 50K → 25K. The Discord message says which floor was used.
	6. 	Posts **CONTENT IDEAS** + date range, then 10 numbered embeds (hook, views, likes, outlier score, reel link, thumbnail attached as an image because Instagram CDN links expire). Embeds are split across messages if Discord's 10-embed / 6000-character limits would be exceeded.
	7. 	Commits the new post IDs to sent.json so nothing is sent twice.

Errors, empty Apify results and cost warnings are posted to Discord, so it never fails silently. Each Apify call is retried once.

Setup

1. Put the files in a GitHub repo

Create a private repo and commit: main.py, config.json, requirements.txt, sent.json, README.md
and .github/workflows/weekly.yml.

2. Allow the workflow to commit

Repo → Settings → Actions → General → Workflow permissions → select Read and write permissions → Save.
(Needed so the Action can commit sent.json back.)

3. Add the secrets

Repo → Settings → Secrets and variables → Actions → New repository secret.

Secret	Required	Where to get it
APIFY_TOKEN	Yes	Apify Console → Settings → API & Integrations → Personal API token
DISCORD_WEBHOOK	Yes	Discord channel → Edit Channel → Integrations → Webhooks → New Webhook → Copy Webhook URL
ANTHROPIC_API_KEY	Optional	console.anthropic.com → API Keys. Gives much better text-on-screen reading than easyocr and costs pennies per run. Leave it out to use free easyocr.

4. Test it

Repo → Actions → Weekly content ideas → Run workflow. Check Discord. The first run with easyocr is slower
(it downloads OCR models); later runs reuse a cache.

Adding hashtags and accounts

Edit config.json:

"hashtags": ["tradingpsychology", "entrepreneurmindset", "relatable", "forextrader"],
"accounts": ["someaccount", "anotheraccount"]

No # or @ needed (they're stripped if you include them). The post cap is split evenly across all sources, so
adding more sources means fewer posts per source, not a bigger bill.

Config reference

Key	Default	Meaning
max_posts_total	300	Hard cap on posts scraped per run (this is your cost control)
days_back	7	Only posts newer than this
views_floors	[100000, 50000, 25000]	Tried in order until top_n reels pass
min_like_ratio	0.03	Likes ÷ views minimum
max_words	25	Max words in the hook
top_n	10	Reels posted
max_profile_lookups	80	Max accounts looked up for follower counts
max_ocr_images	150	Max cover frames read per run
claude_model	claude-haiku-5-5	Model used for vision OCR
apify.monthly_credit_usd	5.0	Your Apify free monthly credit, used for the cost warning

Cost

Each run logs the Apify cost (Apify's reported usage where available, otherwise an estimate from per-item rates)
and projects it to a month (×4.35 weekly runs). If the projection exceeds monthly_credit_usd, a warning is
added to the Discord message. If that happens, lower max_posts_total.

Check the real per-1,000-result prices on each actor's Apify page and update est_usd_per_1000 in
config.json if they differ from my defaults. Prices change.

Troubleshooting

	•	Nothing posted and no error: check the Actions run log. The gate step skips the off-hour cron on purpose.
	•	"Apify returned no posts": an actor may have changed its input fields or been rate limited. The error text is in Discord.
	•	Outlier scores show "n/a": the follower lookup failed (a warning is shown). Reels are then ranked by views only.
	•	Workflow can't push sent.json: redo step 2.
	•	Why two cron lines? GitHub schedules in UTC only. Running at 08:00 and 09:00 UTC and skipping whichever
isn't 09:00 in London keeps it on UK time through daylight saving.
	•	GitHub may delay scheduled runs by a few minutes during busy periods, and disables scheduled workflows in repos
with no activity for 60 days. The weekly sent.json commit keeps the repo active.
