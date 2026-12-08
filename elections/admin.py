from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Min
from django.utils.translation import gettext_lazy as _

from .models import (
    AuditEvent,
    Candidate,
    Election,
    ElectionArchive,
    EmailDelivery,
    KioskDevice,
    Office,
    Voter,
    VotingWindow,
)
from .services import audit

# Committee sign-in is username + password only (no authenticator), by committee decision.
site = admin.AdminSite(name="committee_admin")
site.site_header = _("HMTG “GEA” ITB — Committee")
site.site_title = "GEA Pemilu"
site.index_title = _("Election configuration")
site.site_url = "/committee/"


class ConfigurationAdmin(admin.ModelAdmin):
    """Every configuration mutation serializes against activation and voting."""

    @transaction.atomic
    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        election = Election.objects.select_for_update().first()
        if request.method == "POST" and election and election.activated_at:
            raise PermissionDenied("Activated election configuration is frozen.")
        return super().changeform_view(request, object_id, form_url, extra_context)

    @transaction.atomic
    def delete_view(self, request, object_id, extra_context=None):
        election = Election.objects.select_for_update().first()
        if election and election.activated_at:
            raise PermissionDenied
        return super().delete_view(request, object_id, extra_context)

    def has_add_permission(self, request):
        return not Election.objects.filter(activated_at__isnull=False).exists() and super().has_add_permission(request)

    def has_change_permission(self, request, obj=None):
        return not Election.objects.filter(activated_at__isnull=False).exists() and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return False

    def log_addition(self, request, obj, message):
        audit(request.user, "configuration.created", model=obj._meta.label, object_id=str(obj.pk))
        return super().log_addition(request, obj, message)

    def log_change(self, request, obj, message):
        audit(request.user, "configuration.changed", model=obj._meta.label, object_id=str(obj.pk))
        return super().log_change(request, obj, message)


class VotingWindowInline(admin.TabularInline):
    """Sessions are managed on the committee page, which enforces the activation rules."""

    model = VotingWindow
    fields = ["__str__"]
    readonly_fields = ["__str__"]
    extra = 0

    def has_view_permission(self, request, obj=None):
        return True  # the election change page itself is permission-gated

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Election, site=site)
class ElectionAdmin(ConfigurationAdmin):
    fields = ["name", "opens_at", "closes_at"]
    readonly_fields = ["opens_at", "closes_at"]
    list_display = ["name", "opens_at", "closes_at", "activated_at", "paused"]
    inlines = [VotingWindowInline]


@admin.register(Office, site=site)
class OfficeAdmin(ConfigurationAdmin):
    list_display = ["slug", "election"]


@admin.register(Candidate, site=site)
class CandidateAdmin(ConfigurationAdmin):
    list_display = ["name", "office", "number"]
    list_filter = ["office"]


class ReadOnlyAdmin(admin.ModelAdmin):
    actions = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class VotedFilter(admin.SimpleListFilter):
    title = _("voted")
    parameter_name = "voted"

    def lookups(self, request, model_admin):
        return [("yes", _("Has voted")), ("no", _("Has not voted"))]

    def queryset(self, request, queryset):
        if self.value() in ("yes", "no"):
            return queryset.filter(voted_at__isnull=self.value() == "no")
        return queryset


@admin.register(Voter, site=site)
class VoterAdmin(ReadOnlyAdmin):
    """Shows whether and when each voter voted, never what they chose."""

    fields = ["user", "display_name", "credentials_issued_at", "voted_at"]
    readonly_fields = ["voted_at"]
    list_display = ["user", "display_name", "credentials_issued_at", "voted", "voted_at"]
    list_filter = [VotedFilter]
    search_fields = ["user__username", "user__email", "display_name"]

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(voted_at=Min("votes__submitted_at"))

    @admin.display(description=_("Voted"), boolean=True, ordering="voted_at")
    def voted(self, voter):
        return voter.voted_at is not None

    @admin.display(description=_("Voted at"), ordering="voted_at")
    def voted_at(self, voter):
        return getattr(voter, "voted_at", None)


@admin.register(EmailDelivery, site=site)
class EmailDeliveryAdmin(ReadOnlyAdmin):
    fields = ["user", "kind", "status", "attempts", "last_error", "provider_id", "created_at", "delivered_at", "bounced_at"]
    list_display = ["user", "kind", "status", "attempts", "last_error", "delivered_at", "bounced_at"]
    list_filter = ["status", "kind"]


@admin.register(KioskDevice, site=site)
class KioskDeviceAdmin(ReadOnlyAdmin):
    fields = ["label", "enrolled_at", "revoked_at"]
    list_display = ["label", "enrolled_at", "revoked_at"]


@admin.register(AuditEvent, site=site)
class AuditAdmin(ReadOnlyAdmin):
    list_display = ["created_at", "actor", "action"]
    fields = ["created_at", "actor", "action", "details"]
    list_filter = ["action"]


@admin.register(ElectionArchive, site=site)
class ElectionArchiveAdmin(ReadOnlyAdmin):
    """Past elections; results and downloads are on the committee page's Past elections."""

    fields = ["name", "is_test", "opens_at", "closes_at", "activated_at", "archived_at", "closed_early", "eligible",
              "results"]
    list_display = ["name", "is_test", "archived_at", "eligible", "closed_early"]
