# jobfinder

Job search across Himalayas, LinkedIn, Indeed and Dice, plus your job-alert emails and replies in Gmail. Data goes into your PostgreSQL and updates go to Telegram. It runs as one container, built from `../jobfinder.dockerfile`. The header of that file is the full reference: build, deploy, API, environment.

## First deploy

```
cp jobfinder/JobFinder.sh /path/to/your/scripts/        # next to ShareBox.sh (it uses lib/telegram.sh too)
cp jobfinder/JobFinder.env.example /root/.secrets/JobFinder.env && chmod 600 /root/.secrets/JobFinder.env
nano /root/.secrets/JobFinder.env                       # JOBFINDER_DB_PASSWORD, JOBFINDER_API_KEY, ...
nano JobFinder.sh                                       # PgContainer / PgNetwork = your Postgres container and its network
./JobFinder.sh createdb                                 # one time
./JobFinder.sh
```

Then open http://127.0.0.1:8088 (change it with `HOST_PORT` / `HOST_IP`; the app's own listen port is `PORT`, default 8080, e.g. `PORT=9090 HOST_PORT=9090 ./JobFinder.sh`). In Settings:

1. **What to search for:** phrases, sources (Dice included), exclusions.
2. **Saved searches:** paste search addresses from LinkedIn, Indeed or Dice.
3. **Site sign-ins → Sign in…:** enter your email and password, then the code the site emails or texts you.
4. **Telegram:** bot token, chat IDs, which events to send, digest, quiet hours, bot commands, and a test button.
5. **Gmail → Connect Gmail…:** paste your OAuth client JSON, open the Google link, then paste back the address you land on.

## Signing in over the API

```bash
H="X-Api-Key: $JOBFINDER_API_KEY"; U=http://127.0.0.1:8088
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
