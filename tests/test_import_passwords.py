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
