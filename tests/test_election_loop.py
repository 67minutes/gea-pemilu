"""The committee's GUI loop: drop the spreadsheet, set up Pemilu GEA, vote, reset, read past results."""
import time
import uuid
from datetime import timedelta

import pytest
from django.contrib.auth import authenticate
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, connection, transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from elections.models import (
    AuditEvent,
    Candidate,
    Election,
    ElectionArchive,
    KioskDevice,
    SavedVoter,
    User,
    Vote,
    Voter,
    VotingWindow,
)
from elections.services import submit_ballot, sync_envelope
from tests.test_import_passwords import workbook

pytestmark = pytest.mark.django_db

VOTERS = "Nama,NIM,Password\nAni,12025001,0411\nBudi,12025002,9026\n"


def spreadsheet(text=VOTERS, name="voters.csv"):
    return SimpleUploadedFile(name, text.encode(), content_type="text/csv")


def post(client, action, **data):
    return client.post(reverse("committee_action"), {"action": action, **data}, follow=True)


def set_up(client, test_run=False, text=VOTERS):
    data = {"file": spreadsheet(text)}
    if test_run:
        data["test_run"] = "on"
    return post(client, "setup", **data)


def open_voting(seconds=3600):
    """Activate the draft with one session running now (activation's future-start rule is for operators)."""
    election = Election.objects.get()
    now = timezone.now()
    VotingWindow.objects.create(election=election, starts_at=now - timedelta(minutes=1),
                                ends_at=now + timedelta(seconds=seconds))
    sync_envelope(election)
    election.activated_at = now
    election.save(update_fields=["activated_at"])
    return Election.objects.get()


def vote(nim, kahim=1, senator=1):
    user = User.objects.get(username=nim)
    choice = {slug: Candidate.objects.get(office__slug=slug, number=number).pk
              for slug, number in [("kahim", kahim), ("senator", senator)]}
    submit_ballot(user, choice, uuid.uuid4())


def test_dashboard_offers_setup_when_empty(staff_client):
    _staff, client, _device = staff_client()
    page = client.get(reverse("committee")).content.decode()
    assert 'value="setup"' in page and 'name="test_run"' in page and "data-dropzone" in page


def test_setup_from_csv_creates_preset_and_voters(staff_client):
    _staff, client, _device = staff_client()
    response = set_up(client)
    assert response.status_code == 200
    election = Election.objects.get()
    assert election.name == 'Pemilu HMTG "GEA" ITB' and not election.is_test and not election.activated_at
    assert sorted(Candidate.objects.values_list("office__slug", "number")) == [
        ("kahim", 1), ("kahim", 2), ("senator", 1), ("senator", 2)]
    assert Voter.objects.get(user__username="12025001").display_name == "Ani"
    assert authenticate(username="12025002", password="9026")
    assert AuditEvent.objects.filter(action="election.created").exists()


def test_setup_from_xlsx_as_test_run(staff_client, tmp_path):
    _staff, client, _device = staff_client()
    path = workbook(tmp_path / "voters.xlsx", {"2025": [[1, "Ani", "12025001", "0411"]],
                                               "2024": [[1, "Cici", "12024003", "7777"]]})
    upload = SimpleUploadedFile("voters.xlsx", path.read_bytes())
    post(client, "setup", file=upload, test_run="on")
    election = Election.objects.get()
    assert election.is_test and election.name.startswith("TEST")
    assert Voter.objects.count() == 2 and authenticate(username="12024003", password="7777")


@pytest.mark.parametrize("text, message", [
    ("NIM,Password\n1202500,0411\n", "Invalid NIM"),
    ("NIM,Password\n12025001,\n", "Missing password"),
    ("Nama,Email\nAni,a@itb.ac.id\n", "NIM and Password"),
    ("NIM,Password\n12025001,1\n12025001,2\n", "twice"),
])
def test_bad_spreadsheet_creates_nothing(staff_client, text, message):
    _staff, client, _device = staff_client()
    client.cookies["django_language"] = "en"
    response = set_up(client, text=text)
    assert message in response.content.decode()
    assert not Election.objects.exists() and not Voter.objects.exists()


def test_setup_refused_when_an_election_exists(staff_client):
    _staff, client, _device = staff_client()
    set_up(client)
    set_up(client, text="NIM,Password\n12025009,1111\n")
    assert Voter.objects.count() == 2 and not User.objects.filter(username="12025009").exists()


def test_draft_reupload_adds_voters_and_changes_passwords(staff_client):
    _staff, client, _device = staff_client()
    set_up(client)
    post(client, "update_voters", file=spreadsheet("NIM,Password\n12025001,1234\n12025003,5555\n"))
    assert Voter.objects.count() == 3
    assert authenticate(username="12025001", password="1234") and authenticate(username="12025003", password="5555")
    assert authenticate(username="12025002", password="9026")  # not in the file: keeps its login
    open_voting()
    post(client, "update_voters", file=spreadsheet("NIM,Password\n12025004,1111\n"))
    assert not User.objects.filter(username="12025004").exists()


def test_setup_and_reset_need_operating_rights(staff_client):
    _staff, client, _device = staff_client(operate=False)
    assert client.post(reverse("committee_action"), {"action": "setup", "file": spreadsheet()}).status_code == 403
    assert not Election.objects.exists()


def test_reset_after_closing_archives_everything_and_starts_over(staff_client):
    staff, client, _device = staff_client(review=True)
    kiosk = KioskDevice.objects.create(label="Laptop 1")
    set_up(client)
    election = open_voting(seconds=2)
    vote("12025001", kahim=1, senator=2)
    vote("12025002", kahim=1, senator=1)
    while timezone.now() < election.closes_at:
        time.sleep(0.05)
    post(client, "reset")

    archive = ElectionArchive.objects.get()
    assert archive.name == election.name and not archive.is_test and not archive.closed_early
    assert archive.eligible == 2 and archive.votes_cast == 2
    counts = {(o["slug"], c["number"]): c["votes"] for o in archive.results["offices"] for c in o["candidates"]}
    assert counts == {("kahim", 1): 2, ("kahim", 2): 0, ("senator", 1): 1, ("senator", 2): 1}
    assert "12025001,Ani," in archive.voters_csv and archive.ballots_csv.count("\n") == 5
    assert "election.archived" in archive.audit_csv

    assert not (Election.objects.exists() or Voter.objects.exists() or Vote.objects.exists())
    assert not User.objects.filter(username__in=["12025001", "12025002"]).exists()
    assert User.objects.filter(pk=staff.pk).exists() and KioskDevice.objects.filter(pk=kiosk.pk).exists()
    assert list(AuditEvent.objects.values_list("action", flat=True)) == ["election.reset"]

    set_up(client)  # the same students can be imported again
    assert Voter.objects.count() == 2 and authenticate(username="12025001", password="0411")


def test_running_real_election_needs_typed_reset(staff_client):
    _staff, client, _device = staff_client()
    set_up(client)
    open_voting()
    vote("12025001")
    post(client, "reset", confirm="yes")
    assert Election.objects.exists() and not ElectionArchive.objects.exists()
    post(client, "reset", confirm="reset")
    archive = ElectionArchive.objects.get()
    assert archive.closed_early and archive.votes_cast == 1 and not Election.objects.exists()


def test_test_run_and_draft_reset_without_typing(staff_client):
    _staff, client, _device = staff_client()
    set_up(client, test_run=True)
    open_voting()
    post(client, "reset")
    assert ElectionArchive.objects.get().is_test
    set_up(client)
    post(client, "reset")
    draft = ElectionArchive.objects.filter(is_test=False).get()
    assert draft.results is None and not draft.activated_at and not Election.objects.exists()


def test_past_elections_are_permanent(staff_client):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL guard")
    _staff, client, _device = staff_client()
    set_up(client)
    post(client, "reset")
    archive = ElectionArchive.objects.get()
    for change in (lambda: ElectionArchive.objects.filter(pk=archive.pk).update(name="x"),
                   lambda: ElectionArchive.objects.filter(pk=archive.pk).delete()):
        with pytest.raises(DatabaseError), transaction.atomic():
            change()


def test_past_elections_pages_and_downloads(staff_client):
    _staff, client, _device = staff_client(operate=True, review=False)
    set_up(client, test_run=True)
    open_voting()
    vote("12025001", kahim=2)
    post(client, "reset")
    archive = ElectionArchive.objects.get()
    assert escape(archive.name) in client.get(reverse("history")).content.decode()
    detail = client.get(reverse("history_detail", args=[archive.pk])).content.decode()
    assert "Kotak kosong" in detail and "Rafael Putra Adventus Naibaho" in detail
    results = client.get(reverse("history_export", args=[archive.pk, "aggregate"]))
    assert results.status_code == 200 and b"kahim,2,Kotak kosong,1" in results.content
    assert client.get(reverse("history_export", args=[archive.pk, "voters"])).status_code == 200
    assert client.get(reverse("history_export", args=[archive.pk, "audit"])).status_code == 200
    assert client.get(reverse("history_export", args=[archive.pk, "ballots"])).status_code == 403


def test_closed_election_shows_counts_on_dashboard(staff_client):
    _staff, client, _device = staff_client()
    set_up(client)
    election = open_voting(seconds=2)
    vote("12025001")
    while timezone.now() < election.closes_at:
        time.sleep(0.05)
    page = client.get(reverse("committee")).content.decode()
    assert 'id="results"' in page and "Juni Martha Octavia" in page


def test_setup_without_a_file_needs_a_saved_list(staff_client):
    _staff, client, _device = staff_client()
    client.cookies["django_language"] = "en"
    response = post(client, "setup")
    assert "no voter list is saved yet" in response.content.decode() and not Election.objects.exists()


def test_saved_voter_list_survives_reset_and_sets_up_without_a_file(staff_client):
    _staff, client, _device = staff_client()
    client.cookies["django_language"] = "en"
    set_up(client)
    post(client, "update_voters", file=spreadsheet("NIM,Password\n12025001,1234\n12025003,5555\n"))
    post(client, "reset")
    assert SavedVoter.objects.count() == 3
    page = client.get(reverse("committee")).content.decode()
    assert "Saved voter list: 3 voters" in page and 'name="file" accept=".xlsx,.csv">' in page  # file optional

    post(client, "setup")
    assert Voter.objects.count() == 3 and Voter.objects.get(user__username="12025002").display_name == "Budi"
    assert authenticate(username="12025001", password="1234") and authenticate(username="12025003", password="5555")

    post(client, "reset")
    set_up(client, text="NIM,Password\n12025009,9999\n")  # a new file replaces the saved list
    assert list(SavedVoter.objects.values_list("nim", flat=True)) == ["12025009"]
    assert Voter.objects.count() == 1
