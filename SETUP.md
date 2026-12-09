# Hilux Sniper: setup guide

The sniper checks Facebook Marketplace about every 10 minutes for N70 Hilux 3.0
diesels within 200 km of Perth. Claude reads each new ad and looks at up to 10
photos to decide whether it's the 2WD or the 4WD. The good ones are sent to your
phone on Telegram, with a message ready to send to the seller.

**How it works**

1. Search (ScrapeCreators API).
2. Free title filter.
3. Claude checks the text and photos.
4. Your price and score rules decide whether it's worth an alert.
5. Telegram alert.

You need about 30–40 minutes on a computer for the setup.

---

## Running costs (estimate)

| Item | What it is | Approx. per month |
|---|---|---|
| ScrapeCreators | ~4,500 searches and listing lookups | ~US$9 (25,000 credits cost US$47 and never expire) |
| Claude (Sonnet 5.5) | ~US$0.02 per listing checked, 10–20 checked a day | ~US$6–12 |
| GitHub Actions | Runs the schedule | Free (public repo) |
| Telegram | Alerts | Free |
| **Total** | | **~US$15–21** |

The script caps itself at 40 AI checks a day, set in `config.toml`. Every night
at 8pm it sends you a check-in on Telegram with what it has spent that day and
that month.

---

## Step 1: Telegram bot (5 min, on your phone)

1. In Telegram, search for **@BotFather** and open it.
2. Send `/newbot`. Give it any name, and a username ending in `bot`
   (for example `perth_hilux_sniper_bot`).
3. BotFather replies with a **token** that looks like `7012345678:AAH...`.
   Save it. This is your `TELEGRAM_BOT_TOKEN`.
4. Open your new bot and send it `hi`.
5. In a browser, go to this address, with your token in place of `<TOKEN>`:
   `https://api.telegram.org/bot<TOKEN>/getUpdates`
   Find `"chat":{"id":123456789` in the page. That number is your
   `TELEGRAM_CHAT_ID`.

## Step 2: ScrapeCreators (5 min)

This service fetches Facebook Marketplace listings for you, so your own Facebook
account is never involved.

1. Sign up at **scrapecreators.com**. You get 100 free credits, which is enough
   for testing (about 16 hours of checks).
2. Copy your API key from the dashboard. This is your `SCRAPECREATORS_API_KEY`.
3. Before you run it full-time, buy a credit pack. The 25k pack lasts roughly
   5 months.

## Step 3: Claude API key (5 min)

1. Go to **console.anthropic.com** and sign up.
2. Under **Billing**, add US$10 of credit. Then go to **Limits** and set a
   monthly spend limit (for example US$20) so it can't run away.
3. Under **API Keys**, create a key. This is your `ANTHROPIC_API_KEY`.

## Step 4: GitHub, which runs it every 10 minutes for free (15 min)

1. Create a free account at **github.com**.
2. Click **+** and choose **New repository**. Name it `hilux-sniper`, choose
   **Public**, and click **Create**.
   - Public matters: scheduled runs are free and unlimited on public repos.
     Your API keys stay hidden (Step 6). The logs only show counts and listing
     numbers, not what you're hunting for.
   - If you'd rather keep it private, the free allowance is 2,000 minutes a
     month. Change `*/10` to `*/25` in the workflow file so it only checks every
     25 minutes.
3. On the repository page, click **uploading an existing file**. Drag in
   `sniper.py`, `config.toml` and `SETUP.md`, then click **Commit changes**.
4. Click **Add file → Create new file**. For the name, type exactly
   `.github/workflows/sniper.yml`. The slashes create the folders. Paste in the
   contents of `sniper.yml` and click **Commit changes**.

## Step 5: Add your keys as secrets

In the repository, go to **Settings → Secrets and variables → Actions → New
repository secret**. Add these four, with names written exactly like this:

| Name | Value |
|---|---|
| `SCRAPECREATORS_API_KEY` | from Step 2 |
| `ANTHROPIC_API_KEY` | from Step 3 |
| `TELEGRAM_BOT_TOKEN` | from Step 1 |
| `TELEGRAM_CHAT_ID` | from Step 1 |

## Step 6: Switch it on

1. Open the **Actions** tab. If GitHub asks, click **I understand… enable them**.
2. Click **marketplace-sniper**, then **Run workflow**, then **Run workflow** again.
3. After about a minute, open the run to check it went green. Any good Hilux
   listings that are already up will arrive on Telegram, because the first run
   also checks existing ads.
4. From then on it runs by itself about every 10 minutes. GitHub sometimes
   starts runs a few minutes late during busy periods.

> GitHub pauses scheduled runs on a repo that has had no changes for 60 days.
> It emails you first. Click the link in that email, or edit any file, to keep
> it going.

---

## Tuning it

Everything is in `config.toml`. Edit it on GitHub with the pencil icon and
commit. Changes take effect on the next run.

- **Prices:** the max price for 2WD, 4WD and "unknown" is under
  `[searches.rules.*]`. These are starting guesses, so set them to what you'd
  really pay.
- **How picky it is:** `min_deal_score` (1–10). On the AI's scale, 5 means a
  fair market price and 8 or more means clearly cheap. The 4WD is set to 7 so
  you only hear about cheap ones.
- **Too many alerts?** Raise the scores. **Too few?** Lower them, or raise the
  max prices.
- **Search area:** change `radius_km`, or `lat`/`lng` to search around somewhere
  else.
- **Hunting something else later:** copy the whole `[[searches]]` block and
  change the query, brief, variants and rules. For example, PS5 disc vs digital
  works the same way.

## Alternative: run it on your own computer

If you have a PC that's always on, you can skip GitHub and check every 5
minutes. You need Python 3.11 or newer.

```
# Windows PowerShell: set your keys for this session
$env:SCRAPECREATORS_API_KEY="..."; $env:ANTHROPIC_API_KEY="..."
$env:TELEGRAM_BOT_TOKEN="..."; $env:TELEGRAM_CHAT_ID="..."

python sniper.py --check            # tests all keys (uses 1 credit)
python sniper.py --test-telegram    # sends a fake alert to your phone
python sniper.py --assess https://www.facebook.com/marketplace/item/123.../   # AI check on one ad
python sniper.py --loop 5           # run forever, every 5 minutes
```

Tip: use `--assess` on a few Hilux ads where you already know the answer. It's
the quickest way to see how reliably it picks 2WD from 4WD.

## Good to know

- **Messaging stays manual.** It drafts the message and you tap send. Automated
  messaging is what gets Facebook accounts flagged.
- **Terms of use.** Facebook's terms don't allow automated data collection.
  Using a third-party data provider keeps your own account out of it, but it's
  your call.
- **Treat "unknown" alerts as a prompt to ask.** The 2WD Hi-Rider looks the same
  as the 4x4 from outside. When the photos don't settle it, the drafted message
  asks the seller.
