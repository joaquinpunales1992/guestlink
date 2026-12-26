import datetime
import decimal

from django.conf import settings
from django.contrib import admin, messages
from django.db.models import Count, Q, Sum
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.utils import timezone
from django.urls import reverse
from django.utils.html import format_html, format_html_join

from django import forms

from .models import (
    Commission,
    DamageDeposit,
    Guest,
    Location,
    LocationEvent,
    Message,
    Provider,
    QrBatch,
    QrTag,
    Service,
    SiteSettings,
    Ticket,
)
from . import paypal
from .links import LANGUAGES, deposit_message
from .referral_preview import PreviewError, fetch_preview, points_at_a_listing
from .translate import TranslationError, fill_missing_names


def _is_fetched_image(service: Service) -> bool:
    """True if this image came from a referral link rather than the host.

    Fetched files are always saved as "<slug>-preview.jpg"; Django may append a
    random suffix on collision, so match the stem rather than the whole name.
    """
    if not service.image:
        return False
    filename = service.image.name.rsplit("/", 1)[-1]
    return filename.startswith(f"{service.slug}-preview")


@admin.register(Service)
class ServiceAdmin(admin.ModelAdmin):
    list_display = (
        "name_en", "slug", "channel", "has_referral", "default_provider", "use_relay",
        "expected_commission_usd", "active", "sort_order",
    )
    list_filter = ("channel", "active")
    search_fields = ("name_en", "name_es", "name_fr", "slug", "keywords")

    actions = ["fetch_preview_images", "fetch_preview_images_replacing", "translate_names"]

    # Grouped by what the host is deciding, and narrowed by channel: the fields
    # a WhatsApp service needs are not the ones a Viator service needs, and
    # showing all of them invites filling in the ignored ones.
    fieldsets = (
        (
            "What guests see",
            {
                "fields": (
                    "name_en", "name_es", "name_fr",
                    "description_en", "description_es", "description_fr",
                    "image",
                ),
                "description": (
                    "Write the English name; Spanish and French are filled in on save "
                    "if left blank. The image is fetched from an Airbnb link automatically. "
                    "Descriptions are stored but not shown on the card yet."
                ),
            },
        ),
        (
            "Where the button sends them",
            {"fields": ("channel",)},
        ),
        (
            "Booking link",
            {
                "classes": ("referral-only",),
                "fields": ("referral_url",),
                "description": (
                    "Paste the whole product URL. Viator links get your affiliate id and "
                    "the venue's campaign added automatically — do not build them by hand."
                ),
            },
        ),
        (
            "WhatsApp routing",
            {
                "classes": ("whatsapp-only",),
                "fields": ("default_provider", "use_relay", "keywords"),
                "description": (
                    "Whose WhatsApp the button opens, and the words that match this "
                    "service when a guest writes to our number instead."
                ),
            },
        ),
        (
            "Money",
            {
                "fields": ("expected_commission_usd",),
                "description": "Used as the default amount when recording a commission.",
            },
        ),
        ("Listing", {"fields": ("slug", "sort_order", "active")}),
    )

    class Media:
        js = ("concierge/admin/service_form.js",)

    def save_model(self, request, obj, form, change):
        """Grab the card image as soon as a referral link is set.

        Only on admin saves, and only when the service has no image of its own:
        a photo uploaded by hand always wins. A failed fetch is a warning on the
        save, never an error — the service is already saved by then, and the
        card falls back to the plain gradient banner.
        """
        super().save_model(request, obj, form, change)
        self._fill_translations(request, obj)

        link_is_new = not change or "referral_url" in getattr(form, "changed_data", [])
        if not (obj.referral_url and link_is_new):
            return

        if not points_at_a_listing(obj.referral_url):
            self.message_user(
                request,
                "This looks like a shared Airbnb search, not a single experience — "
                "guests will land on a list of results. Open the experience itself "
                "and use its Share → Copy link.",
                level=messages.WARNING,
            )
            return

        # A changed link means the current image belongs to a different
        # listing, so keeping it is worse than replacing it — but only images
        # this code fetched are ours to overwrite. Anything uploaded by hand
        # has a different filename and always wins.
        if obj.image and not _is_fetched_image(obj):
            return

        try:
            preview = fetch_preview(obj.referral_url)
        except PreviewError as exc:
            self.message_user(
                request,
                f"Saved, but no card image could be fetched from the referral link: {exc}",
                level=messages.WARNING,
            )
            return

        obj.image.save(f"{obj.slug}-preview.jpg", preview.content, save=True)
        note = f" from “{preview.title}”" if preview.title else ""
        self.message_user(request, f"Card image fetched{note}.")

    def _fill_translations(self, request, service) -> None:
        """Translate the English name into any language left blank.

        A failure is a warning, never an error: the landing page falls back to
        the English name, so a missing translation is a cosmetic gap and not
        worth interrupting a save for.
        """
        if not getattr(settings, "TRANSLATE_SERVICE_NAMES", True):
            return
        try:
            filled = fill_missing_names(service)
        except TranslationError as exc:
            self.message_user(
                request,
                f"Saved, but the name could not be translated: {exc}. "
                "The page will show the English name until you fill it in.",
                level=messages.WARNING,
            )
            return
        if filled:
            Service.objects.filter(pk=service.pk).update(
                **{f"name_{code}": getattr(service, f"name_{code}") for code in filled}
            )
            names = ", ".join(f"{c.upper()}: “{getattr(service, f'name_{c}')}”" for c in filled)
            self.message_user(
                request,
                f"Translated the name — {names}. Machine translation, so check it reads well.",
            )

    @admin.display(description="link set", boolean=True, ordering="referral_url")
    def has_referral(self, obj: Service) -> bool:
        return bool(obj.referral_url)

    @admin.action(description="Translate missing Spanish / French names from English")
    def translate_names(self, request, queryset):
        done = 0
        for service in queryset:
            before = (service.name_es, service.name_fr)
            self._fill_translations(request, service)
            if (service.name_es, service.name_fr) != before:
                done += 1
        if not done:
            self.message_user(
                request, "Nothing to translate — every selected service already has both names."
            )

    @admin.action(description="Fetch card image from referral link (skip ones that have an image)")
    def fetch_preview_images(self, request, queryset):
        self._fetch_previews(request, queryset, replace=False)

    @admin.action(description="Fetch card image from referral link (REPLACE existing images)")
    def fetch_preview_images_replacing(self, request, queryset):
        self._fetch_previews(request, queryset, replace=True)

    def _fetch_previews(self, request, queryset, *, replace: bool) -> None:
        done = skipped = 0
        for service in queryset:
            if not service.referral_url:
                self.message_user(
                    request, f"{service.name_en}: no referral URL set.", level=messages.WARNING
                )
                continue
            if service.image and not replace:
                skipped += 1
                continue
            try:
                preview = fetch_preview(service.referral_url)
            except PreviewError as exc:
                self.message_user(request, f"{service.name_en}: {exc}", level=messages.ERROR)
                continue
            service.image.save(f"{service.slug}-preview.jpg", preview.content, save=True)
            done += 1
            note = f" (source title: {preview.title})" if preview.title else ""
            self.message_user(request, f"{service.name_en}: image updated{note}.")

        if skipped:
            self.message_user(
                request,
                f"{skipped} service(s) already had an image — use the REPLACE action to overwrite.",
                level=messages.WARNING,
            )
        if done:
            self.message_user(request, f"{done} image(s) fetched.")


class QrBatchForm(forms.ModelForm):
    """Adding a batch is really "print me N blank cards"."""

    card_count = forms.IntegerField(
        min_value=0,
        max_value=500,
        initial=24,
        required=False,
        label="Cards to create",
        help_text=(
            "How many blank cards this run contains. They are created unassigned — "
            "print the PDF, then assign each card as you place it. Adding more later "
            "tops the batch up rather than replacing it."
        ),
    )

    class Meta:
        model = QrBatch
        fields = ("label", "notes")


@admin.register(QrBatch)
class QrBatchAdmin(admin.ModelAdmin):
    """Print runs of blank cards."""

    form = QrBatchForm
    list_display = ("label", "card_total", "assigned_total", "print_link", "created_at")
    search_fields = ("label", "notes")
    readonly_fields = ("created_at", "print_link")
    fieldsets = (
        (None, {"fields": ("label", "notes")}),
        ("Cards", {"fields": ("card_count", "print_link", "created_at")}),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            _cards=Count("tags", distinct=True),
            _assigned=Count("tags", filter=Q(tags__location__isnull=False), distinct=True),
        )

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        count = form.cleaned_data.get("card_count") or 0
        if count:
            QrTag.mint(count, batch=obj)
            self.message_user(request, f"{count} blank card(s) created. Use “Print PDF” to print them.")

    @admin.display(description="cards", ordering="_cards")
    def card_total(self, obj: QrBatch) -> int:
        return getattr(obj, "_cards", obj.tags.count())

    @admin.display(description="assigned", ordering="_assigned")
    def assigned_total(self, obj: QrBatch) -> str:
        total = getattr(obj, "_cards", obj.tags.count())
        done = getattr(obj, "_assigned", obj.tags.filter(location__isnull=False).count())
        return f"{done} / {total}"

    @admin.display(description="Print")
    def print_link(self, obj: QrBatch) -> str:
        if not obj.pk:
            return "Save the batch first, then the print sheet appears here."
        return format_html(
            '<a class="button" href="{}">Print PDF</a> '
            '<span style="color:#666">— A4, 12 cards per sheet, with cut marks.</span>',
            reverse("qr_batch_pdf", args=[obj.pk]),
        )


class AssignedFilter(admin.SimpleListFilter):
    """The question actually asked of this list: what is still in the drawer?"""

    title = "assignment"
    parameter_name = "assigned"

    def lookups(self, request, model_admin):
        return (("no", "Unassigned"), ("yes", "Assigned"))

    def queryset(self, request, queryset):
        if self.value() == "no":
            return queryset.filter(location__isnull=True)
        if self.value() == "yes":
            return queryset.filter(location__isnull=False)
        return queryset


@admin.register(QrTag)
class QrTagAdmin(admin.ModelAdmin):
    """Individual printed cards. Assign them here, or by scanning one."""

    list_display = ("token", "location", "batch", "artwork", "assigned_at", "scan_link")
    # The desk flow: filter to Unassigned, set several locations, save once.
    list_editable = ("location",)
    list_filter = (AssignedFilter, "batch", "location")
    search_fields = ("token",)
    readonly_fields = ("token", "assigned_at", "created_at", "scan_link", "qr_preview")
    fields = ("token", "location", "batch", "qr_preview", "scan_link", "assigned_at", "created_at")

    def get_search_results(self, request, queryset, search_term):
        # Tokens are printed and stored uppercase; typing one off a card in
        # lower case should still find it.
        return super().get_search_results(request, queryset, (search_term or "").upper())

    @admin.display(description="opens")
    def scan_link(self, obj: QrTag) -> str:
        if not obj.pk:
            return "—"
        return format_html('<a href="{}" target="_blank">{}</a>', obj.path(), obj.path())

    @admin.display(description="artwork")
    def artwork(self, obj: QrTag) -> str:
        """For dropping this one card's code into a card template elsewhere."""
        if not obj.pk:
            return "—"
        svg = reverse("tag_qr", args=[obj.token, "svg"])
        png = reverse("tag_qr", args=[obj.token, "png"])
        return format_html(
            '<a href="{}?download=1">SVG</a> · <a href="{}?download=1">PNG</a>', svg, png
        )

    @admin.display(description="QR code")
    def qr_preview(self, obj: QrTag) -> str:
        if not obj.pk:
            return "—"
        svg = reverse("tag_qr", args=[obj.token, "svg"])
        png = reverse("tag_qr", args=[obj.token, "png"])
        return format_html(
            '<div><img src="{}" alt="QR code for {}" style="width:200px;height:200px">'
            '<p style="margin:6px 0 0">Encodes <code>{}</code><br>'
            'Download: <a href="{}?download=1">SVG (for a card template)</a> · '
            '<a href="{}?download=1">PNG</a></p></div>',
            svg, obj.token, obj.path(), svg, png,
        )

    def has_add_permission(self, request) -> bool:
        # Cards come from a batch, so the print sheet and the tokens can never
        # drift apart. A one-off card is a batch of one.
        return False


@admin.register(Location)
class LocationAdmin(admin.ModelAdmin):
    list_display = ("name", "kind", "qr_url", "qr_downloads", "menu", "scans_30d", "clicks_30d", "ctr_30d", "active")
    list_filter = ("kind", "active")
    search_fields = ("name", "slug", "contact_name", "notes")
    prepopulated_fields = {"slug": ("name",)}
    filter_horizontal = ("services",)
    readonly_fields = ("created_at", "qr_preview")
    fieldsets = (
        ("The business", {"fields": ("name", "slug", "kind", "active", "contact_name", "notes")}),
        (
            "Its page",
            {
                "fields": (
                    "tab_title",
                    "headline_en", "headline_es", "headline_fr",
                    "tagline_en", "tagline_es", "tagline_fr",
                    "footer_text",
                ),
                "description": (
                    "This venue's own wording. Leave a field blank to use the site-wide "
                    "default from Site settings."
                ),
            },
        ),
        ("Menu", {"fields": ("services",)}),
        ("Attribution", {"fields": ("campaign_code",)}),
        ("QR code", {"fields": ("qr_preview", "created_at")}),
    )

    def get_queryset(self, request):
        since = timezone.now() - datetime.timedelta(days=30)
        recent = Q(events__created_at__gte=since)
        return super().get_queryset(request).annotate(
            _scans=Count("events", filter=recent & Q(events__kind=LocationEvent.Kind.SCAN), distinct=False),
            _clicks=Count("events", filter=recent & Q(events__kind=LocationEvent.Kind.CLICK), distinct=False),
        )

    @admin.display(description="QR code")
    def qr_downloads(self, obj: Location) -> str:
        if not obj.pk:
            return "—"
        svg = reverse("location_qr", args=[obj.slug, "svg"])
        png = reverse("location_qr", args=[obj.slug, "png"])
        return format_html(
            '<a href="{}?download=1">SVG</a> · <a href="{}?download=1">PNG</a>', svg, png
        )

    @admin.display(description="QR code")
    def qr_preview(self, obj: Location) -> str:
        """Shown on the change form so the code can be checked before printing."""
        if not obj.pk:
            return "Save the location first, then its QR code appears here."
        svg = reverse("location_qr", args=[obj.slug, "svg"])
        png = reverse("location_qr", args=[obj.slug, "png"])
        return format_html(
            '<div><img src="{}" alt="QR code for {}" style="width:200px;height:200px">'
            '<p style="margin:6px 0 0">Encodes <code>/{}</code><br>'
            'Download: <a href="{}?download=1">SVG (for print)</a> · '
            '<a href="{}?download=1">PNG</a></p></div>',
            svg, obj.name, obj.slug, svg, png,
        )

    @admin.display(description="QR points at")
    def qr_url(self, obj: Location) -> str:
        return format_html('<a href="/{}" target="_blank">/{}</a>', obj.slug, obj.slug)

    @admin.display(description="menu")
    def menu(self, obj: Location) -> str:
        chosen = obj.services.count()
        return f"{chosen} chosen" if chosen else "all services"

    @admin.display(description="scans (30d)", ordering="_scans")
    def scans_30d(self, obj: Location) -> int:
        return obj._scans

    @admin.display(description="clicks (30d)", ordering="_clicks")
    def clicks_30d(self, obj: Location) -> int:
        return obj._clicks

    @admin.display(description="click rate (30d)")
    def ctr_30d(self, obj: Location) -> str:
        # Scans are page opens, so a rate above 100% just means guests tapped
        # more than one service — worth seeing rather than clamping.
        return f"{obj._clicks / obj._scans:.0%}" if obj._scans else "—"


@admin.register(LocationEvent)
class LocationEventAdmin(admin.ModelAdmin):
    list_display = ("created_at", "kind", "location", "service", "channel")
    list_filter = ("kind", "channel", "location")
    date_hierarchy = "created_at"
    readonly_fields = ("created_at", "kind", "location", "service", "channel")

    def has_add_permission(self, request) -> bool:
        return False  # written by the site, never by hand


@admin.register(Commission)
class CommissionAdmin(admin.ModelAdmin):
    list_display = (
        "occurred_on", "channel", "location", "service", "owed_by",
        "gross_usd", "status", "venue_share", "payout_status",
    )
    list_filter = ("status", "payout_status", "channel", "location")
    search_fields = ("reference", "notes", "location__name", "provider__name")
    date_hierarchy = "occurred_on"
    autocomplete_fields = ()
    readonly_fields = ("venue_share_usd", "created_at")
    actions = ["mark_claimed", "mark_received", "mark_venue_paid"]

    @admin.display(description="owed by")
    def owed_by(self, obj: Commission) -> str:
        """Who you collect from — the whole point of the WhatsApp column."""
        if obj.channel == Service.Channel.WHATSAPP:
            return obj.provider.name if obj.provider else "— (no provider set)"
        return obj.get_channel_display().split(" — ")[0]

    @admin.display(description="venue share")
    def venue_share(self, obj: Commission) -> str:
        if obj.venue_share_usd <= 0:
            return "—"
        return f"${obj.venue_share_usd} ({obj.venue_share_pct:g}%)"

    def changelist_view(self, request, extra_context=None):
        """Put the three numbers that matter at the top of the list.

        The filters apply, so "what do I owe La Bahía this month" is a filter
        away rather than a spreadsheet export.
        """
        response = super().changelist_view(request, extra_context)
        try:
            qs = response.context_data["cl"].queryset
        except (AttributeError, KeyError):
            return response

        def total(queryset, field):
            # SQLite returns SUM(decimal) with float artefacts (21.6000000000000);
            # quantize so the figures are exact money, not just rounded on screen.
            value = queryset.aggregate(t=Sum(field))["t"] or decimal.Decimal("0")
            return decimal.Decimal(value).quantize(decimal.Decimal("0.01"))

        outstanding = qs.exclude(status__in=[Commission.Status.RECEIVED, Commission.Status.WRITTEN_OFF])
        received = qs.filter(status=Commission.Status.RECEIVED)
        response.context_data["summary"] = {
            "to_collect": total(outstanding, "gross_usd"),
            "to_collect_count": outstanding.count(),
            "received": total(received, "gross_usd"),
            "owed_to_venues": total(qs.filter(payout_status=Commission.Payout.OWED), "venue_share_usd"),
            "paid_to_venues": total(qs.filter(payout_status=Commission.Payout.PAID), "venue_share_usd"),
            "net_kept": total(received, "gross_usd") - total(received, "venue_share_usd"),
        }
        return response

    @admin.action(description="Mark as claimed / invoiced")
    def mark_claimed(self, request, queryset):
        n = queryset.exclude(status=Commission.Status.RECEIVED).update(status=Commission.Status.CLAIMED)
        self.message_user(request, f"{n} commission(s) marked as claimed.")

    @admin.action(description="Mark as received")
    def mark_received(self, request, queryset):
        n = queryset.update(status=Commission.Status.RECEIVED)
        self.message_user(request, f"{n} commission(s) marked as received.")

    @admin.action(description="Mark the venue's share as paid")
    def mark_venue_paid(self, request, queryset):
        n = queryset.filter(payout_status=Commission.Payout.OWED).update(
            payout_status=Commission.Payout.PAID
        )
        self.message_user(request, f"{n} venue payout(s) marked as paid.")


@admin.register(Provider)
class ProviderAdmin(admin.ModelAdmin):
    list_display = ("name", "phone", "active", "created_at")
    list_filter = ("active", "services")
    search_fields = ("name", "phone", "notes")
    filter_horizontal = ("services",)


@admin.register(Guest)
class GuestAdmin(admin.ModelAdmin):
    list_display = ("phone", "name", "first_seen", "last_seen")
    search_fields = ("phone", "name")
    readonly_fields = ("first_seen",)


class MessageInline(admin.TabularInline):
    model = Message
    extra = 0
    fields = ("created_at", "direction", "from_phone", "to_phone", "body")
    readonly_fields = ("created_at", "direction", "from_phone", "to_phone", "body")
    can_delete = False
    show_change_link = True


@admin.register(Ticket)
class TicketAdmin(admin.ModelAdmin):
    list_display = (
        "short_code", "guest", "service", "provider", "location", "status",
        "expected_commission_usd", "commission_recorded", "created_at", "thread_link",
    )
    list_filter = ("status", "service", "provider", "location")
    search_fields = ("short_code", "guest__phone", "guest__name", "notes")
    readonly_fields = ("short_code", "created_at", "raw_first_message", "extracted_fields", "thread_link")
    inlines = [MessageInline]
    actions = ["record_commission", "mark_completed", "mark_no_show", "mark_cancelled"]

    @admin.display(description="commission", boolean=True)
    def commission_recorded(self, obj: Ticket) -> bool:
        return obj.commissions.exists()

    @admin.action(description="Record the commission to claim from the provider")
    def record_commission(self, request, queryset):
        """Open a claim for each ticket, so WhatsApp referrals are chased too.

        Airbnb and Viator report their own commissions; a lanchero does not,
        which is exactly why these need recording by hand.
        """
        created = skipped = 0
        for ticket in queryset.select_related("service", "provider", "location"):
            if ticket.commissions.exists():
                skipped += 1
                continue
            Commission.objects.create(
                occurred_on=ticket.created_at.date(),
                location=ticket.location,
                service=ticket.service,
                channel=Service.Channel.WHATSAPP,
                provider=ticket.provider,
                ticket=ticket,
                gross_usd=ticket.expected_commission_usd,
                reference=ticket.short_code,
            )
            created += 1
        if created:
            self.message_user(
                request,
                f"{created} commission(s) recorded as expected. "
                "Amounts come from the service's expected commission — edit any that differed.",
            )
        if skipped:
            self.message_user(
                request, f"{skipped} ticket(s) already had a commission.", level=messages.WARNING
            )

    @admin.display(description="Chat view")
    def thread_link(self, obj: Ticket) -> str:
        url = reverse("ticket_thread", args=[obj.short_code])
        return format_html('<a href="{}" target="_blank">Open thread →</a>', url)

    @admin.action(description="Mark selected tickets as completed")
    def mark_completed(self, request, queryset):
        for t in queryset:
            t.close(Ticket.Status.COMPLETED)

    @admin.action(description="Mark selected tickets as no-show")
    def mark_no_show(self, request, queryset):
        for t in queryset:
            t.close(Ticket.Status.NO_SHOW)

    @admin.action(description="Mark selected tickets as cancelled")
    def mark_cancelled(self, request, queryset):
        for t in queryset:
            t.close(Ticket.Status.CANCELLED)


@admin.register(SiteSettings)
class SiteSettingsAdmin(admin.ModelAdmin):
    # NB: fieldsets are a whitelist — a new model field is invisible in the
    # admin until it is listed here.
    fieldsets = (
        (
            "Service buttons",
            {
                "fields": (
                    "cta_mode",
                    "referral_cta_en",
                    "referral_cta_es",
                    "referral_cta_fr",
                    "referral_disclosure",
                    "viator_partner_id",
                    "viator_mcid",
                    "viator_campaign",
                ),
                "description": (
                    "Set a Referral URL on each service, then choose a mode here. "
                    "Services without a referral link keep their WhatsApp button "
                    "whichever mode is selected."
                ),
            },
        ),
        ("Tab & footer", {"fields": ("tab_title", "footer_text")}),
        ("Headline (big h1)", {"fields": ("headline_en", "headline_es", "headline_fr")}),
        ("Tagline (subtitle under h1)", {"fields": ("tagline_en", "tagline_es", "tagline_fr")}),
        (
            "Damage deposits",
            {
                "fields": (
                    "deposit_amount",
                    "deposit_currency",
                    "deposit_terms_en",
                    "deposit_terms_es",
                    "deposit_terms_fr",
                ),
                "description": (
                    "One amount for every booking. Set it to 0 to stop new deposits "
                    "being created — holds already placed are unaffected. Whatever "
                    "you put here must match the damage deposit declared in your "
                    "Booking.com listing policies."
                ),
            },
        ),
    )

    def has_add_permission(self, request) -> bool:
        return not SiteSettings.objects.exists()

    def has_delete_permission(self, request, obj=None) -> bool:
        return False


@admin.register(Message)
class MessageAdmin(admin.ModelAdmin):
    list_display = (
        "created_at", "direction", "delivered", "from_phone", "to_phone", "ticket", "body_short",
    )
    # delivery_status first: "did anything fail to reach someone?" is the
    # question worth answering at a glance.
    list_filter = ("delivery_status", "direction")
    search_fields = ("body", "from_phone", "to_phone", "wa_message_id", "delivery_error")
    readonly_fields = ("created_at", "raw_payload", "wa_message_id", "delivery_error")

    @admin.display(description="delivery", ordering="delivery_status")
    def delivered(self, obj: Message) -> str:
        if obj.delivery_status == Message.Delivery.FAILED:
            return format_html(
                '<span style="color:#b3261e;font-weight:600" title="{}">✕ failed</span>',
                obj.delivery_error or "unknown error",
            )
        if obj.delivery_status == Message.Delivery.DRY_RUN:
            return format_html('<span style="color:#8a6d00">dry run</span>')
        if obj.delivery_status == Message.Delivery.SENT:
            return format_html('<span style="color:#1e7b34">✓ sent</span>')
        return ""  # inbound

    @admin.display(description="body")
    def body_short(self, obj: Message) -> str:
        return (obj.body[:60] + "…") if len(obj.body) > 60 else obj.body


class CaptureForm(forms.Form):
    """How much of a hold to take, and why.

    A separate form rather than inline fields on the change page because a
    capture is irreversible from this side — it must be a deliberate step with
    the amount typed each time, not a field that can be left set by accident.
    """

    amount = forms.DecimalField(
        max_digits=10,
        decimal_places=2,
        min_value=decimal.Decimal("0.01"),
        label="Amount to charge",
        help_text="Never more than the amount held. The rest is released automatically.",
    )
    reason = forms.CharField(
        max_length=255,
        label="What was damaged",
        help_text="Shown on the guest's PayPal receipt, and kept in the deposit's notes.",
    )
    confirm = forms.BooleanField(
        label="I have evidence of this damage and have told the guest",
        help_text="PayPal disputes are decided on evidence, and a deposit has no seller protection.",
    )


class DepositStateFilter(admin.SimpleListFilter):
    """The questions actually asked of this list, which statuses alone can't answer."""

    title = "needs attention"
    parameter_name = "attention"

    def lookups(self, request, model_admin):
        return (
            ("expiring", "Hold expiring within 5 days"),
            ("stale", "Past check-out, still held"),
            ("unsent", "Created but never sent"),
        )

    def queryset(self, request, queryset):
        now = timezone.now()
        if self.value() == "expiring":
            return queryset.filter(
                status=DamageDeposit.Status.HELD,
                expires_at__lte=now + datetime.timedelta(days=5),
            )
        if self.value() == "stale":
            return queryset.filter(
                status=DamageDeposit.Status.HELD, check_out__lt=now.date()
            )
        if self.value() == "unsent":
            return queryset.filter(status=DamageDeposit.Status.DRAFT)
        return queryset


def _wrong_environment(record: DamageDeposit) -> str:
    """Why this deposit must not be acted on right now, or "" if it may be.

    A hold placed against live PayPal cannot be voided, captured or renewed
    through sandbox credentials: the authorization id does not exist there, so
    the call fails with a confusing "not found" while the guest's money stays
    reserved. Refusing up front names the real problem instead.
    """
    current = settings.PAYPAL_ENV
    if record.environment and record.environment != current:
        return (
            f"{record.guest_name}: this hold was placed against PayPal "
            f"{record.environment}, but PAYPAL_ENV is now {current}. Switch it back "
            f"to {record.environment} and restart before touching this deposit."
        )
    return ""


@admin.register(DamageDeposit)
class DamageDepositAdmin(admin.ModelAdmin):
    list_display = (
        "guest_name", "booking_reference", "kind", "booking_state", "held_amount", "state",
        "clock", "check_out", "env", "created_at",
    )
    list_filter = (
        DepositStateFilter, "kind", "booking_status", "status", "language", "location", "environment",
    )
    search_fields = ("guest_name", "booking_reference", "guest_email", "guest_phone", "notes")
    date_hierarchy = "created_at"
    actions = ["mark_sent", "send_link_whatsapp", "release_holds", "reauthorize_holds", "refresh_from_paypal"]

    readonly_fields = (
        "token", "status", "booking_status", "booking_order_id", "booking_capture_id",
        "booking_paid_at", "paypal_order_id", "paypal_authorization_id",
        "paypal_capture_id", "expires_at", "authorized_at", "resolved_at",
        "captured_amount", "environment", "created_at", "last_error", "lifecycle",
    )
    fieldsets = (
        (
            "The guest",
            {
                "fields": (
                    "guest_name", "booking_reference", "language",
                    "guest_email", "guest_phone",
                    "location", "check_in", "check_out",
                ),
            },
        ),
        (
            "What the link asks for",
            {
                "fields": ("kind", "currency", "lifecycle", "sent_at"),
                "description": (
                    "Deposit only: the deposit is held, nothing is charged. Booking payment "
                    "only: the booking is charged. Booking + deposit: one link, two steps — "
                    "the booking is charged first, then the deposit is held."
                ),
            },
        ),
        (
            "The booking payment",
            {
                "fields": ("booking_amount", "booking_status"),
                "description": (
                    "Charged when the guest approves. Leave at 0 for a deposit-only link. "
                    "Refunds are done from PayPal's own dashboard."
                ),
            },
        ),
        (
            "The deposit",
            {
                "fields": ("amount", "status"),
                "description": (
                    "Only held, never charged unless you claim it for damage. The amount is "
                    "copied from Site settings when the link is created and then fixed, so "
                    "changing the site-wide figure never alters a hold a guest has already "
                    "agreed to. Ignored on a booking-only link."
                ),
            },
        ),
        ("Notes", {"fields": ("notes",)}),
        (
            "PayPal",
            {
                "classes": ("collapse",),
                "fields": (
                    "environment", "booking_order_id", "booking_capture_id", "booking_paid_at",
                    "paypal_order_id", "paypal_authorization_id",
                    "paypal_capture_id", "captured_amount", "authorized_at",
                    "expires_at", "resolved_at", "last_error", "token", "created_at",
                ),
            },
        ),
    )

    def get_readonly_fields(self, request, obj=None):
        fields = list(super().get_readonly_fields(request, obj))
        # Once PayPal is holding money against a figure, that figure is settled
        # between you and the guest; editing it here would only make the admin
        # disagree with PayPal.
        if obj and obj.status != DamageDeposit.Status.DRAFT:
            fields += ["amount", "currency"]
        # Same for the booking once the guest has paid it, and for what the
        # link asks for once any money has moved: switching a paid link to
        # "deposit only" would hide a payment the guest has made.
        if obj and obj.booking_status != DamageDeposit.BookingStatus.UNPAID:
            fields += ["booking_amount", "currency"]
        if obj and (obj.booking_settled or obj.status not in DamageDeposit.OPEN_STATUSES):
            fields += ["kind"]
        return list(dict.fromkeys(fields))

    def get_changeform_initial_data(self, request):
        """Pre-fill a new deposit with the site-wide amount."""
        site = SiteSettings.load()
        return {"amount": site.deposit_amount, "currency": site.deposit_currency}

    # --- columns ---------------------------------------------------------

    @admin.display(description="booking", ordering="booking_status")
    def booking_state(self, obj: DamageDeposit) -> str:
        if not obj.wants_booking:
            return "—"
        colours = {
            DamageDeposit.BookingStatus.PAID: "#1e7b34",
            DamageDeposit.BookingStatus.PENDING: "#8a6d00",
            DamageDeposit.BookingStatus.FAILED: "#b3261e",
        }
        label = {
            DamageDeposit.BookingStatus.UNPAID: "unpaid",
            DamageDeposit.BookingStatus.PAID: "paid",
            DamageDeposit.BookingStatus.PENDING: "paid, clearing",
            DamageDeposit.BookingStatus.FAILED: "failed",
        }[obj.booking_status]
        return format_html(
            '<span style="color:{};font-weight:600">{} {}</span>',
            colours.get(obj.booking_status, "#143840"), f"{obj.booking_amount:.2f}", label,
        )

    @admin.display(description="deposit", ordering="amount")
    def held_amount(self, obj: DamageDeposit) -> str:
        if not obj.wants_deposit:
            return "—"
        if obj.captured_amount:
            return format_html(
                "<span title='captured'>{} {} <b>of</b> {}</span>",
                obj.currency, f"{obj.captured_amount:.2f}", f"{obj.amount:.2f}",
            )
        return f"{obj.currency} {obj.amount:.2f}"

    @admin.display(description="deposit status", ordering="status")
    def state(self, obj: DamageDeposit) -> str:
        if not obj.wants_deposit:
            return "—"
        colours = {
            DamageDeposit.Status.HELD: "#1e7b34",
            DamageDeposit.Status.RELEASED: "#5f7b81",
            DamageDeposit.Status.CLAIMED: "#8a6d00",
            DamageDeposit.Status.EXPIRED: "#b3261e",
            DamageDeposit.Status.FAILED: "#b3261e",
        }
        label = obj.get_status_display().split(" — ")[0]
        colour = colours.get(obj.status, "#143840")
        if obj.last_error and obj.status == DamageDeposit.Status.FAILED:
            return format_html(
                '<span style="color:{};font-weight:600" title="{}">{}</span>',
                colour, obj.last_error[:300], label,
            )
        return format_html('<span style="color:{};font-weight:600">{}</span>', colour, label)

    @admin.display(description="hold expires")
    def clock(self, obj: DamageDeposit) -> str:
        """How long the hold has left — the thing most likely to catch you out."""
        if not obj.is_held:
            return "—"
        days = obj.days_left
        if days is None:
            return "—"
        if days < 0:
            return format_html('<span style="color:#b3261e;font-weight:600">expired</span>')
        if not obj.outlasts_the_stay:
            return format_html(
                '<span style="color:#b3261e;font-weight:600" '
                'title="This hold dies before the guest checks out.">{} days ⚠</span>',
                days,
            )
        colour = "#b3261e" if days <= 3 else ("#8a6d00" if days <= 7 else "#1e7b34")
        suffix = " · reauth" if obj.needs_reauthorization else ""
        return format_html('<span style="color:{}">{} days{}</span>', colour, days, suffix)

    @admin.display(description="env", ordering="environment")
    def env(self, obj: DamageDeposit) -> str:
        if obj.environment == "live":
            return format_html('<span style="color:#1e7b34;font-weight:600">live</span>')
        return format_html('<span style="color:#d9694a;font-weight:600">sandbox</span>')

    @admin.display(description="Where this stands")
    def lifecycle(self, obj: DamageDeposit) -> str:
        """Plain English about where the link stands, booking and deposit both.

        The deposit half is mostly about PayPal's clock, which the status alone
        hides.
        """
        if not obj.pk:
            return "—"
        lines = []
        if obj.status == DamageDeposit.Status.DRAFT and not obj.booking_settled:
            lines.append("Not sent yet. Copy the message at the top of this page to the guest.")
        if obj.wants_booking:
            lines.append(self._booking_line(obj))
        if obj.wants_deposit:
            lines.extend(self._deposit_lines(obj))
        return format_html("<br>".join("{}" for _ in lines), *lines)

    def _booking_line(self, obj: DamageDeposit) -> str:
        amount = f"{obj.currency} {obj.booking_amount:.2f}"
        status = obj.booking_status
        if status == DamageDeposit.BookingStatus.PAID:
            return f"Booking: {amount} paid on {obj.booking_paid_at:%d %b %Y}."
        if status == DamageDeposit.BookingStatus.PENDING:
            return (
                f"Booking: {amount} paid, but PayPal is still clearing it — "
                "check PayPal before counting on it."
            )
        if status == DamageDeposit.BookingStatus.FAILED:
            return f"Booking: PayPal declined the payment. {obj.last_error}"
        return f"Booking: {amount} not paid yet."

    def _deposit_lines(self, obj: DamageDeposit) -> list:
        status = obj.status
        amount = f"{obj.currency} {obj.amount:.2f}"
        if status in (DamageDeposit.Status.DRAFT, DamageDeposit.Status.SENT):
            waiting = (
                "waits for the booking to be paid first" if obj.booking_open
                else "waiting for the guest to approve"
            )
            lines = [f"Deposit: {amount}, {waiting}. Nothing is held."]
            # The hold dies 29 days after the guest approves. Sent too early,
            # it is gone by check-out — the quiet failure of this feature.
            if obj.check_out:
                latest = timezone.localdate() + datetime.timedelta(days=paypal.VALIDITY_PERIOD_DAYS)
                if obj.check_out > latest:
                    lines.append(
                        f"⚠ Check-out is more than {paypal.VALIDITY_PERIOD_DAYS} days away: a hold "
                        "approved today expires before then. Send the deposit closer to check-in."
                    )
            return lines
        if status == DamageDeposit.Status.FAILED:
            return [format_html("Deposit: PayPal declined the hold. <code>{}</code>", obj.last_error)]
        if status == DamageDeposit.Status.CLAIMED:
            return [f"Deposit: captured {obj.currency} {obj.captured_amount:.2f}. Any remainder was released."]
        if status == DamageDeposit.Status.RELEASED:
            return ["Deposit: released. The guest was never charged for it."]
        if status == DamageDeposit.Status.EXPIRED:
            return ["Deposit: PayPal expired this hold. Nothing can be captured from it."]

        lines = [f"Deposit: holding {amount}. Nothing charged."]
        if obj.needs_reauthorization:
            lines.append(
                f"Past the {paypal.HONOR_PERIOD_DAYS}-day guaranteed window — a capture may "
                "now fail. Use “Reauthorize” to restart it."
            )
        if not obj.outlasts_the_stay:
            lines.append("⚠ This hold expires before check-out. Reauthorize before then.")
        return lines

    # --- actions ---------------------------------------------------------

    @admin.action(description="Mark the link as sent")
    def mark_sent(self, request, queryset):
        updated = queryset.filter(status=DamageDeposit.Status.DRAFT).update(
            status=DamageDeposit.Status.SENT, sent_at=timezone.now()
        )
        self.message_user(request, f"{updated} marked as sent.", messages.SUCCESS)

    @admin.action(description="Send the link over WhatsApp")
    def send_link_whatsapp(self, request, queryset):
        """Only useful for guests who gave a WhatsApp number.

        Booking.com guests usually have not, so the normal route is still
        copying the link into the Booking.com thread — this is for the ones who
        have already messaged you.
        """
        from .whatsapp import WhatsAppError, send_text

        sent = skipped = 0
        for record in queryset:
            if not record.guest_phone:
                skipped += 1
                continue
            url = request.build_absolute_uri(f"{record.path()}?lang={record.language}")
            body = deposit_message(record, url, settings.BUSINESS_NAME)
            try:
                send_text(record.guest_phone, body)
            except WhatsAppError as exc:
                self.message_user(request, f"{record.guest_name}: {exc}", messages.ERROR)
                continue
            if record.status == DamageDeposit.Status.DRAFT:
                record.status = DamageDeposit.Status.SENT
            record.sent_at = timezone.now()
            record.save(update_fields=("status", "sent_at"))
            sent += 1

        if sent:
            self.message_user(request, f"Link sent to {sent} guest(s).", messages.SUCCESS)
        if skipped:
            self.message_user(
                request, f"{skipped} skipped — no WhatsApp number on file.", messages.WARNING
            )

    @admin.action(description="Release the hold (guest is charged nothing)")
    def release_holds(self, request, queryset):
        released = 0
        for record in queryset.filter(status=DamageDeposit.Status.HELD):
            mismatch = _wrong_environment(record)
            if mismatch:
                self.message_user(request, mismatch, messages.ERROR)
                continue
            try:
                paypal.void(record.paypal_authorization_id)
            except paypal.PayPalError as exc:
                self.message_user(request, f"{record.guest_name}: {exc}", messages.ERROR)
                continue
            record.mark_resolved(DamageDeposit.Status.RELEASED)
            record.save(update_fields=("status", "resolved_at"))
            released += 1
        if released:
            self.message_user(request, f"{released} hold(s) released.", messages.SUCCESS)

    @admin.action(description="Reauthorize (restart the 3-day window)")
    def reauthorize_holds(self, request, queryset):
        """Mint a fresh authorization for a stay that outran the honor period.

        PayPal returns a new id and supersedes the old one, so the stored id is
        replaced — keeping the old one would mean later voiding something that
        is no longer the live hold.
        """
        done = 0
        for record in queryset.filter(status=DamageDeposit.Status.HELD):
            mismatch = _wrong_environment(record)
            if mismatch:
                self.message_user(request, mismatch, messages.ERROR)
                continue
            try:
                fresh = paypal.reauthorize(
                    record.paypal_authorization_id,
                    amount=record.amount,
                    currency=record.currency,
                )
            except paypal.PayPalError as exc:
                self.message_user(request, f"{record.guest_name}: {exc}", messages.ERROR)
                continue
            record.paypal_authorization_id = fresh.id
            record.expires_at = fresh.expires_at
            record.authorized_at = timezone.now()
            record.save(update_fields=("paypal_authorization_id", "expires_at", "authorized_at"))
            done += 1
        if done:
            self.message_user(request, f"{done} hold(s) reauthorized.", messages.SUCCESS)

    @admin.action(description="Refresh status from PayPal")
    def refresh_from_paypal(self, request, queryset):
        """PayPal expires holds on its own schedule and never tells us."""
        changed = checked = 0
        for record in queryset.exclude(paypal_authorization_id=""):
            try:
                live = paypal.get_authorization(record.paypal_authorization_id)
            except paypal.PayPalError as exc:
                self.message_user(request, f"{record.guest_name}: {exc}", messages.ERROR)
                continue
            checked += 1
            if sync_authorization(record, live):
                changed += 1
        self.message_user(
            request, f"Checked {checked}; {changed} changed.", messages.SUCCESS
        )

    # --- capture, which gets its own page --------------------------------

    def get_urls(self):
        from django.urls import path as url_path

        return [
            url_path(
                "<int:pk>/capture/",
                self.admin_site.admin_view(self.capture_view),
                name="concierge_damagedeposit_capture",
            ),
        ] + super().get_urls()

    def _guest_message_context(self, request, record: DamageDeposit) -> dict:
        """The link and the ready-to-paste message, shown above the form.

        Built here rather than in a readonly field because only the view has
        the request, and the link has to be absolute: a bare path pasted into
        Booking.com is not a link at all.
        """
        url = request.build_absolute_uri(f"{record.path()}?lang={record.language}")
        return {
            "guest_url": url,
            "guest_message": deposit_message(record, url, settings.BUSINESS_NAME),
            "guest_language": record.get_language_display(),
            "other_languages": [
                (code.upper(), request.build_absolute_uri(f"{record.path()}?lang={code}"))
                for code in LANGUAGES if code != record.language
            ],
        }

    def change_view(self, request, object_id, form_url="", extra_context=None):
        """Offer the capture page from the deposit, but only while one is held."""
        record = self.get_object(request, object_id)
        extra_context = extra_context or {}
        if record:
            extra_context.update(self._guest_message_context(request, record))
        if record and record.is_held:
            extra_context["capture_url"] = reverse(
                "admin:concierge_damagedeposit_capture", args=[record.pk]
            )
        return super().change_view(request, object_id, form_url, extra_context)

    def capture_view(self, request, pk):
        """Take money off a hold, for damage actually found."""
        record = self.get_object(request, pk)
        if record is None:
            self.message_user(request, "No such deposit.", messages.ERROR)
            return HttpResponseRedirect(reverse("admin:concierge_damagedeposit_changelist"))
        if not record.is_held:
            self.message_user(request, "Nothing is held against this deposit.", messages.ERROR)
            return HttpResponseRedirect(
                reverse("admin:concierge_damagedeposit_change", args=[record.pk])
            )
        mismatch = _wrong_environment(record)
        if mismatch:
            self.message_user(request, mismatch, messages.ERROR)
            return HttpResponseRedirect(
                reverse("admin:concierge_damagedeposit_change", args=[record.pk])
            )

        if request.method == "POST":
            form = CaptureForm(request.POST)
            if form.is_valid():
                amount = form.cleaned_data["amount"]
                if amount > record.amount:
                    form.add_error(
                        "amount",
                        f"Only {record.currency} {record.amount:.2f} is held. "
                        "PayPal will reject anything above it.",
                    )
                else:
                    return self._do_capture(request, record, form)
        else:
            form = CaptureForm(initial={"amount": record.amount})

        return render(
            request,
            "admin/concierge/damagedeposit/capture.html",
            {
                **self.admin_site.each_context(request),
                "opts": self.model._meta,
                "deposit": record,
                "form": form,
                "title": f"Charge for damage — {record.guest_name}",
            },
        )

    def _do_capture(self, request, record: DamageDeposit, form: CaptureForm):
        amount = form.cleaned_data["amount"]
        reason = form.cleaned_data["reason"]
        try:
            result = paypal.capture(
                record.paypal_authorization_id,
                amount=amount,
                currency=record.currency,
                note=reason,
                final=True,
            )
        except paypal.PayPalError as exc:
            self.message_user(request, f"PayPal refused the capture: {exc}", messages.ERROR)
            return HttpResponseRedirect(
                reverse("admin:concierge_damagedeposit_change", args=[record.pk])
            )

        record.paypal_capture_id = result.get("id", "")
        record.captured_amount = amount
        record.mark_resolved(DamageDeposit.Status.CLAIMED)
        stamp = timezone.now().strftime("%Y-%m-%d")
        record.notes = (
            f"{record.notes}\n[{stamp}] Charged {record.currency} {amount:.2f}: {reason}"
        ).strip()
        record.save(update_fields=(
            "paypal_capture_id", "captured_amount", "status", "resolved_at", "notes",
        ))
        self.message_user(
            request,
            f"Charged {record.currency} {amount:.2f}. Any remainder was released to the guest.",
            messages.SUCCESS,
        )
        return HttpResponseRedirect(
            reverse("admin:concierge_damagedeposit_change", args=[record.pk])
        )


def sync_authorization(record: DamageDeposit, live) -> bool:
    """Bring one deposit in line with what PayPal says. True if it changed.

    Shared by the admin action and the `sync_deposits` command so the two can
    never disagree about what a PayPal status means.
    """
    fields = []
    if live.expires_at and live.expires_at != record.expires_at:
        record.expires_at = live.expires_at
        fields.append("expires_at")

    # PayPal's vocabulary, mapped onto ours. CREATED and PENDING both mean the
    # hold stands; anything else means it no longer does.
    mapped = {
        "CREATED": DamageDeposit.Status.HELD,
        "PENDING": DamageDeposit.Status.HELD,
        "CAPTURED": DamageDeposit.Status.CLAIMED,
        "VOIDED": DamageDeposit.Status.RELEASED,
        "EXPIRED": DamageDeposit.Status.EXPIRED,
        "DENIED": DamageDeposit.Status.FAILED,
    }.get(live.status)

    if mapped and mapped != record.status:
        record.status = mapped
        fields.append("status")
        if mapped != DamageDeposit.Status.HELD and not record.resolved_at:
            record.resolved_at = timezone.now()
            fields.append("resolved_at")

    if fields:
        record.save(update_fields=tuple(fields))
    return bool(fields)
