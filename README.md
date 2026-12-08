# HMTG “GEA” ITB — Pemilu

Django 5.2 LTS / PostgreSQL backbone for separate Ketua Umum BPH (internal slug `kahim`) and senator voting. Indonesian and
English screens, approved CSV voter list, emailed random credentials, password-protected committee,
in-person voting on enrolled committee laptops during admin-defined sessions, a whole ballot
reviewed and finalized at once, and automatic aggregate results after the last session closes.

**Identity-linked ballots:** authorized reviewers can export individual choices after closing.
Voters see this notice before logging in and finalizing. Database operators remain trusted.

## Run locally on Windows

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/). From this directory:

```powershell
uv sync --frozen
Copy-Item .env.example .env
uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Put the generated value in `.env` as `OUTBOX_KEY`, and replace `SECRET_KEY` with a fresh random
secret. The local `.env` is ignored by Git. Default local email transport writes messages to
`output/mail/` for private inspection, rather than sending to any real address.

With Docker running:

```powershell
docker compose up -d db mail
```

Set `DATABASE_URL=postgresql://gea:local-development-only@localhost:55432/gea` in `.env`.
If Docker Desktop is unavailable, the optional Windows helper downloads checksum-verified
PostgreSQL 17 test binaries into `output/postgres/` and starts an isolated local server:

```powershell
uv run python scripts/windows_postgres.py start
```

Then:

```powershell
uv run python scripts/compile_translations.py
uv run python manage.py migrate
uv run python manage.py seed_demo --open
uv run python manage.py runserver 127.0.0.1:8000 --noreload
```

`.env.example` sets `KIOSK_REQUIRED=false`, so demo voters can log in from any browser. Set it to
`true` to try kiosk enrollment locally (enroll the browser at `/committee/kiosks/` first).

Open [localhost:8000](http://localhost:8000). Synthetic voter credentials are in
`output/demo-voters.json`; the seed command refuses a nonempty database. Never import real
voters into a demo database. SQLite is available when `DATABASE_URL` is unset for quick UI
inspection, but it does **not** exercise PostgreSQL triggers or row locking.

Optional all-container setup:

```powershell
docker compose build
docker compose run --rm web python manage.py migrate
docker compose run --rm web python manage.py seed_demo --open
docker compose up -d web outbox
```

Container emails arrive in [Mailpit](http://localhost:8025). With host-based Django, use the
file transport or set `EMAIL_TRANSPORT=smtp`, `EMAIL_HOST=localhost`, `EMAIL_PORT=1025`.
Process the host-based queue with `uv run python manage.py process_outbox`.

## Set up a real election

Use a fresh PostgreSQL database, not the demo. Provision committee accounts interactively:

```powershell
uv run python manage.py create_committee committee-name committee-email@itb.ac.id --review-ballots
```

This prompts for a password (no length rules) and creates the account. Omit
`--review-ballots` for operators who must not access voter-level exports. Committee password
recovery is an operator procedure, not the public voter recovery form.

Sign in at `/committee/admin/login/` with username and password. By committee decision there is
no authenticator step: anyone who knows a committee password has full committee access.

Everything else happens on `/committee/`, for real elections and test runs alike:

1. **Set up.** Drop the committee's voter spreadsheet (`.xlsx` with every sheet read, or UTF-8 `.csv`;
   columns `NIM`, `Password`, optional `Nama`) on the drop zone. Tick **Test run** for a rehearsal, then
   press **Set up Pemilu GEA**. This creates the draft election, the Ketua Umum BPH and senator candidates
   from `elections/candidate_roster.py`, and one login per NIM with the password from the sheet. A bad
   row names its sheet and line and nothing is created. The voter list is saved (password hashes only), so
   after a reset the button works without a file; dropping a new sheet at setup replaces the saved list.
   While the election is a draft, dropping the sheet again adds new NIMs and changes passwords, and
   updates the saved list too.
2. **Sessions.** Add the voting sessions (WIB). The first start and the last end become the opening and
   closing times.
3. **Activate** before the first session starts. This freezes the voter list, candidates and schedule;
   afterwards sessions can only be added in the future or extended before they end.
4. Enroll each voting laptop at `/committee/kiosks/` and log out of the committee on it. See
   [Kiosk laptops](docs/OPERATIONS.md#kiosk-laptops).
5. **Results.** After the last session ends, `/committee/` shows the full counts and the exports, and
   `/results/` publishes the winners.
6. **Start a new election.** Saves the election in **Past elections** (`/committee/history/`: counts,
   voter list, identity-linked ballots for `review_ballots`, audit log) and clears the voters, candidates,
   sessions, votes and audit log so step 1 can start again. Committee accounts, kiosk laptops and past
   elections stay. A real election that has not closed is only ended early after typing `RESET`; test
   runs and closed or draft elections need just the confirmation. Past elections cannot be edited or deleted.

`import_voter_passwords` (the Render Shell paste flow) still works for operators who prefer it.

## Verify and deploy

### Supplied candidate roster and prepared demo accounts

The supplied roster is Rafael Putra Adventus Naibaho (12024017, BPH no. 1) and Juni Martha
Octavia (12024071, senator no. 1), each with Kotak kosong as choice 2. Dzaki Fachri Rusadhi
(12024001) withdrew from the BPH race; his portrait file remains but is no longer shown. Original portraits are stored under `static/img/candidates/`.
No candidate platform was supplied; the setup retains profiles for matching names and otherwise
leaves profiles empty, so a replaced candidate's platform is never reassigned to someone else.
Unavailable-profile placeholders and decorative eyebrow copy are omitted from the interface.

`uv run python manage.py configure_candidates` applies this roster only to an **existing draft**.
It refuses an absent or activated election and never changes voting sessions or opens voting.
Do not repurpose a frozen test election or its historical votes for these candidates.

`uv run python manage.py prepare_demo_accounts` prepares 21 inactive synthetic user accounts and
writes their private credentials to ignored `output/prepared-demo-accounts.json`. These accounts
have no voter registrations and cannot log in or vote until enrolled and enabled for a later demo.
It does not create an election, alter the existing roster, or send email. Repeating the command
refuses to reset existing accounts or overwrite the credential file.

For a later demo, `uv run python manage.py enroll_demo_accounts` enrolls and enables those same
accounts only in an existing unactivated election whose name starts with `DEMO` or `TEST`.
It preserves the generated passwords, refuses a real or activated election, and does not open voting.
The credential file records the accounts' initial preparation status; enrollment is a separate step.

Public results show only each office's unique winner, portrait, and winning vote count, side by side
on desktop and stacked on phones. Ties and zero-vote results announce no winner. If the empty box
wins, the page says no one was elected to that office. Complete totals remain in the immutable snapshot and
authorized committee exports. Previously finalized snapshots without portrait metadata still render.

The requested 17:00 WIB / 24-hour session is intentionally **not scheduled**: no new election
is created or opened by these changes.

### Checks

```powershell
uv run pytest -q
uv run ruff check .
uv run python manage.py makemigrations --check --dry-run
```

Run tests with PostgreSQL configured: the suite includes real concurrent submissions, SQL-level
immutability checks, and finalization waiting for an in-flight closing-boundary vote.

See [deployment and election operations](docs/OPERATIONS.md),
[capacity rehearsal](loadtest/README.md), and [verification status](docs/VALIDATION.md).
The Render Blueprint provisions paid resources; applying it incurs hosting charges.
This workspace has not been published or deployed.

## Structure and contracts

- `elections/services.py`: short transactions serialize voting, activation, pause, revocation,
  and finalization on the election row. Database time determines whether a voting session is open.
- PostgreSQL triggers guard immutable votes/audit records, configuration freeze, candidate-office
  consistency, eligibility, deadlines, and finalized snapshots, including bulk ORM writes.
- POST `/vote/`: CSRF-protected fields `office_<slug>` (one candidate per office), UUID `request_id`,
  and `action=review|change|finalize`. The voter comes exclusively from the session. `finalize` writes
  every office in one transaction, logs the voter out and redirects to `/done/`, which shows no choice;
  a voter who already voted is sent to the dashboard and nothing is replaced.
- Voter sessions require an enrolled kiosk (`KIOSK_REQUIRED`), end after `KIOSK_IDLE_SECONDS` without
  activity (`/kiosk/ping/` keeps an active one alive), and a newer login ends an older session.
- `/results/` finalizes under the same lock after closing; identities are never in public results.
- `/committee/export/aggregate|audit|ballots/`: after-close exports with role checks and access audit.
- `/health/live/` and `/health/ready/`: process and database readiness; neither discloses secrets.
- `/webhooks/resend/`: signed provider delivery/failure events; duplicate events are safe.

No browser analytics, externally hosted fonts or scripts, accounts created by public registration, local application
state, or emails in the voting request path. The theme (p5.js backgrounds, OFL serif fonts) is self-hosted under `static/`.
