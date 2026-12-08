"""The committee's election loop: set up from the voter spreadsheet, run, archive, reset."""
import csv
import io

from django.contrib.auth.hashers import make_password
from django.db import connection, transaction
from django.db.models import Min
from django.utils.translation import gettext as _

from .candidate_roster import ROSTER
from .models import (
    AuditEvent,
    Candidate,
    Election,
    ElectionArchive,
    EmailDelivery,
    Office,
    SavedVoter,
    ThrottleBucket,
    User,
    Vote,
    Voter,
    VotingWindow,
)
from .services import ElectionError, audit, database_now, finalize_results, lock_election, tally_results
from .voter_import import SpreadsheetError, parse_file

ELECTION_NAME = 'Pemilu HMTG "GEA" ITB'
TEST_PREFIX = "TEST — "
VOTER_HASHER = "pbkdf2_voter"


def safe_row(row):
    # Spreadsheet formula injection also applies to committee-authored names.
    return ["'" + str(v) if str(v).startswith(("=", "+", "-", "@", "\t", "\r")) else v for v in row]


def csv_text(header, rows):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(header)
    writer.writerows(safe_row(row) for row in rows)
    return out.getvalue()


AGGREGATE_HEADER = ["office", "candidate_number", "candidate_name", "votes", "eligible", "turnout_percent"]
BALLOTS_HEADER = ["nim", "office", "candidate_number", "candidate_name", "submitted_at", "receipt_id"]
AUDIT_HEADER = ["timestamp", "actor", "action", "details"]
VOTERS_HEADER = ["nim", "name", "voted_at"]


def aggregate_rows(snapshot):
    return ((o["slug"], c["number"], c["name"], c["votes"], snapshot["eligible"], o["turnout_percent"])
            for o in snapshot["offices"] for c in o["candidates"])


def ballot_rows():
    return ((v.voter.user.username, v.office.slug, v.candidate.number, v.candidate.name,
             v.submitted_at.isoformat(), v.receipt_id)
            for v in Vote.objects.select_related("voter__user", "office", "candidate").order_by("id"))


def audit_rows():
    return ((a.created_at.isoformat(), a.actor_id or "system", a.action, str(a.details))
            for a in AuditEvent.objects.order_by("id"))


def voter_rows(election):
    return ((v.user.username, v.display_name, v.voted_at.isoformat() if v.voted_at else "")
            for v in election.voters.select_related("user").annotate(voted_at=Min("votes__submitted_at"))
            .order_by("user__username"))


def apply_candidate_roster(election):
    """The Pemilu GEA preset: both offices with the committee-supplied candidates (candidate_roster.ROSTER)."""
    if election.activated_at:
        raise ElectionError(_("The activated election configuration is frozen."))
    for entry in ROSTER:
        office, _created = Office.objects.get_or_create(election=election, slug=entry["slug"])
        candidate, _created = Candidate.objects.get_or_create(office=office, number=entry["number"], defaults={
            "name": entry["name"], "profile_id": "", "profile_en": "",
        })
        if candidate.name != entry["name"]:
            candidate.profile_id = ""
            candidate.profile_en = ""
        candidate.name = entry["name"]
        candidate.nim = entry["nim"]
        candidate.is_blank = entry.get("is_blank", False)
        if candidate.is_blank:
            candidate.profile_id = entry["profile_id"]
            candidate.profile_en = entry["profile_en"]
        candidate.full_clean()
        candidate.save()
    audit(None, "configuration.candidate_roster_applied")


def read_voters(upload):
    """{nim: (name, password hash)} from the dropped spreadsheet."""
    try:
        rows, _sheets = parse_file(upload, upload.name)
    except SpreadsheetError as exc:
        raise ElectionError(str(exc)) from exc
    return {nim: (row["name"], make_password(row["password"], hasher=VOTER_HASHER)) for nim, row in rows.items()}


def saved_voters():
    return {v.nim: (v.name, v.password) for v in SavedVoter.objects.all()}


def remember_voters(voters, replace):
    """Keep the list for the next setup: a setup upload replaces it, a draft upload is merged in."""
    now = database_now()
    if replace:
        SavedVoter.objects.all().delete()
    SavedVoter.objects.bulk_create(
        [SavedVoter(nim=nim, name=name, password=hashed, saved_at=now) for nim, (name, hashed) in voters.items()],
        update_conflicts=True, unique_fields=["nim"], update_fields=["name", "password", "saved_at"])


def save_voters(election, voters):
    """New NIMs become voters; NIMs already on the list get the new password. Returns (created, updated)."""
    users = {u.username: u for u in User.objects.filter(username__in=voters).select_related("voter")}
    not_voters = sorted(nim for nim, u in users.items() if u.is_staff or not hasattr(u, "voter"))
    if not_voters:
        raise ElectionError(_("These NIMs belong to committee accounts: %(nims)s") % {"nims": ", ".join(not_voters)})
    now = database_now()
    new = [nim for nim in voters if nim not in users]
    created = User.objects.bulk_create(
        [User(username=nim, email=f"{nim}@voter.invalid", password=voters[nim][1]) for nim in new])
    Voter.objects.bulk_create([Voter(election=election, user=user, display_name=voters[user.username][0],
                                     credentials_issued_at=now) for user in created])
    for nim, user in users.items():
        name, user.password = voters[nim]
        user.save(update_fields=["password"])
        voter = user.voter
        voter.credentials_issued_at = now
        if name:
            voter.display_name = name
        voter.save(update_fields=["credentials_issued_at", "display_name"])
    return len(new), len(users)


@transaction.atomic
def setup_election(actor, upload, test_run):
    """One click: the draft Pemilu GEA election with its candidates and voters.

    Voters come from the dropped spreadsheet, which then becomes the saved list; without a file, from the
    saved list of the last upload.
    """
    if upload:
        voters = read_voters(upload)
    else:
        voters = saved_voters()
        if not voters:
            raise ElectionError(_("Drop the voter spreadsheet: no voter list is saved yet."))
    if Election.objects.select_for_update().exists():
        raise ElectionError(_("An election already exists. Start a new election to reset it first."))
    election = Election.objects.create(pk=1, name=(TEST_PREFIX if test_run else "") + ELECTION_NAME)
    apply_candidate_roster(election)
    created, _updated = save_voters(election, voters)
    if upload:
        remember_voters(voters, replace=True)
    audit(actor, "election.created", name=election.name, voters=created, saved_list=not upload)
    return election, created


@transaction.atomic
def update_voters(actor, upload):
    voters = read_voters(upload)
    election = lock_election()
    if election.activated_at:
        raise ElectionError(_("The activated voter list is frozen."))
    created, updated = save_voters(election, voters)
    remember_voters(voters, replace=False)
    audit(actor, "credentials.imported", created=created, updated=updated)
    return created, updated


LIVE_TABLES = [Vote, Voter, Candidate, Office, VotingWindow, Election, EmailDelivery, AuditEvent, ThrottleBucket]


def clear_live_data(voter_user_ids):
    """Empty every table of the current election. Committee accounts, kiosk laptops and archives stay."""
    if connection.vendor == "postgresql":
        # The append-only guards are row triggers; TRUNCATE is the one deliberate way past them.
        tables = ", ".join(model._meta.db_table for model in LIVE_TABLES)
        with connection.cursor() as cursor:
            # Run the deferred foreign-key checks of rows written in this transaction (the archive's audit
            # event, for one) now: PostgreSQL refuses to truncate a table with checks still pending.
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
            cursor.execute(f"TRUNCATE {tables}")
    else:
        for model in LIVE_TABLES:
            model.objects.all()._raw_delete(model.objects.db)
    User.objects.filter(pk__in=voter_user_ids, is_staff=False, is_superuser=False).delete()


@transaction.atomic
def reset_election(actor, confirm=""):
    """Archive the current election (results, voters, ballots, audit log) and clear it for a new one.

    A real election that is still running is only ended early when the committee types RESET.
    """
    election = lock_election()
    now = database_now()
    closed = bool(election.activated_at) and now >= election.closes_at
    running = bool(election.activated_at) and not closed
    if running and not election.is_test and confirm.strip().upper() != "RESET":
        raise ElectionError(_("Type RESET to end this election early."))
    if closed:
        results = finalize_results()
    elif running:
        results = tally_results(election)
    else:
        results = None
    audit(actor, "election.archived", name=election.name, closed_early=running)
    archive = ElectionArchive.objects.create(
        name=election.name, is_test=election.is_test, opens_at=election.opens_at, closes_at=election.closes_at,
        activated_at=election.activated_at, archived_at=now, closed_early=running, results=results,
        eligible=election.voters.count(),
        voters_csv=csv_text(VOTERS_HEADER, voter_rows(election)),
        ballots_csv=csv_text(BALLOTS_HEADER, ballot_rows()),
        audit_csv=csv_text(AUDIT_HEADER, audit_rows()))
    voter_user_ids = list(election.voters.values_list("user_id", flat=True))
    clear_live_data(voter_user_ids)
    audit(actor, "election.reset", archive=archive.pk, name=archive.name)
    return archive
