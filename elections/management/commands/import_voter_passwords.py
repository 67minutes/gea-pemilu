import csv
import re
import secrets
from pathlib import Path

from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import Permission
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from elections.models import Election, User, Voter
from elections.services import audit, database_now, lock_election

from .create_committee import COMMITTEE_PERMISSIONS

ADMINS = [f"admin{n}" for n in range(1, 21)]

HEADERS = {"nim": "nim", "password": "password", "nama": "name", "name": "name", "display_name": "name"}


def read_rows(path):
    """Yield (sheet, line, {nim, name, password}) from an .xlsx (every sheet) or a UTF-8 .csv."""
    if path.suffix.lower() == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as handle:
            yield from _rows(path.name, list(csv.reader(handle)))
        return
    try:
        import openpyxl
    except ImportError as exc:
        raise CommandError("Reading .xlsx needs openpyxl (uv sync installs it), or save the file as CSV.") from exc
    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        for sheet in workbook.worksheets:
            yield from _rows(sheet.title, [list(row) for row in sheet.iter_rows(values_only=True)])
    finally:
        workbook.close()


def _rows(sheet, table):
    table = [row for row in table if any(cell not in (None, "") for cell in row)]
    if not table:
        return
    columns = {HEADERS[str(cell).strip().lower()]: i for i, cell in enumerate(table[0])
               if cell is not None and str(cell).strip().lower() in HEADERS}
    if not {"nim", "password"} <= columns.keys():
        raise CommandError(f"Sheet {sheet!r} needs NIM and Password columns.")
    for line, row in enumerate(table[1:], 2):
        def cell(key):
            value = row[columns[key]] if key in columns and columns[key] < len(row) else None
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            return "" if value is None else str(value).strip()
        yield sheet, line, {"nim": cell("nim"), "name": cell("name"), "password": cell("password")}


class Command(BaseCommand):
    help = ("Load committee-issued voter credentials (NIM, name, password) from an .xlsx or .csv. "
            "Existing voters get the new password; new NIMs are added while the voter list is not frozen. "
            "Voter passwords are never printed. Also creates committee accounts admin1-admin20 with random "
            "4-digit passwords (existing ones are kept), shown once and saved next to the spreadsheet. "
            "Keep both files off the server and out of git.")

    def add_arguments(self, parser):
        parser.add_argument("file", type=Path)
        parser.add_argument("--dry-run", action="store_true", help="Validate and summarise without saving")

    def handle(self, *args, file, dry_run, **options):
        if not file.is_file():
            raise CommandError(f"No such file: {file}")
        if not Election.objects.filter(pk=1).exists():
            raise CommandError("Create the election first.")
        rows, per_sheet = {}, {}
        for sheet, line, row in read_rows(file):
            where = f"{sheet} line {line}"
            if not re.fullmatch(r"[0-9]{8}", row["nim"]):
                raise CommandError(f"Invalid NIM on {where}.")
            if not row["password"]:
                raise CommandError(f"Missing password on {where}.")
            if len(row["name"]) > 150:
                raise CommandError(f"Name longer than 150 characters on {where}.")
            if row["nim"] in rows:
                raise CommandError(f"NIM {row['nim']} appears twice (again on {where}).")
            rows[row["nim"]] = row
            per_sheet[sheet] = per_sheet.get(sheet, 0) + 1
        if not rows:
            raise CommandError("The file has no voters.")

        users = {u.username: u for u in User.objects.filter(username__in=rows).select_related("voter")}
        not_voters = sorted(nim for nim, u in users.items() if u.is_staff or not hasattr(u, "voter"))
        if not_voters:
            raise CommandError(f"These NIMs belong to non-voter accounts: {', '.join(not_voters)}")
        new = sorted(set(rows) - set(users))
        election = Election.objects.get(pk=1)
        if new and election.activated_at:
            raise CommandError(f"The activated voter list is frozen; {len(new)} NIMs are not on it "
                               f"(first: {', '.join(new[:5])}).")
        others = Voter.objects.filter(election=election).exclude(user__username__in=rows).count()

        for sheet, count in per_sheet.items():
            self.stdout.write(f"  {sheet}: {count}")
        self.stdout.write(f"{len(rows)} voters: {len(rows) - len(new)} existing get a new password, "
                          f"{len(new)} new. {others} voters already in the system are not in the file "
                          "and keep their current login.")
        existing_admins = set(User.objects.filter(username__in=ADMINS).values_list("username", flat=True))
        new_admins = [name for name in ADMINS if name not in existing_admins]
        self.stdout.write(f"Committee accounts: {len(new_admins)} new"
                          + (f", {len(existing_admins)} already exist and keep their password." if existing_admins else "."))
        if dry_run:
            self.stdout.write("Dry run: nothing saved.")
            return

        self.stdout.write("Hashing passwords...")
        hashes = {nim: make_password(row["password"]) for nim, row in rows.items()}
        admin_passwords = {name: f"{secrets.randbelow(10000):04d}" for name in new_admins}
        admin_hashes = {name: make_password(password) for name, password in admin_passwords.items()}
        permissions = list(Permission.objects.filter(content_type__app_label="elections",
                                                     codename__in=COMMITTEE_PERMISSIONS))
        with transaction.atomic():
            election = lock_election()
            if new and election.activated_at:
                raise CommandError("The election was activated meanwhile; nothing saved.")
            now = database_now()
            for nim, row in rows.items():
                user = users.get(nim)
                if user is None:
                    user = User(username=nim, email=f"{nim}@voter.invalid", password=hashes[nim])
                    user.save()
                    Voter.objects.create(election=election, user=user, display_name=row["name"],
                                         credentials_issued_at=now)
                    continue
                user.password = hashes[nim]
                user.save(update_fields=["password"])
                voter = user.voter
                voter.credentials_issued_at = now
                fields = ["credentials_issued_at"]
                if not election.activated_at and row["name"]:  # names freeze with the voter list
                    voter.display_name = row["name"]
                    fields.append("display_name")
                voter.save(update_fields=fields)
            audit(None, "credentials.imported", count=len(rows), created=len(new))
            for name in new_admins:
                if User.objects.filter(username=name).exists():
                    raise CommandError(f"{name} was created meanwhile; nothing saved.")
                admin = User(username=name, email=f"{name}@committee.invalid", password=admin_hashes[name],
                             is_staff=True)
                admin.save()
                admin.user_permissions.set(permissions)
            if new_admins:
                audit(None, "committee.provisioned", accounts=new_admins)
        self.stdout.write(self.style.SUCCESS(f"Saved credentials for {len(rows)} voters."))
        if new_admins:
            self.write_admins(file, admin_passwords)

    def write_admins(self, spreadsheet, passwords):
        stamp = timezone.localtime().strftime("%Y%m%d-%H%M%S")
        target = spreadsheet.resolve().parent / f"(RAHASIA) admin-credentials-{stamp}.csv"
        with target.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["Username", "Password"])
            writer.writerows(passwords.items())
        self.stdout.write("\nCommittee accounts (sign in at /committee/admin/login/):")
        for name, password in passwords.items():
            self.stdout.write(f"  {name:<8} {password}")
        self.stdout.write(self.style.WARNING(f"Saved to {target}. These passwords are not shown again."))
