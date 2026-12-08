import csv
import uuid
from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import LoginView
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.db.models import Count, Max
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .forms import BallotForm, KioskForm, VoterFileForm, VoterLoginForm, WindowForm
from .kiosk import COOKIE, current_device, sign_device
from .lifecycle import (
    AGGREGATE_HEADER,
    AUDIT_HEADER,
    BALLOTS_HEADER,
    aggregate_rows,
    audit_rows,
    ballot_rows,
    reset_election,
    safe_row,
    setup_election,
    update_voters,
)
from .models import Election, ElectionArchive, EmailDelivery, KioskDevice, Office, SavedVoter, Vote, Voter
from .services import (
    ElectionError,
    activate,
    add_window,
    audit,
    delivery_summary,
    extend_window,
    finalize_results,
    published_results,
    remove_window,
    request_credentials,
    revoke_access,
    set_paused,
    submit_ballot,
)

# Election committee (panitia), shown on the About page. Division titles are proper names, not translated.
COMMITTEE_CHAIR = ("Ketua", "Wafda Agung Mulkinegara", "12024106")
COMMITTEE = [
    ("IT", "Sahara Nada Maheswari", "12024107"),
    ("Pencalonan", "Fernanda Rheza Adiyasa", "12024048"),
    ("Hearing", "Rayhan Pratama", "12024081"),
    ("Uji Panelis dan Debat", "Abdallah Yazid Ma’ruf", "12024034"),
    ("Pemungutan dan Rekapitulasi Suara", "Yedija Giovanni Wistoro", "12024068"),
    ("Grafis", "Masarra Amarantine", "12024101"),
    ("Videografi", "Muhammad Rafie Putra", "12024096"),
    ("Dokumentasi", "Muhammad Iqbal", "12024089"),
    ("Publikasi", "Theo Jonathan Prakarsa Ginting", "12024005"),
    ("Pensuasanaan", "Muhammad Naufal", "12024059"),
    ("Relasi", "Vira Hana Syifa", "12024018"),
    ("Operasional", "Daniel Sitopu", "12024079"),
    ("Sekretaris dan Bendahara", "Rayna Amelia", "12024097"),
    ("Disiplin", "Muhammad Iqbal Rifa’i", "12024076"),
]
# NIMs with a portrait at static/img/committee/<nim>.jpg; the rest keep the placeholder.
COMMITTEE_PHOTOS = {"12024106", "12024107", "12024048", "12024081", "12024034", "12024101", "12024096",
                    "12024089", "12024005", "12024059", "12024018", "12024079", "12024097", "12024076", "12024068"}
HELPDESK = {"name": "Relations Committee - IT", "phone": "0812-9811-7028", "e164": "6281298117028"}


class VoterLoginView(LoginView):
    template_name = "registration/login.html"
    authentication_form = VoterLoginForm
    redirect_authenticated_user = True

    def form_valid(self, form):
        response = super().form_valid(form)
        # Only the newest login stays signed in: KioskMiddleware ends any older session.
        Voter.objects.filter(user=self.request.user).update(session_key=self.request.session.session_key)
        return response

    def get_context_data(self, **kwargs):
        return {**super().get_context_data(**kwargs),
                "kiosk_unenrolled": settings.KIOSK_REQUIRED and not current_device(self.request)}


def committee_required(permission=None):
    def decorate(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if not request.user.is_authenticated or not request.user.is_staff:
                return redirect(f"{reverse('committee_admin:login')}?next={request.path}")
            if permission and not request.user.has_perm(permission):
                raise PermissionDenied
            return view(request, *args, **kwargs)
        return wrapped
    return decorate


@require_GET
def home(request):
    election = Election.objects.first()
    return render(request, "elections/home.html", {"election": election})


@login_required
@never_cache
@require_GET
def dashboard(request):
    voter = get_object_or_404(Voter, user=request.user, user__is_staff=False)
    return render(request, "elections/dashboard.html", {"election": voter.election,
        "voted_at": voter.votes.order_by("submitted_at").values_list("submitted_at", flat=True).first()})


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def ballot(request):
    voter = get_object_or_404(Voter, user=request.user, user__is_staff=False)
    if voter.votes.exists():
        return redirect("dashboard")
    election = voter.election
    if election.state != "open":
        messages.error(request, _("Voting is not open."))
        return redirect("dashboard")
    form = BallotForm(request.POST or None, election=election)
    action = request.POST.get("action")
    if request.method == "POST" and action in {"review", "finalize"} and form.is_valid():
        if action == "finalize":
            try:
                submit_ballot(request.user, form.choices(), form.cleaned_data["request_id"])
            except ElectionError as exc:
                messages.error(request, str(exc))
                return redirect("dashboard")
            # The kiosk is shared: end the session so the next voter starts at the login page.
            logout(request)
            return redirect("done")
        return render(request, "elections/review.html", {"form": form, "election": election,
            "picks": [{"office": office, "candidate": form.cleaned_data[f"office_{office.slug}"]}
                      for office in form.offices]})
    if action == "change":
        form.errors.clear()  # returning to edit is not a failed submission
    return render(request, "elections/ballot.html", {"form": form, "election": election})


@never_cache
@require_GET
def done(request):
    return render(request, "elections/done.html")


@never_cache
@require_GET
def results(request):
    election = Election.objects.first()
    snapshot = published_results() if election else None
    labels = dict(Office.Slug.choices)
    offices = []
    for office in snapshot["offices"] if snapshot else []:
        highest = max((c["votes"] for c in office["candidates"]), default=0)
        leaders = [c for c in office["candidates"] if c["votes"] == highest]
        winner = dict(leaders[0]) if highest > 0 and len(leaders) == 1 else None
        if winner:
            winner["display_name"] = _("Empty box") if winner.get("is_blank") else winner["name"]
        offices.append({"slug": office["slug"], "label": labels.get(office["slug"], office["slug"]), "winner": winner,
                        "no_votes": highest == 0})
    # Only the public projection reaches the template; full counts stay in the committee snapshot.
    return render(request, "elections/results.html", {"election": election if snapshot is None else None,
                                                       "published": snapshot is not None,
                                                       "offices": offices})


@require_GET
def about(request):
    return render(request, "elections/about.html", {"chair": COMMITTEE_CHAIR, "committee": COMMITTEE,
        "photos": COMMITTEE_PHOTOS})


@require_GET
def helpdesk(request):
    return render(request, "elections/helpdesk.html", {"contact": HELPDESK})


@committee_required()
@never_cache
@require_GET
def committee(request):
    election = Election.objects.first()
    results = published_results() if election else None
    turnout = []
    if election:
        turnout = [{"office": office, "votes": Vote.objects.filter(office=office).count()}
                   for office in election.offices.all()]
    return render(request, "committee/index.html", {"election": election, "turnout": turnout,
        "eligible": election.voters.count() if election else 0, "deliveries": delivery_summary(),
        "failed_deliveries": EmailDelivery.objects.filter(status="failed").select_related("user")[:100],
        "can_operate": request.user.has_perm("elections.operate_election"),
        "can_review": request.user.has_perm("elections.review_ballots"),
        "voters": Voter.objects.select_related("user").order_by("user__username"),
        "windows": election.windows.all() if election else [], "now": timezone.now(),
        "window_form": WindowForm(), "voter_form": VoterFileForm(),
        "results": results, "results_offices": labelled_offices(results),
        "archive_count": ElectionArchive.objects.count(),
        "saved_list": SavedVoter.objects.aggregate(count=Count("nim"), saved_at=Max("saved_at"))})


def labelled_offices(snapshot):
    labels = dict(Office.Slug.choices)
    return [{**office, "label": labels.get(office["slug"], office["slug"])}
            for office in (snapshot or {}).get("offices", [])]


def window_action(request, action):
    form = WindowForm(request.POST)
    if not form.is_valid():
        raise ElectionError(_("Enter a valid date and time for the voting session."))
    data = form.cleaned_data
    if action == "add_window":
        if not data["starts_at"]:
            raise ElectionError(_("Enter a valid date and time for the voting session."))
        add_window(request.user, data["starts_at"], data["ends_at"])
    elif action == "extend_window":
        extend_window(request.user, data["window_id"], data["ends_at"])


@committee_required("elections.operate_election")
@never_cache
@require_http_methods(["GET", "POST"])
def kiosks(request):
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "enroll":
            form = KioskForm(request.POST)
            if not form.is_valid():
                messages.error(request, _("Enter a label for this laptop."))
                return redirect("kiosks")
            device = KioskDevice.objects.create(label=form.cleaned_data["label"])
            audit(request.user, "kiosk.enrolled", device=str(device.pk), label=device.label)
            messages.success(request, _("This browser is now enrolled. Log out of the committee before voters use it."))
            response = redirect("kiosks")
            response.set_cookie(COOKIE, sign_device(device), max_age=settings.KIOSK_COOKIE_AGE,
                                secure=settings.SESSION_COOKIE_SECURE, httponly=True, samesite="Lax")
            return response
        if action == "revoke":
            try:
                device_id = uuid.UUID(request.POST.get("device_id", ""))
            except ValueError:
                device_id = None
            device = device_id and KioskDevice.objects.filter(pk=device_id, revoked_at__isnull=True).first()
            if not device:
                messages.error(request, _("Invalid kiosk laptop."))
                return redirect("kiosks")
            device.revoked_at = timezone.now()
            device.save(update_fields=["revoked_at"])
            audit(request.user, "kiosk.revoked", device=str(device.pk), label=device.label)
            messages.success(request, _("Kiosk laptop revoked. Voters signed in on it are logged out."))
            return redirect("kiosks")
        raise PermissionDenied
    return render(request, "committee/kiosks.html", {"devices": KioskDevice.objects.all(),
        "current": current_device(request), "form": KioskForm()})


@committee_required("elections.operate_election")
@require_POST
def committee_action(request):
    action = request.POST.get("action")
    try:
        if action in {"setup", "update_voters"}:
            form = VoterFileForm(request.POST, request.FILES)
            if not form.is_valid():
                raise ElectionError(" ".join(e for errors in form.errors.values() for e in errors))
            if action == "setup":
                election, created = setup_election(request.user, form.cleaned_data["file"],
                                                   form.cleaned_data["test_run"])
                messages.success(request, _("%(name)s is set up with %(count)s voters. Add the voting sessions, "
                                            "then activate.") % {"name": election.name, "count": created})
            else:
                if not form.cleaned_data["file"]:
                    raise ElectionError(_("Choose the voter spreadsheet."))
                created, updated = update_voters(request.user, form.cleaned_data["file"])
                messages.success(request, _("Added %(created)s voters and changed the password of %(updated)s.")
                                 % {"created": created, "updated": updated})
        elif action == "reset":
            archive = reset_election(request.user, request.POST.get("confirm", ""))
            messages.success(request, _("%(name)s is saved in Past elections. Set up the next election below.")
                             % {"name": archive.name})
        elif action == "activate":
            activate(request.user)
        elif action in {"pause", "resume"}:
            set_paused(request.user, action == "pause")
        elif action in {"add_window", "extend_window"}:
            window_action(request, action)
        elif action == "remove_window":
            window_id = request.POST.get("window_id", "")
            if not window_id.isdigit():
                raise ElectionError(_("Invalid voting session."))
            remove_window(request.user, int(window_id))
        elif action == "credentials":
            request_credentials(request.user)
            messages.success(request, _("Credential generation is queued. Check delivery status shortly."))
        elif action == "revoke":
            voter_id = request.POST.get("voter_id", "")
            if not voter_id.isdigit() or not Voter.objects.filter(pk=voter_id).exists():
                raise ElectionError(_("Invalid voter."))
            revoke_access(request.user, voter_id)
        else:
            raise PermissionDenied
    except ElectionError as exc:
        messages.error(request, str(exc))
    return redirect("committee")


def csv_response(filename, header, rows):
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Cache-Control"] = "no-store, private"
    writer = csv.writer(response)
    writer.writerow(header)
    writer.writerows(safe_row(row) for row in rows)
    return response


def stored_csv(filename, text):
    response = HttpResponse(text, content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Cache-Control"] = "no-store, private"
    return response


@committee_required()
@never_cache
@require_GET
def export_results(request, kind):
    check_export_permission(request, kind)
    snapshot = finalize_results()
    if not snapshot:
        raise PermissionDenied(_("Exports are available after closing."))
    if kind == "ballots":
        audit(request.user, "export.identity_ballots")
        return csv_response("gea-ballots.csv", BALLOTS_HEADER, ballot_rows())
    if kind == "aggregate":
        audit(request.user, "export.aggregate")
        return csv_response("gea-results.csv", AGGREGATE_HEADER, aggregate_rows(snapshot))
    if kind == "audit":
        audit(request.user, "export.audit")
        return csv_response("gea-audit.csv", AUDIT_HEADER, audit_rows())
    raise PermissionDenied


def check_export_permission(request, kind):
    if kind == "ballots" and not request.user.has_perm("elections.review_ballots"):
        raise PermissionDenied
    if kind == "audit" and not request.user.has_perm("elections.operate_election"):
        raise PermissionDenied


@committee_required()
@never_cache
@require_GET
def history(request):
    return render(request, "committee/history.html", {"archives": ElectionArchive.objects.all()})


@committee_required()
@never_cache
@require_GET
def history_detail(request, pk):
    archive = get_object_or_404(ElectionArchive, pk=pk)
    return render(request, "committee/history_detail.html", {"archive": archive,
        "offices": labelled_offices(archive.results),
        "can_operate": request.user.has_perm("elections.operate_election"),
        "can_review": request.user.has_perm("elections.review_ballots")})


@committee_required()
@never_cache
@require_GET
def history_export(request, pk, kind):
    archive = get_object_or_404(ElectionArchive, pk=pk)
    check_export_permission(request, kind)
    stem = f"gea-{archive.archived_at:%Y%m%d}-{archive.pk}"
    audit(request.user, "export.archive", archive=archive.pk, kind=kind)
    if kind == "aggregate" and archive.results:
        return csv_response(f"{stem}-results.csv", AGGREGATE_HEADER, aggregate_rows(archive.results))
    if kind == "voters":
        return stored_csv(f"{stem}-voters.csv", archive.voters_csv)
    if kind == "ballots":
        return stored_csv(f"{stem}-ballots.csv", archive.ballots_csv)
    if kind == "audit":
        return stored_csv(f"{stem}-audit.csv", archive.audit_csv)
    raise PermissionDenied


@require_GET
def health_live(request):
    return JsonResponse({"status": "ok"})


@require_GET
def health_ready(request):
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        return JsonResponse({"status": "ready"})
    except Exception:
        return JsonResponse({"status": "unavailable"}, status=503)
