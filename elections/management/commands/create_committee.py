import getpass

from django.contrib.auth.models import Permission
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from elections.models import User
from elections.services import audit

COMMITTEE_PERMISSIONS = ["operate_election", "view_election", "add_election", "change_election",
                         "view_office", "add_office", "change_office", "view_candidate", "add_candidate",
                         "change_candidate", "view_voter", "view_emaildelivery", "view_auditevent"]


class Command(BaseCommand):
    help = "Create a committee account that signs in with username and password only."

    def add_arguments(self, parser):
        parser.add_argument("username")
        parser.add_argument("email")
        parser.add_argument("--review-ballots", action="store_true")

    @transaction.atomic
    def handle(self, *args, **options):
        if User.objects.filter(username=options["username"]).exists():
            raise CommandError("Username already exists. Use a separate committee identity.")
        password = getpass.getpass("Committee password: ")
        if not password:
            raise CommandError("Password cannot be empty.")
        if password != getpass.getpass("Confirm password: "):
            raise CommandError("Passwords do not match.")
        user = User(username=options["username"], email=options["email"], is_staff=True)
        user.full_clean(exclude=["password"])
        user.set_password(password)
        user.save()
        codes = list(COMMITTEE_PERMISSIONS)
        if options["review_ballots"]:
            codes.append("review_ballots")
        user.user_permissions.set(Permission.objects.filter(content_type__app_label="elections", codename__in=codes))
        audit(user, "committee.provisioned", ballot_reviewer=options["review_ballots"])
        self.stdout.write(self.style.SUCCESS("Account created. Sign in at /committee/admin/login/."))
