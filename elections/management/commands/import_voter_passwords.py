import base64
import csv
import json
import secrets
import sys
import textwrap
import zlib
from io import StringIO
from pathlib import Path

from django.contrib.auth.hashers import identify_hasher, make_password
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone, translation

from elections import voter_import as spreadsheet
from elections.models import Election, User, Voter
from elections.services import audit, database_now, lock_election

from .create_committee import COMMITTEE_PERMISSIONS

ADMINS = [f"admin{n}" for n in range(1, 21)]
BUNDLE_END = "GEA_BUNDLE"

def check_voter(nim, name, where):
    try:
        with translation.override("en"):
            spreadsheet.check_voter(nim, name, where)
    except spreadsheet.SpreadsheetError as exc:
        raise CommandError(str(exc)) from exc


def parse_file(path):
    try:
        with path.open("rb") as handle, translation.override("en"):
            return spreadsheet.parse_file(handle, path.name)
    except spreadsheet.SpreadsheetError as exc:
        raise CommandError(str(exc)) from exc


def encode_bundle(voters, admins):
    """voters: {nim: (name, hash)}, admins: {username: hash} -> base64 lines.

    Hashes of 4-digit passwords are trivial to brute-force: treat the block as secret as the spreadsheet.
    """
    data = json.dumps({"v": 1, "voters": [[nim, name, hashed] for nim, (name, hashed) in voters.items()],
                       "admins": admins}, separators=(",", ":")).encode()
    return "\n".join(textwrap.wrap(base64.b64encode(zlib.compress(data, 9)).decode(), 76))


def decode_bundle(text):
    try:
        lines = [line.strip() for line in text.splitlines()]
        data = json.loads(zlib.decompress(base64.b64decode("".join(line for line in lines if line and line != BUNDLE_END))))
        assert data["v"] == 1
        voters, admins = {}, {}
        for nim, name, hashed in data["voters"]:
            check_voter(nim, name, f"NIM {nim}")
            identify_hasher(hashed)
            if nim in voters:
                raise CommandError(f"NIM {nim} appears twice.")
            voters[nim] = (name, hashed)
        for username, hashed in data["admins"].items():
            if username not in ADMINS:
                raise CommandError(f"Unexpected account {username}.")
            identify_hasher(hashed)
            admins[username] = hashed
    except CommandError:
        raise
    except Exception as exc:
        raise CommandError("The pasted block is incomplete or damaged. Copy the whole block again.") from exc
    if not voters:
        raise CommandError("The pasted block has no voters.")
    return voters, admins


def stamp():
    return timezone.localtime().strftime("%Y%m%d-%H%M%S")


class Command(BaseCommand):
    help = ("Load committee-issued voter credentials (NIM, name, password) and create committee accounts "
            "admin1-admin20 with random 4-digit passwords. "
            "Laptop: `FILE --make-bundle` writes a block to paste into the Render Shell (no database "
            "needed; as secret as the spreadsheet). Server: `--bundle -` reads that block. `FILE` alone writes straight to the "
            "database in DATABASE_URL. Existing voters get the new password; new NIMs are added only before "
            "activation; existing admins keep theirs. Keep the spreadsheet and admin CSV out of git.")

    def add_arguments(self, parser):
        parser.add_argument("file", type=Path, nargs="?", help="The committee spreadsheet (.xlsx or .csv)")
        parser.add_argument("--make-bundle", action="store_true",
                            help="Write a block to paste into the Render Shell instead of saving here")
        parser.add_argument("--bundle", help="Read a pasted block from this file, or - for standard input")
        parser.add_argument("--dry-run", action="store_true", help="Validate and summarise without saving")

    def handle(self, *args, file, make_bundle, bundle, dry_run, **options):
        if bundle:
            text = sys.stdin.read() if bundle == "-" else Path(bundle).read_text(encoding="utf-8")
            voters, admin_hashes = decode_bundle(text)
            self.stdout.write(f"Read {len(voters)} voters and {len(admin_hashes)} committee accounts.")
            plan = self.plan(voters, admin_hashes)
            if dry_run:
                self.stdout.write("Dry run: nothing saved.")
                return
            created = self.save(voters, admin_hashes, plan)
            skipped = [name for name in admin_hashes if name not in created]
            if skipped:
                self.stdout.write(self.style.WARNING(
                    f"Already existed, password NOT changed (ignore their line in the CSV): {', '.join(skipped)}"))
            return

        if not file or not file.is_file():
            raise CommandError(f"No such file: {file}" if file else "Give the spreadsheet, or --bundle -.")
        rows, per_sheet = parse_file(file)
        for sheet, count in per_sheet.items():
            self.stdout.write(f"  {sheet}: {count}")

        if make_bundle:
            self.stdout.write(f"{len(rows)} voters. Hashing passwords...")
            voters = {nim: (row["name"], make_password(row["password"])) for nim, row in rows.items()}
            passwords = {name: f"{secrets.randbelow(10000):04d}" for name in ADMINS}
            if dry_run:
                self.stdout.write("Dry run: nothing written.")
                return
            hashes = {name: make_password(password) for name, password in passwords.items()}
            target = file.resolve().parent / f"(RAHASIA) render-shell-paste-{stamp()}.txt"
            target.write_text(f"python manage.py import_voter_passwords --bundle - <<'{BUNDLE_END}'\n"
                              f"{encode_bundle(voters, hashes)}\n{BUNDLE_END}\n", encoding="utf-8", newline="\n")
            self.write_admins(file, passwords)
            self.stdout.write(self.style.SUCCESS(f"Paste block saved to {target}"))
            self.stdout.write(f"PASTE_FILE={target}")
            return

        plan = self.plan({nim: (row["name"], None) for nim, row in rows.items()}, dict.fromkeys(ADMINS))
        if dry_run:
            self.stdout.write("Dry run: nothing saved.")
            return
        self.stdout.write("Hashing passwords...")
        voters = {nim: (row["name"], make_password(row["password"])) for nim, row in rows.items()}
        passwords = {name: f"{secrets.randbelow(10000):04d}" for name in plan["new_admins"]}
        created = self.save(voters, {name: make_password(p) for name, p in passwords.items()}, plan)
        if created:
            self.write_admins(file, {name: passwords[name] for name in created})

    def plan(self, voters, admins):
        election = Election.objects.filter(pk=1).first()
        if election is None:
            self.stdout.write("No election yet: a draft election with the supplied candidates will be created.")
        users = {u.username: u for u in User.objects.filter(username__in=voters).select_related("voter")}
        not_voters = sorted(nim for nim, u in users.items() if u.is_staff or not hasattr(u, "voter"))
        if not_voters:
            raise CommandError(f"These NIMs belong to non-voter accounts: {', '.join(not_voters)}")
        new = sorted(set(voters) - set(users))
        if new and election and election.activated_at:
            raise CommandError(f"The activated voter list is frozen; {len(new)} NIMs are not on it "
                               f"(first: {', '.join(new[:5])}).")
        others = Voter.objects.filter(election=election).exclude(user__username__in=voters).count() if election else 0
        existing_admins = set(User.objects.filter(username__in=admins).values_list("username", flat=True))
        new_admins = [name for name in admins if name not in existing_admins]
        self.stdout.write(f"{len(voters)} voters: {len(voters) - len(new)} existing get a new password, "
                          f"{len(new)} new. {others} voters already in the system are not in the list "
                          "and keep their current login.")
        self.stdout.write(f"Committee accounts: {len(new_admins)} new"
                          + (f", {len(existing_admins)} already exist and keep their password."
                             if existing_admins else "."))
        return {"users": users, "new": new, "new_admins": new_admins}

    def save(self, voters, admin_hashes, plan):
        users, new = plan["users"], plan["new"]
        permissions = list(Permission.objects.filter(content_type__app_label="elections",
                                                     codename__in=COMMITTEE_PERMISSIONS))
        created = []
        with transaction.atomic():
            if not Election.objects.filter(pk=1).exists():
                Election.objects.create(pk=1)
                call_command("configure_candidates", stdout=StringIO())
                audit(None, "election.created", via="import_voter_passwords")
                self.stdout.write("Created the draft election with the supplied candidates.")
            election = lock_election()
            if new and election.activated_at:
                raise CommandError("The election was activated meanwhile; nothing saved.")
            now = database_now()
            for nim, (name, hashed) in voters.items():
                user = users.get(nim)
                if user is None:
                    user = User(username=nim, email=f"{nim}@voter.invalid", password=hashed)
                    user.save()
                    Voter.objects.create(election=election, user=user, display_name=name,
                                         credentials_issued_at=now)
                    continue
                user.password = hashed
                user.save(update_fields=["password"])
                voter = user.voter
                voter.credentials_issued_at = now
                fields = ["credentials_issued_at"]
                if not election.activated_at and name:  # names freeze with the voter list
                    voter.display_name = name
                    fields.append("display_name")
                voter.save(update_fields=fields)
            audit(None, "credentials.imported", count=len(voters), created=len(new))
            for name in plan["new_admins"]:
                if User.objects.filter(username=name).exists():
                    continue
                admin = User(username=name, email=f"{name}@committee.invalid", password=admin_hashes[name],
                             is_staff=True)
                admin.save()
                admin.user_permissions.set(permissions)
                created.append(name)
            if created:
                audit(None, "committee.provisioned", accounts=created)
        self.stdout.write(self.style.SUCCESS(f"Saved credentials for {len(voters)} voters"
                                             + (f" and created {', '.join(created)}." if created else ".")))
        return created

    def write_admins(self, spreadsheet, passwords):
        target = spreadsheet.resolve().parent / f"(RAHASIA) admin-credentials-{stamp()}.csv"
        with target.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["Username", "Password"])
            writer.writerows(passwords.items())
        self.stdout.write("\nCommittee accounts (sign in at /committee/admin/login/):")
        for name, password in passwords.items():
            self.stdout.write(f"  {name:<8} {password}")
        self.stdout.write(self.style.WARNING(f"Saved to {target}. These passwords are not shown again."))
