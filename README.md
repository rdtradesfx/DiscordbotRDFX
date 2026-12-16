# Weekly Viral Short-Form Videos → Discord

A free GitHub Actions bot. Every Sunday at 09:00 UK time it:

1. **Finds viral short videos** (Instagram Reels, TikTok and YouTube Shorts) with text on screen in the business, money, motivation and relatable niche, and posts the top 10 to Discord with views, likes, shares (when available), outlier score and the hook. Off-topic videos (dogs, dancing, ads) are dropped by a niche-relevance check.
2. **Writes 10 fresh, original hooks** for 7-second b-roll clips in your style, using your own best hooks as the style guide. It never repeats your hooks, a hook it already sent, or a hook it just scraped.

## What you get in Discord

1. `**CONTENT IDEAS**` with the date range actually searched and where the 10 reels came from (which filters).
2. Up to 10 embeds: hook as the title, Views, Likes (with %), Outlier score, Shares and Comments when known, Length, the reel link and the cover image.
3. `FRESH HOOKS · 7-SEC B-ROLL`: original hooks, each with its topic, who would share it and why, and a b-roll idea.

## How the search works

- Searches the **last 30 days first**. If fewer than 10 reels qualify it widens step by step: lower views, then 60 and 90 days, then longer clips (see `tiers`). A reel is always taken from the best tier it qualifies for, so strong reels come first and the message says which filters were needed.
- **Short clips:** both Apify scrapers return the video length, so the first tiers only take clips up to 20 to 30 seconds. Clips with an unknown length are not excluded.
- **B-roll detection:** with `ANTHROPIC_API_KEY`, one Claude vision call per cover frame returns the on-screen text, whether it is b-roll with text or a talking head or meme, and the topic. Talking heads, memes and screen recordings are skipped in the first tiers. Without the key, only the text is read (easyocr) and this check is skipped.
- **Ranking:** by outlier score (views ÷ followers). If the scraper returns share counts for most reels, it ranks by share rate first.
- **Shares:** Instagram does not publish share counts everywhere. The hashtag scraper's reel output includes them; the account scraper's does not. When a reel has no share count it shows no Shares field, and the Discord message says how it was ranked.
- Hidden like counts are not penalised.
- Reels already sent (`sent.json`) are skipped, and so is any hook that repeats an earlier one.

## Setup

### 1. Files in your repo
Put all of these at the top level, except the workflow:
`main.py`, `hooks.py`, **`sources.py`**, `hook_library.json`, `hook_prompt.md`, `config.json`, `requirements.txt`, `sent.json`, `README.md`
and `.github/workflows/weekly.yml`.

### 2. Allow the workflow to commit
Repo → **Settings → Actions → General → Workflow permissions** → **Read and write permissions** → Save.

### 3. Secrets
Repo → **Settings → Secrets and variables → Actions → New repository secret**.

| Secret | Needed for |
|---|---|
| `APIFY_TOKEN` | Required. Apify Console → Settings → API & Integrations |
| `DISCORD_WEBHOOK` | Required. Channel → Edit Channel → Integrations → Webhooks |
| `ANTHROPIC_API_KEY` | Optional but needed for niche-relevance checks, fresh hooks, b-roll detection. console.anthropic.com → API Keys |
| `YOUTUBE_API_KEY` | Optional, free. Adds YouTube Shorts. Google Cloud Console → new project → enable "YouTube Data API v3" → Credentials → Create API key |

### 4. Test
**Actions → Weekly content ideas → Run workflow**.

## Where videos come from

- **Instagram** (Apify): your hashtags and accounts, plus a built-in list of creators from your example reels.
- **TikTok** (Apify `clockworks/tiktok-scraper`): hashtags, search phrases and creators from `config.json` → `tiktok`. TikTok returns share counts, saves and comments.
- **YouTube Shorts** (free YouTube API): searches in `youtube.queries`, keeps only videos of 60 seconds or less.
- **Creator snowball:** creators whose videos made your top 10 are scraped automatically next week (`auto_creators`), so the bot gets better at finding your niche over time.
- **Ranking:** a blend of outlier score (views ÷ followers) and share rate. When a platform gives no share count, like rate stands in.
- **Calibration:** in your 17 example reels, sends ran from 6.7% to 47% of likes, median 14%. Shares in Discord show as "x% of likes" so you can compare against that.

## Teaching the bot your hooks

Open `hook_library.json`. Each entry has:

```json
{
  "text": "the hook exactly as written",
  "category": "motivation | business | relatable | funny | controversial",
  "pattern": "short_name_for_the_mechanic",
  "why": "one or two sentences on why it works",
  "share_trigger": "who sends it to whom"
}
```

Add your new best hooks there. A plain string also works (`"hooks": ["my hook"]`). The bot uses `pattern`, `why` and `share_trigger` to learn the mechanic and refuses to repeat the text. `banned_terms` is a list of words no generated hook may contain (pips, FVG, prop firm and so on).

To change how the writer thinks (audience, voice, rules, compliance), edit `hook_prompt.md`. Keep the `{{N}}`, `{{LIBRARY}}` and `{{BANNED_TERMS}}` placeholders; the bot fills them in.

## Adding hashtags and accounts

Edit `config.json`. No `#` or `@` needed:

```json
"hashtags": ["tradingpsychology", "relatable", "workmemes"],
"accounts": ["someaccount", "anotheraccount"]
```

The post cap is split evenly across all sources. For genuinely viral reels, accounts of big creators in your niche beat hashtags.

`config.example.json` shows every setting. You only need to copy the ones you want to change; anything missing uses the built-in default.

## Config reference

| Key | Default | Meaning |
|---|---|---|
| `max_posts_total` | 300 | Hard cap on reels scraped per run (your cost control) |
| `tiers` | see file | Filters, best first. Each: `min_views`, `min_like_ratio`, `days_back`, `max_duration` (seconds), optional `broll_only` |
| `top_n` | 10 | Reels posted |
| `fresh_hooks` | 10 | Original hooks written per run. `0` turns it off |
| `broll_only` | true | Skip talking heads, memes and screen recordings (needs the Claude key) |
| `require_screen_text` | true | Skip reels whose cover has no overlaid text. If false, falls back to the caption |
| `rank_by` | auto | `auto`, `outlier` or `shares` |
| `max_words` | 30 | Longest on-screen text allowed |
| `vision_model` / `hook_model` | haiku / sonnet | Models for reading covers and writing hooks |
| `max_ocr_images` | 150 | Max cover frames read per run |

## Cost

Each run logs the Apify cost and projects it to a month (x4.35). If it would exceed `apify.monthly_credit_usd` (default $5), a warning appears in Discord; lower `max_posts_total`. Claude usage (up to 150 small image reads plus one hook-writing call) should come to pennies a run. Check the Apify pricing tab for each actor and update `apify.est_usd_per_1000` if the rates differ.

## Troubleshooting

- **Fewer than 10 reels:** the message shows where they dropped out, for example `212 scraped → 41 last 30 days → 12 100K+ views → 9 ≥3% likes`, and what was rejected after reading covers (no text on screen, not b-roll, repeat). Add more sources or loosen `tiers`.
- **"Only 6 of 10 fresh hooks passed the repeat/brand checks":** the writer's drafts were rejected as repeats, too long or off-brand. Hooks repeat less as `hook_library.json` grows; running it again also helps.
- **No Shares field:** the scraper did not return share counts for that reel (YouTube never does).
- **Run fails in under a minute with only "exit code 1":** a bot file is missing from the repo. The workflow now has a check step that names the missing file.
- **TikTok or YouTube missing:** the Discord message lists warnings. TikTok needs Apify credit; YouTube needs the `YOUTUBE_API_KEY` secret.
- **Workflow can't push `sent.json`:** redo step 2.
- GitHub may delay scheduled runs by a few minutes, and disables scheduled workflows in repos with 60 days of no activity. The weekly `sent.json` commit keeps it active.
