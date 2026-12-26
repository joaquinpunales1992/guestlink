"""Core models for guestlink concierge relay."""

import datetime
import decimal
import re
import secrets

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models
from django.utils import timezone

from .affiliate import CAMPAIGN_RE
from .links import LANGUAGE_LABELS


def normalize_phone(phone: str) -> str:
    """Strip whitespace and any '+' prefix variations into canonical '+<digits>'.

    Lives here rather than in relay.py because Provider.save() needs it and
    relay.py already imports from this module.
    """
    phone = phone.strip()
    if not phone:
        return ""
    digits = re.sub(r"\D", "", phone)
    return f"+{digits}" if digits else ""


# no 0/O/1/I to avoid confusion in chat, and — for QR tags — when read off a
# printed card by eye.
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _generate_short_code() -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(5))


def _unique_qr_token() -> str:
    """A token no existing card carries.

    The unique constraint is the real guarantee; this just avoids handing the
    database a duplicate in the first place. Bounded because an unbounded retry
    on a full keyspace would hang the request rather than fail it.
    """
    for _ in range(20):
        token = "".join(secrets.choice(CODE_ALPHABET) for _ in range(QrTag.TOKEN_LENGTH))
        if not QrTag.objects.filter(token=token).exists():
            return token
    raise RuntimeError("Could not find an unused QR token after 20 attempts.")


def _unique_deposit_token() -> str:
    """An unguessable token for a deposit link.

    Longer and from a wider alphabet than a QR token, because this one is not
    read off a card by eye — it is pasted into a Booking.com message, and
    anyone who guesses it sees the guest's name and booking reference.
    """
    for _ in range(20):
        token = secrets.token_urlsafe(18)
        if not DamageDeposit.objects.filter(token=token).exists():
            return token
    raise RuntimeError("Could not find an unused deposit token after 20 attempts.")


class Service(models.Model):
    """A category of service the host offers via the QR (e.g. Saona excursion, airport taxi)."""

    class Channel(models.TextChoices):
        WHATSAPP = "whatsapp", "WhatsApp — guest messages the provider"
        AIRBNB = "airbnb", "Airbnb — guest books via the referral link"
        VIATOR = "viator", "Viator — guest books via the referral link"

    slug = models.SlugField(unique=True)
    name_en = models.CharField(max_length=120)
    # Optional: filled by translating name_en on save when an Anthropic key is
    # configured, and falling back to English on the page when it isn't.
    name_es = models.CharField(max_length=120, blank=True)
    name_fr = models.CharField(max_length=120, blank=True)
    description_en = models.TextField(blank=True)
    description_es = models.TextField(blank=True)
    description_fr = models.TextField(blank=True)
    image = models.ImageField(
        upload_to="services/",
        blank=True,
        null=True,
        help_text="Banner shown at the top of the service card on the landing page.",
    )
    keywords = models.TextField(
        blank=True,
        help_text="Comma-separated keywords used by the fallback classifier when no LLM is available.",
    )
    channel = models.CharField(
        max_length=20,
        choices=Channel.choices,
        default=Channel.WHATSAPP,
        help_text=(
            "Where this service's button sends guests. Airbnb and Viator both need "
            "a Referral URL below — without one the card falls back to WhatsApp so "
            "it is never a dead end."
        ),
    )
    referral_url = models.URLField(
        blank=True,
        # URLField defaults to 200, which renders maxlength="200" on the admin
        # input — a browser silently truncates a longer paste, with no error.
        # Airbnb share links run to ~350 characters and carry listing_id near
        # the end, so the part that identifies the experience is exactly what
        # got cut off.
        max_length=800,
        help_text=(
            "Affiliate or referral link, matching the channel above. Paste the whole "
            "link — Airbnb's are long, and the listing_id near the end is what points "
            "at the right experience."
        ),
    )
    default_provider = models.ForeignKey(
        "Provider", on_delete=models.SET_NULL, null=True, blank=True, related_name="default_for_services",
        help_text="The button opens this provider's WhatsApp. Blank or inactive sends guests to our number.",
    )
    use_relay = models.BooleanField(
        "relay through our number",
        default=False,
        help_text=(
            "On: guests write to our business number and the app passes messages to the "
            "provider and back, keeping a ticket. Off: the button opens the provider's "
            "own WhatsApp. Only works once the business number is live on the Cloud API."
        ),
    )
    expected_commission_usd = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    sort_order = models.PositiveSmallIntegerField(default=100)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ("sort_order", "name_en")

    def __str__(self) -> str:
        return self.name_en

    @property
    def keyword_list(self) -> list[str]:
        return [k.strip().lower() for k in self.keywords.split(",") if k.strip()]

    @property
    def uses_referral_link(self) -> bool:
        """True when this card should send guests to the booking provider.

        A referral channel with no URL falls back to WhatsApp rather than
        rendering a card that goes nowhere — links get filled in gradually.
        """
        return self.channel in (self.Channel.AIRBNB, self.Channel.VIATOR) and bool(self.referral_url)

    @property
    def channel_label(self) -> str:
        """"Airbnb" / "Viator" for display; empty for WhatsApp."""
        return dict(self.Channel.choices).get(self.channel, "").split(" — ")[0] if self.uses_referral_link else ""

    # The landing page reads these rather than the raw columns so a missing
    # translation shows the English name instead of an empty card title — and,
    # in the pre-filled WhatsApp message, instead of "info sobre ." .
    @property
    def display_name_es(self) -> str:
        return self.name_es or self.name_en

    @property
    def display_name_fr(self) -> str:
        return self.name_fr or self.name_en


class Location(models.Model):
    """A place a QR code is displayed — a restaurant, dive shop, apartment, lobby.

    Each has its own landing URL, its own menu of services, and its own Viator
    campaign code, so bookings and traffic can be attributed to the venue that
    produced them.
    """

    class Kind(models.TextChoices):
        APARTMENT = "apartment", "Holiday apartment"
        HOTEL = "hotel", "Hotel"
        RESIDENCE = "residence", "Residential building"
        RESTAURANT = "restaurant", "Restaurant / bar"
        DIVE_SHOP = "dive_shop", "Dive shop"
        SUPERMARKET = "supermarket", "Supermarket / shop"
        OTHER = "other", "Other"

    name = models.CharField(max_length=120, help_text="Shown to guests, e.g. “Restaurante La Bahía”.")
    slug = models.SlugField(
        unique=True,
        help_text="The QR address: bookyourtickets.online/<slug>. Changing it orphans printed codes.",
    )
    kind = models.CharField(max_length=20, choices=Kind.choices, default=Kind.OTHER)
    services = models.ManyToManyField(
        Service,
        blank=True,
        related_name="locations",
        help_text=(
            "Which services this venue shows. Leave empty to show all active ones. "
            "Use it to avoid advertising a venue's own competitors."
        ),
    )
    campaign_code = models.SlugField(
        max_length=60,
        blank=True,
        help_text=(
            "How Viator attributes a booking to this venue — this is what a revenue "
            "share is paid on. Defaults to the slug; set one only if Viator asks for "
            "a particular format. Letters, numbers and dashes only."
        ),
    )
    # --- how this business presents itself -------------------------------
    # Each location is its own business with its own page. Every field here is
    # optional and falls back to the site-wide default, so a venue you have not
    # written copy for still renders — and the original single-apartment setup
    # keeps working unchanged.
    tab_title = models.CharField(
        max_length=120, blank=True, help_text="Browser tab title. Blank uses the site default."
    )
    headline_en = models.CharField(max_length=160, blank=True, help_text="The big line at the top.")
    headline_es = models.CharField(max_length=160, blank=True)
    headline_fr = models.CharField(max_length=160, blank=True)
    tagline_en = models.CharField(max_length=240, blank=True, help_text="The sentence under the headline.")
    tagline_es = models.CharField(max_length=240, blank=True)
    tagline_fr = models.CharField(max_length=240, blank=True)
    footer_text = models.CharField(max_length=200, blank=True)

    commission_share_pct = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        help_text=(
            "This venue's cut, as a percentage of the commission you receive — not of "
            "the booking price. 20 means you keep 80%. Changing it only affects "
            "commissions recorded from now on."
        ),
    )
    contact_name = models.CharField(max_length=120, blank=True)
    notes = models.TextField(blank=True, help_text="Internal — revenue share agreed, who to invoice, etc.")
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ("name",)

    def __str__(self) -> str:
        return self.name

    # Copy fields this venue can override; anything blank falls back site-wide.
    BRANDING_FIELDS = (
        "tab_title", "footer_text",
        "headline_en", "headline_es", "headline_fr",
        "tagline_en", "tagline_es", "tagline_fr",
    )

    @property
    def viator_campaign(self) -> str:
        """Campaign code sent to Viator; the slug is the default.

        This is what makes a booking traceable back to the venue whose QR
        produced it, which is what a revenue share is paid on — so every venue
        gets one automatically rather than only those configured by hand. A
        venue silently sharing another's campaign would mean paying the wrong
        partner.
        """
        return self.campaign_code or self.slug

    def branding(self, site) -> dict:
        """This venue's page copy, filling any gap from the site defaults."""
        return {
            field: (getattr(self, field, "") or getattr(site, field, ""))
            for field in self.BRANDING_FIELDS
        }

    def visible_services(self):
        """Active services for this venue — all of them when none are chosen."""
        chosen = self.services.filter(active=True)
        return chosen if chosen.exists() else Service.objects.filter(active=True)


class QrBatch(models.Model):
    """One print run of blank QR cards.

    Grouping them means a run can be reprinted identically, and a card found
    loose in a drawer can be traced back to when it was made.
    """

    label = models.CharField(
        max_length=80, help_text="What to call this run, e.g. “Bayahibe restaurants, August”."
    )
    notes = models.TextField(blank=True, help_text="Internal — who printed it, what stock, where they went.")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ("-created_at",)
        verbose_name_plural = "QR batches"

    def __str__(self) -> str:
        return self.label


class QrTag(models.Model):
    """One printed QR card, whose venue is decided after the ink is dry.

    A location's own /<slug> code has to be printed per venue, because the slug
    is in the ink — which is also why changing a slug orphans printed cards.
    This carries an opaque token instead and keeps the token→location mapping
    in the database, so a stack of identical-looking cards can be printed in
    advance and assigned as they are placed. The same property makes a card
    reassignable: when a venue drops out, re-point its card instead of
    reprinting.
    """

    # Six characters from the unambiguous alphabet — 1.07 billion combinations,
    # so collisions are a formality, and no 0/O/1/I to misread off a card.
    TOKEN_LENGTH = 6

    token = models.CharField(
        max_length=12,
        unique=True,
        editable=False,
        help_text="Printed on the card. This is what the QR encodes; it never changes.",
    )
    batch = models.ForeignKey(
        QrBatch, on_delete=models.SET_NULL, null=True, blank=True, related_name="tags"
    )
    # SET_NULL, not CASCADE: deleting a venue must not delete the record of a
    # card that physically exists. It becomes unassigned and can be reused.
    location = models.ForeignKey(
        Location,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="qr_tags",
        help_text="Where this card is stuck. Blank means it is still unassigned.",
    )
    assigned_at = models.DateTimeField(null=True, blank=True, editable=False)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ("token",)
        verbose_name = "QR tag"

    def __str__(self) -> str:
        return f"{self.token} → {self.location.name if self.location else 'unassigned'}"

    def save(self, *args, **kwargs):
        if not self.token:
            self.token = _unique_qr_token()
        # Kept in step with the FK wherever it is set — the admin's inline
        # editing and the scan-to-assign screen both go through save().
        if self.location_id and self.assigned_at is None:
            self.assigned_at = timezone.now()
        elif not self.location_id:
            self.assigned_at = None
        return super().save(*args, **kwargs)

    @property
    def is_assigned(self) -> bool:
        return self.location_id is not None

    def path(self) -> str:
        """The path the QR encodes. No trailing slash, as with location codes."""
        return f"/q/{self.token}"

    @classmethod
    def mint(cls, count: int, batch: "QrBatch | None" = None) -> list:
        """Create `count` fresh unassigned cards."""
        return [cls.objects.create(batch=batch) for _ in range(max(0, count))]


class LocationEvent(models.Model):
    """A QR scan or an outbound click, counted per location.

    Deliberately holds no IP address, user agent, or anything else identifying
    a visitor — these are counters for attribution and revenue share, not
    analytics about people.
    """

    class Kind(models.TextChoices):
        SCAN = "scan", "Scan (landing page opened)"
        CLICK = "click", "Click (guest followed a service)"

    location = models.ForeignKey(
        Location, on_delete=models.CASCADE, null=True, blank=True, related_name="events"
    )
    kind = models.CharField(max_length=10, choices=Kind.choices)
    service = models.ForeignKey(
        Service, on_delete=models.SET_NULL, null=True, blank=True, related_name="events"
    )
    # Copied rather than derived: the service's channel may change later, and
    # historic counts should reflect where the guest was actually sent.
    channel = models.CharField(max_length=20, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [models.Index(fields=("location", "kind", "created_at"))]

    def __str__(self) -> str:
        where = self.location.name if self.location else "no location"
        return f"{self.kind} @ {where} ({self.created_at:%Y-%m-%d %H:%M})"


class Commission(models.Model):
    """One commission: what you earn on a booking, and what you owe the venue.

    Both sides live on one row because they are two halves of the same event —
    a Saona booking from the restaurant's QR earns you $15 and owes the
    restaurant its share of that $15. Tracking them separately would let the
    two drift apart.

    Amounts are the commission itself, never the booking price, and always in
    USD.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Expected — not claimed yet"
        CLAIMED = "claimed", "Claimed / invoiced"
        RECEIVED = "received", "Received"
        WRITTEN_OFF = "written_off", "Written off"

    class Payout(models.TextChoices):
        NONE = "none", "No share due"
        OWED = "owed", "Owed to the venue"
        PAID = "paid", "Paid to the venue"

    occurred_on = models.DateField(
        default=datetime.date.today, help_text="Date of the booking this commission is for."
    )
    location = models.ForeignKey(
        Location, on_delete=models.PROTECT, null=True, blank=True, related_name="commissions",
        help_text="Which venue's QR produced it. Blank means it came from no particular venue.",
    )
    service = models.ForeignKey(
        Service, on_delete=models.PROTECT, null=True, blank=True, related_name="commissions"
    )
    channel = models.CharField(
        max_length=20,
        choices=Service.Channel.choices,
        help_text="Who owes you: the provider (WhatsApp), Airbnb, or Viator.",
    )
    provider = models.ForeignKey(
        "Provider", on_delete=models.PROTECT, null=True, blank=True,
        related_name="commissions",
        help_text="For WhatsApp referrals: the provider you claim this from.",
    )
    ticket = models.ForeignKey(
        "Ticket", on_delete=models.SET_NULL, null=True, blank=True, related_name="commissions"
    )

    gross_usd = models.DecimalField(
        max_digits=10, decimal_places=2,
        validators=[MinValueValidator(0)],
        help_text="The commission you earn, in USD. Not the price the guest paid.",
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)

    # Snapshot, not a live lookup: renegotiating a venue's share must not
    # silently rewrite what you already owe on past bookings.
    venue_share_pct = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    venue_share_usd = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    payout_status = models.CharField(max_length=20, choices=Payout.choices, default=Payout.NONE)

    reference = models.CharField(
        max_length=120, blank=True, help_text="Booking or payout reference, for reconciling."
    )
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ("-occurred_on", "-created_at")
        indexes = [
            models.Index(fields=("status", "occurred_on")),
            models.Index(fields=("payout_status", "occurred_on")),
            models.Index(fields=("location", "occurred_on")),
        ]

    def __str__(self) -> str:
        where = self.location.name if self.location else "no venue"
        return f"{self.get_channel_display()} · ${self.gross_usd} · {where} · {self.occurred_on}"

    @property
    def net_usd(self):
        """What you keep once the venue is paid."""
        return self.gross_usd - self.venue_share_usd

    def save(self, *args, **kwargs):
        # Default the share from the venue, then keep amount and status in step
        # with it so a hand-edited percentage can't leave a stale figure behind.
        if self.venue_share_pct == 0 and self.location_id and not self.pk:
            self.venue_share_pct = self.location.commission_share_pct
        self.venue_share_usd = (self.gross_usd * self.venue_share_pct / 100).quantize(
            decimal.Decimal("0.01"), rounding=decimal.ROUND_HALF_UP
        )
        if self.venue_share_usd <= 0:
            self.payout_status = self.Payout.NONE
        elif self.payout_status == self.Payout.NONE:
            self.payout_status = self.Payout.OWED
        super().save(*args, **kwargs)


class Provider(models.Model):
    """A local provider we refer guests to (lanchero, taxista, restaurant, etc.)."""

    name = models.CharField(max_length=120)
    phone = models.CharField(max_length=20, unique=True, help_text="E.164 format, e.g. +18091234567")
    services = models.ManyToManyField(Service, blank=True, related_name="providers")
    notes = models.TextField(blank=True)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ("name",)

    def __str__(self) -> str:
        return f"{self.name} ({self.phone})"

    def save(self, *args, **kwargs):
        # Inbound routing matches this column against a normalized '+<digits>'
        # string (relay.handle_inbound). A number typed into the admin as
        # "+1 809-222-3333" would never match, and the provider's replies would
        # be treated as a brand-new guest instead of being forwarded.
        self.phone = normalize_phone(self.phone)
        super().save(*args, **kwargs)


class Guest(models.Model):
    """A guest who has contacted us via the QR / WhatsApp."""

    phone = models.CharField(max_length=20, unique=True)
    name = models.CharField(max_length=120, blank=True)
    first_seen = models.DateTimeField(default=timezone.now)
    last_seen = models.DateTimeField(default=timezone.now)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ("-last_seen",)

    def __str__(self) -> str:
        return self.name or self.phone


class Ticket(models.Model):
    """A referral instance: guest asked for a service, we routed to a provider."""

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        IN_PROGRESS = "in_progress", "In progress"
        COMPLETED = "completed", "Completed"
        NO_SHOW = "no_show", "No show"
        CANCELLED = "cancelled", "Cancelled"

    guest = models.ForeignKey(Guest, on_delete=models.CASCADE, related_name="tickets")
    provider = models.ForeignKey(Provider, on_delete=models.PROTECT, related_name="tickets")
    # Detected from the guest's first message, which the QR pre-fills with the
    # venue's name. Blank when they typed their own opener instead.
    location = models.ForeignKey(
        Location, on_delete=models.SET_NULL, null=True, blank=True, related_name="tickets"
    )
    service = models.ForeignKey(Service, on_delete=models.PROTECT, related_name="tickets")
    short_code = models.CharField(max_length=10, unique=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN)
    created_at = models.DateTimeField(default=timezone.now)
    closed_at = models.DateTimeField(null=True, blank=True)
    expected_commission_usd = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    raw_first_message = models.TextField(blank=True)
    extracted_fields = models.JSONField(default=dict, blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [
            models.Index(fields=("guest", "status")),
            models.Index(fields=("provider", "status")),
        ]

    def __str__(self) -> str:
        return f"[{self.short_code}] {self.service} → {self.provider} ({self.status})"

    @classmethod
    def new_short_code(cls) -> str:
        for _ in range(20):
            code = _generate_short_code()
            if not cls.objects.filter(short_code=code).exists():
                return code
        raise RuntimeError("Could not allocate unique short_code after 20 tries")

    def close(self, status: str = Status.COMPLETED) -> None:
        self.status = status
        self.closed_at = timezone.now()
        self.save(update_fields=("status", "closed_at"))

    @property
    def is_active(self) -> bool:
        return self.status in {self.Status.OPEN, self.Status.IN_PROGRESS}


class SiteSettings(models.Model):
    """Singleton holding admin-editable copy for the guest-facing landing page."""

    class CtaMode(models.TextChoices):
        WHATSAPP = "whatsapp", "WhatsApp for everything (ignore each service's channel)"
        REFERRAL = "referral", "Use each service's own channel"
        BOTH = "both", "Use each service's channel, with WhatsApp underneath"

    cta_mode = models.CharField(
        max_length=20,
        choices=CtaMode.choices,
        default=CtaMode.WHATSAPP,
        help_text=(
            "Site-wide switch over the per-service Channel. The first option is a "
            "kill switch that routes every card to WhatsApp — useful if a referral "
            "programme is paused."
        ),
    )
    viator_partner_id = models.CharField(
        max_length=32,
        blank=True,
        help_text=(
            "Your Viator affiliate PID, e.g. P00012345. Set this once and any plain "
            "viator.com product URL becomes a referral link — no need to build one "
            "per service."
        ),
    )
    viator_mcid = models.CharField(
        max_length=32,
        blank=True,
        help_text=(
            "Leave blank to send 42383, which is what Viator's own link builder "
            "emits for link placements."
        ),
    )
    viator_campaign = models.CharField(
        max_length=60,
        blank=True,
        validators=[
            RegexValidator(
                CAMPAIGN_RE,
                "Letters, numbers and dashes only — other characters break Viator's tracking.",
            )
        ],
        help_text="Optional label for your own reporting, e.g. apto-reef-qr.",
    )

    referral_cta_en = models.CharField(max_length=60, default="Book online")
    referral_cta_es = models.CharField(max_length=60, default="Reservar online")
    referral_cta_fr = models.CharField(max_length=60, default="Réserver en ligne")
    referral_disclosure = models.CharField(
        max_length=200,
        blank=True,
        default="Some links are referral links — booking through them may earn us a commission at no extra cost to you.",
        help_text="Shown in the footer whenever referral links are on the page. Leave blank to hide.",
    )

    tab_title = models.CharField(max_length=120, help_text="Browser tab title (single string, language-neutral).")
    footer_text = models.CharField(max_length=200, help_text="Line shown in the page footer.")
    headline_en = models.CharField(max_length=160)
    headline_es = models.CharField(max_length=160)
    headline_fr = models.CharField(max_length=160, blank=True)
    tagline_en = models.CharField(max_length=240, blank=True)
    tagline_es = models.CharField(max_length=240, blank=True)
    tagline_fr = models.CharField(max_length=240, blank=True)

    # --- damage protection ------------------------------------------------
    # One figure for every booking, by choice: a per-venue amount is a second
    # thing to keep right, and the deposit is quoted to the guest in the
    # Booking.com listing policy, which is also site-wide.
    deposit_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0)],
        help_text=(
            "How much to hold per booking. 0 turns damage deposits off — no new "
            "ones can be created. Changing it never touches a deposit already "
            "created; each one keeps the amount it was created with."
        ),
    )
    deposit_currency = models.CharField(
        max_length=3,
        default="USD",
        help_text="Three-letter code, e.g. USD or EUR. Must be one your PayPal account accepts.",
    )
    deposit_terms_en = models.TextField(
        blank=True,
        help_text=(
            "Shown to the guest above the PayPal button. Say what the hold is for, "
            "that it is not a charge, and when you release it."
        ),
    )
    deposit_terms_es = models.TextField(blank=True)
    deposit_terms_fr = models.TextField(blank=True)

    class Meta:
        verbose_name = "Site settings"
        verbose_name_plural = "Site settings"

    def __str__(self) -> str:
        return self.tab_title or "Site settings"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        return  # singleton, deletion disabled

    @classmethod
    def load(cls) -> "SiteSettings":
        obj, _ = cls.objects.get_or_create(pk=1, defaults=cls._defaults())
        return obj

    @classmethod
    def _defaults(cls) -> dict:
        from django.conf import settings as dj_settings

        host = getattr(dj_settings, "BUSINESS_NAME", "Book Your Tickets Online")
        apt = getattr(dj_settings, "HOST_APARTMENT_LABEL", "1")
        return {
            "tab_title": f"{host} · Apto {apt} · Bayahibe",
            "footer_text": f"{host} · Bayahibe, Dominican Republic",
            "headline_en": f"Welcome to Apto {apt}",
            "headline_es": f"Bienvenido al Apto {apt}",
            "headline_fr": f"Bienvenue à l'Apto {apt}",
            "tagline_en": "Whatever you need during your stay, we'll arrange it for you over WhatsApp.",
            "tagline_es": "Lo que necesites durante tu estadía, lo coordinamos por WhatsApp.",
            "tagline_fr": "Tout ce dont vous avez besoin pendant votre séjour, nous l'organisons sur WhatsApp.",
            "deposit_terms_en": (
                "This is a refundable security deposit held against damage. Your card "
                "is not charged — PayPal only reserves the amount, and we release it "
                "within 48 hours of check-out once the apartment has been checked."
            ),
            "deposit_terms_es": (
                "Es un depósito de garantía reembolsable por daños. No se cobra nada a "
                "tu tarjeta — PayPal solo reserva el importe, y lo liberamos en las 48 "
                "horas siguientes a tu salida, una vez revisado el apartamento."
            ),
            "deposit_terms_fr": (
                "Il s'agit d'une caution remboursable en cas de dégâts. Votre carte "
                "n'est pas débitée — PayPal ne fait que réserver le montant, et nous le "
                "libérons dans les 48 heures suivant votre départ, après vérification."
            ),
        }


class Message(models.Model):
    """Every inbound and outbound WhatsApp message we observe or send."""

    class Direction(models.TextChoices):
        GUEST_IN = "guest_in", "From guest"
        GUEST_OUT = "guest_out", "To guest"
        PROVIDER_IN = "provider_in", "From provider"
        PROVIDER_OUT = "provider_out", "To provider"
        SYSTEM_OUT = "system_out", "System → user"

    class Delivery(models.TextChoices):
        """Outbound only — inbound rows leave this blank."""

        SENT = "sent", "Sent"
        DRY_RUN = "dry_run", "Dry run"
        FAILED = "failed", "Failed"

    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, null=True, blank=True, related_name="messages")
    direction = models.CharField(max_length=20, choices=Direction.choices)
    from_phone = models.CharField(max_length=20, blank=True)
    to_phone = models.CharField(max_length=20, blank=True)
    body = models.TextField()
    wa_message_id = models.CharField(max_length=120, blank=True, db_index=True)
    raw_payload = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    delivery_status = models.CharField(
        max_length=20,
        blank=True,
        choices=Delivery.choices,
        help_text="Outbound only. 'failed' means the guest or provider never received this.",
    )
    delivery_error = models.TextField(
        blank=True,
        help_text="Why the send failed — usually an expired token or a closed 24-hour window.",
    )

    class Meta:
        ordering = ("-created_at",)
        indexes = [
            models.Index(fields=("ticket", "direction")),
            # The admin's "undelivered" view scans this; keep it cheap.
            models.Index(fields=("delivery_status", "created_at")),
        ]

    def __str__(self) -> str:
        return f"{self.direction} @ {self.created_at:%Y-%m-%d %H:%M}: {self.body[:40]}"


class DamageDeposit(models.Model):
    """A refundable hold placed on a guest's card against damage.

    PayPal has no "reserve some money" primitive; what it has is the
    authorize/capture flow built for shipping goods, and this bends it to a
    deposit. The consequence is PayPal's clock, which the rest of this model
    exists to keep track of: the hold is guaranteed capturable for 3 days, is
    reauthorizable up to 29, and is gone after that.

    So a deposit is only worth creating close to check-in, and a stay longer
    than four weeks cannot be covered by a single hold at all. `sync_deposits`
    is what keeps the stored status honest, because PayPal expires a hold on
    its own schedule and never tells us.

    No card details touch this server. The guest approves on PayPal's own page
    and all that comes back is an authorization id.
    """

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft — link not sent yet"
        SENT = "sent", "Link sent — waiting for the guest"
        HELD = "held", "Held — funds reserved, nothing charged"
        RELEASED = "released", "Released — hold cancelled, guest owes nothing"
        CLAIMED = "claimed", "Claimed — captured for damage"
        EXPIRED = "expired", "Expired — PayPal released it after 29 days"
        FAILED = "failed", "Failed — PayPal declined the hold"

    # Statuses where PayPal is holding the guest's money right now. Used by
    # the admin and by sync_deposits to decide what still needs watching.
    LIVE_STATUSES = (Status.HELD,)
    # Statuses from which a guest may still place the hold. Anything else
    # means the deposit is settled, and a second hold would be a second
    # reservation against their card.
    OPEN_STATUSES = (Status.DRAFT, Status.SENT, Status.FAILED)

    class Kind(models.TextChoices):
        DEPOSIT = "deposit", "Deposit only"
        BOOKING = "booking", "Booking payment only"
        BOTH = "both", "Booking payment + deposit"

    class BookingStatus(models.TextChoices):
        UNPAID = "unpaid", "Not paid yet"
        PAID = "paid", "Paid"
        # PayPal took the payment but has not cleared it (an eCheck, a
        # review). The guest has paid; the money is not in the account yet.
        PENDING = "pending", "Paid — PayPal still clearing it"
        FAILED = "failed", "Failed — PayPal declined the payment"

    token = models.CharField(
        max_length=64,
        unique=True,
        editable=False,
        help_text="The secret in the deposit link. Anyone holding it can open this page.",
    )
    kind = models.CharField(
        "what the link asks for",
        max_length=10,
        choices=Kind.choices,
        default=Kind.DEPOSIT,
        help_text=(
            "Booking + deposit is two steps on one page: the booking is charged, "
            "then the deposit is held. The guest approves each in PayPal."
        ),
    )

    # --- who and what for -------------------------------------------------
    guest_name = models.CharField(max_length=120, help_text="As it appears on the booking.")
    booking_reference = models.CharField(
        max_length=60,
        blank=True,
        help_text="The Booking.com confirmation number, so a hold can be traced back to a stay.",
    )
    guest_email = models.EmailField(blank=True)
    language = models.CharField(
        max_length=5,
        choices=LANGUAGE_LABELS,
        default="en",
        help_text=(
            "What the guest speaks. The link opens in this language and the WhatsApp "
            "message is written in it. They can still switch on the page."
        ),
    )
    guest_phone = models.CharField(
        max_length=20,
        blank=True,
        help_text="E.164, e.g. +4915112345678. Only needed to send the link over WhatsApp.",
    )
    location = models.ForeignKey(
        Location,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="deposits",
        help_text="Which property the stay is at. Optional while there is only one.",
    )
    check_in = models.DateField(
        null=True,
        blank=True,
        help_text="Used to warn you when a hold would expire before check-out.",
    )
    check_out = models.DateField(null=True, blank=True)

    # --- the money --------------------------------------------------------
    # Snapshot, not a live lookup, for the same reason Commission snapshots the
    # venue share: raising the site-wide deposit must not silently change what
    # a guest already agreed to and what PayPal is already holding.
    amount = models.DecimalField(
        max_digits=10, decimal_places=2, validators=[MinValueValidator(0)],
        help_text="Taken from Site settings when the deposit is created, then fixed.",
    )
    currency = models.CharField(max_length=3, default="USD")

    status = models.CharField(
        "deposit status", max_length=20, choices=Status.choices, default=Status.DRAFT, db_index=True,
    )

    # --- the booking payment ----------------------------------------------
    # A plain charge, unlike the deposit: no hold and no clock. Refunds, if
    # ever needed, are done from PayPal's own dashboard.
    booking_amount = models.DecimalField(
        max_digits=10, decimal_places=2, default=0, validators=[MinValueValidator(0)],
        help_text="What the guest pays for the stay. Charged when they approve. Same currency as the deposit.",
    )
    booking_status = models.CharField(
        max_length=10, choices=BookingStatus.choices, default=BookingStatus.UNPAID, db_index=True,
    )
    booking_order_id = models.CharField(max_length=64, blank=True, editable=False)
    booking_capture_id = models.CharField(max_length=64, blank=True, editable=False)
    booking_paid_at = models.DateTimeField(null=True, blank=True, editable=False)

    # --- what PayPal gave us ---------------------------------------------
    paypal_order_id = models.CharField(max_length=64, blank=True, editable=False)
    paypal_authorization_id = models.CharField(
        max_length=64, blank=True, editable=False,
        help_text="Changes every time the hold is reauthorized — the newest one is the live hold.",
    )
    paypal_capture_id = models.CharField(max_length=64, blank=True, editable=False)
    # PayPal's own figure, not ours: it is the authority on when the hold dies.
    expires_at = models.DateTimeField(null=True, blank=True, editable=False)
    captured_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0, editable=False)
    # Which PayPal is actually holding the money. Seeded at creation but
    # rewritten when the hold is placed, because PAYPAL_ENV can change in
    # between — a deposit created under sandbox and approved after a switch to
    # live holds real money, and this field reading "sandbox" would be the one
    # lie that matters.
    environment = models.CharField(max_length=10, blank=True, editable=False)

    created_at = models.DateTimeField(default=timezone.now)
    sent_at = models.DateTimeField(null=True, blank=True)
    authorized_at = models.DateTimeField(null=True, blank=True, editable=False)
    resolved_at = models.DateTimeField(
        null=True, blank=True, editable=False,
        help_text="When the hold was released, claimed, or expired.",
    )
    last_error = models.TextField(blank=True, editable=False)
    notes = models.TextField(blank=True, help_text="Internal — what was damaged, what you charged for.")

    class Meta:
        ordering = ("-created_at",)
        verbose_name = "booking payment / deposit link"
        indexes = [
            models.Index(fields=("status", "expires_at")),
            models.Index(fields=("status", "check_out")),
        ]

    def __str__(self) -> str:
        return f"{self.guest_name} · {self.currency} {self.amount} · {self.get_status_display()}"

    def save(self, *args, **kwargs):
        if not self.token:
            self.token = _unique_deposit_token()
        if not self.environment:
            from django.conf import settings as dj_settings

            self.environment = getattr(dj_settings, "PAYPAL_ENV", "sandbox")
        return super().save(*args, **kwargs)

    def clean(self):
        super().clean()
        errors = {}
        if self.wants_booking and not (self.booking_amount and self.booking_amount > 0):
            errors["booking_amount"] = "This link charges the booking — set how much."
        if self.wants_deposit and not (self.amount and self.amount > 0):
            errors["amount"] = "This link holds a deposit — set how much."
        if errors:
            raise ValidationError(errors)

    # --- the link ---------------------------------------------------------

    def path(self) -> str:
        return f"/deposit/{self.token}/"

    # --- what the link asks for -------------------------------------------

    @property
    def wants_booking(self) -> bool:
        return self.kind in (self.Kind.BOOKING, self.Kind.BOTH)

    @property
    def wants_deposit(self) -> bool:
        return self.kind in (self.Kind.DEPOSIT, self.Kind.BOTH)

    @property
    def booking_open(self) -> bool:
        """The guest still has the booking to pay."""
        return self.wants_booking and self.booking_status in (
            self.BookingStatus.UNPAID, self.BookingStatus.FAILED,
        )

    @property
    def booking_settled(self) -> bool:
        return self.booking_status in (self.BookingStatus.PAID, self.BookingStatus.PENDING)

    @property
    def deposit_open(self) -> bool:
        """The guest still has the deposit to leave."""
        return self.wants_deposit and self.status in self.OPEN_STATUSES

    @property
    def next_step(self) -> str:
        """What the guest's page should ask for now: "booking", "deposit" or "".

        Always the booking first. Paying is what secures the stay, so a guest
        who stops halfway has done the part that matters most.
        """
        if self.booking_open:
            return "booking"
        if self.deposit_open:
            return "deposit"
        return ""

    # --- PayPal's clock ---------------------------------------------------

    @property
    def honor_period_ends(self):
        """Until when PayPal guarantees the hold can still be captured.

        After this, a capture may well work — it just stops being guaranteed,
        which is the point at which reauthorizing is worth doing.
        """
        if not self.authorized_at:
            return None
        return self.authorized_at + datetime.timedelta(days=paypal_windows()[0])

    @property
    def expiry(self):
        """When the hold dies: PayPal's figure, or the 29-day rule as a fallback."""
        if self.expires_at:
            return self.expires_at
        if self.authorized_at:
            return self.authorized_at + datetime.timedelta(days=paypal_windows()[1])
        return None

    @property
    def days_left(self):
        """Whole days until the hold expires. None when nothing is held."""
        expiry = self.expiry
        if not expiry or self.status not in self.LIVE_STATUSES:
            return None
        return (expiry - timezone.now()).days

    @property
    def is_held(self) -> bool:
        return self.status in self.LIVE_STATUSES

    @property
    def needs_reauthorization(self) -> bool:
        """Past the guaranteed window, but the hold is still alive to renew."""
        if not self.is_held:
            return False
        ends = self.honor_period_ends
        return bool(ends and timezone.now() > ends and (self.days_left or 0) > 0)

    @property
    def outlasts_the_stay(self) -> bool:
        """True when the hold will still be alive at check-out.

        A hold placed too early is the quiet failure mode of this whole
        feature: it looks fine in the admin and is gone by the time anyone
        checks the apartment.
        """
        expiry = self.expiry
        if not (expiry and self.check_out):
            return True
        return expiry.date() >= self.check_out

    def mark_resolved(self, status: str) -> None:
        self.status = status
        self.resolved_at = timezone.now()


def paypal_windows() -> tuple:
    """(honor period, validity period) in days, read from the PayPal client.

    Imported lazily so models.py does not pull in `requests` at import time —
    the admin and the landing page have no reason to.
    """
    from .paypal import HONOR_PERIOD_DAYS, VALIDITY_PERIOD_DAYS

    return HONOR_PERIOD_DAYS, VALIDITY_PERIOD_DAYS
