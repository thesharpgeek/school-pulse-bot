# school-pulse

A small AWS Lambda project that logs into your son's Moodle site at <https://YOUR-SCHOOL.example.com/> on a schedule and sends WhatsApp reports about his school progress, via Twilio:

- **Daily at 7 AM**: assignment completion percentage over the last two weeks, plus a list of any quizzes/tests/assignments due today and in the coming week.
- **Sunday at 7 PM**: a weekly grade summary, one line per course with the student's current grade.
- **Daily at 11 PM**: silent grade-history snapshot to DynamoDB. No WhatsApp; this is the foundation for trend analysis and the tutoring engine's "did the grade improve?" check.
- **Daily at 4 PM**: tutoring recommendation. Scans the student's recent low-grade items (specifically: graded between 1% and 75%, since 0% means "didn't try" and is a deadline issue, not a learning issue), picks the **single weakest** topic that isn't on cooldown or already improved, and WhatsApps you 2–3 curated Khan Academy / YouTube tutorial links for it. Sends nothing if there's no weak topic to send — designed to never overwhelm. Once that topic's grade improves by 5+ points it's auto-resolved and never resurfaces. Spanish-language assignment names get translated to English (via Bedrock Claude Haiku) before searching, so "Pretérito vs Imperfecto" becomes "Spanish preterite vs imperfect tense" — much better tutorial hits.
- **Ad-hoc by text**: WhatsApp the sandbox number a keyword and get the matching report back within a few seconds. Recognised keywords:
  - `grades` (or `weekly`) — full grade report
  - `today` (or `daily`) — completion % + what's due (upcoming items grouped by class, soonest first)
  - `due` (or `upcoming`) — just the upcoming quizzes/tests/assignments, grouped by class
  - `classes` (or `courses`) — list this semester's enrolled classes
  - `outstanding` (or `todo` / `pending` / `missing`) — every **active** unsubmitted assignment across all classes, grouped by class. Items past the deadline are filtered out (those go in `catchup` instead) so this list reflects what the student can still act on.
  - `catchup` (or `overdue` / `late` / `missed` / `behind`) — past-deadline items that need a teacher conversation about late credit. Includes both teacher-recorded zeros and unsubmitted-and-overdue work, deduplicated. The cutoff is "Friday of the previous week" — anything older than that is treated as missed-the-window. Spanish-class items are rendered with an English translation underneath so you can see what the assignment was about.
  - `assignments <class>` (or `show assignments <class>`) — every assignment in one class, grouped Outstanding → Submitted → Graded; the `<class>` part is fuzzy-matched (e.g. `assignments chem`)
  - `tutoring` (or `practice` / `study`) — trigger the daily tutoring recommendation now (same logic as the 4 PM job)
  - `help` (or `?`) — the keyword reference

Twilio's WhatsApp sandbox is used so you don't need to go through Meta's business-verification process. The recipient (you) joins the sandbox once by texting a join code from your phone, and after that the bot can send free-form messages.

## Architecture at a glance

```
       EventBridge Scheduler (cron)
        ├── 7 AM daily ─────────► Lambda: daily_report          ┐
        ├── 7 PM Sunday ────────► Lambda: weekly_report         │
        ├── 4 PM daily ─────────► Lambda: tutoring_recs         │
        └── 11 PM daily ────────► Lambda: snapshot_history ──┐  │
                                                              │  │
       You text a keyword on WhatsApp                         │  │
        └── Twilio inbound webhook ─────► API Gateway ─► Lambda: webhook ┤
                                                              │  │      │
                                  pulls credentials from      │  │      │
                                       Secrets Manager ───────┤  │      │
                                                              │  │      │
                                           DynamoDB           ▼  ▼      │
                                  ├── school-pulse-history ◄──┘─────────┤
                                  └── school-pulse-tutoring-state ◄─────┤
                                                              ▼         │
                                Moodle Web Services (YOUR-SCHOOL.example.com) ◄┘
                                + Twilio Messages API (WhatsApp sandbox)
                                + YouTube Data API v3 + khanacademy.org
                                                         │
                                                         ▼
                                          WhatsApp message to your phone
```

Everything runs serverless on AWS, on the `arm64` (Graviton) architecture for the lowest per-invocation cost.

## Expected cost

| Service                                  | Monthly cost (this workload)         |
|------------------------------------------|--------------------------------------|
| Lambda (5 functions, low frequency)      | ~$0.00 (well within free tier)       |
| EventBridge Scheduler (4 schedules)      | ~$0.00 (well within free tier)       |
| API Gateway (HTTP API for inbound texts) | ~$0.00 (1M req/mo free tier)         |
| DynamoDB (3 tables: history, tutoring, translations) | ~$0.00 (PAY_PER_REQUEST, free-tier)  |
| Bedrock (Claude Haiku for translation)   | <$0.01 (cached aggressively, only Spanish strings) |
| CloudWatch Logs                          | <$0.05                               |
| Secrets Manager (1 secret)               | $0.40                                |
| YouTube Data API v3                      | **$0.00** (10k units/day free)       |
| Twilio WhatsApp sandbox                  | **$0.00** (sandbox is free)          |
| **Total**                                | **~$0.50 / month**                   |

If you later graduate from the sandbox to a Twilio-purchased WhatsApp sender, the cost would be roughly $0.005 per message — still well under $1/month at this volume.

---

## Setup

Three streams that run in parallel, then a deploy step at the end.

### Stream A — AWS account & tooling (15 min)

1. **Create an AWS account** at <https://aws.amazon.com/>. New accounts get 12 months of free tier, which fully covers this workload.
2. **Install the AWS CLI**:
   - macOS: `brew install awscli`
   - Windows: download from <https://aws.amazon.com/cli/>
3. **Install the AWS SAM CLI** (one extra tool needed to deploy):
   - macOS: `brew install aws-sam-cli`
   - Windows: <https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html>
4. **Configure credentials**:
   ```bash
   aws configure
   ```
   Enter the Access Key ID and Secret Access Key from an IAM user with `AdministratorAccess`. Use region `us-east-1` (or edit `samconfig.toml`).

### Stream B — Moodle credentials (5 min)

1. Confirm your son's Moodle login works by signing in manually at <https://YOUR-SCHOOL.example.com/>.
2. Optional sanity check: in a browser, visit
   ```
   https://YOUR-SCHOOL.example.com/login/token.php?username=USERNAME&password=PASSWORD&service=moodle_mobile_app
   ```
   replacing USERNAME/PASSWORD with his credentials. You should get JSON like `{"token":"abc123…"}`. If you get an error mentioning "Web service is not available," contact the school's IT and ask them to enable the `moodle_mobile_app` web service — it's the default in modern Moodle, but some districts disable it.

### Stream C — YouTube Data API key (5 min, free, REQUIRED for tutoring)

The tutoring-recommendation engine searches a curated allow-list of educational YouTube channels — Khan Academy, CrashCourse, TED-Ed, 3Blue1Brown, Eddie Woo, Veritasium, Organic Chemistry Tutor, etc. — and prioritizes Khan Academy results to the top whenever it finds them. ([Khan Academy retired their public search API in 2025](https://github.com/Khan/khan-api/issues), so we route Khan content through their official YouTube channel.)

Without a YouTube API key, the daily tutoring Lambda just stays silent — the rest of school-pulse (daily/weekly/keyword reports) is unaffected.

1. Open <https://console.cloud.google.com/> and create a new project (e.g. "school-pulse").
2. **APIs & Services → Library →** search **YouTube Data API v3 → Enable**.
3. **APIs & Services → Credentials → Create Credentials → API key.** Copy it.
4. (Recommended) Click the new key → **Edit API restrictions → Restrict key → YouTube Data API v3** so the key only works for that one API. Do NOT add an "Application restriction" (HTTP referrer or IP) unless you want the headache of allow-listing AWS Lambda's outbound IP ranges.

You'll paste the key into your secret in step 5 of the deploy section. Quota: 10,000 units/day, well above what one student's recommendation cycle uses (~100 units/day).

### Stream D — Bedrock model access (2 min, free at this volume)

The `catchup` keyword and the tutoring engine translate Spanish assignment names to English using AWS Bedrock (Anthropic Claude 3 Haiku, the cheapest production-grade model). You need to enable model access once per AWS account.

1. Open <https://console.aws.amazon.com/bedrock/> in the same region you'll deploy school-pulse to (matches `samconfig.toml`, default `us-east-1`).
2. Left nav → **Model access** → **Manage model access**.
3. Check the box for **Anthropic → Claude 3 Haiku**. Submit. Approval is usually instant for Anthropic models.
4. That's it — the IAM permission is already in `template.yaml`.

If you skip this stream, the catchup and tutoring reports still work; they just render Spanish names as-is without an English subtitle. The translator catches the permission error and degrades gracefully.

### Stream E — Twilio WhatsApp sandbox (10 min, no verification needed)

1. **Create a free Twilio account** at <https://www.twilio.com/try-twilio>. New accounts get a trial credit and the WhatsApp sandbox is free to use.

2. **Activate the WhatsApp sandbox.** In the Twilio Console, go to **Messaging → Try it out → Send a WhatsApp message**. You'll see a sandbox phone number (typically `+1 415 523 8886`) and a join code that looks like `join two-words`.

3. **Join the sandbox from your personal WhatsApp.** Send a WhatsApp message containing exactly the join code (e.g. `join clever-pencil`) to the sandbox number. You'll get a confirmation message back. This needs to be done from any phone that should *receive* school-pulse reports.

4. **Grab your credentials.** From the Twilio Console dashboard (top-right of the home page) copy:
   - **Account SID** — starts with `AC...`
   - **Auth Token** — click the "view" eye to reveal it

5. **Keep the sandbox session warm.** Twilio's sandbox follows WhatsApp's 24-hour conversation window: if you haven't sent the bot a message in the last 24 hours, scheduled messages can be blocked. Two easy fixes:
   - Reply to any school-pulse message with anything ("ok") once a day or so. The daily 7 AM message itself opens the window for the rest of that day.
   - If you find weekly reports occasionally don't arrive, text the sandbox number on Sunday before 7 PM.
   The daily report essentially keeps the window open continuously, so in practice this isn't an issue.

---

## Test locally before deploying

Smart move: run the report generation against the real Moodle account *without* sending any WhatsApp messages, so you can confirm the data looks right.

1. From the project root, create `secrets.local.json` (this file is gitignored):

   ```json
   {
     "moodle_base_url": "https://YOUR-SCHOOL.example.com",
     "moodle_username": "your-son's-moodle-username",
     "moodle_password": "his-password",
     "twilio_account_sid": "AC...your-sid...",
     "twilio_auth_token": "...your-auth-token...",
     "twilio_from_number": "whatsapp:+14155238886",
     "whatsapp_recipient": "whatsapp:+15551234567",
     "student_first_name": "Alex",
     "timezone": "America/Los_Angeles",
     "youtube_api_key": "AIza...your-key-or-blank-string..."
   }
   ```

   `whatsapp_recipient` is your number with the country code and a `+`, prefixed with `whatsapp:`. The client also accepts plain numbers (`"15551234567"`) and will normalise.

2. Verify Moodle data extraction (no message sent):
   ```bash
   python3 scripts/test_locally.py
   ```

   You'll see something like:
   ```
   Connecting to https://YOUR-SCHOOL.example.com as alex.smith ...
     ✓ Logged in as Alex Smith (userid=12345)

   ============================================================
   DAILY REPORT
   ============================================================
   Daily school update for Alex — Mon Mar 9

   Assignment completion (last 2 weeks): 12/15 (80%)

   🚨 Due TODAY:
     • Quiz: Stoichiometry (Chemistry) — due Mon Mar 9, 11:59 PM

   Coming up this week:
     • Assignment: Essay draft (English Lit) — due Wed Mar 11, 11:59 PM
   ```

3. Preview what the keyword bot will reply with — pass a keyword as an argument and the same dispatcher the deployed Lambda webhook uses runs locally:

   ```bash
   python3 scripts/test_locally.py grades                   # full grade report
   python3 scripts/test_locally.py today                    # daily digest
   python3 scripts/test_locally.py due                      # upcoming only
   python3 scripts/test_locally.py classes                  # list enrolled classes
   python3 scripts/test_locally.py outstanding              # everything unsubmitted across all classes
   python3 scripts/test_locally.py "assignments chem"       # one class, grouped
   python3 scripts/test_locally.py "show assignments math"  # alias works too
   python3 scripts/test_locally.py help                     # keyword reference (no Moodle login)
   ```

4. Send a real test WhatsApp message to confirm Twilio wiring:
   ```bash
   python3 scripts/send_test_whatsapp.py
   ```
   You should receive "✅ school-pulse test message — wiring works." on your phone within a few seconds. If you get a Twilio error mentioning "this number is not in your sandbox", you forgot step 3 in the Twilio setup — re-send the `join <two-words>` code from the receiving phone.

---

## Deploy to AWS

From the project root:

```bash
sam build
sam deploy --guided     # first time only; answers are saved in samconfig.toml
```

For subsequent deploys, just `sam deploy`.

If you want your student's first name and timezone baked into the deploy config (so you don't have to pass them every time):

```bash
cp samconfig.local.toml.example samconfig.local.toml
# edit samconfig.local.toml — change StudentFirstName and ReportTimezone
sam deploy --config-file samconfig.local.toml
```

The local config is gitignored. Alternatively, override at the CLI each time:

```bash
sam deploy --parameter-overrides 'StudentFirstName="Alex" ReportTimezone="America/Denver"'
```

After the first deploy, **populate the Secrets Manager secret** with real values:

```bash
aws secretsmanager put-secret-value \
  --secret-id school-pulse/credentials \
  --secret-string '{
    "moodle_base_url": "https://YOUR-SCHOOL.example.com",
    "moodle_username": "your-son's-moodle-username",
    "moodle_password": "his-password",
    "twilio_account_sid": "AC...",
    "twilio_auth_token": "...",
    "twilio_from_number": "whatsapp:+14155238886",
    "whatsapp_recipient": "whatsapp:+15551234567",
    "youtube_api_key": "AIza...optional..."
  }'
```

`youtube_api_key` is optional. Without it, the tutoring Lambda runs silently each day (it tries to search and finds nothing) — the rest of the bot keeps working. Once you do set the key, recommendations start arriving the next afternoon.

### Wire up the inbound keyword webhook (one-time, in Twilio)

This is what makes the "text a keyword to get a report" feature work. `sam deploy` printed a `WebhookUrl` output — it looks like `https://abc123.execute-api.us-east-1.amazonaws.com/twilio/inbound`. If you didn't capture it, run:

```bash
aws cloudformation describe-stacks --stack-name school-pulse \
  --query "Stacks[0].Outputs[?OutputKey=='WebhookUrl'].OutputValue" --output text
```

Then in the Twilio Console:

1. Go to **Messaging → Try it out → Send a WhatsApp message → Sandbox settings**.
2. Under **"When a message comes in"**, paste the `WebhookUrl` and make sure the method is **HTTP POST**.
3. Save.

Now any WhatsApp message you send to the sandbox number from your registered phone gets POSTed to the Lambda. The Lambda verifies Twilio's `X-Twilio-Signature` header (so random people hitting the URL get a 403), looks at the first word of your message, and replies with the matching report.

---

## Verify

Manually invoke each Lambda to confirm:

```bash
# Daily report (should arrive on your phone within a few seconds)
aws lambda invoke --function-name school-pulse-daily /tmp/daily-out.json
cat /tmp/daily-out.json

# Weekly report
aws lambda invoke --function-name school-pulse-weekly /tmp/weekly-out.json
cat /tmp/weekly-out.json

# Nightly history snapshot (writes to DynamoDB; no WhatsApp message sent)
aws lambda invoke --function-name school-pulse-snapshot-history /tmp/snap-out.json
cat /tmp/snap-out.json    # → {"ok": true, "courses": N, "assignments": M, "errors": []}

# Tutoring recommendation (sends a WhatsApp message ONLY if there's a weak
# topic that's not on cooldown; otherwise just returns "no_weak_items" or
# "all_on_cooldown" and stays silent)
aws lambda invoke --function-name school-pulse-tutoring-recs /tmp/tutor-out.json
cat /tmp/tutor-out.json
```

To verify the inbound keyword bot is wired up, just text the sandbox number from your registered phone:

```
help                       → keyword reference
today                      → daily report
grades                     → weekly grade report
due                        → upcoming quizzes/tests/assignments
classes                    → list enrolled classes
outstanding                → unsubmitted ACTIVE assignments (excludes overdue)
catchup                    → past-deadline items needing teacher convo (with English translations)
assignments <class name>   → all assignments in one class, grouped by status
tutoring                   → today's curated Khan/YouTube tutorial picks
```

You should get the matching reply within 5–10 seconds (most of which is the Moodle login round-trip). Unknown keywords get the help text back. Anyone hitting the webhook URL without a valid Twilio signature gets a 403, so the URL is safe to leave public.

Logs land in CloudWatch under `/aws/lambda/school-pulse-daily`, `/aws/lambda/school-pulse-weekly`, `/aws/lambda/school-pulse-webhook`, `/aws/lambda/school-pulse-snapshot-history`, and `/aws/lambda/school-pulse-tutoring-recs`.

---

## Changing things later

| To change…                          | Edit…                                                          |
|-------------------------------------|----------------------------------------------------------------|
| Daily / weekly / tutoring / snapshot send time | `DailyCron` / `WeeklyCron` / `TutoringCron` / `SnapshotCron` parameter in `template.yaml`, then `sam deploy` |
| Student's first name in messages    | `StudentFirstName` parameter, then `sam deploy`                |
| Timezone used for cron + dates      | `ReportTimezone` parameter, then `sam deploy`                  |
| Moodle / Twilio / YouTube credentials | `aws secretsmanager put-secret-value` (no redeploy needed)   |
| Tutoring weak threshold             | `TutoringWeakThreshold` parameter (default 75), then `sam deploy` |
| Tutoring cooldown                   | `TutoringMinCooldownDays` parameter (default 14), then `sam deploy` |
| Tutoring "improved → resolved" gap  | `TutoringImprovementPoints` parameter (default 5 percentage points), then `sam deploy` |
| Message wording                     | Edit `src/common.py` (functions `build_daily_report`, `build_weekly_report`, `build_due_only_report`, `build_classes_report`, `build_class_assignments_report`) and `sam deploy` |
| Curated YouTube channel allowlist   | Edit `DEFAULT_YOUTUBE_ALLOWLIST` in `src/content_search.py`, then `sam deploy` |
| Add a new keyword                   | Edit `src/webhook.py` — extend `HELP_TEXT` and the `*_KEYWORDS` sets, add a branch in `_dispatch`, then `sam deploy` |
| WhatsApp body chunk size            | `MAX_BODY` in `src/whatsapp_client.py` (Twilio sandbox enforces 1600 chars; we chunk at 1500 to leave room for `(part N/M)` labels) |

## Privacy model (this is a public repo)

All your real values — Twilio auth token, Moodle credentials, your student's name, school URL, parent phone — live in **two places that are never in git**:

1. `secrets.local.json` (gitignored) — local, for testing and seeding the AWS secret.
2. AWS Secrets Manager (`school-pulse/credentials`) — what Lambda actually reads at runtime.

The repo contains **only placeholders** (`REPLACE_ME`, `YOUR-SCHOOL.example.com`, `YOUR_STUDENT_NAME`). Nothing in `template.yaml`, `src/`, `samconfig.toml`, or this README identifies the student or the school.

### Redeploy without leaking anything

For routine redeploys after editing source code:

```bash
sam build && sam deploy --config-file samconfig.local.toml
```

If you change credentials (rotated Twilio token, new YouTube key, etc.), update **only** the secret — never paste them into `template.yaml`:

```bash
aws secretsmanager put-secret-value \
  --secret-id school-pulse/credentials \
  --secret-string file://secrets.local.json
```

### Pre-commit safety net

A pre-commit hook lives at `scripts/git-hooks/pre-commit`. It reads your `secrets.local.json` and blocks any `git commit` whose staged content contains those values verbatim. To enable it (one time, per clone):

```bash
git config core.hooksPath scripts/git-hooks
```

Test that it works:

```bash
echo "leak: $(jq -r .twilio_auth_token secrets.local.json)" > leak.md
git add leak.md
git commit -m "should fail"   # → blocked by pre-commit
git reset HEAD leak.md && rm leak.md
```

### What GitHub catches automatically

Public repos get **secret scanning + push protection** enabled by default. If you ever push a string that matches AWS, Twilio, Google API key, or ~200 other patterns, GitHub refuses the push with a clear error. So the pre-commit hook is belt; GitHub's scanner is suspenders.

### Future hygiene gotchas

- **Don't paste CloudWatch logs into GitHub issues** without redacting — log lines contain phone numbers, message bodies, and sometimes the student's name.
- **Don't write commit messages or PR titles that name the student or school.**
- Debug branches with real test data should stay local (`git push` rejected if the hook flags them).
- If you need to share a screenshot of the bot working, crop or blur the WhatsApp header.

### Escape hatch

If you ever want to put real values in temporarily for debugging, flip the repo to private with one command:

```bash
gh repo edit thesharpgeek/school-pulse-bot --visibility private --accept-visibility-change-consequences
```

Flip it back to public with `--visibility public` when you're done.

## File map

```
school-pulse/
├── README.md                  ← you are here
├── template.yaml              ← AWS SAM / CloudFormation: defines all infra
├── samconfig.toml             ← SAM CLI defaults (region, stack name)
├── samconfig.local.toml.example ← copy → samconfig.local.toml for personal overrides
├── .gitignore
├── src/
│   ├── requirements.txt       ← Lambda Python deps (just boto3)
│   ├── moodle_client.py       ← Moodle Web Services REST wrapper
│   ├── whatsapp_client.py     ← Twilio Messages API wrapper
│   ├── common.py              ← config loading + report-building logic
│   ├── daily_report.py        ← Lambda handler: daily 7 AM
│   ├── weekly_report.py       ← Lambda handler: Sunday 7 PM
│   ├── webhook.py             ← Lambda handler: Twilio inbound, keyword router
│   ├── snapshot_history.py    ← Lambda handler: nightly 11 PM gradebook snapshot to DynamoDB
│   ├── tutoring_recs.py       ← Lambda handler: daily 4 PM tutoring rec
│   ├── content_search.py      ← YouTube search w/ curated channel allowlist (Khan Academy first)
│   ├── translator.py          ← Bedrock + DynamoDB-cached Spanish→English translation
│   ├── history_store.py       ← DynamoDB wrapper for HistoryTable
│   └── tutoring_store.py      ← DynamoDB wrapper for TutoringStateTable
└── scripts/
    ├── test_locally.py        ← run the report generation locally (no send) —
    │                            also previews keyword replies, e.g. `... grades`
    ├── send_test_whatsapp.py  ← send a test message via Twilio to verify wiring
    ├── dry_run_tutoring.py    ← preview tutoring recs without sending
    └── git-hooks/
        └── pre-commit         ← blocks commits containing values from secrets.local.json
                                  (enable with `git config core.hooksPath scripts/git-hooks`)
```

## Troubleshooting

**"Web service is not available" from Moodle.** The school's Moodle admins have disabled the `moodle_mobile_app` web service. Ask IT to enable it — it's a standard part of Moodle and used by the official mobile app.

**Twilio error 63007 / "Channel with the specified From address not found".** The `twilio_from_number` in your secret doesn't match the sandbox sender shown in your Twilio Console. The sandbox number is the same for everyone — usually `whatsapp:+14155238886` — but double-check it matches.

**Twilio error 63015 / "Number is not opted-in to your sandbox".** Your recipient phone hasn't joined the sandbox. Open WhatsApp on that phone and text the join code (`join <two-words>`) to the sandbox number.

**Twilio error 63016 / "Failed to send freeform message because you are outside the allowed window".** You're outside WhatsApp's 24-hour customer-service window. Send any message from the receiving phone to the sandbox number — that resets the window.

**No assignments showing up.** Some schools use Moodle for course materials but post grades in a separate SIS, or use forum posts instead of the *Assignment* module. Log in manually and confirm assignments appear under each course's "Activities" list.

**You text a keyword and never get a reply.** Check `/aws/lambda/school-pulse-webhook` in CloudWatch. The most common causes:

- *"Twilio signature verification failed"* in the logs → the webhook URL configured in the Twilio Sandbox settings doesn't exactly match the API Gateway URL (e.g. trailing slash, wrong stage, http instead of https). Re-paste the `WebhookUrl` output exactly.
- No log entries at all when you text → Twilio isn't calling the webhook. Double-check the **"When a message comes in"** field is set in **Sandbox settings** (not the per-number Messaging settings) and that the method is HTTP POST.
- Reply send fails with Twilio error 63016 → you're outside the 24-hour window from Twilio's side. The first inbound text from you opens the window, so simply texting again should work.

---

## Graduating from the sandbox (optional, future)

If you ever want to use a custom From number, you'd need to:
1. Buy a Twilio number, or BYO an existing number.
2. Apply for WhatsApp sender registration through Twilio (Twilio handles the Meta business verification on your behalf — easier than doing it yourself).
3. Register at least one message template via Twilio Content Builder for any messages that go *outside* the 24-hour conversation window.

None of this is necessary for personal use. The sandbox is fine for one or two recipients indefinitely.
