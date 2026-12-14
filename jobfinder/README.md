# jobfinder

Job search across Himalayas, LinkedIn, Indeed and Dice, plus your job-alert emails and replies in Gmail. Data goes into your PostgreSQL and updates go to Telegram. It runs as one container, built from `../jobfinder.dockerfile`. The header of that file is the full reference: build, deploy, API, environment.

## First deploy

```
cp jobfinder/JobFinder.sh /path/to/your/scripts/        # next to ShareBox.sh (it uses lib/telegram.sh too)
cp jobfinder/JobFinder.env.example /root/.secrets/JobFinder.env && chmod 600 /root/.secrets/JobFinder.env
nano /root/.secrets/JobFinder.env                       # JOBFINDER_DB_PASSWORD, ADMIN_USER, ADMIN_PASSWORD, ...
nano JobFinder.sh                                       # PgContainer / PgNetwork = your Postgres container and its network
./JobFinder.sh createdb                                 # one time
./JobFinder.sh dbcheck                                  # optional: tests DNS, TCP, login and tables step by step
./JobFinder.sh
```

If the container can't reach Postgres, `./JobFinder.sh dbcheck` says which step fails and why (wrong network or
container name, port, pg_hba.conf, password, or a missing database), and `./JobFinder.sh logs` shows the full error.

Then open http://127.0.0.1:8088 (change it with `HOST_PORT` / `HOST_IP`; the app's own listen port is `PORT`, default 8080, e.g. `PORT=9090 HOST_PORT=9090 ./JobFinder.sh`) and log in as `ADMIN_USER`.

## Accounts

Every page needs a login. Each account has its own jobs, applications, follow-ups, saved searches, watched companies,
job board sign-ins, Gmail, Telegram settings, schedule and API keys (its own PostgreSQL schema, plus its own folder under
`/data/users/` for browser profiles and the Gmail token). Scans run for every enabled account, one after another.

- **ADMIN_USER / ADMIN_PASSWORD** in JobFinder.env create the admin account on start. It keeps the data from before
  accounts existed, and it's the only account that uses `<SITE>_EMAIL/_PASSWORD`, `TELEGRAM_BOT_TOKEN` and
  `JOBFINDER_API_KEY` from the env file. The env password always wins, so changing it and redeploying resets it.
- **Users** (admins only): add accounts, set passwords, make admin, disable, or delete an account with all its data.
  Or from the host: `./JobFinder.sh adduser <name> [--admin]`, `./JobFinder.sh passwd <name>`, `./JobFinder.sh users`.
- **Account**: change your password and create or revoke API keys. A key is shown once and acts as your account.
- Other users sign in to LinkedIn, Indeed and Dice by typing their email and password on the sign-in page; passwords
  are never stored. Telegram: each account needs its own bot token (two accounts polling one bot would steal each
  other's commands).
- Behind https (e.g. SWAG), set `COOKIE_SECURE=1` so the login cookie is https-only.
- **Open sign-ups:** `ALLOW_SIGNUP=true` adds **Create an account** to the login page. Anyone who can reach the page
  can then make an ordinary (non-admin) account, which opens on its Profile page. Each address can make at most
  `SIGNUPS_PER_HOUR` accounts an hour (default 3). Admins can still disable or delete any account under **Users**.
  Leave it `false` (the default) when Job Finder is reachable from the internet and you don't want strangers in.

## Jobs list: fit score, logos and filters

- **Fit (0–100)** shows next to each role; hover it (or open the job) for the reasons. It scores the title against your
  Profile's target titles and your search phrases (40), how many of your Profile skills the posting mentions (35),
  remote (10) and pay against your pay floor (15). Sort by **Best fit**, or pick **Good fit or better** to hide the rest.
  Scores update by themselves when you change your Profile, criteria or pay floor.
- **Logos** are linked from the job site (LinkedIn, Himalayas, Indeed and Dice when they show one), never downloaded.
  Companies without one show their initials.
- **Defaults**: Profile → Jobs list defaults sets how the list starts out (sort, fit, source, remote only) each time
  you open Jobs. Filters you pick there still apply until you leave the page.
- **Filters apply as you change them**: ticking Remote or picking a sort updates the list straight away, and typing in
  the search box updates it when you pause.

## Résumés, cover letters and Auto apply

- **Profile → Résumé and cover letter defaults**: tailor the résumé with AI or use your base résumé as is; write a
  cover letter with AI or not; and whether to write new ones when a job already has them.
- **Résumé** on each row of the Jobs list makes them that way in the background; download links appear in the row.
  A job's own page still has every choice by hand.
- **Auto apply** on each row opens a page where Job Finder's own browser (on the server) goes through the
  application while you watch:
  - it makes the résumé/cover letter first if the job has none, opens the posting (signed in for LinkedIn, Indeed
    and Dice when you are) and clicks Apply;
  - fills what it knows from your Profile (name, contact, links, work authorization, sponsorship, salary, start date,
    voluntary questions…), your saved answers and the job's Application questions, and attaches the files;
  - **stops** for any required question it has no answer for (answer on the page; tick "Save to my standard
    answers" so next time it knows), for consent boxes, sign-ins, account creation and human checks (do those by
    clicking and typing in the browser view), and when it can't find Next or Submit;
  - **never presses the final Submit**: you press **Submit application**. When the site confirms, the job is marked
    Applied and added to Applications.
- **Learned answers** (Profile → Learned answers): every question Auto apply couldn't answer is kept with the answer
  you gave, and used the next time the same or a similar question comes up. The closest choice is picked when the
  wording differs ("White" → "White (Not Hispanic or Latino)"), and your one Race/ethnicity answer on the Profile
  covers forms that ask it as one question or as two (Hispanic yes/no plus race). Answer waiting ones ahead of time.
- **Himalayas links**: Himalayas' API only gives its own page, and Himalayas only shows where to apply to someone
  signed in. So after each job scan, Job Finder opens up to 25 Himalayas jobs (best fit first) with your saved
  Himalayas sign-in and replaces the link with the employer's own application link (the Himalayas page is kept for
  posting checks). Jobs where none is found are tried again after 3 days. Auto apply does the same for any job still
  on a Himalayas link, and follows a second Apply button on the employer's page.
- **Human checks** (Cloudflare, reCAPTCHA and the like) are built to turn away automated browsers, so they can't be
  completed in Auto apply's browser view, and Job Finder doesn't try to get around them. Auto apply stops and says so;
  finish that application in your own browser.
- **Overnight preparation** (Profile): between 6 PM and 6 AM (your hours), it writes the résumé and cover letter for
  jobs you haven't applied to with fit 80 or more, best first, one at a time, so Auto apply starts straight away.
- While documents are being written, the Jobs list and the job page show the part being written ("Résumé – Skills",
  "Cover letter – Paragraph 2").
- It handles ordinary web forms well. Sites built from custom widgets (Workday, some iCIMS forms) often need you to
  click through parts in the browser view. One Auto apply runs at a time per account; it closes after 30 idle minutes.

## Chrome extension (Auto apply for Himalayas jobs, in your own browser)

Profile → **Chrome extension** → **Download for Chrome**: a zip set up for this server with its own API key (listed
under Account; revoke it there). Unzip it, open `chrome://extensions`, turn on Developer mode, click **Load unpacked**
and pick the `jobfinder-chrome` folder. Chrome only installs from a web page through the Web Store, hence the steps.

With it installed, **Auto apply** on a Himalayas job opens in your browser: the extension reads the employer's
application link off the Himalayas page (ignoring Himalayas' sales pop-up), saves it to the job, goes to the employer's
site and fills in the application from your Profile, learned answers and documents. Anything it can't answer is
outlined in red and asked in a small panel (your answer is saved to Learned answers). Any "I'm human" check is yours to
tick, like always; it waits. It never presses Next or Submit: you do. When the site confirms, the job is marked Applied.
If Job Finder sits behind a proxy, it takes its address from the proxy's X-Forwarded-Host/Proto headers, or set
`PUBLIC_URL` in JobFinder.env.

## Run on Kubernetes (several Ollama nodes)

Settings → AI → Kubernetes. List your Ollama nodes (one per line, or `OLLAMA_NODES` in JobFinder.env) and tick
**Run on Kubernetes**. Until it's ticked, everything uses `OLLAMA_URL` exactly as before.

- Each request goes to the least busy node that answers and has the model; a node that stops answering is rested for
  5 minutes and the request moves to another. With no node answering, it falls back to `OLLAMA_URL` (untick that to
  stop instead).
- Preparation (overnight and Prepare now) writes one job per working node at the same time, so 4 nodes ≈ 4× as many
  jobs per night. Writing quality doesn't change: it's the same model.
- Each node needs the writing model (e.g. `gemma3:12b`, about 8 GB, plan 12 GB+ with the 16k context) and the
  sorting model pulled, and must be reachable from this server. Address nodes individually (a per-pod Service or
  node IP), not one load-balanced Service, so each job lands on its own node. The node table on the Settings page
  shows which nodes answer and have the model.

## Schedules

Settings → Schedule has two schedules: **job sites** (Himalayas, LinkedIn, Indeed, Dice and posting checks) and
**Gmail** (job-alert emails and replies). They run separately, so job sites can be scanned often without using any of
Gmail's API quota. **Scan now** in the top bar does both; Settings has buttons for each on its own.

## Commute radius (onsite and hybrid jobs)

On **Profile → Commute**, set a radius in miles. Onsite and hybrid jobs farther than that from home are hidden from the
Jobs list, the API and Telegram; remote jobs always show. Home is your Profile **Location** unless you fill in Home.
The Jobs list shows each onsite/hybrid job's distance and has **Show outside my radius** to see the hidden ones.

- Distances are straight-line miles to the closest of a job's locations.
- Locations are matched against a bundled list of about 21,000 US towns (`app/jobfinder/data/us_places.csv.gz`, from
  [GeoNames](https://www.geonames.org/), CC BY 4.0), so almost nothing needs the internet. A town not in the list is
  looked up once on OpenStreetMap's Nominatim during a scan and remembered. `GEOCODER=off` in JobFinder.env turns
  those lookups off.
- Jobs listed only as "United States" or a whole state can't be placed; choose whether to show or hide those.

## Time zone

Every time shown (pages, Telegram, the run history), Telegram quiet hours, follow-up due dates and the scan schedule
use `TIMEZONE` from JobFinder.env. Times are still stored in UTC, so changing it never changes your data.

| `TIMEZONE=` | What you get |
|---|---|
| *(empty)*, `ET` or `auto` | US Eastern, switching between EST and EDT automatically (the default) |
| `EDT` | EDT (UTC-4) all year, no switch in November |
| `EST` | EST (UTC-5) all year, no switch in March |
| `UTC`, `America/Chicago`, `Europe/London`, … | any tz database name |

An account can still give its scan schedule a different zone under **Settings → Schedule**; leave that box empty to
follow `TIMEZONE`. Change `TIMEZONE`, then run `./JobFinder.sh` to redeploy.

## Where each account's files live

Everything an account keeps as files is in `data/accounts/<username>/` on the docker host (`/opt/port/JobFinder/data`):
`browser/` (saved site sign-ins), `gmail_credentials.json` and `gmail_token.json`, `documents/` (copies of résumés and
cover letters) and `apply/`. Jobs, settings and everything else are in each account's own PostgreSQL schema.

Before this layout, the first account used the top of the data folder and others `data/users/u_<number>/`. To move
them: `./JobFinder.sh migrate --dry-run` shows what would move, `./JobFinder.sh migrate` moves it (it stops Job Finder
while files move, never overwrites anything, and is safe to run again), then `./JobFinder.sh` starts it again. A full
redeploy (`./JobFinder.sh`) also runs the move on its own. Until an account has been moved, it keeps using its old
folder, so nothing breaks in between.

## Server settings (admins only)

The AI models, the Ollama address and the Kubernetes nodes are set once for the whole server under Settings → AI and
only admins see them; so are the scan limits (how many job pages a scan opens). Everything else on Settings is each
account's own.

## AI, saved passwords and importing

- **AI (Ollama):** set `OLLAMA_URL` and `OLLAMA_MODEL` in JobFinder.env, redeploy, then Settings -> Gmail ->
  "Sort replies with AI" and **Test the AI**. Without it, replies are sorted by keyword rules.
- **Saved job-site logins:** Profile -> Site sign-ins -> "Saved login" (LinkedIn, Indeed, Dice, Himalayas). Passwords
  are encrypted with `JOBFINDER_SECRET_KEY` (the script adds one to JobFinder.env on first run; keep it) and are only
  used for that account's automatic re-sign-in. Choose "Also sign in again with my password" to use them.
- **Profile, tailored résumés, cover letters, application answers:** fill in **Profile** (your base résumé and
  standard answers). On any job page: "Tailor my résumé with AI", "Write a cover letter with AI", and "Draft answers"
  for pasted application questions. Everything can be edited and downloaded as Word or text, and each save also writes
  a Word copy under `documents/` in the account's data folder (`/opt/port/JobFinder/data/...` on the host).
  Bigger local models write noticeably better résumés; 14B+ is a good start.
- **Pay:** when a site doesn't list pay, it's read from the posting's text (ranges, "$X/hr", pay tables by state;
  bonuses, stipends and funding amounts are skipped). Jobs already stored are re-read once on the next scan. Fix any
  job's pay by hand on its page. **Profile -> Pay** sets your base salary and how far below it a job may pay before
  it's hidden from Jobs, the API and Telegram (hourly x 2,080).
- **Import from the Claude-hosted page:** there, Settings -> Export everything (.json); here, Account -> Import, or
  `./JobFinder.sh import job-finder-export.json [user]`. Safe to repeat.

In Settings:

1. **What to search for:** phrases, sources (Dice included), exclusions.
2. **Saved searches:** paste search addresses from LinkedIn, Indeed or Dice.
3. **Profile → Site sign-ins → Sign in…:** enter your email and password, then the code the site emails or texts you.
4. **Telegram:** bot token, chat IDs, which events to send, digest, quiet hours, bot commands, and a test button.
5. **Gmail → Connect Gmail…:** paste your OAuth client JSON, open the Google link, then paste back the address you land on.

## Signing in over the API

```bash
H="X-Api-Key: jf_…"; U=http://127.0.0.1:8088      # a key from Account -> API keys (or JOBFINDER_API_KEY for ADMIN_USER)
curl -s -H "$H" -H 'Content-Type: application/json' -d '{"email":"me@example.com","password":"…"}' $U/api/logins/linkedin/start
# {"site":"linkedin","state":"code_required","message":"The site sent you a code. Send it with /code."}
curl -s -H "$H" -H 'Content-Type: application/json' -d '{"code":"123456"}' $U/api/logins/linkedin/code
# {"site":"linkedin","state":"signed_in",...}
curl -s -H "$H" $U/api/logins/linkedin/screenshot -o step.png          # what the page shows at any step
curl -s -H "$H" --data-binary @linkedin-cookies.json $U/api/logins/linkedin/cookies   # when a site shows a CAPTCHA
```

You can do the same in Telegram: `/signin linkedin` uses the email and password from the secrets file; `/code linkedin 123456` sends the code; `/check linkedin` checks the result. From the terminal, run `./JobFinder.sh signin linkedin`.

## Tests

```
pip install -r jobfinder/requirements.txt playwright pytest && playwright install chromium
DATABASE_URL=postgresql://…/scratch_db pytest jobfinder/tests       # the tests drop and recreate the schema
```

## Changing the logo and its spacing

### Login page spacing

Everything is in the `<style>` block near the top of `app/jobfinder/web/templates/signin.html` (the login page).
`signup.html` (Create an account) has the same two lines; change both so the pages match.

```css
.logo { width:min(320px, 75vw); ... margin:0 auto -28px; ... }
.card { ... padding:17px 26px 26px; ... }
```

As shipped, the bottom of the logo's swoosh just touches "Welcome back". The box's top edge sits the same distance
above "Welcome back" (about 27px) as the Log in button sits above the box's bottom edge.

| To change | Edit | Effect |
|---|---|---|
| Where the box's top edge sits | `17px`, the first number in `.card { padding:... }` | Bigger raises the box's top edge (the logo sits deeper in the box). |
| Gap between the logo and "Welcome back" | `-28px` in `.logo { margin:... }` | Less negative (e.g. `-30px`) opens a gap; more negative makes the logo overlap the text. |
| Space under the Log in button | `26px`, the last number in `.card { padding:... }` | Bottom gap of the box. |
| Logo size | `320px` in `.logo { width:... }` | Bigger or smaller logo. The `75vw` caps it on phones. |

The two numbers work together: the logo-to-text gap depends on both. To move only the box's top edge and keep the
logo touching the text, change both by the same amount in opposite directions. For example, `padding:30px ...` with
`margin:0 auto -41px` makes the box start 13px higher, with the logo still touching.

### Menu bar logo

In `app/jobfinder/web/templates/base.html`, change the height in `header .brand img { height:72px; ... }`, and the
`width` / `height` attributes on the `<img>` a few lines below it to match.

### The images

In `app/jobfinder/web/static/`:

| File | Used for |
|---|---|
| `logo.png` | The login page logo |
| `logo-144.png` | The menu bar logo, made at twice its displayed size so it stays sharp on high-resolution screens |
| `icon-32.png` | The browser-tab icon |
| `icon-180.png` | The icon when the page is saved to a phone's home screen |

To use a different logo, replace these files and keep the names (or change the names in `base.html` and
`signin.html` too). PNGs with a transparent background look best.

### Applying changes

The templates and images are copied into the image when it's built, so after any change rebuild the image
(`docker build -f jobfinder.dockerfile ...` or the Jenkins job) and run `./JobFinder.sh`.
