from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from elections.lifecycle import apply_candidate_roster
from elections.models import Election


class Command(BaseCommand):
    help = "Apply the supplied BPH and senator candidates to an existing draft. Never creates or opens an election."

    @transaction.atomic
    def handle(self, *args, **options):
        election = Election.objects.select_for_update().first()
        if not election or election.activated_at:
            raise CommandError("An existing, unactivated draft election is required. Nothing was changed.")
        apply_candidate_roster(election)
        self.stdout.write("Configured Rafael and the empty box for BPH; Juni and the empty box for senator. Schedule unchanged.")
