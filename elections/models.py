import uuid

from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone
from django.utils.translation import get_language
from django.utils.translation import gettext_lazy as _


class User(AbstractUser):
    email = models.EmailField(unique=True)

    class Meta(AbstractUser.Meta):
        constraints = [models.UniqueConstraint(Lower("email"), name="unique_email_casefold")]

    def save(self, *args, **kwargs):
        self.email = self.email.strip().lower()
        old = User.objects.filter(pk=self.pk).first() if self.pk else None
        if self.pk and Voter.objects.filter(user_id=self.pk, election__activated_at__isnull=False).exists():
            if (old.username, old.email) != (self.username, self.email):
                raise ValidationError("Activated voter identity is frozen.")
        super().save(*args, **kwargs)
        if old and old.password != self.password:
            EmailDelivery.objects.filter(user=self, kind="credentials", status="pending").update(
                status="failed", encrypted_payload="", last_error="Superseded by password change")


class Election(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    name = models.CharField(_("Name"), max_length=150, default='Pemilu HMTG "GEA" ITB')
    # Derived from the voting windows: earliest start and latest end (services.sync_envelope).
    opens_at = models.DateTimeField(_("Opens at"), null=True, blank=True, editable=False)
    closes_at = models.DateTimeField(_("Closes at"), null=True, blank=True, editable=False)
    activated_at = models.DateTimeField(null=True, blank=True, editable=False)
    paused = models.BooleanField(default=False, editable=False)
    finalized_at = models.DateTimeField(null=True, blank=True, editable=False)
    result_snapshot = models.JSONField(null=True, blank=True, editable=False)
    credentials_requested_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        verbose_name = _("Election")
        verbose_name_plural = _("Elections")
        constraints = [
            models.CheckConstraint(condition=models.Q(id=1), name="one_election"),
            models.CheckConstraint(condition=models.Q(closes_at__gt=models.F("opens_at")), name="valid_window"),
        ]
        permissions = [("operate_election", "Operate election and send credentials"),
                       ("review_ballots", "Review identity-linked ballots after closing")]

    def clean(self):
        # closes_at may still grow after activation when an operator extends or adds a window.
        if self.pk:
            old = Election.objects.filter(pk=self.pk, activated_at__isnull=False).first()
            if old and (old.name, old.opens_at) != (self.name, self.opens_at):
                raise ValidationError("Activated election configuration is frozen.")

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    @property
    def is_demo(self):
        return self.name.startswith("DEMO")

    @property
    def is_test(self):
        return self.name.startswith("TEST")

    @property
    def state(self):
        now = timezone.now()
        if not self.activated_at:
            return "draft"
        if self.opens_at is None or now < self.opens_at:
            return "scheduled"
        if now >= self.closes_at:
            return "closed"
        if self.paused:
            return "paused"
        return "open" if self.current_window(now) else "between"

    def current_window(self, now=None):
        now = now or timezone.now()
        return self.windows.filter(starts_at__lte=now, ends_at__gt=now).first()

    def next_window(self, now=None):
        now = now or timezone.now()
        return self.windows.filter(starts_at__gt=now).first()

    def __str__(self):
        return self.name


class VotingWindow(models.Model):
    """A half-open voting session [starts_at, ends_at). Change only through the window services."""

    election = models.ForeignKey(Election, on_delete=models.PROTECT, related_name="windows")
    starts_at = models.DateTimeField(_("Starts at"))
    ends_at = models.DateTimeField(_("Ends at"))

    class Meta:
        verbose_name = _("Voting session")
        verbose_name_plural = _("Voting sessions")
        ordering = ["starts_at"]
        constraints = [models.CheckConstraint(condition=models.Q(ends_at__gt=models.F("starts_at")),
                                              name="window_order")]

    def __str__(self):
        return f"{timezone.localtime(self.starts_at):%d %b %Y %H:%M}–{timezone.localtime(self.ends_at):%H:%M}"


class Office(models.Model):
    class Slug(models.TextChoices):
        KAHIM = "kahim", _("Ketua Umum BPH")
        SENATOR = "senator", "Senator"

    election = models.ForeignKey(Election, on_delete=models.PROTECT, related_name="offices", verbose_name=_("Election"))
    slug = models.CharField(_("Office"), max_length=10, choices=Slug.choices)

    class Meta:
        verbose_name = _("Office")
        verbose_name_plural = _("Offices")
        constraints = [models.UniqueConstraint(fields=["election", "slug"], name="unique_office")]
        ordering = ["slug"]

    def __str__(self):
        return self.get_slug_display()

    @property
    def candidate_heading(self):
        return _("Calon Ketua Umum BPH") if self.slug == self.Slug.KAHIM else _("Calon Senator")


class Candidate(models.Model):
    office = models.ForeignKey(Office, on_delete=models.PROTECT, related_name="candidates", verbose_name=_("Office"))
    number = models.PositiveSmallIntegerField(_("Candidate number"), choices=[(1, "1"), (2, "2")])
    name = models.CharField(_("Name"), max_length=150)
    profile_id = models.TextField(_("Profile (Indonesian)"), blank=True)
    profile_en = models.TextField(_("Profile (English)"), blank=True)
    nim = models.CharField("NIM", max_length=8, blank=True,
                           validators=[RegexValidator(r"^[0-9]{8}$", "Enter an eight-digit NIM.")])
    is_blank = models.BooleanField(_("Empty box"), default=False)

    def clean(self):
        super().clean()
        if self.is_blank and (self.number != 2 or self.nim):
            raise ValidationError("The empty box must be choice 2, without a NIM.")

    @property
    def photo_path(self):
        from .candidate_roster import PORTRAITS

        return PORTRAITS.get(self.nim, "") if not self.is_blank else ""

    @property
    def display_name(self):
        return _("Empty box") if self.is_blank else self.name

    class Meta:
        verbose_name = _("Candidate")
        verbose_name_plural = _("Candidates")
        constraints = [models.UniqueConstraint(fields=["office", "number"], name="unique_candidate_number"),
                       models.CheckConstraint(condition=models.Q(number__in=[1, 2]), name="two_candidate_numbers")]
        ordering = ["number"]

    @property
    def profile(self):
        profile = self.profile_en if get_language() == "en" else self.profile_id
        # Hide old placeholders without rewriting frozen election content.
        if profile.strip().rstrip(".").casefold() in {
            "profil belum tersedia", "profil tidak tersedia", "profile not yet available",
            "profile unavailable", "profile not available",
            "visi dan misi calon akan ditampilkan di sini",
            "the candidate's vision and mission will appear here",
        }:
            return ""
        return profile

    def __str__(self):
        return f"{self.office} / {self.number}. {self.name}"


class Voter(models.Model):
    election = models.ForeignKey(Election, on_delete=models.PROTECT, related_name="voters")
    user = models.OneToOneField(User, on_delete=models.PROTECT, related_name="voter")
    display_name = models.CharField(max_length=150, blank=True)
    credentials_issued_at = models.DateTimeField(null=True, blank=True, editable=False)
    # The newest login's session; any older session for this voter is ended on its next request.
    session_key = models.CharField(max_length=40, blank=True, editable=False)

    class Meta:
        verbose_name = _("Voter")
        verbose_name_plural = _("Voters")

    def __str__(self):
        return self.user.username


class Vote(models.Model):
    election = models.ForeignKey(Election, on_delete=models.PROTECT)
    voter = models.ForeignKey(Voter, on_delete=models.PROTECT, related_name="votes")
    office = models.ForeignKey(Office, on_delete=models.PROTECT)
    candidate = models.ForeignKey(Candidate, on_delete=models.PROTECT)
    submitted_at = models.DateTimeField()
    receipt_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    request_id = models.UUIDField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["election", "voter", "office"], name="one_vote_per_office")]
        default_permissions = ()

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Votes are immutable.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Votes are immutable.")


class EmailDelivery(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", _("Pending")
        SENT = "sent", _("Sent")
        FAILED = "failed", _("Failed / review required")

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.PROTECT)
    kind = models.CharField(max_length=20, choices=[("credentials", "Credentials"), ("reset", "Password reset")])
    encrypted_payload = models.TextField(editable=False)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    attempts = models.PositiveSmallIntegerField(default=0)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    provider_id = models.CharField(max_length=100, blank=True)
    last_error = models.CharField(max_length=100, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    bounced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("Email delivery")
        verbose_name_plural = _("Email deliveries")
        indexes = [models.Index(fields=["status", "next_attempt_at"])]


class KioskDevice(models.Model):
    """A committee laptop enrolled for voter logins; the browser holds a signed cookie naming it."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    label = models.CharField(_("label"), max_length=50)
    enrolled_at = models.DateTimeField(default=timezone.now, editable=False)
    revoked_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        ordering = ["enrolled_at"]
        verbose_name = _("Kiosk laptop")
        verbose_name_plural = _("Kiosk laptops")

    def __str__(self):
        return self.label


class AuditEvent(models.Model):
    actor = models.ForeignKey(User, null=True, on_delete=models.PROTECT)
    action = models.CharField(max_length=80)
    details = models.JSONField(default=dict)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = _("Audit event")
        verbose_name_plural = _("Audit events")


class ElectionArchive(models.Model):
    """A finished (or reset) election, kept after its live data is cleared. Append-only; no foreign keys."""

    name = models.CharField(_("Name"), max_length=150)
    is_test = models.BooleanField(_("Test run"), default=False)
    opens_at = models.DateTimeField(null=True)
    closes_at = models.DateTimeField(null=True)
    activated_at = models.DateTimeField(null=True)
    archived_at = models.DateTimeField(default=timezone.now)
    closed_early = models.BooleanField(default=False)  # reset before voting closed
    results = models.JSONField(null=True)  # same shape as Election.result_snapshot; None if never activated
    eligible = models.PositiveIntegerField(default=0)
    voters_csv = models.TextField(blank=True)
    ballots_csv = models.TextField(blank=True)
    audit_csv = models.TextField(blank=True)

    class Meta:
        ordering = ["-archived_at"]
        verbose_name = _("Past election")
        verbose_name_plural = _("Past elections")

    def __str__(self):
        return self.name

    @property
    def votes_cast(self):
        return max((office["total"] for office in (self.results or {}).get("offices", [])), default=0)


class SavedVoter(models.Model):
    """The committee's voter list, remembered across resets so the next setup needs no file.

    Holds password hashes, never passwords. Replaced by each setup upload; merged by each draft upload.
    """

    nim = models.CharField(max_length=8, primary_key=True)
    name = models.CharField(max_length=150, blank=True)
    password = models.CharField(max_length=128)
    saved_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["nim"]
        default_permissions = ()


class ThrottleBucket(models.Model):
    key = models.CharField(max_length=64, primary_key=True)
    window = models.BigIntegerField()
    count = models.PositiveIntegerField(default=0)
