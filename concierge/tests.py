"""Smoke tests for the relay routing logic.

Runs with WHATSAPP_DRY_RUN=1 (default) so no network calls are made — outbound
messages are still persisted as Message rows, which is what we assert against.
"""

from __future__ import annotations

import datetime
import html as html_lib
import importlib
import json
import re
from io import BytesIO, StringIO
from urllib.parse import parse_qsl, quote, urlparse
from unittest.mock import Mock, patch

import qrcode
from decimal import Decimal

from django.conf import settings
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from concierge import qr, qr_pdf
from concierge.affiliate import is_viator, viator_url
from concierge.classifier import Classification
from concierge.models import (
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
from concierge.referral_preview import (
    PreviewError,
    canonical_page_url,
    fetch_preview,
    og_value,
    points_at_a_listing,
)
from concierge.relay import CODE_RE, _strip_code, detect_location, handle_inbound, normalize_phone
from concierge.translate import TranslationError, fill_missing_names, translate
from concierge.whatsapp import WhatsAppError


def destination_of(client, service_slug, **params):
    """Follow one card's counting redirect and return where it points."""
    resp = client.get(f"/go/{service_slug}/", params)
    assert resp.status_code == 302, f"expected a redirect, got {resp.status_code}"
    return resp["Location"]


@override_settings(WHATSAPP_DRY_RUN=True, ANTHROPIC_API_KEY="")
class RelayTests(TestCase):
    def setUp(self) -> None:
        self.saona_provider = Provider.objects.create(name="María (Saona)", phone="+18091111111")
        self.taxi_provider = Provider.objects.create(name="Pedro Taxi", phone="+18092222222")

        self.saona = Service.objects.create(
            slug="saona",
            name_en="Saona Island excursion",
            name_es="Excursión Isla Saona",
            keywords="saona, island, isla, excursion, excursión",
            default_provider=self.saona_provider,
            expected_commission_usd=15,
        )
        self.taxi = Service.objects.create(
            slug="airport-taxi",
            name_en="Airport taxi",
            name_es="Taxi al aeropuerto",
            keywords="airport, aeropuerto, taxi, transfer",
            default_provider=self.taxi_provider,
            expected_commission_usd=5,
        )

    # ---- helpers ----------------------------------------------------------

    def _msgs(self, direction: str | None = None):
        qs = Message.objects.all()
        if direction:
            qs = qs.filter(direction=direction)
        return list(qs.order_by("created_at"))

    # ---- code parsing -----------------------------------------------------

    def test_code_regex_matches_brackets(self) -> None:
        m = CODE_RE.search("[A47B3] sí podemos llevarlo")
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1).upper(), "A47B3")

    def test_strip_code_removes_first_bracket_group(self) -> None:
        self.assertEqual(_strip_code("[A47B3] Sí, claro"), "Sí, claro")
        self.assertEqual(_strip_code("Sí, claro"), "Sí, claro")

    def test_normalize_phone_strips_punctuation(self) -> None:
        self.assertEqual(normalize_phone("+1 (809) 222-3333"), "+18092223333")
        self.assertEqual(normalize_phone("  "), "")

    # ---- guest → first message → new ticket -------------------------------

    def test_guest_first_message_creates_ticket_and_intros_provider(self) -> None:
        outcome = handle_inbound(
            from_phone="+4915112345678",
            body="Hi, I'd like info about the Saona excursion for tomorrow",
        )
        self.assertTrue(outcome.handled)
        self.assertIsNotNone(outcome.ticket)
        self.assertEqual(outcome.ticket.service, self.saona)
        self.assertEqual(outcome.ticket.provider, self.saona_provider)
        self.assertEqual(outcome.ticket.status, Ticket.Status.OPEN)

        guest_in = self._msgs(Message.Direction.GUEST_IN)
        provider_out = self._msgs(Message.Direction.PROVIDER_OUT)
        guest_out = self._msgs(Message.Direction.GUEST_OUT)

        self.assertEqual(len(guest_in), 1)
        self.assertEqual(len(provider_out), 1)
        self.assertEqual(len(guest_out), 1)
        self.assertIn(f"[{outcome.ticket.short_code}]", provider_out[0].body)
        self.assertEqual(provider_out[0].to_phone, self.saona_provider.phone)
        self.assertEqual(guest_out[0].to_phone, "+4915112345678")

    def test_guest_second_message_routes_to_same_provider_with_prefix(self) -> None:
        first = handle_inbound(from_phone="+4915112345678", body="Hi, I want Saona excursion")
        Message.objects.all().delete()  # focus on the second exchange

        outcome = handle_inbound(from_phone="+4915112345678", body="we are 4 people, possible?")
        self.assertEqual(outcome.ticket, first.ticket)
        provider_out = self._msgs(Message.Direction.PROVIDER_OUT)
        self.assertEqual(len(provider_out), 1)
        self.assertTrue(provider_out[0].body.startswith(f"[{first.ticket.short_code}]"))
        self.assertEqual(provider_out[0].to_phone, self.saona_provider.phone)

    # ---- provider → guest with code --------------------------------------

    def test_provider_with_code_routes_back_to_guest_and_strips_code(self) -> None:
        first = handle_inbound(from_phone="+4915112345678", body="Hi, Saona excursion please")
        Message.objects.all().delete()
        code = first.ticket.short_code

        outcome = handle_inbound(
            from_phone=self.saona_provider.phone,
            body=f"[{code}] sí, podemos llevarlos. USD 60 por persona.",
        )
        self.assertEqual(outcome.ticket, first.ticket)
        guest_out = self._msgs(Message.Direction.GUEST_OUT)
        self.assertEqual(len(guest_out), 1)
        self.assertEqual(guest_out[0].to_phone, "+4915112345678")
        self.assertNotIn("[", guest_out[0].body)
        self.assertIn("USD 60", guest_out[0].body)
        first.ticket.refresh_from_db()
        self.assertEqual(first.ticket.status, Ticket.Status.IN_PROGRESS)

    def test_provider_without_code_but_single_active_ticket_routes_anyway(self) -> None:
        first = handle_inbound(from_phone="+4915112345678", body="Hi, Saona please")
        Message.objects.all().delete()

        outcome = handle_inbound(from_phone=self.saona_provider.phone, body="sí, llegamos a las 7am")
        self.assertEqual(outcome.ticket, first.ticket)
        guest_out = self._msgs(Message.Direction.GUEST_OUT)
        self.assertEqual(len(guest_out), 1)

    def test_provider_without_code_and_multiple_active_tickets_asks_for_code(self) -> None:
        # Two guests, both with active tickets pointing at the same provider.
        handle_inbound(from_phone="+4915100000001", body="Saona please")
        handle_inbound(from_phone="+4915100000002", body="Saona excursion thanks")
        Message.objects.all().delete()

        outcome = handle_inbound(from_phone=self.saona_provider.phone, body="ok confirmado")
        self.assertTrue(outcome.handled)
        self.assertIsNone(outcome.ticket)
        system_out = self._msgs(Message.Direction.SYSTEM_OUT)
        self.assertEqual(len(system_out), 1)
        self.assertIn("código", system_out[0].body.lower())

    # ---- unmatched service -----------------------------------------------

    def test_guest_message_with_no_service_match_pings_host_fallback(self) -> None:
        outcome = handle_inbound(from_phone="+4915199999999", body="hola necesito ayuda con algo raro")
        self.assertTrue(outcome.handled)
        self.assertIsNone(outcome.ticket)
        system_out = self._msgs(Message.Direction.SYSTEM_OUT)
        self.assertEqual(len(system_out), 1)
        # No ticket → no PROVIDER_OUT message
        self.assertEqual(len(self._msgs(Message.Direction.PROVIDER_OUT)), 0)

    # ---- the proxy must not leak either side's number ---------------------

    def test_provider_intro_never_contains_the_guest_phone(self) -> None:
        guest_phone = "+4915112345678"
        outcome = handle_inbound(from_phone=guest_phone, body="Hi, Saona excursion please")
        intro = self._msgs(Message.Direction.PROVIDER_OUT)[0].body
        self.assertNotIn(guest_phone, intro)
        self.assertNotIn(guest_phone.lstrip("+"), intro)
        # Falls back to the ticket code so the provider still has a handle.
        self.assertIn(f"Huésped: {outcome.ticket.short_code}", intro)

    def test_provider_intro_uses_the_guest_name_when_known(self) -> None:
        Guest.objects.create(phone="+4915112345678", name="Lena")
        handle_inbound(from_phone="+4915112345678", body="Hi, Saona excursion please")
        intro = self._msgs(Message.Direction.PROVIDER_OUT)[0].body
        self.assertIn("Huésped: Lena", intro)
        self.assertNotIn("4915112345678", intro)

    def test_relay_messages_name_no_host(self) -> None:
        handle_inbound(from_phone="+4915112345678", body="Hi, Saona excursion please")
        handle_inbound(from_phone="+4915112345679", body="zzz")
        sent = Message.objects.exclude(delivery_status="")
        self.assertEqual(sent.count(), 3)  # provider intro, guest ack, no-match reply
        for body in sent.values_list("body", flat=True):
            self.assertNotIn("Joaquin", body)
            self.assertNotIn("your host", body)

    # ---- a failed send must not destroy the conversation -------------------

    def test_failed_send_still_keeps_ticket_and_messages(self) -> None:
        """An expired token used to erase the guest's request entirely.

        handle_inbound is atomic and the webhook view swallows exceptions, so a
        raising send_text rolled back the inbound row and the ticket, returned
        200 to Meta, and left no trace of what the guest asked for.
        """
        with patch("concierge.relay.send_text", side_effect=WhatsAppError("(#190) token expired")):
            outcome = handle_inbound(from_phone="+4915112345678", body="Hi, Saona excursion please")

        self.assertTrue(outcome.handled)
        self.assertTrue(outcome.delivery_failed)
        self.assertIsNotNone(outcome.ticket)
        # The evidence survives.
        self.assertEqual(Ticket.objects.count(), 1)
        self.assertEqual(Guest.objects.count(), 1)
        self.assertEqual(len(self._msgs(Message.Direction.GUEST_IN)), 1)

        failed = Message.objects.filter(delivery_status=Message.Delivery.FAILED)
        self.assertEqual(failed.count(), 2)  # provider intro + guest ack
        self.assertIn("token expired", failed.first().delivery_error)

    @override_settings(
        WHATSAPP_DRY_RUN=False, WHATSAPP_PHONE_NUMBER_ID="1", WHATSAPP_ACCESS_TOKEN="t",
        WHATSAPP_PROVIDER_TEMPLATE="nueva_solicitud", WHATSAPP_PROVIDER_TEMPLATE_LANG="es",
    )
    def test_new_request_reaches_the_provider_as_a_template(self) -> None:
        with patch("concierge.whatsapp.requests.post") as post:
            post.return_value.status_code = 200
            post.return_value.json.return_value = {"messages": [{"id": "wamid.1"}]}
            handle_inbound(from_phone="+4915112345678", body="Hi,\nSaona excursion please")
        provider, guest = [c.kwargs["json"] for c in post.call_args_list]
        self.assertEqual(provider["to"], "18091111111")
        self.assertEqual(provider["template"]["name"], "nueva_solicitud")
        params = [p["text"] for p in provider["template"]["components"][0]["parameters"]]
        self.assertEqual(params[0], Ticket.objects.get().short_code)
        self.assertEqual(params[2], "Hi, Saona excursion please")
        self.assertEqual(guest["type"], "text")

    @override_settings(ALLOWED_HOSTS=["testserver"])
    def test_a_failure_reported_later_is_recorded(self) -> None:
        msg = Message.objects.create(
            direction=Message.Direction.PROVIDER_OUT, body="x",
            wa_message_id="wamid.9", delivery_status=Message.Delivery.SENT,
        )
        status = {"id": "wamid.9", "status": "failed",
                  "errors": [{"code": 131047, "title": "Re-engagement message"}]}
        resp = self.client.post(
            "/webhook/whatsapp/",
            {"object": "whatsapp_business_account",
             "entry": [{"changes": [{"value": {"statuses": [status]}}]}]},
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        msg.refresh_from_db()
        self.assertEqual(msg.delivery_status, Message.Delivery.FAILED)
        self.assertIn("131047", msg.delivery_error)

    def test_successful_send_is_marked_dry_run_under_dry_run(self) -> None:
        handle_inbound(from_phone="+4915112345678", body="Hi, Saona excursion please")
        statuses = set(
            Message.objects.exclude(delivery_status="").values_list("delivery_status", flat=True)
        )
        self.assertEqual(statuses, {Message.Delivery.DRY_RUN})
        # Inbound rows carry no delivery status at all.
        self.assertEqual(
            Message.objects.get(direction=Message.Direction.GUEST_IN).delivery_status, ""
        )

    def test_delivery_failed_is_false_on_a_clean_run(self) -> None:
        outcome = handle_inbound(from_phone="+4915112345678", body="Hi, Saona excursion please")
        self.assertFalse(outcome.delivery_failed)

    # ---- provider phone normalization -------------------------------------

    def test_provider_phone_is_normalized_on_save(self) -> None:
        p = Provider.objects.create(name="Messy", phone="+1 (809) 444-5555")
        p.refresh_from_db()
        self.assertEqual(p.phone, "+18094445555")

    def test_provider_typed_with_punctuation_still_routes_replies(self) -> None:
        """A number entered as '+1 809-333 4444' must still match inbound messages.

        Without normalization on save the lookup in handle_inbound misses, and
        the provider's reply is misread as a brand-new guest enquiry.
        """
        provider = Provider.objects.create(name="Sloppy Entry", phone="+1 809-333 4444")
        self.saona.default_provider = provider
        self.saona.save()
        first = handle_inbound(from_phone="+4915112345678", body="Hi, Saona excursion please")
        Message.objects.all().delete()

        outcome = handle_inbound(from_phone="+18093334444", body=f"[{first.ticket.short_code}] sí, disponible")

        self.assertEqual(outcome.ticket, first.ticket)
        self.assertEqual(outcome.note, "forwarded provider→guest")
        # Routed as a provider, so no second guest/ticket was invented.
        self.assertEqual(Guest.objects.count(), 1)
        self.assertEqual(Ticket.objects.count(), 1)


@override_settings(WHATSAPP_DRY_RUN=True, ANTHROPIC_API_KEY="sk-test")
class ClassifierIntegrationTests(TestCase):
    """When ANTHROPIC_API_KEY is set, the relay should call the Claude classifier.

    We patch the classifier itself so no network call happens.
    """

    def setUp(self) -> None:
        self.provider = Provider.objects.create(name="María", phone="+18091111111")
        self.service = Service.objects.create(
            slug="saona",
            name_en="Saona Island excursion",
            name_es="Excursión Isla Saona",
            keywords="",  # force LLM path
            default_provider=self.provider,
        )

    def test_relay_uses_classifier_result(self) -> None:
        fake = Classification(service_slug="saona", confidence=0.92, extracted_fields={"party_size": 4}, backend="claude")
        with patch("concierge.relay.classify", return_value=fake):
            outcome = handle_inbound(from_phone="+4912345", body="something cryptic the keywords would miss")
        self.assertIsNotNone(outcome.ticket)
        self.assertEqual(outcome.ticket.service, self.service)
        self.assertEqual(outcome.ticket.extracted_fields, {"party_size": 4})


@override_settings(WHATSAPP_DRY_RUN=True, ANTHROPIC_API_KEY="", HOST_APARTMENT_LABEL="Reef")
class CardMessageTests(TestCase):
    """A tapped card must reach its provider without any keywords set up."""

    def setUp(self) -> None:
        driver = Provider.objects.create(name="Pedro", phone="+18092222222")
        self.taxi = Service.objects.create(
            slug="airport-taxi", name_en="Airport Taxi", name_es="Taxi al Aeropuerto",
            name_fr="Taxi d'aéroport", default_provider=driver,
        )
        self.saona = Service.objects.create(slug="saona", name_en="Saona", default_provider=driver)
        self.boat = Service.objects.create(
            slug="saona-catamaran", name_en="Saona Catamaran", default_provider=driver
        )
        self.car = Service.objects.create(slug="car", name_en="Car Rental", name_fr="Transport")

    def test_every_card_message_finds_its_own_service(self) -> None:
        from concierge.classifier import classify
        from concierge.links import LANGUAGES, whatsapp_message

        venue = Location.objects.create(name="La Bahía", slug="bahia", kind=Location.Kind.RESTAURANT)
        for service in (self.taxi, self.saona, self.boat, self.car):
            for location in (None, venue):
                for lang in LANGUAGES:
                    body = whatsapp_message(service, location, lang)
                    self.assertEqual(classify(body).service_slug, service.slug, body)

    def test_the_message_guests_really_send_creates_a_ticket(self) -> None:
        outcome = handle_inbound(
            from_phone="+4912345",
            body="Hi! I'm staying at The Reef 401 Bayahibe. I'd like info about Airport Taxi.",
        )
        self.assertEqual(outcome.ticket.service, self.taxi)

    def test_an_ordinary_word_is_not_mistaken_for_a_service_name(self) -> None:
        from concierge.classifier import classify

        self.assertIsNone(classify("Do you know about transport to Santo Domingo?").service_slug)


@override_settings(
    ALLOWED_HOSTS=["testserver"],
    WHATSAPP_BUSINESS_NUMBER="573222448409",
    HOST_APARTMENT_LABEL="Reef",
)
class LandingCtaModeTests(TestCase):
    """The landing page can send guests to a referral link, to WhatsApp, or both."""

    WA = "https://wa.me/573222448409?text="
    REF = "https://www.airbnb.com/experiences/12345?ref=abc"

    def setUp(self) -> None:
        # One service with a referral link, one without — the mixed catalogue
        # is the case that matters, since links get filled in gradually.
        Service.objects.create(
            slug="saona", name_en="Saona", name_es="Saona",
            channel=Service.Channel.AIRBNB, referral_url=self.REF,
        )
        Service.objects.create(slug="taxi", name_en="Airport taxi", name_es="Taxi")

    def _render(self, mode: str) -> str:
        site = SiteSettings.load()
        site.cta_mode = mode
        site.save()
        return self.client.get("/").content.decode()

    def test_whatsapp_mode_ignores_referral_urls(self) -> None:
        html = self._render(SiteSettings.CtaMode.WHATSAPP)
        self.assertNotIn("commission", html)
        self.assertTrue(destination_of(self.client, "saona").startswith(self.WA))

    def test_referral_mode_uses_the_link_and_falls_back_per_service(self) -> None:
        html = self._render(SiteSettings.CtaMode.REFERRAL)
        self.assertIn("Book online", html)
        self.assertEqual(destination_of(self.client, "saona"), self.REF)
        # The taxi has no referral link, so its card must still reach WhatsApp
        # rather than rendering a dead end.
        self.assertTrue(destination_of(self.client, "taxi").startswith(self.WA))

    def test_both_mode_shows_whatsapp_under_the_referral_card(self) -> None:
        html = self._render(SiteSettings.CtaMode.BOTH)
        self.assertIn("Or ask us on WhatsApp", html)
        self.assertEqual(destination_of(self.client, "saona"), self.REF)
        # The secondary link forces WhatsApp even though the card is a referral.
        self.assertTrue(destination_of(self.client, "saona", ch="wa").startswith(self.WA))

    def test_referral_links_are_not_followed_and_open_safely(self) -> None:
        html = self._render(SiteSettings.CtaMode.REFERRAL)
        self.assertIn('rel="noopener nofollow sponsored"', html)
        self.assertIn('target="_blank"', html)

    def test_disclosure_appears_only_when_a_referral_link_is_shown(self) -> None:
        self.assertNotIn("commission", self._render(SiteSettings.CtaMode.WHATSAPP))
        self.assertIn("commission", self._render(SiteSettings.CtaMode.REFERRAL))

    def test_disclosure_hidden_when_no_service_has_a_link(self) -> None:
        Service.objects.filter(slug="saona").update(referral_url="")
        self.assertNotIn("commission", self._render(SiteSettings.CtaMode.REFERRAL))


class SiteSettingsAdminFormTests(TestCase):
    """Guard against the fieldsets whitelist hiding a field from the host.

    SiteSettingsAdmin lists fields explicitly, so a new model field is invisible
    in the admin until it is added there — silently, with no error anywhere.
    """

    def test_every_editable_field_is_reachable_in_the_admin(self) -> None:
        from django.contrib.admin.sites import site as admin_site

        from concierge.models import SiteSettings as S

        model_admin = admin_site._registry[S]
        in_fieldsets = {
            f for _, opts in model_admin.fieldsets for f in opts["fields"]
        }
        editable = {
            f.name for f in S._meta.get_fields()
            if getattr(f, "editable", False) and not f.auto_created and f.name != "id"
        }
        self.assertEqual(
            editable - in_fieldsets,
            set(),
            "SiteSettings fields missing from SiteSettingsAdmin.fieldsets",
        )


class ReferralPreviewTests(TestCase):
    """Resolving a card image from a referral link. No network in these tests."""

    RP = (
        "https://es-l.airbnb.com/rp/jpunales1?direct_open=true&p=recommendations"
        "&product=experience&listing_id=3015830&s=67&unique_share_id=f3e34064"
    )

    def test_canonical_url_resolves_the_experience_from_a_referral_link(self) -> None:
        # The /rp/ shim carries no og:image, so we must hop to the real page.
        self.assertEqual(
            canonical_page_url(self.RP), "https://www.airbnb.com/experiences/3015830"
        )

    def test_canonical_url_handles_a_direct_experience_url(self) -> None:
        self.assertEqual(
            canonical_page_url("https://www.airbnb.com.co/experiences/3015830?x=1"),
            "https://www.airbnb.com/experiences/3015830",
        )

    def test_canonical_url_passes_other_sites_through_untouched(self) -> None:
        other = "https://www.getyourguide.com/bayahibe-l1234/saona-t5678"
        self.assertEqual(canonical_page_url(other), other)

    def test_og_value_matches_exactly_and_ignores_width_variants(self) -> None:
        html = (
            '<meta property="og:image:width" content="4000"/>'
            '<meta property="og:image" content="https://cdn/x.jpg"/>'
            '<meta name="og:title" content="Saona trip"/>'
        )
        self.assertEqual(og_value(html, "og:image"), "https://cdn/x.jpg")
        self.assertEqual(og_value(html, "og:title"), "Saona trip")
        self.assertIsNone(og_value(html, "og:description"))

    def test_missing_og_image_is_a_clear_error(self) -> None:
        with patch("concierge.referral_preview.requests.get") as get:
            get.return_value = Mock(status_code=200, text="<html><head></head></html>")
            with self.assertRaises(PreviewError) as ctx:
                fetch_preview(self.RP)
        self.assertIn("no og:image", str(ctx.exception))

    def test_fetch_downscales_and_stores_a_jpeg(self) -> None:
        from PIL import Image

        big = BytesIO()
        Image.new("RGB", (4000, 2250), (10, 120, 130)).save(big, format="JPEG")
        page = Mock(status_code=200, text='<meta property="og:image" content="https://cdn/x.jpg">')
        image = Mock(status_code=200)
        image.iter_content = lambda n: iter([big.getvalue()])

        with patch("concierge.referral_preview.requests.get", side_effect=[page, image]):
            preview = fetch_preview(self.RP)

        out = Image.open(BytesIO(preview.content.read()))
        self.assertEqual(out.width, 1200)  # downscaled from 4000
        self.assertEqual(out.format, "JPEG")

    def test_oversized_image_is_refused(self) -> None:
        page = Mock(status_code=200, text='<meta property="og:image" content="https://cdn/x.jpg">')
        image = Mock(status_code=200)
        image.iter_content = lambda n: iter([b"x" * (9 * 1024 * 1024)])
        with patch("concierge.referral_preview.requests.get", side_effect=[page, image]):
            with self.assertRaises(PreviewError) as ctx:
                fetch_preview(self.RP)
        self.assertIn("larger than 8 MB", str(ctx.exception))


@override_settings(TRANSLATE_SERVICE_NAMES=False)
class ServiceAdminAutoPreviewTests(TestCase):
    """Saving a service with a referral link should pull its card image."""

    RP = "https://es-l.airbnb.com/rp/jpunales1?product=experience&listing_id=3015830"

    def setUp(self) -> None:
        from django.contrib.admin.sites import site as admin_site

        self.admin = admin_site._registry[Service]
        self.request = RequestFactory().post("/admin/concierge/service/add/")

    def _save(self, service, *, change=False, changed_data=()):
        form = Mock(changed_data=list(changed_data))
        with patch.object(type(self.admin), "message_user"):
            self.admin.save_model(self.request, service, form, change)

    def _fake_preview(self):
        from PIL import Image

        buf = BytesIO()
        Image.new("RGB", (1200, 675), (10, 120, 130)).save(buf, format="JPEG")
        return Mock(content=ContentFile(buf.getvalue()), title="Saona trip", source_url="https://cdn/x.jpg")

    def test_new_service_with_referral_link_gets_an_image(self) -> None:
        s = Service(slug="saona", name_en="Saona", name_es="Saona", referral_url=self.RP)
        with patch("concierge.admin.fetch_preview", return_value=self._fake_preview()) as fp:
            self._save(s)
        fp.assert_called_once_with(self.RP)
        s.refresh_from_db()
        self.assertTrue(s.image)

    def test_a_hand_uploaded_image_is_never_overwritten(self) -> None:
        s = Service(slug="saona", name_en="Saona", name_es="Saona", referral_url=self.RP)
        s.image.save("mine.jpg", ContentFile(b"not-a-real-jpeg"), save=False)
        with patch("concierge.admin.fetch_preview") as fp:
            self._save(s)
        fp.assert_not_called()

    def test_unrelated_edit_does_not_refetch(self) -> None:
        s = Service.objects.create(slug="saona", name_en="Saona", name_es="Saona", referral_url=self.RP)
        with patch("concierge.admin.fetch_preview") as fp:
            self._save(s, change=True, changed_data=["name_en"])
        fp.assert_not_called()

    def test_failed_fetch_still_saves_the_service(self) -> None:
        s = Service(slug="saona", name_en="Saona", name_es="Saona", referral_url=self.RP)
        with patch("concierge.admin.fetch_preview", side_effect=PreviewError("no og:image")):
            self._save(s)
        self.assertTrue(Service.objects.filter(slug="saona").exists())
        self.assertFalse(Service.objects.get(slug="saona").image)


@override_settings(TRANSLATE_SERVICE_NAMES=False)
class ReferralLinkShapeTests(TestCase):
    """A shared Airbnb *search* is a valid referral link that lands guests wrong."""

    SEARCH_SHARE = (
        "https://es-l.airbnb.com/rp/jpunales1?location=Bayah%C3%ADbe%2C+Rep%C3%BAblica+Dominicana"
        "&currentTab=experience_tab&federatedSearchId=8670d415&searchId=065b630a"
    )
    EXPERIENCE_SHARE = (
        "https://es-l.airbnb.com/rp/jpunales1?product=experience&listing_id=3015830"
    )

    def test_search_share_link_is_flagged(self) -> None:
        self.assertFalse(points_at_a_listing(self.SEARCH_SHARE))

    def test_experience_share_link_passes(self) -> None:
        self.assertTrue(points_at_a_listing(self.EXPERIENCE_SHARE))

    def test_plain_experience_url_passes(self) -> None:
        self.assertTrue(points_at_a_listing("https://www.airbnb.com.co/experiences/3015830"))

    def test_non_airbnb_links_are_left_alone(self) -> None:
        self.assertTrue(points_at_a_listing("https://www.getyourguide.com/x-t5678"))

    def test_admin_warns_and_skips_the_fetch_for_a_search_link(self) -> None:
        from django.contrib.admin.sites import site as admin_site

        model_admin = admin_site._registry[Service]
        request = RequestFactory().post("/admin/concierge/service/add/")
        s = Service(slug="saona", name_en="Saona", name_es="Saona", referral_url=self.SEARCH_SHARE)
        with patch("concierge.admin.fetch_preview") as fp, \
             patch.object(type(model_admin), "message_user") as msg:
            model_admin.save_model(request, s, Mock(changed_data=["referral_url"]), False)
        fp.assert_not_called()
        self.assertIn("shared Airbnb search", msg.call_args[0][1])


class ReferralUrlLengthTests(TestCase):
    """Airbnb share links are far longer than URLField's 200-character default.

    The default renders maxlength="200" on the admin input, so a browser
    truncates the paste silently — and listing_id sits near the end of an
    Airbnb link, so exactly the identifying part disappears.
    """

    FULL = (
        "https://es-l.airbnb.com/rp/jpunales1?location=Bayah%C3%ADbe%2C+Rep%C3%BAblica+Dominicana"
        "&currentTab=experience_tab&federatedSearchId=661ba9d2-6904-44a8-9a76-b401289116ce"
        "&searchId=6180823b-a5db-413e-b661-ced41fb17b15"
        "&sectionId=f5b6f4c3-70c3-402d-8540-0ade51f50643&p=recommendations"
        "&product=experience&listing_id=591291&s=67"
        "&unique_share_id=0fcf77ef-fda5-437d-8e96-454fe2618fe0"
    )

    def test_a_real_airbnb_share_link_exceeds_the_old_default(self) -> None:
        self.assertGreater(len(self.FULL), 200)

    def test_the_field_accepts_it_whole(self) -> None:
        self.assertGreaterEqual(Service._meta.get_field("referral_url").max_length, len(self.FULL))
        s = Service.objects.create(
            slug="taxi", name_en="Ride", name_es="Traslado", referral_url=self.FULL
        )
        s.refresh_from_db()
        self.assertEqual(s.referral_url, self.FULL)
        self.assertTrue(points_at_a_listing(s.referral_url))

    def test_truncating_it_loses_the_listing_id(self) -> None:
        # Precisely the failure seen in production: 200 chars, no listing_id.
        self.assertFalse(points_at_a_listing(self.FULL[:200]))


@override_settings(TRANSLATE_SERVICE_NAMES=False)
class StaleCardImageTests(TestCase):
    """Changing the referral link must not leave the previous listing's photo.

    Observed in production: two cards kept images fetched while the links were
    truncated, because save_model skipped the fetch whenever any image existed.
    """

    OLD = "https://es-l.airbnb.com/rp/jpunales1?product=experience&listing_id=111111"
    NEW = "https://es-l.airbnb.com/rp/jpunales1?product=experience&listing_id=222222"

    def setUp(self) -> None:
        from django.contrib.admin.sites import site as admin_site

        self.admin = admin_site._registry[Service]
        self.request = RequestFactory().post("/admin/concierge/service/add/")

    def _preview(self):
        from PIL import Image

        buf = BytesIO()
        Image.new("RGB", (1200, 675), (200, 90, 60)).save(buf, format="JPEG")
        return Mock(content=ContentFile(buf.getvalue()), title="New listing", source_url="https://cdn/n.jpg")

    def _save(self, service, changed_data):
        form = Mock(changed_data=list(changed_data))
        with patch.object(type(self.admin), "message_user"):
            with patch("concierge.admin.fetch_preview", return_value=self._preview()) as fp:
                self.admin.save_model(self.request, service, form, True)
        return fp

    def test_changing_the_link_refetches_over_a_previously_fetched_image(self) -> None:
        s = Service.objects.create(slug="saona", name_en="Saona", name_es="Saona", referral_url=self.OLD)
        s.image.save("saona-preview.jpg", ContentFile(b"old"), save=True)
        s.referral_url = self.NEW
        fp = self._save(s, ["referral_url"])
        fp.assert_called_once_with(self.NEW)

    def test_a_hand_uploaded_photo_survives_a_link_change(self) -> None:
        s = Service.objects.create(slug="saona", name_en="Saona", name_es="Saona", referral_url=self.OLD)
        s.image.save("my-own-photo.jpg", ContentFile(b"mine"), save=True)
        s.referral_url = self.NEW
        fp = self._save(s, ["referral_url"])
        fp.assert_not_called()
        s.refresh_from_db()
        self.assertIn("my-own-photo", s.image.name)


class TranslationTests(TestCase):
    """Machine translation of service names, over MyMemory's free API."""

    def _reply(self, text, status=200):
        return Mock(status_code=status, json=lambda: {"responseData": {"translatedText": text}})

    def test_each_target_language_is_requested(self) -> None:
        with patch("concierge.translate.requests.get") as get:
            get.side_effect = [self._reply("Excursión a la isla Saona"), self._reply("Excursion sur l'île")]
            out = translate("Saona Island excursion")
        self.assertEqual(out["es"], "Excursión a la isla Saona")
        self.assertEqual(out["fr"], "Excursion sur l'île")
        pairs = [call.kwargs["params"]["langpair"] for call in get.call_args_list]
        self.assertEqual(pairs, ["en|es", "en|fr"])

    def test_only_blank_languages_are_requested_and_filled(self) -> None:
        s = Service.objects.create(
            slug="saona", name_en="Saona Island excursion", name_es="Mi propia traducción"
        )
        with patch("concierge.translate.requests.get") as get:
            get.return_value = self._reply("Excursion sur l'île")
            filled = fill_missing_names(s)
        self.assertEqual(filled, ["fr"])
        self.assertEqual(s.name_es, "Mi propia traducción")  # the host's wording wins
        self.assertEqual(get.call_count, 1)

    def test_nothing_to_do_makes_no_request(self) -> None:
        s = Service.objects.create(slug="s", name_en="Taxi", name_es="Taxi", name_fr="Taxi")
        with patch("concierge.translate.requests.get") as get:
            self.assertEqual(fill_missing_names(s), [])
        get.assert_not_called()

    def test_a_lower_cased_result_keeps_the_title_capitalised(self) -> None:
        with patch("concierge.translate.requests.get") as get:
            get.return_value = self._reply("excursión a la isla saona")
            self.assertEqual(translate("Saona Island excursion", ("es",))["es"][0], "E")

    def test_html_entities_are_decoded(self) -> None:
        with patch("concierge.translate.requests.get") as get:
            get.return_value = self._reply("Alquiler de coches &amp; motos")
            self.assertEqual(translate("Car rental", ("es",))["es"], "Alquiler de coches & motos")

    def test_an_exhausted_quota_is_reported_as_such(self) -> None:
        # MyMemory returns this inside the text with HTTP 200, not as an error.
        with patch("concierge.translate.requests.get") as get:
            get.return_value = self._reply("MYMEMORY WARNING: YOU USED ALL AVAILABLE FREE TRANSLATIONS")
            with self.assertRaises(TranslationError) as ctx:
                translate("Saona", ("es",))
        self.assertIn("quota", str(ctx.exception))

    def test_an_empty_translation_is_an_error_not_a_blank_name(self) -> None:
        with patch("concierge.translate.requests.get") as get:
            get.return_value = self._reply("")
            with self.assertRaises(TranslationError):
                translate("Saona", ("es",))

    def test_network_failure_is_wrapped(self) -> None:
        import requests as _requests

        with patch("concierge.translate.requests.get", side_effect=_requests.ConnectionError("down")):
            with self.assertRaises(TranslationError) as ctx:
                translate("Saona", ("es",))
        self.assertIn("could not reach", str(ctx.exception))

    def test_http_error_is_wrapped(self) -> None:
        with patch("concierge.translate.requests.get") as get:
            get.return_value = self._reply("x", status=503)
            with self.assertRaises(TranslationError) as ctx:
                translate("Saona", ("es",))
        self.assertIn("503", str(ctx.exception))

    @override_settings(MYMEMORY_EMAIL="host@example.com")
    def test_the_email_is_sent_when_configured_to_raise_the_quota(self) -> None:
        with patch("concierge.translate.requests.get") as get:
            get.return_value = self._reply("Taxi")
            translate("Taxi", ("es",))
        self.assertEqual(get.call_args.kwargs["params"]["de"], "host@example.com")

    def test_no_api_key_is_required(self) -> None:
        # The whole point of the swap: translation must not depend on an LLM key.
        with override_settings(ANTHROPIC_API_KEY=""):
            with patch("concierge.translate.requests.get") as get:
                get.return_value = self._reply("Taxi")
                self.assertEqual(translate("Taxi", ("es",)), {"es": "Taxi"})


class MissingTranslationFallbackTests(TestCase):
    """A blank translation must never render as an empty title or a broken message."""

    def test_display_names_fall_back_to_english(self) -> None:
        s = Service(slug="saona", name_en="Saona Island excursion")
        self.assertEqual(s.display_name_es, "Saona Island excursion")
        self.assertEqual(s.display_name_fr, "Saona Island excursion")

    @override_settings(
        ALLOWED_HOSTS=["testserver"], WHATSAPP_BUSINESS_NUMBER="573222448409", ANTHROPIC_API_KEY=""
    )
    def test_landing_page_uses_english_when_a_translation_is_missing(self) -> None:
        Service.objects.create(slug="saona", name_en="Saona Island excursion")
        html = self.client.get("/").content.decode()
        # Every language span shows the English name — none render empty.
        self.assertGreaterEqual(html.count("Saona Island excursion"), 3)
        self.assertNotIn('<span class="es"></span>', html)
        self.assertNotIn('<span class="fr"></span>', html)
        # And the pre-filled Spanish message is not "info sobre ."
        self.assertNotIn("sobre%20.", html)


@override_settings(
    ALLOWED_HOSTS=["testserver"],
    WHATSAPP_BUSINESS_NUMBER="573222448409",
    HOST_APARTMENT_LABEL="Reef",
    ANTHROPIC_API_KEY="",
)
class ServiceChannelTests(TestCase):
    """Each service picks its own destination: WhatsApp, Airbnb, or Viator."""

    WA = "https://wa.me/573222448409?text="
    AIRBNB = "https://es-l.airbnb.com/rp/jpunales1?product=experience&listing_id=591291"
    VIATOR = "https://www.viator.com/tours/Bayahibe/Saona/d123-abc?pid=P00012345"

    def setUp(self) -> None:
        self.saona = Service.objects.create(
            slug="saona", name_en="Saona", channel=Service.Channel.AIRBNB, referral_url=self.AIRBNB
        )
        self.catalina = Service.objects.create(
            slug="catalina", name_en="Catalina", channel=Service.Channel.VIATOR, referral_url=self.VIATOR
        )
        self.taxi = Service.objects.create(
            slug="taxi", name_en="Airport taxi", channel=Service.Channel.WHATSAPP
        )

    def _render(self, mode=SiteSettings.CtaMode.REFERRAL) -> str:
        site = SiteSettings.load()
        site.cta_mode = mode
        site.save()
        # Unescape: Django renders & as &amp; inside href attributes.
        return html_lib.unescape(self.client.get("/").content.decode())

    def test_each_channel_routes_to_its_own_destination(self) -> None:
        self._render()
        self.assertEqual(destination_of(self.client, "saona"), self.AIRBNB)
        self.assertTrue(destination_of(self.client, "catalina").startswith(self.VIATOR))
        self.assertTrue(destination_of(self.client, "taxi").startswith(self.WA))

    def test_whatsapp_channel_ignores_a_referral_url_that_is_set(self) -> None:
        # Switching a service back to WhatsApp must take effect even though the
        # link is still on record — the host may be pausing a programme.
        self.taxi.referral_url = "https://www.viator.com/tours/parked-d999"
        self.taxi.channel = Service.Channel.WHATSAPP
        self.taxi.save()
        self.assertFalse(self.taxi.uses_referral_link)
        self._render()
        self.assertTrue(destination_of(self.client, "taxi").startswith(self.WA))

    def test_referral_channel_without_a_link_falls_back_to_whatsapp(self) -> None:
        self.saona.referral_url = ""
        self.saona.save()
        self.assertFalse(self.saona.uses_referral_link)
        self._render()
        self.assertTrue(destination_of(self.client, "saona").startswith(self.WA))

    def test_site_wide_kill_switch_overrides_every_channel(self) -> None:
        html = self._render(SiteSettings.CtaMode.WHATSAPP)
        self.assertNotIn("commission", html)  # nothing to disclose
        for slug in ("saona", "catalina", "taxi"):
            self.assertTrue(destination_of(self.client, slug).startswith(self.WA), slug)

    def test_card_opens_the_providers_own_whatsapp(self) -> None:
        self.taxi.default_provider = Provider.objects.create(name="Pedro", phone="+1 809-222-2222")
        self.taxi.save()
        for mode in SiteSettings.CtaMode.values:
            self._render(mode)
            self.assertTrue(
                destination_of(self.client, "taxi").startswith("https://wa.me/18092222222?text="), mode
            )

    def test_inactive_provider_falls_back_to_our_number(self) -> None:
        self.taxi.default_provider = Provider.objects.create(
            name="Pedro", phone="+18092222222", active=False
        )
        self.taxi.save()
        self._render()
        self.assertTrue(destination_of(self.client, "taxi").startswith(self.WA))

    def test_relayed_service_opens_our_number(self) -> None:
        self.taxi.default_provider = Provider.objects.create(name="Pedro", phone="+18092222222")
        self.taxi.use_relay = True
        self.taxi.save()
        self._render()
        self.assertTrue(destination_of(self.client, "taxi").startswith(self.WA))

    def test_ask_us_link_stays_on_our_number(self) -> None:
        self.saona.default_provider = Provider.objects.create(name="María", phone="+18091111111")
        self.saona.save()
        self._render(SiteSettings.CtaMode.BOTH)
        resp = self.client.get("/go/saona/", {"ch": "wa"})
        self.assertTrue(resp["Location"].startswith(self.WA))

    def test_channel_label_names_the_provider(self) -> None:
        self.assertEqual(self.saona.channel_label, "Airbnb")
        self.assertEqual(self.catalina.channel_label, "Viator")
        self.assertEqual(self.taxi.channel_label, "")

    def test_disclosure_shows_when_any_channel_is_a_referral(self) -> None:
        self.assertIn("commission", self._render())


class ViatorAffiliateUrlTests(TestCase):
    """Any viator.com URL becomes a referral link from one configured PID."""

    PID = "P00012345"
    PLAIN = "https://www.viator.com/tours/Bayahibe/Saona/d5021-123456P7"

    def _params(self, url):
        return dict(parse_qsl(urlparse(url).query))

    def test_output_matches_viator_own_link_builder(self) -> None:
        # Pasting a product URL into Viator's affiliate link tool returns
        # exactly this shape; reproducing it is the whole job. The one addition
        # is target_lander, which their support told us to append by hand.
        out = viator_url(self.PLAIN, pid=self.PID)
        self.assertEqual(
            self._params(out),
            {"pid": self.PID, "mcid": "42383", "medium": "link", "target_lander": "NONE"},
        )
        self.assertTrue(out.startswith(self.PLAIN + "?"))

    def test_the_guest_lands_on_the_activity_not_a_list_of_alternatives(self) -> None:
        # Without target_lander=NONE Viator deliberately shows a carousel of
        # similar tours. The card named one service, so that reads as a broken
        # link — the guest must arrive at the activity they tapped.
        self.assertEqual(self._params(viator_url(self.PLAIN, pid=self.PID))["target_lander"], "NONE")

    def test_a_host_pasted_lander_choice_is_respected(self) -> None:
        already = self.PLAIN + "?target_lander=SEARCH"
        self.assertEqual(self._params(viator_url(already, pid=self.PID))["target_lander"], "SEARCH")

    def test_a_campaign_is_added_only_when_configured(self) -> None:
        self.assertNotIn("campaign=", viator_url(self.PLAIN, pid=self.PID))
        self.assertIn("campaign=la-bahia", viator_url(self.PLAIN, pid=self.PID, campaign="la-bahia"))

    def test_a_configured_mcid_overrides_the_default(self) -> None:
        self.assertEqual(self._params(viator_url(self.PLAIN, pid=self.PID, mcid="99999"))["mcid"], "99999")

    def test_existing_query_parameters_are_preserved(self) -> None:
        out = viator_url(self.PLAIN + "?m=1&sortType=rating", pid=self.PID)
        params = self._params(out)
        self.assertEqual(params["m"], "1")
        self.assertEqual(params["sortType"], "rating")
        self.assertEqual(params["pid"], self.PID)

    def test_existing_tracking_is_never_overwritten(self) -> None:
        # Viator will not pay out if pid or mcid is modified — every parameter
        # the host pasted keeps its value. target_lander is still appended:
        # it carries no attribution, and a link that lands on a listing is
        # just as broken whoever built it.
        already = self.PLAIN + "?pid=P00099999&mcid=11111&medium=banner"
        params = self._params(viator_url(already, pid=self.PID))
        self.assertEqual(params, dict(self._params(already), target_lander="NONE"))

    def test_campaign_is_added_only_when_configured(self) -> None:
        self.assertNotIn("campaign", self._params(viator_url(self.PLAIN, pid=self.PID)))
        out = viator_url(self.PLAIN, pid=self.PID, campaign="apto-reef-qr")
        self.assertEqual(self._params(out)["campaign"], "apto-reef-qr")

    def test_non_viator_and_unconfigured_urls_pass_through(self) -> None:
        airbnb = "https://es-l.airbnb.com/rp/x?listing_id=1"
        self.assertEqual(viator_url(airbnb, pid=self.PID), airbnb)      # not viator
        self.assertEqual(viator_url(self.PLAIN, pid=""), self.PLAIN)    # no PID set
        self.assertEqual(viator_url("", pid=self.PID), "")

    def test_lookalike_domains_are_not_treated_as_viator(self) -> None:
        self.assertFalse(is_viator("https://viator.com.evil.example/tours/x"))


@override_settings(
    ALLOWED_HOSTS=["testserver"], WHATSAPP_BUSINESS_NUMBER="573222448409", ANTHROPIC_API_KEY=""
)
class ViatorAffiliateRenderingTests(TestCase):
    PLAIN = "https://www.viator.com/tours/Bayahibe/Saona/d5021-123456P7"

    def setUp(self) -> None:
        Service.objects.create(
            slug="saona", name_en="Saona", channel=Service.Channel.VIATOR, referral_url=self.PLAIN
        )
        self.site = SiteSettings.load()
        self.site.cta_mode = SiteSettings.CtaMode.REFERRAL

    def _html(self) -> str:
        self.site.save()
        return html_lib.unescape(self.client.get("/").content.decode())

    def test_the_rendered_link_carries_the_affiliate_id(self) -> None:
        self.site.viator_partner_id = "P00012345"
        self.site.viator_campaign = "apto-reef-qr"
        self._html()
        dest = destination_of(self.client, "saona")
        self.assertIn("pid=P00012345", dest)
        self.assertIn("campaign=apto-reef-qr", dest)

    def test_without_a_pid_the_plain_link_still_renders(self) -> None:
        self._html()
        self.assertEqual(destination_of(self.client, "saona"), self.PLAIN)

    def test_campaign_rejects_characters_that_break_tracking(self) -> None:
        self.site.viator_campaign = "apto reef!"
        with self.assertRaises(ValidationError):
            self.site.full_clean()


@override_settings(
    ALLOWED_HOSTS=["testserver"],
    WHATSAPP_BUSINESS_NUMBER="573222448409",
    HOST_APARTMENT_LABEL="Reef",
    ANTHROPIC_API_KEY="",
)
class LocationTests(TestCase):
    """One QR per venue: its own page, its own menu, its own attribution."""

    VIATOR = "https://www.viator.com/tours/Bayahibe/Saona/d5021-123P4"

    def setUp(self) -> None:
        self.saona = Service.objects.create(
            slug="saona", name_en="Saona trip", channel=Service.Channel.VIATOR, referral_url=self.VIATOR
        )
        self.diving = Service.objects.create(slug="diving", name_en="Diving")
        self.taxi = Service.objects.create(slug="taxi", name_en="Airport taxi")

        # This slug already exists: migration 0013 creates it from the old
        # APARTMENT_SLUG setting so the printed cards keep working.
        self.apto, _ = Location.objects.update_or_create(
            slug="the-reef-401",
            defaults={"name": "Apto Reef", "kind": Location.Kind.APARTMENT, "active": True},
        )
        self.dive_shop = Location.objects.create(
            name="Scuba Caribe", slug="scuba-caribe", kind=Location.Kind.DIVE_SHOP
        )
        # A dive shop should not advertise a rival dive trip.
        self.dive_shop.services.set([self.saona, self.taxi])

        site = SiteSettings.load()
        site.cta_mode = SiteSettings.CtaMode.REFERRAL
        site.viator_partner_id = "P00012345"
        site.save()

    def test_the_printed_apartment_slug_survived_the_migration(self) -> None:
        # Migration 0013 must create this row; without it every QR card already
        # hanging in the apartment 404s.
        self.assertTrue(Location.objects.filter(slug="the-reef-401").exists())

    def test_each_location_has_its_own_page(self) -> None:
        self.assertEqual(self.client.get("/the-reef-401/").status_code, 200)
        self.assertEqual(self.client.get("/scuba-caribe/").status_code, 200)

    def test_printed_qr_payloads_without_a_trailing_slash_are_served_directly(self) -> None:
        # A 301 here would cost the guest an extra round trip on mobile data.
        self.assertEqual(self.client.get("/the-reef-401").status_code, 200)

    def test_an_unknown_or_inactive_slug_is_a_404(self) -> None:
        self.assertEqual(self.client.get("/no-such-venue/").status_code, 404)
        Location.objects.filter(slug="scuba-caribe").update(active=False)
        self.assertEqual(self.client.get("/scuba-caribe/").status_code, 404)

    def test_a_location_shows_only_its_chosen_services(self) -> None:
        html = self.client.get("/scuba-caribe/").content.decode()
        self.assertIn("Saona trip", html)
        self.assertIn("Airport taxi", html)
        self.assertNotIn("Diving", html)

    def test_no_selection_means_every_active_service(self) -> None:
        html = self.client.get("/the-reef-401/").content.decode()
        for name in ("Saona trip", "Diving", "Airport taxi"):
            self.assertIn(name, html)

    def test_fixed_routes_still_win_over_location_slugs(self) -> None:
        Location.objects.create(name="Impostor", slug="privacy")
        self.assertIn("Privacy Policy", self.client.get("/privacy/").content.decode())

    # ---- attribution -------------------------------------------------------

    def test_every_venue_gets_a_campaign_so_bookings_are_attributable(self) -> None:
        # Revenue share is paid on bookings traced back to a venue, so a venue
        # without its own campaign would be invisible in Viator's reporting.
        dest = destination_of(self.client, "saona", at="scuba-caribe")
        self.assertIn("pid=P00012345", dest)
        self.assertIn("campaign=scuba-caribe", dest)

    def test_an_explicit_campaign_code_overrides_the_slug(self) -> None:
        Location.objects.filter(slug="scuba-caribe").update(campaign_code="dive-partner-a")
        self.assertIn("campaign=dive-partner-a", destination_of(self.client, "saona", at="scuba-caribe"))

    def test_two_venues_never_share_a_campaign(self) -> None:
        # Two venues on one code would mean paying the wrong partner.
        a = destination_of(self.client, "saona", at="scuba-caribe")
        b = destination_of(self.client, "saona", at="the-reef-401")
        self.assertIn("campaign=scuba-caribe", a)
        self.assertIn("campaign=the-reef-401", b)
        self.assertNotEqual(a, b)

    def test_an_explicit_code_overrides_the_slug(self) -> None:
        Location.objects.filter(slug="scuba-caribe").update(campaign_code="dive-shop")
        self.assertIn("campaign=dive-shop", destination_of(self.client, "saona", at="scuba-caribe"))

    def test_whatsapp_message_names_the_venue(self) -> None:
        at_shop = destination_of(self.client, "taxi", at="scuba-caribe")
        self.assertIn(quote("I'm at Scuba Caribe"), at_shop)
        # "Staying at" reads right for an apartment and wrong for a shop.
        at_apto = destination_of(self.client, "taxi", at="the-reef-401")
        self.assertIn(quote("I'm staying at Apto Reef"), at_apto)

    def test_whatsapp_message_follows_the_language(self) -> None:
        self.assertIn(quote("Quisiera info sobre"), destination_of(self.client, "taxi", at="scuba-caribe", lang="es"))
        self.assertIn(quote("Je voudrais"), destination_of(self.client, "taxi", at="scuba-caribe", lang="fr"))

    # ---- counting ----------------------------------------------------------

    def test_a_page_view_counts_as_a_scan_for_that_location(self) -> None:
        self.client.get("/scuba-caribe/")
        event = LocationEvent.objects.get()
        self.assertEqual(event.kind, LocationEvent.Kind.SCAN)
        self.assertEqual(event.location, self.dive_shop)

    def test_a_click_is_counted_against_the_location_and_service(self) -> None:
        destination_of(self.client, "saona", at="scuba-caribe")
        event = LocationEvent.objects.get(kind=LocationEvent.Kind.CLICK)
        self.assertEqual(event.location, self.dive_shop)
        self.assertEqual(event.service, self.saona)
        self.assertEqual(event.channel, "viator")

    def test_a_whatsapp_click_records_the_whatsapp_channel(self) -> None:
        destination_of(self.client, "saona", at="scuba-caribe", ch="wa")
        self.assertEqual(LocationEvent.objects.get(kind=LocationEvent.Kind.CLICK).channel, "whatsapp")

    def test_clicks_without_a_location_are_still_counted(self) -> None:
        destination_of(self.client, "taxi")
        self.assertIsNone(LocationEvent.objects.get(kind=LocationEvent.Kind.CLICK).location)

    def test_events_hold_nothing_that_identifies_a_visitor(self) -> None:
        self.client.get("/scuba-caribe/", HTTP_USER_AGENT="Mozilla/5.0", REMOTE_ADDR="203.0.113.9")
        fields = {f.name for f in LocationEvent._meta.get_fields()}
        self.assertEqual(fields & {"ip", "ip_address", "user_agent", "session_key"}, set())

    def test_the_page_links_through_the_counter_carrying_the_location(self) -> None:
        html = self.client.get("/scuba-caribe/").content.decode()
        self.assertIn("/go/saona/?at=scuba-caribe", html.replace("&amp;", "&"))


class PrivacyPolicyAccuracyTests(TestCase):
    """The policy has to describe what the site actually does."""

    @override_settings(ALLOWED_HOSTS=["testserver"])
    def test_it_discloses_the_scan_and_click_counting(self) -> None:
        html = self.client.get("/privacy/").content.decode()
        self.assertIn("count", html.lower())
        self.assertIn("QR code", html)
        # The old copy claimed no automatic collection at all — now untrue.
        self.assertNotIn("Nothing is collected from you automatically", html)
        # And it must still be honest about what is NOT stored.
        self.assertIn("no IP address", html)

    @override_settings(ALLOWED_HOSTS=["testserver"], WHATSAPP_BUSINESS_NUMBER="+573222448409")
    def test_the_hosts_personal_number_never_reaches_the_page(self) -> None:
        # The WhatsApp line is the host's own; the policy speaks for the
        # service. Checking the raw HTML, not the visible text — a wa.me href
        # would hide the digits from a reader and still hand them to a scraper.
        html = self.client.get("/privacy/").content.decode()
        self.assertNotIn("573222448409", html)
        self.assertNotIn("wa.me", html)

    @override_settings(ALLOWED_HOSTS=["testserver"], PRIVACY_CONTACT_EMAIL="hola@example.com")
    def test_a_configured_email_becomes_the_contact_route(self) -> None:
        html = self.client.get("/privacy/").content.decode()
        self.assertIn("mailto:hola@example.com", html)


class LocationQrTests(TestCase):
    """A printable QR per venue, generated from its landing URL."""

    def setUp(self) -> None:
        self.loc = Location.objects.create(name="Restaurante La Bahía", slug="la-bahia")
        User = get_user_model()
        self.staff = User.objects.create_user("staffer", password="pw", is_staff=True)

    def test_payload_is_the_absolute_landing_url_without_a_trailing_slash(self) -> None:
        # A trailing slash would encode a longer string (denser code) anddiffer from
        # the payload already printed on the apartment's cards.
        request = RequestFactory().get("/admin/")
        self.assertEqual(qr.payload(request, self.loc), "http://testserver/la-bahia")

    def test_svg_renders_and_is_scalable(self) -> None:
        body = qr.svg_bytes("https://bookyourtickets.online/la-bahia")
        self.assertIn(b"<svg", body)
        self.assertIn(b"path", body)  # vector, not an embedded bitmap

    def test_png_renders_with_a_valid_header(self) -> None:
        self.assertTrue(qr.png_bytes("https://bookyourtickets.online/la-bahia").startswith(b"\x89PNG\r\n\x1a\n"))

    def test_quiet_zone_and_error_correction_are_print_safe(self) -> None:
        # Scanners need the 4-module quiet zone; Q survives a scuffed card.
        self.assertGreaterEqual(qr.BORDER, 4)
        self.assertEqual(qr.ERROR_CORRECTION, qrcode.constants.ERROR_CORRECT_Q)

    @override_settings(ALLOWED_HOSTS=["testserver"])
    def test_the_view_serves_both_formats_to_staff(self) -> None:
        self.client.force_login(self.staff)
        svg = self.client.get("/qr/la-bahia.svg")
        png = self.client.get("/qr/la-bahia.png")
        self.assertEqual(svg["Content-Type"], "image/svg+xml")
        self.assertEqual(png["Content-Type"], "image/png")
        self.assertIn("inline", svg["Content-Disposition"])

    @override_settings(ALLOWED_HOSTS=["testserver"])
    def test_download_flag_sets_a_filename(self) -> None:
        self.client.force_login(self.staff)
        resp = self.client.get("/qr/la-bahia.svg?download=1")
        self.assertIn('attachment; filename="qr-la-bahia.svg"', resp["Content-Disposition"])

    @override_settings(ALLOWED_HOSTS=["testserver"])
    def test_it_is_staff_only(self) -> None:
        self.assertEqual(self.client.get("/qr/la-bahia.svg").status_code, 302)  # to admin login

    @override_settings(ALLOWED_HOSTS=["testserver"])
    def test_unknown_venue_is_a_404(self) -> None:
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get("/qr/nope.svg").status_code, 404)

    @override_settings(ALLOWED_HOSTS=["testserver"])
    def test_the_qr_route_is_not_shadowed_by_a_location_slug(self) -> None:
        Location.objects.create(name="Impostor", slug="qr")
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get("/qr/la-bahia.svg")["Content-Type"], "image/svg+xml")


class QrTagTokenTests(TestCase):
    """The token is the part that gets printed, so it has to survive a drawer."""

    def test_tokens_are_minted_unique_and_readable(self) -> None:
        tags = QrTag.mint(40)
        tokens = {tag.token for tag in tags}
        self.assertEqual(len(tokens), 40)
        for token in tokens:
            self.assertEqual(len(token), QrTag.TOKEN_LENGTH)
            # Nothing a human can misread off a printed card.
            self.assertFalse(set(token) & set("01OI"))
            self.assertTrue(token.isupper())

    def test_a_fresh_card_is_unassigned(self) -> None:
        tag = QrTag.mint(1)[0]
        self.assertFalse(tag.is_assigned)
        self.assertIsNone(tag.assigned_at)

    def test_assigning_and_releasing_keeps_the_timestamp_honest(self) -> None:
        tag = QrTag.mint(1)[0]
        tag.location = Location.objects.create(name="La Bahía", slug="la-bahia")
        tag.save()
        self.assertIsNotNone(tag.assigned_at)

        tag.location = None
        tag.save()
        self.assertIsNone(tag.assigned_at)

    def test_the_token_never_changes_once_minted(self) -> None:
        # It is in the ink. A regenerated token would orphan a printed card,
        # which is the exact failure this model exists to avoid.
        tag = QrTag.mint(1)[0]
        original = tag.token
        tag.location = Location.objects.create(name="Reef", slug="reef")
        tag.save()
        tag.refresh_from_db()
        self.assertEqual(tag.token, original)

    def test_deleting_a_venue_leaves_the_card_reusable(self) -> None:
        # The card physically exists; losing the row would lose the token that
        # is printed on it.
        location = Location.objects.create(name="Gone", slug="gone")
        tag = QrTag.mint(1)[0]
        tag.location = location
        tag.save()

        location.delete()
        tag.refresh_from_db()
        self.assertIsNone(tag.location)
        self.assertFalse(tag.is_assigned)


@override_settings(ALLOWED_HOSTS=["testserver"], WHATSAPP_BUSINESS_NUMBER="573222448409")
class QrTagScanTests(TestCase):
    """What a scan of a pre-printed card actually does."""

    def setUp(self) -> None:
        Service.objects.create(slug="saona", name_en="Saona excursion")
        self.location = Location.objects.create(name="Restaurante La Bahía", slug="la-bahia")
        self.tag = QrTag.mint(1)[0]
        User = get_user_model()
        self.staff = User.objects.create_user("staffer", password="pw", is_staff=True)

    def test_an_assigned_card_attributes_to_its_venue(self) -> None:
        # Not the venue's name — that only shows if it has its own branding
        # copy. The ?at= on every link is what carries the attribution the
        # revenue share is paid on, so that is the thing worth asserting.
        self.tag.location = self.location
        self.tag.save()
        html = self.client.get(self.tag.path()).content.decode()
        self.assertIn("at=la-bahia", html.replace("&amp;", "&"))

    def test_an_assigned_card_matches_what_the_slug_url_serves(self) -> None:
        # The whole point of routing through _landing_response: a tag must not
        # become a second, subtly different rendering of the same venue.
        self.tag.location = self.location
        self.tag.save()
        by_tag = self.client.get(self.tag.path()).content.decode()
        by_slug = self.client.get("/la-bahia").content.decode()
        self.assertEqual(by_tag, by_slug)

    def test_an_unassigned_card_shows_the_generic_page_not_an_error(self) -> None:
        # A guest holding a real card in a real venue gets a working menu.
        response = self.client.get(self.tag.path())
        self.assertEqual(response.status_code, 200)
        self.assertIn("Saona excursion", response.content.decode())

    def test_a_scan_is_counted_either_way(self) -> None:
        self.client.get(self.tag.path())
        self.assertEqual(LocationEvent.objects.filter(kind=LocationEvent.Kind.SCAN).count(), 1)
        # Unassigned, so it belongs to no venue and owes no revenue share.
        self.assertIsNone(LocationEvent.objects.get().location)

    def test_a_deactivated_venue_falls_back_rather_than_404ing(self) -> None:
        self.tag.location = self.location
        self.tag.save()
        Location.objects.filter(pk=self.location.pk).update(active=False)
        self.assertEqual(self.client.get(self.tag.path()).status_code, 200)

    def test_the_token_is_case_insensitive(self) -> None:
        # Printed uppercase, but typed by hand into a phone that autocorrects.
        self.assertEqual(self.client.get(f"/q/{self.tag.token.lower()}").status_code, 200)

    def test_an_unknown_token_is_a_404(self) -> None:
        self.assertEqual(self.client.get("/q/ZZZZZZ").status_code, 404)

    def test_the_route_is_not_shadowed_by_a_location_slug(self) -> None:
        Location.objects.create(name="Impostor", slug="q")
        self.assertEqual(self.client.get(self.tag.path()).status_code, 200)

    def test_a_guest_never_sees_the_assign_screen(self) -> None:
        html = self.client.get(self.tag.path()).content.decode()
        self.assertNotIn("Stick this card at", html)


@override_settings(ALLOWED_HOSTS=["testserver"], WHATSAPP_BUSINESS_NUMBER="573222448409")
class QrTagAssignTests(TestCase):
    """Assigning a card by scanning it, standing in the venue."""

    def setUp(self) -> None:
        Service.objects.create(slug="saona", name_en="Saona excursion")
        self.location = Location.objects.create(name="Restaurante La Bahía", slug="la-bahia")
        self.tag = QrTag.mint(1)[0]
        User = get_user_model()
        self.staff = User.objects.create_user("staffer", password="pw", is_staff=True)

    def test_staff_scanning_an_unassigned_card_get_the_assign_screen(self) -> None:
        self.client.force_login(self.staff)
        html = self.client.get(self.tag.path()).content.decode()
        self.assertIn("Stick this card at", html)
        self.assertIn(self.tag.token, html)

    def test_staff_can_still_see_the_guest_view(self) -> None:
        self.client.force_login(self.staff)
        html = self.client.get(f"{self.tag.path()}?preview=1").content.decode()
        self.assertNotIn("Stick this card at", html)
        self.assertIn("Saona excursion", html)

    def test_posting_a_location_assigns_the_card(self) -> None:
        self.client.force_login(self.staff)
        self.client.post(f"/q/{self.tag.token}/assign/", {"location": self.location.pk})
        self.tag.refresh_from_db()
        self.assertEqual(self.tag.location, self.location)

    def test_an_assigned_card_can_be_repointed_without_reprinting(self) -> None:
        other = Location.objects.create(name="The Reef", slug="the-reef")
        self.tag.location = self.location
        self.tag.save()

        self.client.force_login(self.staff)
        self.client.post(f"/q/{self.tag.token}/assign/", {"location": other.pk})
        self.tag.refresh_from_db()
        self.assertEqual(self.tag.location, other)
        # The same physical card now attributes to the new venue.
        html = self.client.get(self.tag.path()).content.decode().replace("&amp;", "&")
        self.assertIn("at=the-reef", html)
        self.assertNotIn("at=la-bahia", html)

    def test_posting_a_blank_releases_the_card(self) -> None:
        self.tag.location = self.location
        self.tag.save()
        self.client.force_login(self.staff)
        self.client.post(f"/q/{self.tag.token}/assign/", {"location": ""})
        self.tag.refresh_from_db()
        self.assertIsNone(self.tag.location)

    def test_assigning_is_staff_only(self) -> None:
        response = self.client.post(f"/q/{self.tag.token}/assign/", {"location": self.location.pk})
        self.assertEqual(response.status_code, 302)  # to the admin login
        self.tag.refresh_from_db()
        self.assertIsNone(self.tag.location)


@override_settings(ALLOWED_HOSTS=["testserver"])
class QrTagArtworkTests(TestCase):
    """One card's code on its own, for pasting into a card template."""

    def setUp(self) -> None:
        self.tag = QrTag.mint(1)[0]
        User = get_user_model()
        self.staff = User.objects.create_user("staffer", password="pw", is_staff=True)
        self.client.force_login(self.staff)

    def test_both_formats_render(self) -> None:
        svg = self.client.get(f"/qr/tag/{self.tag.token}.svg")
        png = self.client.get(f"/qr/tag/{self.tag.token}.png")
        self.assertEqual(svg["Content-Type"], "image/svg+xml")
        self.assertEqual(png["Content-Type"], "image/png")
        self.assertIn(b"<svg", svg.content)
        self.assertIn(b"path", svg.content)  # vector, so it scales in the template

    def test_it_encodes_the_same_url_the_printed_card_does(self) -> None:
        # Artwork that disagrees with the batch PDF would be the worst kind of
        # bug here: both scan, one goes to the wrong place.
        with patch("concierge.qr.svg_bytes", return_value=b"<svg/>") as render:
            self.client.get(f"/qr/tag/{self.tag.token}.svg")
        self.assertEqual(render.call_args[0][0], f"http://testserver/q/{self.tag.token}")

    def test_download_flag_names_the_file_after_the_token(self) -> None:
        response = self.client.get(f"/qr/tag/{self.tag.token}.svg?download=1")
        self.assertIn(f'attachment; filename="qr-{self.tag.token}.svg"', response["Content-Disposition"])

    def test_the_token_is_case_insensitive(self) -> None:
        self.assertEqual(self.client.get(f"/qr/tag/{self.tag.token.lower()}.svg").status_code, 200)

    def test_it_is_staff_only(self) -> None:
        self.client.logout()
        self.assertEqual(self.client.get(f"/qr/tag/{self.tag.token}.svg").status_code, 302)

    def test_an_unknown_token_is_a_404(self) -> None:
        self.assertEqual(self.client.get("/qr/tag/ZZZZZZ.svg").status_code, 404)

    def test_it_does_not_shadow_the_location_route(self) -> None:
        Location.objects.create(name="Tag", slug="tag")
        self.assertEqual(self.client.get("/qr/tag.svg")["Content-Type"], "image/svg+xml")


class QrBatchPdfTests(TestCase):
    """The printable sheet."""

    def setUp(self) -> None:
        self.batch = QrBatch.objects.create(label="Bayahibe, August")
        QrTag.mint(3, batch=self.batch)
        User = get_user_model()
        self.staff = User.objects.create_user("staffer", password="pw", is_staff=True)

    @override_settings(ALLOWED_HOSTS=["testserver"])
    def test_it_renders_a_pdf_for_staff(self) -> None:
        self.client.force_login(self.staff)
        response = self.client.get(f"/qr-batch/{self.batch.pk}.pdf")
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF-"))
        self.assertIn(f"qr-batch-{self.batch.pk}.pdf", response["Content-Disposition"])

    @override_settings(ALLOWED_HOSTS=["testserver"])
    def test_it_is_staff_only(self) -> None:
        self.assertEqual(self.client.get(f"/qr-batch/{self.batch.pk}.pdf").status_code, 302)

    def test_an_empty_batch_still_produces_a_valid_pdf(self) -> None:
        # A zero-byte response reads to the browser as a corrupt download.
        body = qr_pdf.batch_pdf_bytes([], title="empty")
        self.assertTrue(body.startswith(b"%PDF-"))

    def test_every_card_encodes_its_own_absolute_url(self) -> None:
        # A card printed with the wrong host is landfill, so the URL has to
        # come from the request rather than from a constant.
        self.client.force_login(self.staff)
        with patch("concierge.qr_pdf.batch_pdf_bytes", return_value=b"%PDF-fake") as render:
            self.client.get(f"/qr-batch/{self.batch.pk}.pdf")
        cards = render.call_args[0][0]
        tokens = {tag.token for tag in self.batch.tags.all()}
        self.assertEqual({token for token, _ in cards}, tokens)
        for token, url in cards:
            self.assertEqual(url, f"http://testserver/q/{token}")

    def test_print_settings_stay_scannable(self) -> None:
        # Same recovery level and quiet zone as the per-venue codes; a card
        # gets handled, taped and rained on.
        self.assertEqual(qr_pdf.BAR_LEVEL, "Q")
        self.assertGreaterEqual(qr_pdf.BAR_BORDER, 4)

    def test_the_pdf_encoder_agrees_with_the_svg_one(self) -> None:
        """The sheet is drawn by reportlab, not by `qrcode` — prove they agree.

        Two libraries encoding the same URL is the risk this feature runs: a
        card that renders beautifully and scans to the wrong place is only
        discovered after the print run. The two differ in which mask pattern
        they pick (both valid), so compare against every mask rather than the
        default one.
        """
        from reportlab.graphics.barcode.qr import QrCodeWidget

        url = "https://bookyourtickets.online/q/K7M2P0"
        widget = QrCodeWidget(url, barLevel=qr_pdf.BAR_LEVEL, barBorder=qr_pdf.BAR_BORDER)
        widget.qr.make()
        size = widget.qr.getModuleCount()
        theirs = [[bool(widget.qr.isDark(r, c)) for c in range(size)] for r in range(size)]

        border = qr.BORDER
        for mask in range(8):
            code = qrcode.QRCode(
                error_correction=qr.ERROR_CORRECTION, border=border, mask_pattern=mask
            )
            code.add_data(url)
            code.make(fit=True)
            matrix = code.get_matrix()
            ours = [[bool(cell) for cell in row[border:-border]] for row in matrix[border:-border]]
            if ours == theirs:
                return
        self.fail("reportlab's QR does not match the qrcode library's under any mask pattern")


# The admin templates load hashed static files, and WhiteNoise's manifest
# storage refuses to serve anything collectstatic has not seen. Rendering an
# admin page in tests is new here, so swap in the plain storage rather than
# making the suite depend on a build step.
@override_settings(
    ALLOWED_HOSTS=["testserver"],
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
)
class QrAdminTests(TestCase):
    """The desk flow: make a batch, print it, assign the cards."""

    def setUp(self) -> None:
        User = get_user_model()
        self.admin = User.objects.create_superuser("boss", "boss@example.com", "pw")
        self.client.force_login(self.admin)

    def test_creating_a_batch_mints_that_many_cards(self) -> None:
        self.client.post(
            "/admin/concierge/qrbatch/add/",
            {"label": "Bayahibe, August", "notes": "", "card_count": 5},
        )
        batch = QrBatch.objects.get(label="Bayahibe, August")
        self.assertEqual(batch.tags.count(), 5)
        self.assertEqual(batch.tags.filter(location__isnull=True).count(), 5)

    def test_a_batch_can_be_topped_up_without_losing_its_cards(self) -> None:
        batch = QrBatch.objects.create(label="Run one")
        QrTag.mint(2, batch=batch)
        original = set(batch.tags.values_list("token", flat=True))

        self.client.post(
            f"/admin/concierge/qrbatch/{batch.pk}/change/",
            {"label": "Run one", "notes": "", "card_count": 3},
        )
        self.assertEqual(batch.tags.count(), 5)
        self.assertTrue(original <= set(batch.tags.values_list("token", flat=True)))

    def test_the_changelists_render(self) -> None:
        QrTag.mint(2, batch=QrBatch.objects.create(label="Run"))
        self.assertEqual(self.client.get("/admin/concierge/qrbatch/").status_code, 200)
        self.assertEqual(self.client.get("/admin/concierge/qrtag/").status_code, 200)

    def test_unassigned_cards_can_be_filtered(self) -> None:
        batch = QrBatch.objects.create(label="Run")
        tags = QrTag.mint(2, batch=batch)
        tags[0].location = Location.objects.create(name="Bahía", slug="bahia")
        tags[0].save()

        html = self.client.get("/admin/concierge/qrtag/?assigned=no").content.decode()
        self.assertIn(tags[1].token, html)
        self.assertNotIn(tags[0].token, html)

    def test_a_token_can_be_looked_up_in_lower_case(self) -> None:
        # You are reading it off a card and typing it into a search box.
        tag = QrTag.mint(1)[0]
        html = self.client.get(f"/admin/concierge/qrtag/?q={tag.token.lower()}").content.decode()
        self.assertIn(tag.token, html)

    def test_cards_cannot_be_added_outside_a_batch(self) -> None:
        # Otherwise a card exists with no print sheet it belongs to.
        self.assertEqual(self.client.get("/admin/concierge/qrtag/add/").status_code, 403)

    def test_the_index_is_grouped_by_task(self) -> None:
        response = self.client.get("/admin/")
        sections = [app["name"] for app in response.context["app_list"]]
        self.assertEqual(
            sections,
            ["Guest-facing", "QR cards", "Bookings & money", "Records", "Settings"],
        )

    def test_every_registered_model_still_appears(self) -> None:
        # The grouping must never hide a model by forgetting to list it.
        response = self.client.get("/admin/")
        shown = {
            model["object_name"]
            for app in response.context["app_list"]
            for model in app["models"]
        }
        registered = {model._meta.object_name for model in admin.site._registry}
        self.assertEqual(shown, registered)

    def test_an_unmapped_model_falls_through_to_other(self) -> None:
        from concierge.admin_site import SECTIONS

        mapped = {name for _, names in SECTIONS for name in names}
        with patch("concierge.admin_site.SECTIONS", (("Guest-facing", ("Location",)),)):
            response = self.client.get("/admin/")
        sections = [app["name"] for app in response.context["app_list"]]
        self.assertEqual(sections, ["Guest-facing", "Other"])
        other = next(a for a in response.context["app_list"] if a["name"] == "Other")
        self.assertIn("QrTag", {m["object_name"] for m in other["models"]})
        # The real map still covers everything, so "Other" never renders in practice.
        self.assertTrue({"QrTag", "Location", "SiteSettings"} <= mapped)

    def test_the_per_app_page_is_left_alone(self) -> None:
        # Django builds it with the same method; regrouping there would be wrong.
        self.assertEqual(self.client.get("/admin/concierge/").status_code, 200)


@override_settings(ALLOWED_HOSTS=["testserver"], WHATSAPP_BUSINESS_NUMBER="573222448409")
class LocationBrandingTests(TestCase):
    """A location is a business, so it carries its own page copy."""

    def setUp(self) -> None:
        Service.objects.create(slug="taxi", name_en="Airport taxi")
        self.site = SiteSettings.load()
        self.site.tab_title = "Default tab"
        self.site.headline_en = "Default headline"
        self.site.tagline_en = "Default tagline"
        self.site.footer_text = "Default footer"
        self.site.save()

    def test_a_venue_overrides_the_site_copy(self) -> None:
        Location.objects.create(
            name="Restaurante La Bahía", slug="la-bahia",
            tab_title="La Bahía · Bayahibe",
            headline_en="Welcome to La Bahía",
            tagline_en="Ask us about anything nearby.",
            footer_text="Restaurante La Bahía",
        )
        html = self.client.get("/la-bahia/").content.decode()
        self.assertIn("<title>La Bahía · Bayahibe</title>", html)
        self.assertIn("Welcome to La Bahía", html)
        self.assertIn("Ask us about anything nearby.", html)
        self.assertNotIn("Default headline", html)

    def test_blank_fields_fall_back_to_the_site_default(self) -> None:
        # A venue added in a hurry still renders a complete page.
        Location.objects.create(name="Scuba Caribe", slug="scuba-caribe", headline_en="Dive with us")
        html = self.client.get("/scuba-caribe/").content.decode()
        self.assertIn("Dive with us", html)          # its own
        self.assertIn("<title>Default tab</title>", html)  # inherited
        self.assertIn("Default footer", html)

    def test_the_bare_domain_uses_the_site_defaults(self) -> None:
        html = self.client.get("/").content.decode()
        self.assertIn("<title>Default tab</title>", html)
        self.assertIn("Default headline", html)

    def test_two_venues_render_different_identities(self) -> None:
        Location.objects.create(name="A", slug="venue-a", headline_en="I am A")
        Location.objects.create(name="B", slug="venue-b", headline_en="I am B")
        self.assertIn("I am A", self.client.get("/venue-a/").content.decode())
        self.assertIn("I am B", self.client.get("/venue-b/").content.decode())

    def test_the_apartment_kept_its_original_copy_through_the_move(self) -> None:
        # Migration 0015 stamps the old site-wide copy onto the apartment so its
        # page does not silently change when the defaults later do.
        apto = Location.objects.filter(slug="the-reef-401").first()
        self.assertIsNotNone(apto)
        self.assertTrue(apto.headline_en, "the apartment should carry its own headline")


class CommissionTests(TestCase):
    """Two sides of one event: what you collect, and what you owe the venue."""

    def setUp(self) -> None:
        self.venue = Location.objects.create(
            name="Restaurante La Bahía", slug="la-bahia", commission_share_pct=Decimal("20")
        )
        self.service = Service.objects.create(slug="saona", name_en="Saona")

    def _commission(self, **kw):
        return Commission.objects.create(
            **{
                "location": self.venue,
                "service": self.service,
                "channel": Service.Channel.VIATOR,
                "gross_usd": Decimal("50.00"),
                **kw,
            }
        )

    def test_the_venue_share_is_taken_from_the_location(self) -> None:
        c = self._commission()
        self.assertEqual(c.venue_share_pct, Decimal("20"))
        self.assertEqual(c.venue_share_usd, Decimal("10.00"))
        self.assertEqual(c.net_usd, Decimal("40.00"))
        self.assertEqual(c.payout_status, Commission.Payout.OWED)

    def test_the_share_is_a_snapshot_not_a_live_lookup(self) -> None:
        # Renegotiating a venue's cut must not rewrite what is already owed.
        c = self._commission()
        Location.objects.filter(pk=self.venue.pk).update(commission_share_pct=Decimal("50"))
        c.refresh_from_db()
        self.assertEqual(c.venue_share_usd, Decimal("10.00"))

    def test_rounding_is_to_the_cent(self) -> None:
        c = self._commission(gross_usd=Decimal("33.33"), venue_share_pct=Decimal("33.33"))
        self.assertEqual(c.venue_share_usd, Decimal("11.11"))

    def test_no_share_means_nothing_to_pay(self) -> None:
        free = Location.objects.create(name="Own apartment", slug="own", commission_share_pct=0)
        c = self._commission(location=free)
        self.assertEqual(c.venue_share_usd, Decimal("0.00"))
        self.assertEqual(c.payout_status, Commission.Payout.NONE)
        self.assertEqual(c.net_usd, c.gross_usd)

    def test_editing_the_percentage_recalculates_the_amount(self) -> None:
        c = self._commission()
        c.venue_share_pct = Decimal("10")
        c.save()
        self.assertEqual(c.venue_share_usd, Decimal("5.00"))

    def test_a_commission_can_have_no_venue(self) -> None:
        c = self._commission(location=None)
        self.assertEqual(c.venue_share_usd, Decimal("0.00"))
        self.assertEqual(c.payout_status, Commission.Payout.NONE)


@override_settings(WHATSAPP_DRY_RUN=True, ANTHROPIC_API_KEY="")
class WhatsAppCommissionTests(TestCase):
    """WhatsApp is the channel nobody reports for you — it must be claimable."""

    def setUp(self) -> None:
        self.provider = Provider.objects.create(name="María (Saona)", phone="+18091111111")
        self.service = Service.objects.create(
            slug="saona", name_en="Saona Island excursion", name_es="Excursión Isla Saona",
            keywords="saona", default_provider=self.provider, expected_commission_usd=Decimal("15.00"),
        )
        self.venue = Location.objects.create(
            name="Restaurante La Bahía", slug="la-bahia", commission_share_pct=Decimal("25")
        )

    def test_the_ticket_records_which_venue_sent_the_guest(self) -> None:
        # The QR pre-fills "I'm at <venue>", so the name arrives in the message.
        outcome = handle_inbound(
            from_phone="+4915112345678",
            body="Hi! I'm at Restaurante La Bahía. I'd like info about Saona.",
        )
        self.assertEqual(outcome.ticket.location, self.venue)

    def test_a_guest_typing_their_own_message_leaves_the_venue_unknown(self) -> None:
        outcome = handle_inbound(from_phone="+4915112345678", body="hola quiero ir a saona")
        self.assertIsNone(outcome.ticket.location)

    def test_the_longest_matching_venue_name_wins(self) -> None:
        Location.objects.create(name="Bahía", slug="bahia")
        self.assertEqual(
            detect_location("I'm at Restaurante La Bahía today"), self.venue
        )

    def test_recording_a_claim_from_a_ticket_carries_venue_and_provider(self) -> None:
        from django.contrib.admin.sites import site as admin_site

        outcome = handle_inbound(
            from_phone="+4915112345678",
            body="Hi! I'm at Restaurante La Bahía. I'd like info about Saona.",
        )
        model_admin = admin_site._registry[Ticket]
        request = RequestFactory().post("/admin/")
        with patch.object(type(model_admin), "message_user"):
            model_admin.record_commission(request, Ticket.objects.filter(pk=outcome.ticket.pk))

        c = Commission.objects.get()
        self.assertEqual(c.channel, Service.Channel.WHATSAPP)
        self.assertEqual(c.provider, self.provider)       # who to claim from
        self.assertEqual(c.location, self.venue)          # who to pay
        self.assertEqual(c.gross_usd, Decimal("15.00"))
        self.assertEqual(c.venue_share_usd, Decimal("3.75"))
        self.assertEqual(c.reference, outcome.ticket.short_code)
        self.assertEqual(c.status, Commission.Status.PENDING)

    def test_recording_twice_does_not_double_count(self) -> None:
        from django.contrib.admin.sites import site as admin_site

        outcome = handle_inbound(from_phone="+4915112345678", body="Saona please")
        model_admin = admin_site._registry[Ticket]
        request = RequestFactory().post("/admin/")
        qs = Ticket.objects.filter(pk=outcome.ticket.pk)
        with patch.object(type(model_admin), "message_user"):
            model_admin.record_commission(request, qs)
            model_admin.record_commission(request, qs)
        self.assertEqual(Commission.objects.count(), 1)


PLAIN_STATIC = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}


@override_settings(STORAGES=PLAIN_STATIC)
class CommissionSummaryTests(TestCase):
    """The admin has to answer: what do I collect, and what do I owe?

    Rendering the real admin page rather than calling the aggregate directly:
    the totals are only useful if they survive the template.
    """

    def setUp(self) -> None:
        self.venue = Location.objects.create(
            name="La Bahía", slug="la-bahia", commission_share_pct=Decimal("20")
        )
        User = get_user_model()
        self.staff = User.objects.create_superuser("boss", "b@example.com", "pw")

    def _c(self, gross, status=Commission.Status.PENDING, payout=None):
        c = Commission.objects.create(
            location=self.venue, channel=Service.Channel.VIATOR,
            gross_usd=Decimal(gross), status=status,
        )
        if payout:
            Commission.objects.filter(pk=c.pk).update(payout_status=payout)
        return c

    @override_settings(ALLOWED_HOSTS=["testserver"])
    def test_the_totals_answer_both_questions(self) -> None:
        self._c("100")                                                  # to collect
        self._c("50", status=Commission.Status.CLAIMED)                 # to collect
        self._c("40", status=Commission.Status.RECEIVED)                # received
        self._c("10", status=Commission.Status.WRITTEN_OFF)             # neither

        self.client.force_login(self.staff)
        summary = self.client.get("/admin/concierge/commission/").context["summary"]
        self.assertEqual(summary["to_collect"], Decimal("150.00"))
        self.assertEqual(summary["to_collect_count"], 2)
        self.assertEqual(summary["received"], Decimal("40.00"))
        self.assertEqual(summary["owed_to_venues"], Decimal("40.00"))   # 20% of 200
        self.assertEqual(summary["net_kept"], Decimal("32.00"))         # 40 - 20%

    @override_settings(ALLOWED_HOSTS=["testserver"])
    def test_totals_follow_the_filters(self) -> None:
        other = Location.objects.create(name="Other", slug="other", commission_share_pct=Decimal("50"))
        self._c("100")
        Commission.objects.create(location=other, channel=Service.Channel.VIATOR, gross_usd=Decimal("80"))

        self.client.force_login(self.staff)
        url = f"/admin/concierge/commission/?location__id__exact={self.venue.pk}"
        summary = self.client.get(url).context["summary"]
        self.assertEqual(summary["to_collect"], Decimal("100.00"))
        self.assertEqual(summary["owed_to_venues"], Decimal("20.00"))


class QrDependencyTests(TestCase):
    """A missing optional dependency must not take the whole site down."""

    def test_the_module_imports_without_the_library(self) -> None:
        # views.py imports this module, so an import-time dependency would stop
        # Django booting at all — the guest-facing site down over an admin tool.
        with patch.dict("sys.modules", {"qrcode": None, "qrcode.image.svg": None}):
            importlib.reload(qr)
            self.assertEqual(qr.BORDER, 4)

    def test_the_hardcoded_level_still_matches_the_library(self) -> None:
        self.assertEqual(qr.ERROR_CORRECTION, qrcode.constants.ERROR_CORRECT_Q)

    def test_generating_without_the_library_raises_an_actionable_error(self) -> None:
        with patch("concierge.qr._load", side_effect=qr.QrUnavailable("not installed: pip install")):
            with self.assertRaises(qr.QrUnavailable) as ctx:
                qr.png_bytes("https://example.com/x")
        self.assertIn("pip install", str(ctx.exception))

    @override_settings(ALLOWED_HOSTS=["testserver"])
    def test_the_view_explains_itself_instead_of_500ing(self) -> None:
        Location.objects.create(name="La Bahía", slug="la-bahia")
        User = get_user_model()
        staff = User.objects.create_user("s2", password="pw", is_staff=True)
        self.client.force_login(staff)
        with patch("concierge.qr._load", side_effect=qr.QrUnavailable("Run: pip install -r requirements.txt")):
            resp = self.client.get("/qr/la-bahia.png")
        self.assertEqual(resp.status_code, 503)
        self.assertIn(b"pip install", resp.content)

    @override_settings(ALLOWED_HOSTS=["testserver"])
    def test_the_landing_page_is_unaffected(self) -> None:
        Service.objects.create(slug="taxi", name_en="Taxi")
        with patch("concierge.qr._load", side_effect=qr.QrUnavailable("nope")):
            self.assertEqual(self.client.get("/").status_code, 200)


@override_settings(ALLOWED_HOSTS=["testserver"], BUSINESS_NAME="Joaquin")
class PrivacyPolicyAnonymityTests(TestCase):
    """The policy speaks for the service, not for a named individual."""

    def test_no_personal_name_appears(self) -> None:
        html = self.client.get("/privacy/").content.decode()
        self.assertNotIn("Joaquin", html)
        self.assertNotIn(settings.BUSINESS_NAME, html)

    def test_it_still_says_who_to_contact(self) -> None:
        html = self.client.get("/privacy/").content.decode()
        self.assertIn("For anything about this policy", html)
        # A policy with no contact route is not a usable policy.
        self.assertTrue("wa.me" in html or "mailto:" in html or "us directly" in html)

    def test_it_says_what_the_provider_sees(self) -> None:
        html = self.client.get("/privacy/").content.decode()
        text = " ".join(html.split())
        self.assertIn("open a WhatsApp chat directly with the provider", text)
        self.assertIn("they see your phone number", text)


class ViatorPathIsPreservedTests(TestCase):
    """The path, locale segment included, must reach Viator untouched.

    Stripping a leading /es-PE/ shipped briefly and broke every link: Viator
    re-applied the visitor's locale and the English slug no longer resolved
    under it, so product pages fell back to a destination listing.
    """

    PID = "P00313645"
    LOCALISED = "https://www.viator.com/es-PE/tours/La-Romana/Saona-Island-Excursion/d4176-17571P10"

    def test_the_locale_segment_survives(self) -> None:
        out = viator_url(self.LOCALISED, pid=self.PID)
        self.assertIn("/es-PE/tours/La-Romana/Saona-Island-Excursion/d4176-17571P10", out)

    def test_the_product_slug_and_code_survive(self) -> None:
        out = viator_url(self.LOCALISED, pid=self.PID)
        self.assertIn("Saona-Island-Excursion", out)
        self.assertIn("d4176-17571P10", out)

    def test_only_the_query_string_is_added_to(self) -> None:
        out = viator_url(self.LOCALISED, pid=self.PID, campaign="la-bahia")
        self.assertEqual(out.split("?")[0], self.LOCALISED)
        self.assertIn(f"pid={self.PID}", out)
        self.assertIn("campaign=la-bahia", out)

    def test_a_url_with_no_locale_is_equally_untouched(self) -> None:
        plain = "https://www.viator.com/tours/La-Romana/Saona/d4176-17571P10"
        self.assertEqual(viator_url(plain, pid=self.PID).split("?")[0], plain)


class BlockedPreviewTests(TestCase):
    """Some sites refuse server-side fetches; say so plainly."""

    URL = "https://www.viator.com/tours/La-Romana/ATV/d4176-238420P3"

    def _fetch_with_status(self, status):
        with patch("concierge.referral_preview.requests.get") as get:
            get.return_value = Mock(status_code=status, text="<html>challenge</html>")
            with self.assertRaises(PreviewError) as ctx:
                fetch_preview(self.URL)
        return str(ctx.exception)

    def test_bot_protection_gets_an_actionable_message(self) -> None:
        for status in (401, 403, 429):
            message = self._fetch_with_status(status)
            self.assertIn("blocks automated fetches", message)
            self.assertIn("by hand", message)
            self.assertIn("viator.com", message)

    def test_other_failures_keep_the_plain_status(self) -> None:
        self.assertIn("HTTP 500", self._fetch_with_status(500))


class ServiceAdminFormTests(TestCase):
    """The form should only offer the fields the chosen channel actually uses."""

    def setUp(self) -> None:
        from django.contrib.admin.sites import site as admin_site

        self.model_admin = admin_site._registry[Service]

    def _fields(self):
        return {f for _, opts in self.model_admin.fieldsets for f in opts["fields"]}

    def test_every_editable_field_is_reachable(self) -> None:
        # fieldsets are a whitelist: a field missing here is invisible in the
        # admin with no error anywhere.
        editable = {
            f.name for f in Service._meta.get_fields()
            if getattr(f, "editable", False) and not f.auto_created and f.name != "id"
        }
        self.assertEqual(editable - self._fields(), set())

    def test_channel_specific_groups_are_marked_for_the_form_script(self) -> None:
        classes = {c for _, opts in self.model_admin.fieldsets for c in opts.get("classes", ())}
        self.assertIn("referral-only", classes)
        self.assertIn("whatsapp-only", classes)

    def test_the_referral_url_sits_in_the_referral_group(self) -> None:
        for name, opts in self.model_admin.fieldsets:
            if "referral_url" in opts["fields"]:
                self.assertIn("referral-only", opts.get("classes", ()))
                break
        else:
            self.fail("referral_url is not in any fieldset")

    def test_provider_routing_sits_in_the_whatsapp_group(self) -> None:
        for name, opts in self.model_admin.fieldsets:
            if "default_provider" in opts["fields"]:
                self.assertIn("whatsapp-only", opts.get("classes", ()))
                break
        else:
            self.fail("default_provider is not in any fieldset")

    def test_the_toggle_script_is_loaded(self) -> None:
        self.assertIn("concierge/admin/service_form.js", list(self.model_admin.media._js))


# --- damage deposits ------------------------------------------------------


def _authorization(**overrides):
    """A paypal.Authorization as the client would return it after a hold."""
    from concierge import paypal as paypal_module

    defaults = dict(
        id="AUTH-123",
        status="CREATED",
        amount=Decimal("300.00"),
        currency="USD",
        expires_at=timezone.now() + datetime.timedelta(days=29),
        raw={},
    )
    defaults.update(overrides)
    return paypal_module.Authorization(**defaults)


@override_settings(PAYPAL_CLIENT_ID="test-client", PAYPAL_CLIENT_SECRET="test-secret")
class DepositPageTests(TestCase):
    """What the guest sees when they open the link from the Booking.com thread."""

    def setUp(self) -> None:
        site = SiteSettings.load()
        site.deposit_amount = Decimal("300.00")
        site.deposit_terms_en = "Refundable deposit against damage."
        site.save()
        self.deposit = DamageDeposit.objects.create(
            guest_name="Lena Hoffmann",
            booking_reference="4821993077",
            amount=Decimal("300.00"),
            currency="USD",
        )

    def test_the_page_shows_the_guest_their_own_booking(self) -> None:
        html = self.client.get(self.deposit.path()).content.decode()
        self.assertIn("Lena Hoffmann", html)
        self.assertIn("4821993077", html)
        self.assertIn("300.00", html)

    def test_it_says_the_card_is_not_charged(self) -> None:
        html = self.client.get(self.deposit.path()).content.decode()
        self.assertIn("held, not charged", html)
        self.assertIn("Refundable deposit against damage.", html)

    def test_an_unknown_token_is_a_404(self) -> None:
        self.assertEqual(self.client.get("/deposit/nonsense/").status_code, 404)

    def test_the_page_is_not_indexable(self) -> None:
        # It carries the guest's name and booking reference.
        html = self.client.get(self.deposit.path()).content.decode()
        self.assertIn('name="robots" content="noindex, nofollow"', html)

    def test_sandbox_credentials_are_announced_on_the_page(self) -> None:
        html = self.client.get(self.deposit.path()).content.decode()
        self.assertIn("TEST MODE", html)

    @override_settings(PAYPAL_ENV="live")
    def test_live_credentials_show_no_test_banner(self) -> None:
        html = self.client.get(self.deposit.path()).content.decode()
        self.assertNotIn("TEST MODE", html)

    @override_settings(PAYPAL_CLIENT_ID="", PAYPAL_CLIENT_SECRET="")
    def test_without_credentials_the_guest_is_not_shown_a_dead_button(self) -> None:
        html = self.client.get(self.deposit.path()).content.decode()
        self.assertNotIn("paypal.com/sdk/js", html)
        self.assertIn("not ready yet", html)

    def test_a_held_deposit_tells_the_guest_it_is_done(self) -> None:
        self.deposit.status = DamageDeposit.Status.HELD
        self.deposit.save()
        html = self.client.get(self.deposit.path()).content.decode()
        self.assertIn("your deposit is held", html.lower())
        self.assertNotIn("paypal.com/sdk/js", html)

    def test_spanish_is_served_when_asked_for(self) -> None:
        html = self.client.get(f"{self.deposit.path()}?lang=es").content.decode()
        self.assertIn("reservado, no cobrado", html)


@override_settings(PAYPAL_CLIENT_ID="test-client", PAYPAL_CLIENT_SECRET="test-secret")
class DepositHoldTests(TestCase):
    """Placing the hold — the two JSON endpoints PayPal's button calls."""

    def setUp(self) -> None:
        self.deposit = DamageDeposit.objects.create(
            guest_name="Lena Hoffmann", amount=Decimal("300.00"), currency="USD",
        )

    def test_creating_an_order_stores_the_id(self) -> None:
        with patch("concierge.paypal.create_order", return_value={"id": "ORDER-9"}) as create:
            response = self.client.post(f"{self.deposit.path()}order/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id"], "ORDER-9")
        self.deposit.refresh_from_db()
        self.assertEqual(self.deposit.paypal_order_id, "ORDER-9")
        # Still nothing held — creating an order reserves no money.
        self.assertEqual(self.deposit.status, DamageDeposit.Status.DRAFT)
        self.assertEqual(create.call_args.kwargs["amount"], Decimal("300.00"))

    def test_authorizing_places_the_hold(self) -> None:
        self.deposit.paypal_order_id = "ORDER-9"
        self.deposit.save()
        with patch("concierge.paypal.authorize_order", return_value=_authorization()):
            response = self.client.post(f"{self.deposit.path()}authorize/")
        self.assertEqual(response.status_code, 200)
        self.deposit.refresh_from_db()
        self.assertEqual(self.deposit.status, DamageDeposit.Status.HELD)
        self.assertEqual(self.deposit.paypal_authorization_id, "AUTH-123")
        self.assertIsNotNone(self.deposit.expires_at)
        self.assertIsNotNone(self.deposit.authorized_at)

    def test_the_order_id_comes_from_the_database_not_the_request(self) -> None:
        """A forged body must not attach someone else's payment to this deposit."""
        self.deposit.paypal_order_id = "ORDER-MINE"
        self.deposit.save()
        with patch("concierge.paypal.authorize_order", return_value=_authorization()) as authorize:
            self.client.post(
                f"{self.deposit.path()}authorize/",
                data=json.dumps({"orderID": "ORDER-SOMEONE-ELSES"}),
                content_type="application/json",
            )
        authorize.assert_called_once_with("ORDER-MINE")

    def test_a_double_tap_does_not_place_a_second_hold(self) -> None:
        self.deposit.paypal_order_id = "ORDER-9"
        self.deposit.save()
        with patch("concierge.paypal.authorize_order", return_value=_authorization()) as authorize:
            self.client.post(f"{self.deposit.path()}authorize/")
            response = self.client.post(f"{self.deposit.path()}authorize/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(authorize.call_count, 1)

    def test_a_settled_deposit_cannot_be_held_again(self) -> None:
        self.deposit.status = DamageDeposit.Status.RELEASED
        self.deposit.save()
        response = self.client.post(f"{self.deposit.path()}order/")
        self.assertEqual(response.status_code, 409)

    def test_a_paypal_failure_is_recorded_and_not_leaked_to_the_guest(self) -> None:
        from concierge.paypal import PayPalError

        error = PayPalError("INSTRUMENT_DECLINED: card refused", debug_id="d-42")
        with patch("concierge.paypal.create_order", side_effect=error):
            response = self.client.post(f"{self.deposit.path()}order/")

        self.assertEqual(response.status_code, 502)
        # The guest is told to retry; PayPal's wording is not repeated to them.
        self.assertNotIn("INSTRUMENT_DECLINED", response.json()["error"])
        self.deposit.refresh_from_db()
        self.assertEqual(self.deposit.status, DamageDeposit.Status.FAILED)
        # The host keeps the detail, including the id PayPal support asks for.
        self.assertIn("INSTRUMENT_DECLINED", self.deposit.last_error)
        self.assertIn("d-42", self.deposit.last_error)

    def test_a_failed_attempt_can_be_retried(self) -> None:
        self.deposit.status = DamageDeposit.Status.FAILED
        self.deposit.save()
        with patch("concierge.paypal.create_order", return_value={"id": "ORDER-2"}):
            response = self.client.post(f"{self.deposit.path()}order/")
        self.assertEqual(response.status_code, 200)

    def test_a_zero_amount_deposit_is_refused(self) -> None:
        self.deposit.amount = Decimal("0")
        self.deposit.save()
        response = self.client.post(f"{self.deposit.path()}order/")
        self.assertEqual(response.status_code, 400)


def _capture(status="COMPLETED"):
    from concierge.paypal import Capture

    return Capture(id="CAP-77", status=status, amount=Decimal("480.00"), currency="USD")


@override_settings(PAYPAL_CLIENT_ID="test-client", PAYPAL_CLIENT_SECRET="test-secret")
class BookingPaymentTests(TestCase):
    """A link that charges the booking — alone, or before the deposit."""

    def setUp(self) -> None:
        self.link = DamageDeposit.objects.create(
            guest_name="Lena Hoffmann", amount=Decimal("200.00"), currency="USD",
            kind=DamageDeposit.Kind.BOTH, booking_amount=Decimal("480.00"),
        )

    def _pay_booking(self, capture=None):
        with patch("concierge.paypal.create_order", return_value={"id": "ORDER-B"}) as create:
            self.client.post(f"{self.link.path()}booking/order/")
        with patch("concierge.paypal.capture_order", return_value=capture or _capture()) as cap:
            response = self.client.post(f"{self.link.path()}booking/capture/")
        return create, cap, response

    def test_the_booking_order_is_a_charge_for_the_booking_amount(self) -> None:
        create, _, _ = self._pay_booking()
        self.assertEqual(create.call_args.kwargs["intent"], "CAPTURE")
        self.assertEqual(create.call_args.kwargs["amount"], Decimal("480.00"))

    def test_capturing_marks_the_booking_paid_and_leaves_the_deposit_open(self) -> None:
        _, cap, response = self._pay_booking()
        self.assertEqual(response.status_code, 200)
        cap.assert_called_once_with("ORDER-B")
        self.link.refresh_from_db()
        self.assertEqual(self.link.booking_status, DamageDeposit.BookingStatus.PAID)
        self.assertEqual(self.link.booking_capture_id, "CAP-77")
        self.assertIsNotNone(self.link.booking_paid_at)
        self.assertEqual(self.link.status, DamageDeposit.Status.DRAFT)
        self.assertEqual(self.link.next_step, "deposit")

    def test_a_pending_capture_is_paid_but_flagged(self) -> None:
        self._pay_booking(_capture("PENDING"))
        self.link.refresh_from_db()
        self.assertEqual(self.link.booking_status, DamageDeposit.BookingStatus.PENDING)
        self.assertEqual(self.link.next_step, "deposit")

    def test_the_booking_is_never_charged_twice(self) -> None:
        self._pay_booking()
        with patch("concierge.paypal.capture_order") as cap:
            response = self.client.post(f"{self.link.path()}booking/capture/")
        cap.assert_not_called()
        self.assertEqual(response.status_code, 200)
        response = self.client.post(f"{self.link.path()}booking/order/")
        self.assertEqual(response.status_code, 409)

    def test_the_captured_order_id_comes_from_the_database(self) -> None:
        self.link.booking_order_id = "ORDER-MINE"
        self.link.save()
        with patch("concierge.paypal.capture_order", return_value=_capture()) as cap:
            self.client.post(
                f"{self.link.path()}booking/capture/",
                data=json.dumps({"orderID": "ORDER-SOMEONE-ELSES"}),
                content_type="application/json",
            )
        cap.assert_called_once_with("ORDER-MINE")

    def test_the_deposit_waits_for_the_booking(self) -> None:
        with patch("concierge.paypal.create_order") as create:
            response = self.client.post(f"{self.link.path()}order/")
        self.assertEqual(response.status_code, 409)
        create.assert_not_called()

    def test_a_failed_payment_is_recorded_without_failing_the_deposit(self) -> None:
        from concierge.paypal import PayPalError

        self.link.booking_order_id = "ORDER-B"
        self.link.save()
        error = PayPalError("INSTRUMENT_DECLINED", debug_id="d-9")
        with patch("concierge.paypal.capture_order", side_effect=error), \
                patch("concierge.paypal.get_order", return_value={"status": "APPROVED"}):
            response = self.client.post(f"{self.link.path()}booking/capture/")
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("INSTRUMENT_DECLINED", response.json()["error"])
        self.link.refresh_from_db()
        self.assertEqual(self.link.booking_status, DamageDeposit.BookingStatus.FAILED)
        self.assertEqual(self.link.status, DamageDeposit.Status.DRAFT)
        self.assertIn("d-9", self.link.last_error)
        self.assertEqual(self.link.next_step, "booking")  # can retry

    def test_an_error_after_paypal_already_charged_is_still_recorded_as_paid(self) -> None:
        """A capture that timed out here but went through at PayPal is money taken."""
        from concierge.paypal import PayPalError

        self.link.booking_order_id = "ORDER-B"
        self.link.save()
        completed = {"status": "COMPLETED", "purchase_units": [{"payments": {"captures": [
            {"id": "CAP-LATE", "status": "COMPLETED", "amount": {"value": "480.00", "currency_code": "USD"}},
        ]}}]}
        with patch("concierge.paypal.capture_order", side_effect=PayPalError("ORDER_ALREADY_CAPTURED")), \
                patch("concierge.paypal.get_order", return_value=completed):
            response = self.client.post(f"{self.link.path()}booking/capture/")
        self.assertEqual(response.status_code, 200)
        self.link.refresh_from_db()
        self.assertEqual(self.link.booking_status, DamageDeposit.BookingStatus.PAID)
        self.assertEqual(self.link.booking_capture_id, "CAP-LATE")

    def test_a_deposit_only_link_has_no_booking_to_pay(self) -> None:
        self.link.kind = DamageDeposit.Kind.DEPOSIT
        self.link.save()
        response = self.client.post(f"{self.link.path()}booking/order/")
        self.assertEqual(response.status_code, 409)

    def test_a_booking_only_link_has_no_deposit_to_hold(self) -> None:
        self.link.kind = DamageDeposit.Kind.BOOKING
        self.link.booking_status = DamageDeposit.BookingStatus.PAID
        self.link.save()
        response = self.client.post(f"{self.link.path()}order/")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.link.next_step, "")

    def test_a_link_that_charges_must_say_how_much(self) -> None:
        link = DamageDeposit(guest_name="X", amount=Decimal("200.00"), kind=DamageDeposit.Kind.BOTH)
        with self.assertRaises(ValidationError) as caught:
            link.full_clean()
        self.assertIn("booking_amount", caught.exception.message_dict)


@override_settings(PAYPAL_CLIENT_ID="test-client", PAYPAL_CLIENT_SECRET="test-secret")
class BookingPageTests(TestCase):
    """What the guest reads must make plain which amount is charged and which is held."""

    def setUp(self) -> None:
        self.link = DamageDeposit.objects.create(
            guest_name="Lena Hoffmann", amount=Decimal("200.00"), currency="USD",
            kind=DamageDeposit.Kind.BOTH, booking_amount=Decimal("480.00"), language="es",
        )

    def _page(self) -> str:
        return self.client.get(self.link.path()).content.decode()

    def test_both_amounts_and_what_happens_to_each(self) -> None:
        html = self._page()
        self.assertIn("480.00", html)
        self.assertIn("200.00", html)
        self.assertIn("solo se retiene, no se cobra", html)
        self.assertIn("Paso 1 de 2", html)
        self.assertIn("Esto es un pago", html)

    def test_step_one_loads_paypal_to_charge(self) -> None:
        html = self._page()
        self.assertIn("intent=capture", html)
        self.assertIn("booking/order/", html)

    def test_after_paying_step_two_loads_paypal_to_hold(self) -> None:
        self.link.booking_status = DamageDeposit.BookingStatus.PAID
        self.link.save()
        html = self._page()
        self.assertIn("Tu reserva está pagada", html)
        self.assertIn("Paso 2 de 2", html)
        self.assertIn("Esto no es un cobro", html)
        self.assertIn("intent=authorize", html)
        self.assertNotIn("booking/order/", html)

    def test_when_everything_is_done_no_button_is_shown(self) -> None:
        self.link.booking_status = DamageDeposit.BookingStatus.PAID
        self.link.status = DamageDeposit.Status.HELD
        self.link.save()
        html = self._page()
        self.assertNotIn("paypal.com/sdk/js", html)
        self.assertNotIn("no está listo", html)

    def test_a_booking_only_page_says_nothing_about_a_deposit(self) -> None:
        self.link.kind = DamageDeposit.Kind.BOOKING
        self.link.language = "en"
        self.link.save()
        html = self._page()
        self.assertIn("This is a payment", html)
        visible = re.sub(r"(?s)<(script|style)[^>]*>.*?</\1>|<[^>]+>", " ", html)
        self.assertNotIn("deposit", visible.lower())


class GuestMessageTests(TestCase):
    """The message the host pastes, per kind of link."""

    def _message(self, kind, lang="en"):
        from concierge.links import deposit_message

        link = DamageDeposit(
            guest_name="Lena", amount=Decimal("200.00"), currency="USD",
            booking_amount=Decimal("480.00"), kind=kind, language=lang,
        )
        return deposit_message(link, "https://x/deposit/t/", "Joaquin")

    def test_every_kind_in_every_language(self) -> None:
        from concierge.links import LANGUAGES

        for kind in DamageDeposit.Kind.values:
            for lang in LANGUAGES:
                body = self._message(kind, lang)
                self.assertIn("Lena", body)
                self.assertIn("https://x/deposit/t/", body)

    def test_booking_and_deposit_asks_for_both(self) -> None:
        body = self._message(DamageDeposit.Kind.BOTH, "es")
        self.assertIn("realizar el pago de tu reserva y autorizar el depósito por daños", body)
        self.assertIn("El depósito se reintegra por completo", body)

    def test_booking_only_mentions_no_deposit(self) -> None:
        body = self._message(DamageDeposit.Kind.BOOKING)
        self.assertIn("complete the payment for your booking", body)
        self.assertNotIn("deposit", body.replace("/deposit/", ""))

    def test_no_message_is_signed(self) -> None:
        from concierge.links import LANGUAGES

        for kind in DamageDeposit.Kind.values:
            for lang in LANGUAGES:
                self.assertNotIn("Joaquin", self._message(kind, lang))


@override_settings(PAYPAL_CLIENT_ID="test-client", PAYPAL_CLIENT_SECRET="test-secret")
class DepositEnvironmentTests(TestCase):
    """Which PayPal actually holds the money — the field that must not lie.

    Regression: `environment` used to be stamped when the record was created,
    so a deposit created under sandbox and approved after a switch to live read
    "sandbox" while holding real money on a real card.
    """

    def setUp(self) -> None:
        self.deposit = DamageDeposit.objects.create(
            guest_name="Lena Hoffmann", amount=Decimal("1.00"), currency="USD",
            paypal_order_id="ORDER-9",
        )

    def test_the_stamp_follows_the_call_not_the_creation(self) -> None:
        self.assertEqual(self.deposit.environment, "sandbox")
        with override_settings(PAYPAL_ENV="live"):
            with patch("concierge.paypal.authorize_order", return_value=_authorization()):
                self.client.post(f"{self.deposit.path()}authorize/")
        self.deposit.refresh_from_db()
        self.assertEqual(self.deposit.environment, "live")

    def test_creating_the_order_restamps_it_too(self) -> None:
        with override_settings(PAYPAL_ENV="live"):
            with patch("concierge.paypal.create_order", return_value={"id": "O-1"}):
                self.client.post(f"{self.deposit.path()}order/")
        self.deposit.refresh_from_db()
        self.assertEqual(self.deposit.environment, "live")

    def test_a_live_hold_cannot_be_released_through_sandbox(self) -> None:
        """The id does not exist there; the call would fail and leave it held."""
        from concierge.admin import _wrong_environment

        self.deposit.environment = "live"
        self.assertIn("PAYPAL_ENV is now sandbox", _wrong_environment(self.deposit))
        with override_settings(PAYPAL_ENV="live"):
            self.assertEqual(_wrong_environment(self.deposit), "")


@override_settings(PAYPAL_CLIENT_ID="test-client", PAYPAL_CLIENT_SECRET="test-secret")
@override_settings(STORAGES=PLAIN_STATIC)
class DepositLanguageTests(TestCase):
    """The link is pasted into Booking.com as-is, so it must carry the language."""

    def setUp(self) -> None:
        self.deposit = DamageDeposit.objects.create(
            guest_name="Lena Hoffmann", amount=Decimal("300.00"), currency="USD",
            language="fr",
        )

    def test_the_page_opens_in_the_guests_language_without_a_query(self) -> None:
        html = self.client.get(self.deposit.path()).content.decode()
        self.assertIn("réservé, non débité", html)
        self.assertNotIn("held, not charged", html)

    def test_the_guest_can_still_switch(self) -> None:
        html = self.client.get(f"{self.deposit.path()}?lang=es").content.decode()
        self.assertIn("reservado, no cobrado", html)

    def test_the_html_lang_attribute_follows(self) -> None:
        html = self.client.get(self.deposit.path()).content.decode()
        self.assertIn('<html lang="fr">', html)

    def test_a_regional_code_falls_back_to_its_base_language(self) -> None:
        """Booking systems and browsers send es-419, fr-CA, en-GB."""
        from concierge.links import normalize_language

        self.assertEqual(normalize_language("es-419"), "es")
        self.assertEqual(normalize_language("fr-CA"), "fr")
        self.assertEqual(normalize_language("de"), "en")
        self.assertEqual(normalize_language(""), "en")
        self.assertEqual(normalize_language("  ES  "), "es")

    def test_an_unknown_lang_in_the_url_does_not_blank_the_page(self) -> None:
        html = self.client.get(f"{self.deposit.path()}?lang=zz").content.decode()
        self.assertIn("held, not charged", html)

    def _admin_page(self) -> str:
        User = get_user_model()
        self.client.force_login(User.objects.create_superuser("boss", "boss@example.com", "pw"))
        return self.client.get(f"/admin/concierge/damagedeposit/{self.deposit.pk}/change/").content.decode()

    def test_the_admin_link_carries_the_language(self) -> None:
        html = self._admin_page()
        # Absolute: a bare path pasted into Booking.com is not a link.
        self.assertIn(f"http://testserver{self.deposit.path()}?lang=fr", html)
        # and offers the others, so a wrongly-recorded language is one click away
        self.assertIn("lang=en", html)
        self.assertIn("lang=es", html)

    @override_settings(BUSINESS_NAME="Joaquin")
    def test_the_admin_shows_the_message_ready_to_paste(self) -> None:
        html = self._admin_page()
        self.assertIn('id="guest-message-text"', html)
        self.assertIn("Bonjour Lena Hoffmann, comment allez-vous ?", html)
        # the message carries the full link, not just the path
        self.assertIn(f"\nhttp://testserver{self.deposit.path()}?lang=fr\n", html)

    def test_the_whatsapp_message_is_in_the_guests_language(self) -> None:
        from concierge.links import deposit_message

        body = deposit_message(self.deposit, "https://x/deposit/t/?lang=fr", "Joaquín")
        self.assertIn("Bonjour Lena Hoffmann", body)
        self.assertIn("dépôt de garantie", body)
        # Unsigned on purpose: the host asked for the name to be left out.
        self.assertNotIn("Joaquín", body)
        self.assertTrue(body.endswith("À très bientôt !"))
        self.assertNotIn("damage deposit", body)

    def test_every_language_has_a_whatsapp_template(self) -> None:
        from concierge.links import LANGUAGES, deposit_message

        for code in LANGUAGES:
            self.deposit.language = code
            body = deposit_message(self.deposit, "https://x/", "Joaquin")
            self.assertIn("Lena Hoffmann", body)
            self.assertIn("https://x/", body)


class DepositClockTests(TestCase):
    """PayPal's 3-day and 29-day windows, which decide when a hold is useful."""

    def setUp(self) -> None:
        self.deposit = DamageDeposit.objects.create(
            guest_name="Lena Hoffmann", amount=Decimal("300.00"), currency="USD",
            status=DamageDeposit.Status.HELD,
            authorized_at=timezone.now(),
            expires_at=timezone.now() + datetime.timedelta(days=29),
        )

    def test_a_fresh_hold_is_inside_the_honor_period(self) -> None:
        self.assertFalse(self.deposit.needs_reauthorization)
        self.assertEqual(self.deposit.days_left, 28)  # whole days

    def test_after_three_days_the_hold_wants_reauthorizing(self) -> None:
        self.deposit.authorized_at = timezone.now() - datetime.timedelta(days=4)
        self.assertTrue(self.deposit.needs_reauthorization)

    def test_a_deposit_with_nothing_held_has_no_clock(self) -> None:
        self.deposit.status = DamageDeposit.Status.RELEASED
        self.assertIsNone(self.deposit.days_left)
        self.assertFalse(self.deposit.needs_reauthorization)

    def test_a_hold_that_dies_before_check_out_is_flagged(self) -> None:
        """The quiet failure: it reads as fine and is gone when it is needed."""
        self.deposit.check_out = (timezone.now() + datetime.timedelta(days=40)).date()
        self.assertFalse(self.deposit.outlasts_the_stay)

    def test_a_hold_covering_the_stay_is_not_flagged(self) -> None:
        self.deposit.check_out = (timezone.now() + datetime.timedelta(days=10)).date()
        self.assertTrue(self.deposit.outlasts_the_stay)

    def test_tokens_are_unguessable_and_unique(self) -> None:
        other = DamageDeposit.objects.create(guest_name="B", amount=Decimal("1"))
        self.assertNotEqual(self.deposit.token, other.token)
        self.assertGreaterEqual(len(self.deposit.token), 20)

    def test_the_environment_is_stamped_so_test_holds_are_obvious(self) -> None:
        with override_settings(PAYPAL_ENV="live"):
            live = DamageDeposit.objects.create(guest_name="C", amount=Decimal("1"))
        self.assertEqual(live.environment, "live")
        self.assertEqual(self.deposit.environment, "sandbox")


# These render real admin pages, which reference admin CSS. The project's
# manifest storage demands a collectstatic run that a test suite should not
# need, so plain storage stands in.
@override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }
)
class DepositAdminTests(TestCase):
    """Releasing, reauthorizing and capturing, from the admin."""

    def setUp(self) -> None:
        User = get_user_model()
        self.staff = User.objects.create_superuser("boss", "boss@example.com", "pw")
        self.client.force_login(self.staff)
        self.deposit = DamageDeposit.objects.create(
            guest_name="Lena Hoffmann", amount=Decimal("300.00"), currency="USD",
            status=DamageDeposit.Status.HELD,
            paypal_authorization_id="AUTH-123",
            authorized_at=timezone.now(),
            expires_at=timezone.now() + datetime.timedelta(days=29),
        )

    def _action(self, name):
        return self.client.post(
            "/admin/concierge/damagedeposit/",
            {"action": name, "_selected_action": [str(self.deposit.pk)]},
            follow=True,
        )

    def test_releasing_voids_the_hold(self) -> None:
        with patch("concierge.paypal.void") as void:
            self._action("release_holds")
        void.assert_called_once_with("AUTH-123")
        self.deposit.refresh_from_db()
        self.assertEqual(self.deposit.status, DamageDeposit.Status.RELEASED)
        self.assertIsNotNone(self.deposit.resolved_at)

    def test_a_failed_void_leaves_the_hold_alone(self) -> None:
        from concierge.paypal import PayPalError

        with patch("concierge.paypal.void", side_effect=PayPalError("nope")):
            self._action("release_holds")
        self.deposit.refresh_from_db()
        # Claiming it was released when PayPal still holds the money would be
        # the worst possible lie to tell the host.
        self.assertEqual(self.deposit.status, DamageDeposit.Status.HELD)

    def test_reauthorizing_replaces_the_stored_authorization_id(self) -> None:
        """The old id is superseded; voiding it later would hit the wrong hold."""
        fresh = _authorization(id="AUTH-NEW")
        with patch("concierge.paypal.reauthorize", return_value=fresh):
            self._action("reauthorize_holds")
        self.deposit.refresh_from_db()
        self.assertEqual(self.deposit.paypal_authorization_id, "AUTH-NEW")

    def test_capturing_charges_and_closes_the_deposit(self) -> None:
        with patch("concierge.paypal.capture", return_value={"id": "CAP-7"}) as capture:
            self.client.post(
                f"/admin/concierge/damagedeposit/{self.deposit.pk}/capture/",
                {"amount": "120.00", "reason": "Broken shower screen", "confirm": "on"},
            )
        self.assertEqual(capture.call_args.kwargs["amount"], Decimal("120.00"))
        self.assertTrue(capture.call_args.kwargs["final"])
        self.deposit.refresh_from_db()
        self.assertEqual(self.deposit.status, DamageDeposit.Status.CLAIMED)
        self.assertEqual(self.deposit.captured_amount, Decimal("120.00"))
        self.assertEqual(self.deposit.paypal_capture_id, "CAP-7")
        self.assertIn("Broken shower screen", self.deposit.notes)

    def test_capturing_more_than_is_held_is_refused_before_paypal_is_called(self) -> None:
        with patch("concierge.paypal.capture") as capture:
            response = self.client.post(
                f"/admin/concierge/damagedeposit/{self.deposit.pk}/capture/",
                {"amount": "500.00", "reason": "Everything", "confirm": "on"},
            )
        capture.assert_not_called()
        self.assertContains(response, "Only USD 300.00 is held")

    def test_capture_needs_the_confirmation_ticked(self) -> None:
        with patch("concierge.paypal.capture") as capture:
            self.client.post(
                f"/admin/concierge/damagedeposit/{self.deposit.pk}/capture/",
                {"amount": "50.00", "reason": "Scratch"},
            )
        capture.assert_not_called()

    def test_the_change_form_offers_the_capture_page(self) -> None:
        """The capture page is reachable only from here, so the link must render."""
        html = self.client.get(
            f"/admin/concierge/damagedeposit/{self.deposit.pk}/change/"
        ).content.decode()
        self.assertIn(f"/{self.deposit.pk}/capture/", html)
        self.assertIn("Charge for damage", html)

    def test_no_capture_link_when_nothing_is_held(self) -> None:
        self.deposit.status = DamageDeposit.Status.RELEASED
        self.deposit.save()
        html = self.client.get(
            f"/admin/concierge/damagedeposit/{self.deposit.pk}/change/"
        ).content.decode()
        self.assertNotIn("Charge for damage", html)

    def test_capture_is_staff_only(self) -> None:
        self.client.logout()
        response = self.client.post(
            f"/admin/concierge/damagedeposit/{self.deposit.pk}/capture/",
            {"amount": "50.00", "reason": "Scratch", "confirm": "on"},
        )
        self.assertEqual(response.status_code, 302)
        self.deposit.refresh_from_db()
        self.assertEqual(self.deposit.status, DamageDeposit.Status.HELD)

    def test_the_amount_is_locked_once_money_is_held(self) -> None:
        from concierge.admin import DamageDepositAdmin

        model_admin = DamageDepositAdmin(DamageDeposit, admin.site)
        request = RequestFactory().get("/")
        request.user = self.staff
        self.assertIn("amount", model_admin.get_readonly_fields(request, self.deposit))

        draft = DamageDeposit.objects.create(guest_name="D", amount=Decimal("1"))
        self.assertNotIn("amount", model_admin.get_readonly_fields(request, draft))

    def test_a_new_deposit_is_prefilled_from_site_settings(self) -> None:
        from concierge.admin import DamageDepositAdmin

        site = SiteSettings.load()
        site.deposit_amount = Decimal("250.00")
        site.save()
        model_admin = DamageDepositAdmin(DamageDeposit, admin.site)
        request = RequestFactory().get("/")
        initial = model_admin.get_changeform_initial_data(request)
        self.assertEqual(initial["amount"], Decimal("250.00"))

    def test_changing_the_site_amount_does_not_rewrite_existing_holds(self) -> None:
        site = SiteSettings.load()
        site.deposit_amount = Decimal("999.00")
        site.save()
        self.deposit.refresh_from_db()
        self.assertEqual(self.deposit.amount, Decimal("300.00"))


class DepositSyncTests(TestCase):
    """Reconciling with PayPal, which expires holds without telling us."""

    def setUp(self) -> None:
        self.deposit = DamageDeposit.objects.create(
            guest_name="Lena Hoffmann", amount=Decimal("300.00"), currency="USD",
            status=DamageDeposit.Status.HELD,
            paypal_authorization_id="AUTH-123",
            authorized_at=timezone.now() - datetime.timedelta(days=30),
            expires_at=timezone.now() - datetime.timedelta(days=1),
        )

    def test_an_expired_authorization_is_marked_expired(self) -> None:
        from concierge.admin import sync_authorization

        changed = sync_authorization(self.deposit, _authorization(status="EXPIRED"))
        self.assertTrue(changed)
        self.deposit.refresh_from_db()
        self.assertEqual(self.deposit.status, DamageDeposit.Status.EXPIRED)
        self.assertIsNotNone(self.deposit.resolved_at)

    def test_a_hold_captured_outside_the_app_is_noticed(self) -> None:
        from concierge.admin import sync_authorization

        sync_authorization(self.deposit, _authorization(status="CAPTURED"))
        self.deposit.refresh_from_db()
        self.assertEqual(self.deposit.status, DamageDeposit.Status.CLAIMED)

    def test_a_still_live_hold_is_left_alone(self) -> None:
        from concierge.admin import sync_authorization

        expiry = self.deposit.expires_at
        changed = sync_authorization(self.deposit, _authorization(status="CREATED", expires_at=expiry))
        self.assertFalse(changed)
        self.deposit.refresh_from_db()
        self.assertEqual(self.deposit.status, DamageDeposit.Status.HELD)

    @override_settings(PAYPAL_CLIENT_ID="id", PAYPAL_CLIENT_SECRET="secret")
    def test_the_command_reconciles_live_holds(self) -> None:
        from django.core.management import call_command

        out = StringIO()
        with patch("concierge.paypal.get_authorization", return_value=_authorization(status="EXPIRED")):
            call_command("sync_deposits", stdout=out, stderr=StringIO())
        self.deposit.refresh_from_db()
        self.assertEqual(self.deposit.status, DamageDeposit.Status.EXPIRED)
        self.assertIn("Checked 1", out.getvalue())

    @override_settings(PAYPAL_CLIENT_ID="", PAYPAL_CLIENT_SECRET="")
    def test_the_command_says_so_when_paypal_is_unconfigured(self) -> None:
        from django.core.management import call_command

        err = StringIO()
        call_command("sync_deposits", stdout=StringIO(), stderr=err)
        self.assertIn("PAYPAL_CLIENT_ID", err.getvalue())

    @override_settings(PAYPAL_CLIENT_ID="id", PAYPAL_CLIENT_SECRET="secret")
    def test_reauthorize_flag_renews_a_stale_hold(self) -> None:
        from django.core.management import call_command

        self.deposit.expires_at = timezone.now() + datetime.timedelta(days=10)
        self.deposit.save()
        fresh = _authorization(id="AUTH-NEW")
        with patch("concierge.paypal.get_authorization", return_value=_authorization()), \
             patch("concierge.paypal.reauthorize", return_value=fresh) as reauth:
            call_command("sync_deposits", "--reauthorize", stdout=StringIO(), stderr=StringIO())
        reauth.assert_called_once()
        self.deposit.refresh_from_db()
        self.assertEqual(self.deposit.paypal_authorization_id, "AUTH-NEW")


class PayPalClientTests(TestCase):
    """The wire format, which is where a quiet mistake costs real money."""

    def test_amounts_are_two_decimal_strings(self) -> None:
        from concierge.paypal import money

        self.assertEqual(money(Decimal("300"), "USD"), {"currency_code": "USD", "value": "300.00"})
        self.assertEqual(money(Decimal("12.345"), "eur")["value"], "12.35")
        self.assertEqual(money(Decimal("12.344"), "EUR")["value"], "12.34")

    def test_paypal_timestamps_parse_on_python_39(self) -> None:
        """fromisoformat on 3.9 rejects the trailing Z PayPal sends."""
        from concierge.paypal import _parse_time

        parsed = _parse_time("2026-11-17T10:04:51Z")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.year, 2026)
        self.assertIsNotNone(parsed.tzinfo)
        self.assertIsNone(_parse_time(""))
        self.assertIsNone(_parse_time("not a date"))

    def test_an_order_with_no_authorization_raises_rather_than_storing_nothing(self) -> None:
        """A blank id stored as a hold would read as held and hold nothing."""
        from concierge.paypal import PayPalError, _authorization_from_order

        with self.assertRaises(PayPalError):
            _authorization_from_order({"status": "COMPLETED", "purchase_units": [{}]})

    def test_the_authorization_is_dug_out_of_the_order(self) -> None:
        from concierge.paypal import _authorization_from_order

        parsed = _authorization_from_order({
            "purchase_units": [{
                "payments": {"authorizations": [{
                    "id": "AUTH-9",
                    "status": "CREATED",
                    "amount": {"currency_code": "USD", "value": "300.00"},
                    "expiration_time": "2026-11-17T10:04:51Z",
                }]}
            }]
        })
        self.assertEqual(parsed.id, "AUTH-9")
        self.assertEqual(parsed.amount, Decimal("300.00"))
        self.assertIsNotNone(parsed.expires_at)

    def test_create_order_asks_for_a_hold_not_a_payment(self) -> None:
        from concierge import paypal as paypal_module

        with patch.object(paypal_module, "_request", return_value={"id": "ORDER-1"}) as request:
            paypal_module.create_order(
                amount=Decimal("300"), currency="USD",
                reference="4821993077", description="Deposit",
            )
        body = request.call_args.kwargs["body"]
        self.assertEqual(body["intent"], "AUTHORIZE")
        self.assertEqual(body["purchase_units"][0]["amount"]["value"], "300.00")
        self.assertEqual(body["purchase_units"][0]["custom_id"], "4821993077")

    def test_unconfigured_credentials_fail_loudly(self) -> None:
        from concierge.paypal import PayPalError, _access_token

        with override_settings(PAYPAL_CLIENT_ID="", PAYPAL_CLIENT_SECRET=""):
            with self.assertRaises(PayPalError):
                _access_token()

    def test_sandbox_and_live_hit_different_hosts(self) -> None:
        from concierge import paypal as paypal_module

        with override_settings(PAYPAL_ENV="live"):
            self.assertEqual(paypal_module.api_base(), paypal_module.LIVE_BASE)
        with override_settings(PAYPAL_ENV="sandbox"):
            self.assertEqual(paypal_module.api_base(), paypal_module.SANDBOX_BASE)
