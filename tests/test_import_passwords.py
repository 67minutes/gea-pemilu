from io import StringIO

import openpyxl
import pytest
from django.contrib.auth import authenticate
from django.core.management import call_command
from django.core.management.base import CommandError

from elections.models import AuditEvent, User, Voter

pytestmark = pytest.mark.django_db


def workbook(path, sheets):
    book = openpyxl.Workbook()
    book.remove(book.active)
    for title, rows in sheets.items():
        sheet = book.create_sheet(title)
        sheet.append(["No", "Nama", "NIM", "Password"])
        for row in rows:
            sheet.append(row)
        sheet.append([None, None, None, None])
    book.save(path)
    return path


def test_imports_every_sheet_and_sets_passwords(make_election, tmp_path):
    election, *_ = make_election(active=False, voter_count=1)
    path = workbook(tmp_path / "voters.xlsx", {
        "Angkatan 2025": [[1.0, "Ani", "12025001", "0411"], [2.0, "Budi", "12025002", "9026"]],
        "Angkatan 2024": [[1.0, "Existing", "12000001", "1234"]],
    })
    out = StringIO()
    call_command("import_voter_passwords", str(path), stdout=out)
    assert "0411" not in out.getvalue() and "Saved credentials for 3 voters" in out.getvalue()
    assert authenticate(username="12025001", password="0411")
    assert authenticate(username="12000001", password="1234")
    new = Voter.objects.get(user__username="12025002")
    assert new.display_name == "Budi" and new.credentials_issued_at and new.user.email == "12025002@voter.invalid"
    assert Voter.objects.filter(election=election, credentials_issued_at__isnull=False).count() == 3
    assert AuditEvent.objects.filter(action="credentials.imported").exists()


def test_dry_run_saves_nothing(make_election, tmp_path):
    make_election(active=False, voter_count=0)
    path = workbook(tmp_path / "voters.xlsx", {"A": [[1, "Ani", "12025001", "0411"]]})
    call_command("import_voter_passwords", str(path), "--dry-run", stdout=StringIO())
    assert not User.objects.filter(username="12025001").exists()


def test_activated_list_rejects_new_nims_but_updates_existing(make_election, tmp_path):
    make_election(active=True, voter_count=1)
    with pytest.raises(CommandError, match="frozen"):
        call_command("import_voter_passwords",
                     str(workbook(tmp_path / "a.xlsx", {"A": [[1, "Ani", "12025001", "0411"]]})), stdout=StringIO())
    call_command("import_voter_passwords",
                 str(workbook(tmp_path / "b.xlsx", {"A": [[1, "X", "12000001", "5555"]]})), stdout=StringIO())
    assert authenticate(username="12000001", password="5555")


@pytest.mark.parametrize("rows, message", [
    ([[1, "Ani", "1202500", "0411"]], "Invalid NIM"),
    ([[1, "Ani", "12025001", None]], "Missing password"),
    ([[1, "Ani", "12025001", "1"], [2, "Ani", "12025001", "2"]], "twice"),
])
def test_rejects_bad_rows(make_election, tmp_path, rows, message):
    make_election(active=False, voter_count=0)
    with pytest.raises(CommandError, match=message):
        call_command("import_voter_passwords", str(workbook(tmp_path / "v.xlsx", {"A": rows})), stdout=StringIO())
    assert not User.objects.exists()


def test_refuses_committee_accounts(make_election, tmp_path):
    make_election(active=False, voter_count=0)
    User.objects.create_user(username="12024005", email="c@itb.ac.id", password="x", is_staff=True)
    with pytest.raises(CommandError, match="non-voter"):
        call_command("import_voter_passwords",
                     str(workbook(tmp_path / "v.xlsx", {"A": [[1, "C", "12024005", "1111"]]})), stdout=StringIO())


def test_creates_twenty_committee_accounts_once(make_election, tmp_path):
    import csv

    make_election(active=False, voter_count=0)
    path = workbook(tmp_path / "voters.xlsx", {"A": [[1, "Ani", "12025001", "0411"]]})
    out = StringIO()
    call_command("import_voter_passwords", str(path), stdout=out)
    admins = User.objects.filter(username__startswith="admin", is_staff=True)
    assert sorted(admins.values_list("username", flat=True)) == sorted(f"admin{n}" for n in range(1, 21))
    assert not admins.filter(is_superuser=True).exists()
    assert all(a.has_perm("elections.operate_election") and not a.has_perm("elections.review_ballots")
               for a in admins)
    [saved] = tmp_path.glob("*admin-credentials-*.csv")
    rows = list(csv.DictReader(saved.open(encoding="utf-8-sig")))
    assert len(rows) == 20 and all(len(r["Password"]) == 4 and r["Password"].isdigit() for r in rows)
    assert all(authenticate(username=r["Username"], password=r["Password"]) for r in rows)
    assert "admin20" in out.getvalue()

    hashes = dict(admins.values_list("username", "password"))
    call_command("import_voter_passwords", str(path), stdout=StringIO())
    assert dict(User.objects.filter(username__in=hashes).values_list("username", "password")) == hashes
    assert len(list(tmp_path.glob("*admin-credentials-*.csv"))) == 1


def test_dry_run_creates_no_committee_accounts(make_election, tmp_path):
    make_election(active=False, voter_count=0)
    path = workbook(tmp_path / "voters.xlsx", {"A": [[1, "Ani", "12025001", "0411"]]})
    call_command("import_voter_passwords", str(path), "--dry-run", stdout=StringIO())
    assert not User.objects.filter(is_staff=True).exists() and not list(tmp_path.glob("*.csv"))


def test_bundle_round_trip_through_paste_block(make_election, tmp_path, monkeypatch):
    import csv
    import io

    make_election(active=False, voter_count=1)
    path = workbook(tmp_path / "voters.xlsx", {"A": [[1, "Ani", "12025001", "0411"], [2, "Old", "12000001", "7777"]]})
    out = StringIO()
    call_command("import_voter_passwords", str(path), "--make-bundle", stdout=out)
    [paste] = tmp_path.glob("*render-shell-paste-*.txt")
    text = paste.read_text(encoding="utf-8")
    assert "0411" not in text and "7777" not in text and not User.objects.filter(username="12025001").exists()
    assert text.startswith("python manage.py import_voter_passwords --bundle - <<'GEA_BUNDLE'\n")
    assert text.endswith("\nGEA_BUNDLE\n") and max(len(line) for line in text.splitlines()) <= 80

    body = text.split("\n", 1)[1]  # what the shell feeds on standard input
    monkeypatch.setattr("sys.stdin", io.StringIO(body))
    call_command("import_voter_passwords", "--bundle", "-", stdout=StringIO())
    assert authenticate(username="12025001", password="0411") and authenticate(username="12000001", password="7777")
    [saved] = tmp_path.glob("*admin-credentials-*.csv")
    rows = list(csv.DictReader(saved.open(encoding="utf-8-sig")))
    assert len(rows) == 20 and all(authenticate(username=r["Username"], password=r["Password"]) for r in rows)

    monkeypatch.setattr("sys.stdin", io.StringIO(body))
    again = StringIO()
    call_command("import_voter_passwords", "--bundle", "-", stdout=again)
    assert "password NOT changed" in again.getvalue()


def test_damaged_bundle_saves_nothing(make_election, tmp_path, monkeypatch):
    import io

    make_election(active=False, voter_count=0)
    path = workbook(tmp_path / "voters.xlsx", {"A": [[1, "Ani", "12025001", "0411"]]})
    call_command("import_voter_passwords", str(path), "--make-bundle", stdout=StringIO())
    [paste] = tmp_path.glob("*render-shell-paste-*.txt")
    lines = paste.read_text(encoding="utf-8").splitlines()[1:]
    monkeypatch.setattr("sys.stdin", io.StringIO("\n".join(lines[: len(lines) // 2])))
    with pytest.raises(CommandError, match="incomplete"):
        call_command("import_voter_passwords", "--bundle", "-", stdout=StringIO())
    assert not User.objects.exists()


def test_empty_database_gets_a_draft_election_with_candidates(tmp_path, monkeypatch):
    import io

    from elections.models import Candidate, Election

    path = workbook(tmp_path / "voters.xlsx", {"A": [[1, "Ani", "12025001", "0411"]]})
    call_command("import_voter_passwords", str(path), "--make-bundle", stdout=StringIO())
    [paste] = tmp_path.glob("*render-shell-paste-*.txt")
    monkeypatch.setattr("sys.stdin", io.StringIO(paste.read_text(encoding="utf-8").split("\n", 1)[1]))
    out = StringIO()
    call_command("import_voter_passwords", "--bundle", "-", stdout=out)
    election = Election.objects.get(pk=1)
    assert election.activated_at is None and Candidate.objects.filter(office__election=election).count() == 4
    assert authenticate(username="12025001", password="0411") and "Created the draft election" in out.getvalue()
