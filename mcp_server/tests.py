import asyncio
import base64
import os
import tempfile
from datetime import date, timedelta
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from alerts.models import Alert, AlertConfig
from attachments.models import Attachment
from attachments.services import handle_upload
from bookings.models import Booking, Category, RecurringSeries
from bookings.wizard import create_series_bookings
from reimbursements.models import ExpenseClaim
from tags.models import Tag
from timetracking.models import Client, TimeEntry

from mcp_server import logic
from mcp_server.auth import OAuthBearerMiddleware
from mcp_server.test_utils import create_access_token
from mcp_server.resolvers import resolve_category, resolve_client, resolve_tag, resolve_tags
from mcp_server.server import mcp

TEMP_MEDIA_ROOT = tempfile.mkdtemp()


class McpTestDataMixin:
    def setUp(self):
        self.expense_category = Category.objects.create(
            name="Miete", icon="house", color="#dc3545", category_type='expense'
        )
        self.income_category = Category.objects.create(
            name="Gehalt", icon="wallet", color="#28a745", category_type='income'
        )
        self.client_obj = Client.objects.create(name="Acme GmbH")
        self.project_tag = Tag.objects.create(name="Website-Relaunch", kind='projekt', color="#0d6efd")
        self.client_tag = Tag.objects.create(name="Acme GmbH", kind='kunde', color="#198754")


class CreateBookingTestCase(McpTestDataMixin, TestCase):
    def test_happy_path(self):
        result = logic.create_booking(
            date="2026-08-01", description="Miete August", amount=-950, category="Miete",
        )
        self.assertEqual(result['status'], 'planned')
        self.assertEqual(result['category'], 'Miete')
        self.assertEqual(result['amount'], '-950.00')
        self.assertTrue(Booking.objects.filter(pk=result['id']).exists())

    def test_booked_status_accepted(self):
        result = logic.create_booking(
            date="2026-08-01", description="x", amount=10, category="Gehalt", status="booked",
        )
        self.assertEqual(result['status'], 'booked')

    def test_unknown_category_raises_with_available_names(self):
        with self.assertRaises(ValueError) as ctx:
            logic.create_booking(date="2026-08-01", description="x", amount=10, category="Unbekannt")
        self.assertIn("Miete", str(ctx.exception))

    def test_zero_amount_rejected(self):
        with self.assertRaises(ValueError):
            logic.create_booking(date="2026-08-01", description="x", amount=0, category="Miete")

    def test_invalid_date_rejected(self):
        with self.assertRaises(ValueError):
            logic.create_booking(date="01.08.2026", description="x", amount=10, category="Miete")

    def test_invalid_status_rejected(self):
        with self.assertRaises(ValueError):
            logic.create_booking(date="2026-08-01", description="x", amount=10, category="Miete", status="weird")

    def test_empty_description_rejected(self):
        with self.assertRaises(ValueError):
            logic.create_booking(date="2026-08-01", description="   ", amount=10, category="Miete")

    def test_unknown_series_rejected(self):
        with self.assertRaises(ValueError):
            logic.create_booking(date="2026-08-01", description="x", amount=10, category="Miete", series_id=999)

    def test_unknown_liability_rejected(self):
        with self.assertRaises(ValueError):
            logic.create_booking(date="2026-08-01", description="x", amount=10, category="Miete", liability_id=999)

    def test_tags_assigned_by_name(self):
        result = logic.create_booking(
            date="2026-08-01", description="x", amount=10, category="Miete",
            tags=[self.project_tag.name],
        )
        self.assertEqual([t['id'] for t in result['tags']], [self.project_tag.pk])

    def test_tags_assigned_by_id(self):
        result = logic.create_booking(
            date="2026-08-01", description="x", amount=10, category="Miete",
            tags=[self.project_tag.pk],
        )
        self.assertEqual([t['id'] for t in result['tags']], [self.project_tag.pk])

    def test_no_tags_gives_empty_list(self):
        result = logic.create_booking(date="2026-08-01", description="x", amount=10, category="Miete")
        self.assertEqual(result['tags'], [])

    def test_unknown_tag_rejected(self):
        with self.assertRaises(ValueError):
            logic.create_booking(
                date="2026-08-01", description="x", amount=10, category="Miete", tags=["Nichtvorhanden"],
            )


class ListPlannedBookingsTestCase(McpTestDataMixin, TestCase):
    def setUp(self):
        super().setUp()
        Booking.objects.create(
            date=date(2026, 8, 1), description="Planned 1", amount=Decimal('-100'),
            status='planned', category=self.expense_category,
        )
        Booking.objects.create(
            date=date(2026, 8, 10), description="Planned 2", amount=Decimal('-200'),
            status='planned', category=self.expense_category,
        )
        Booking.objects.create(
            date=date(2026, 8, 5), description="Booked 1", amount=Decimal('-50'),
            status='booked', category=self.expense_category,
        )

    def test_only_planned_returned(self):
        result = logic.list_planned_bookings()
        self.assertEqual(len(result), 2)
        self.assertTrue(all(b['status'] == 'planned' for b in result))

    def test_result_fields_and_order(self):
        result = logic.list_planned_bookings()
        self.assertEqual([b['description'] for b in result], ["Planned 1", "Planned 2"])
        first = result[0]
        self.assertEqual(
            set(first),
            {
                'id', 'date', 'description', 'amount', 'status', 'category', 'series_id',
                'liability_id', 'notes', 'tags', 'attachment_count',
            },
        )

    def test_filter_by_category_name(self):
        self.assertEqual(len(logic.list_planned_bookings(category="Miete")), 2)
        self.assertEqual(logic.list_planned_bookings(category="Gehalt"), [])

    def test_filter_by_category_id(self):
        result = logic.list_planned_bookings(category=self.expense_category.pk)
        self.assertEqual(len(result), 2)
        self.assertEqual(logic.list_planned_bookings(category=self.income_category.pk), [])

    def test_filter_by_date_range_excludes_out_of_range(self):
        self.assertEqual(logic.list_planned_bookings(date_from="2026-08-02", date_to="2026-08-09"), [])

    def test_unknown_category_filter_raises(self):
        with self.assertRaises(ValueError):
            logic.list_planned_bookings(category="Nichtvorhanden")

    def test_limit_restricts_result_count(self):
        result = logic.list_planned_bookings(limit=1)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['description'], "Planned 1")

    def test_zero_limit_rejected(self):
        with self.assertRaises(ValueError):
            logic.list_planned_bookings(limit=0)

    def test_invalid_limit_rejected(self):
        with self.assertRaises(ValueError):
            logic.list_planned_bookings(limit="abc")

    def test_filter_by_tag_name(self):
        tagged = Booking.objects.get(description="Planned 1")
        tagged.tags.set([self.project_tag])
        result = logic.list_planned_bookings(tag=self.project_tag.name)
        self.assertEqual([b['description'] for b in result], ["Planned 1"])

    def test_filter_by_tag_id(self):
        tagged = Booking.objects.get(description="Planned 1")
        tagged.tags.set([self.project_tag])
        result = logic.list_planned_bookings(tag=self.project_tag.pk)
        self.assertEqual([b['description'] for b in result], ["Planned 1"])

    def test_filter_by_tag_kind(self):
        planned_1 = Booking.objects.get(description="Planned 1")
        planned_1.tags.set([self.project_tag])
        planned_2 = Booking.objects.get(description="Planned 2")
        other_project_tag = Tag.objects.create(name="Anderes Projekt", kind='projekt')
        planned_2.tags.set([other_project_tag])

        result = logic.list_planned_bookings(tag_kind='projekt')
        self.assertEqual({b['description'] for b in result}, {"Planned 1", "Planned 2"})

    def test_filter_by_tag_kind_no_duplicates_with_multiple_matching_tags(self):
        planned_1 = Booking.objects.get(description="Planned 1")
        other_project_tag = Tag.objects.create(name="Anderes Projekt", kind='projekt')
        planned_1.tags.set([self.project_tag, other_project_tag])

        result = logic.list_planned_bookings(tag_kind='projekt')
        self.assertEqual(len(result), 1)

    def test_filter_by_invalid_tag_kind_raises(self):
        with self.assertRaises(ValueError):
            logic.list_planned_bookings(tag_kind="nichtvorhanden")

    def test_filter_by_unknown_tag_raises(self):
        with self.assertRaises(ValueError):
            logic.list_planned_bookings(tag="Nichtvorhanden")

    def test_filter_by_archived_tag_still_matches(self):
        tagged = Booking.objects.get(description="Planned 1")
        tagged.tags.set([self.project_tag])
        self.project_tag.archived = True
        self.project_tag.save(update_fields=['archived'])

        result = logic.list_planned_bookings(tag=self.project_tag.name)
        self.assertEqual([b['description'] for b in result], ["Planned 1"])


class ListDueBookingsTestCase(McpTestDataMixin, TestCase):
    def setUp(self):
        super().setUp()
        config = AlertConfig.get()
        config.days_before_due = 3
        config.save()
        self.today = date.today()

    def _make(self, offset_days, description):
        return Booking.objects.create(
            date=self.today + timedelta(days=offset_days), description=description, amount=Decimal('-10'),
            status='planned', category=self.expense_category,
        )

    def test_overdue_and_due_soon_classified(self):
        overdue = self._make(-2, "Overdue")
        due_soon = self._make(1, "DueSoon")
        future = self._make(30, "Future")

        result = logic.list_due_bookings()
        states_by_id = {item['id']: item['due_state'] for item in result}
        self.assertEqual(states_by_id.get(overdue.id), 'overdue')
        self.assertEqual(states_by_id.get(due_soon.id), 'due_soon')
        self.assertNotIn(future.id, states_by_id)

    def test_boundary_today_is_due_soon_not_overdue(self):
        today_booking = self._make(0, "Today")
        result = logic.list_due_bookings()
        item = next(i for i in result if i['id'] == today_booking.id)
        self.assertEqual(item['due_state'], 'due_soon')
        self.assertEqual(item['days_until_due'], 0)

    def test_boundary_yesterday_is_overdue(self):
        yesterday_booking = self._make(-1, "Yesterday")
        result = logic.list_due_bookings()
        item = next(i for i in result if i['id'] == yesterday_booking.id)
        self.assertEqual(item['due_state'], 'overdue')
        self.assertEqual(item['days_until_due'], -1)

    def test_boundary_today_plus_n_is_due_soon(self):
        booking = self._make(3, "TodayPlusN")
        result = logic.list_due_bookings()
        ids = {i['id']: i for i in result}
        self.assertEqual(ids[booking.id]['due_state'], 'due_soon')
        self.assertEqual(ids[booking.id]['days_until_due'], 3)

    def test_boundary_today_plus_n_plus_1_excluded(self):
        self._make(4, "TodayPlusNPlus1")
        result = logic.list_due_bookings()
        self.assertEqual(result, [])

    def test_days_before_due_param_overrides_config(self):
        booking = self._make(4, "TodayPlusNPlus1")
        result = logic.list_due_bookings(days_before_due=4)
        ids = {i['id']: i for i in result}
        self.assertEqual(ids[booking.id]['due_state'], 'due_soon')

    def test_include_overdue_false_excludes_overdue(self):
        self._make(-2, "Overdue")
        due_soon = self._make(1, "DueSoon")
        result = logic.list_due_bookings(include_overdue=False)
        self.assertEqual([i['id'] for i in result], [due_soon.id])

    def test_filter_by_tag_across_overdue_and_due_soon(self):
        overdue = self._make(-2, "Overdue")
        overdue.tags.set([self.project_tag])
        due_soon = self._make(1, "DueSoon")
        due_soon.tags.set([self.project_tag])
        self._make(1, "DueSoonUntagged")

        result = logic.list_due_bookings(tag=self.project_tag.name)
        self.assertEqual({i['id'] for i in result}, {overdue.id, due_soon.id})

    def test_filter_by_unknown_tag_raises(self):
        with self.assertRaises(ValueError):
            logic.list_due_bookings(tag="Nichtvorhanden")

    def test_include_due_soon_false_excludes_due_soon(self):
        overdue = self._make(-2, "Overdue")
        self._make(1, "DueSoon")
        result = logic.list_due_bookings(include_due_soon=False)
        self.assertEqual([i['id'] for i in result], [overdue.id])

    def test_limit_restricts_result_count(self):
        self._make(-2, "Overdue")
        self._make(1, "DueSoon")
        result = logic.list_due_bookings(limit=1)
        self.assertEqual(len(result), 1)

    def test_zero_limit_rejected(self):
        with self.assertRaises(ValueError):
            logic.list_due_bookings(limit=0)

    def test_sorted_ascending_by_date(self):
        self._make(1, "DueSoon")
        self._make(-2, "Overdue")
        result = logic.list_due_bookings()
        self.assertEqual([i['date'] for i in result], sorted(i['date'] for i in result))

    def test_read_only_does_not_create_alert_rows(self):
        Booking.objects.create(
            date=self.today - timedelta(days=1), description="Overdue", amount=Decimal('-10'),
            status='planned', category=self.expense_category,
        )
        logic.list_due_bookings()
        self.assertEqual(Alert.objects.count(), 0)

    def test_booked_entries_never_included(self):
        Booking.objects.create(
            date=self.today - timedelta(days=1), description="Booked overdue-looking", amount=Decimal('-10'),
            status='booked', category=self.expense_category,
        )
        self.assertEqual(logic.list_due_bookings(), [])


class ResolverTestCase(McpTestDataMixin, TestCase):
    def test_resolve_category_by_name_case_insensitive(self):
        self.assertEqual(resolve_category("miete").pk, self.expense_category.pk)

    def test_resolve_category_by_id(self):
        self.assertEqual(resolve_category(self.expense_category.pk).pk, self.expense_category.pk)
        self.assertEqual(resolve_category(str(self.expense_category.pk)).pk, self.expense_category.pk)

    def test_resolve_category_unknown_id_raises(self):
        with self.assertRaises(ValueError):
            resolve_category(999999)

    def test_resolve_category_not_found_lists_available(self):
        with self.assertRaises(ValueError) as ctx:
            resolve_category("Nichtvorhanden")
        self.assertIn("Miete", str(ctx.exception))
        self.assertIn("Gehalt", str(ctx.exception))

    def test_resolve_category_empty_rejected(self):
        with self.assertRaises(ValueError):
            resolve_category("  ")

    def test_resolve_client_by_name(self):
        self.assertEqual(resolve_client("Acme GmbH").pk, self.client_obj.pk)

    def test_resolve_client_by_id(self):
        self.assertEqual(resolve_client(self.client_obj.pk).pk, self.client_obj.pk)
        self.assertEqual(resolve_client(str(self.client_obj.pk)).pk, self.client_obj.pk)

    def test_resolve_client_unknown_id_raises(self):
        with self.assertRaises(ValueError):
            resolve_client(999999)

    def test_resolve_client_not_found(self):
        with self.assertRaises(ValueError):
            resolve_client("Ghost Inc")

    def test_resolve_tag_by_name_case_insensitive(self):
        self.assertEqual(resolve_tag("website-relaunch").pk, self.project_tag.pk)

    def test_resolve_tag_by_id(self):
        self.assertEqual(resolve_tag(self.project_tag.pk).pk, self.project_tag.pk)
        self.assertEqual(resolve_tag(str(self.project_tag.pk)).pk, self.project_tag.pk)

    def test_resolve_tag_unknown_id_raises(self):
        with self.assertRaises(ValueError):
            resolve_tag(999999)

    def test_resolve_tag_not_found_lists_available(self):
        with self.assertRaises(ValueError) as ctx:
            resolve_tag("Nichtvorhanden")
        self.assertIn("Website-Relaunch", str(ctx.exception))
        self.assertIn("Acme GmbH", str(ctx.exception))

    def test_resolve_tag_empty_rejected(self):
        with self.assertRaises(ValueError):
            resolve_tag("  ")

    def test_resolve_tag_ambiguous_name_across_dimensions_raises(self):
        # "Acme GmbH" exists both as kunde-Tag (self.client_tag) and could collide
        # with another dimension - add a second dimension with the same name here.
        Tag.objects.create(name="Acme GmbH", kind='projekt', color="#ffc107")
        with self.assertRaises(ValueError) as ctx:
            resolve_tag("Acme GmbH")
        self.assertIn("nicht eindeutig", str(ctx.exception))

    def test_resolve_tag_archived_rejected_by_default(self):
        self.project_tag.archived = True
        self.project_tag.save(update_fields=['archived'])
        with self.assertRaises(ValueError):
            resolve_tag("Website-Relaunch")

    def test_resolve_tag_archived_allowed_when_include_archived(self):
        self.project_tag.archived = True
        self.project_tag.save(update_fields=['archived'])
        self.assertEqual(
            resolve_tag("Website-Relaunch", include_archived=True).pk, self.project_tag.pk
        )

    def test_resolve_tags_deduplicates_by_id(self):
        tags = resolve_tags([self.project_tag.pk, "Website-Relaunch"])
        self.assertEqual(len(tags), 1)
        self.assertEqual(tags[0].pk, self.project_tag.pk)

    def test_resolve_tags_empty_for_none(self):
        self.assertEqual(resolve_tags(None), [])

    def test_resolve_tags_rejects_non_list(self):
        with self.assertRaises(ValueError):
            resolve_tags("Website-Relaunch")


class ListCategoriesAndClientsTestCase(McpTestDataMixin, TestCase):
    def test_list_categories(self):
        # Migration 0007 seeds a "Neutral" category in every database, so only
        # assert that our own categories are present rather than an exact set.
        names = {c['name'] for c in logic.list_categories()}
        self.assertTrue({"Miete", "Gehalt"}.issubset(names))

    def test_list_categories_includes_description(self):
        Category.objects.filter(name="Miete").update(
            description="Miete fuer die Bueroraeume, geschaeftlich"
        )
        by_name = {c['name']: c for c in logic.list_categories()}
        self.assertEqual(
            by_name["Miete"]['description'], "Miete fuer die Bueroraeume, geschaeftlich"
        )
        self.assertEqual(by_name["Gehalt"]['description'], "")

    def test_list_clients(self):
        names = {c['name'] for c in logic.list_clients()}
        self.assertEqual(names, {"Acme GmbH"})


class ListTagsTestCase(McpTestDataMixin, TestCase):
    def test_list_tags_includes_dimension_and_color(self):
        by_name_kind = {(t['name'], t['kind']): t for t in logic.list_tags()}
        entry = by_name_kind[(self.project_tag.name, 'projekt')]
        self.assertEqual(entry['color'], self.project_tag.color)
        self.assertEqual(entry['kind_display'], 'Projekt')
        self.assertFalse(entry['archived'])

    def test_list_tags_excludes_archived_by_default(self):
        self.project_tag.archived = True
        self.project_tag.save(update_fields=['archived'])
        names = {t['name'] for t in logic.list_tags()}
        self.assertNotIn(self.project_tag.name, names)

    def test_list_tags_include_archived_true_shows_them(self):
        self.project_tag.archived = True
        self.project_tag.save(update_fields=['archived'])
        names = {t['name'] for t in logic.list_tags(include_archived=True)}
        self.assertIn(self.project_tag.name, names)

    def test_list_tags_filters_by_kind(self):
        result = logic.list_tags(kind='projekt')
        self.assertEqual([t['name'] for t in result], [self.project_tag.name])

    def test_list_tags_invalid_kind_rejected(self):
        with self.assertRaises(ValueError):
            logic.list_tags(kind='nichtvorhanden')


class SetBookingTagsTestCase(McpTestDataMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.booking = Booking.objects.create(
            date=date(2026, 8, 1), description="Miete August", amount=Decimal('-950'),
            status='planned', category=self.expense_category,
        )

    def test_sets_tags_by_name(self):
        result = logic.set_booking_tags(self.booking.id, [self.project_tag.name])
        self.assertEqual([t['id'] for t in result['tags']], [self.project_tag.pk])

    def test_replaces_existing_tags_not_additive(self):
        self.booking.tags.set([self.client_tag])
        result = logic.set_booking_tags(self.booking.id, [self.project_tag.pk])
        self.assertEqual([t['id'] for t in result['tags']], [self.project_tag.pk])

    def test_empty_list_clears_tags(self):
        self.booking.tags.set([self.project_tag])
        result = logic.set_booking_tags(self.booking.id, [])
        self.assertEqual(result['tags'], [])

    def test_unknown_booking_rejected(self):
        with self.assertRaises(ValueError):
            logic.set_booking_tags(999999, [self.project_tag.name])

    def test_unknown_tag_rejected(self):
        with self.assertRaises(ValueError):
            logic.set_booking_tags(self.booking.id, ["Nichtvorhanden"])


class TimeEntryTestCase(McpTestDataMixin, TestCase):
    def test_create_time_entry_happy_path(self):
        result = logic.create_time_entry(
            client="Acme GmbH", date="2026-07-01", duration=1.5, hourly_rate=100, description="Beratung",
        )
        self.assertEqual(result['duration'], '1.50')
        self.assertEqual(result['amount'], '150.00')
        self.assertFalse(result['billed'])

    def test_zero_duration_rejected(self):
        with self.assertRaises(ValueError):
            logic.create_time_entry(client="Acme GmbH", date="2026-07-01", duration=0, hourly_rate=100, description="x")

    def test_negative_rate_rejected(self):
        with self.assertRaises(ValueError):
            logic.create_time_entry(client="Acme GmbH", date="2026-07-01", duration=1, hourly_rate=-5, description="x")

    def test_unknown_client_rejected(self):
        with self.assertRaises(ValueError):
            logic.create_time_entry(client="Ghost", date="2026-07-01", duration=1, hourly_rate=10, description="x")

    def test_create_resolves_client_by_id(self):
        result = logic.create_time_entry(
            client=self.client_obj.pk, date="2026-07-01", duration=1, hourly_rate=10, description="x",
        )
        self.assertEqual(result['client'], "Acme GmbH")

    def test_empty_description_rejected(self):
        with self.assertRaises(ValueError):
            logic.create_time_entry(client="Acme GmbH", date="2026-07-01", duration=1, hourly_rate=10, description=" ")

    def test_tags_assigned_by_name(self):
        result = logic.create_time_entry(
            client="Acme GmbH", date="2026-07-01", duration=1, hourly_rate=10, description="x",
            tags=[self.project_tag.name],
        )
        self.assertEqual([t['id'] for t in result['tags']], [self.project_tag.pk])

    def test_no_tags_gives_empty_list(self):
        result = logic.create_time_entry(
            client="Acme GmbH", date="2026-07-01", duration=1, hourly_rate=10, description="x",
        )
        self.assertEqual(result['tags'], [])

    def test_unknown_tag_rejected(self):
        with self.assertRaises(ValueError):
            logic.create_time_entry(
                client="Acme GmbH", date="2026-07-01", duration=1, hourly_rate=10, description="x",
                tags=["Nichtvorhanden"],
            )

    def test_update_partial_fields_only(self):
        entry = TimeEntry.objects.create(
            client=self.client_obj, date=date(2026, 7, 1), duration=Decimal('1.00'),
            hourly_rate=Decimal('50.00'), description="Original",
        )
        result = logic.update_time_entry(entry.id, billed=True)
        self.assertTrue(result['billed'])
        self.assertEqual(result['description'], "Original")

    def test_update_not_found_rejected(self):
        with self.assertRaises(ValueError):
            logic.update_time_entry(999999, billed=True)

    def test_update_resolves_client_by_name(self):
        other_client = Client.objects.create(name="Beta AG")
        entry = TimeEntry.objects.create(
            client=self.client_obj, date=date(2026, 7, 1), duration=Decimal('1.00'),
            hourly_rate=Decimal('50.00'), description="Original",
        )
        result = logic.update_time_entry(entry.id, client="Beta AG")
        self.assertEqual(result['client'], "Beta AG")

    def test_update_resolves_client_by_id(self):
        other_client = Client.objects.create(name="Beta AG")
        entry = TimeEntry.objects.create(
            client=self.client_obj, date=date(2026, 7, 1), duration=Decimal('1.00'),
            hourly_rate=Decimal('50.00'), description="Original",
        )
        result = logic.update_time_entry(entry.id, client=other_client.pk)
        self.assertEqual(result['client'], "Beta AG")

    def test_list_time_entries_filters(self):
        TimeEntry.objects.create(
            client=self.client_obj, date=date(2026, 7, 1), duration=Decimal('1.00'),
            hourly_rate=Decimal('50.00'), description="A", billed=True,
        )
        TimeEntry.objects.create(
            client=self.client_obj, date=date(2026, 7, 2), duration=Decimal('1.00'),
            hourly_rate=Decimal('50.00'), description="B", billed=False,
        )
        self.assertEqual(len(logic.list_time_entries(billed=True)), 1)
        self.assertEqual(len(logic.list_time_entries(billed=False)), 1)
        self.assertEqual(len(logic.list_time_entries(client="Acme GmbH")), 2)
        self.assertEqual(len(logic.list_time_entries(client=self.client_obj.pk)), 2)

    def test_list_time_entries_result_fields_and_amount(self):
        TimeEntry.objects.create(
            client=self.client_obj, date=date(2026, 7, 1), duration=Decimal('1.50'),
            hourly_rate=Decimal('100.00'), description="A",
        )
        result = logic.list_time_entries()
        self.assertEqual(len(result), 1)
        entry = result[0]
        self.assertEqual(
            set(entry),
            {'id', 'client', 'date', 'duration', 'hourly_rate', 'amount', 'description', 'notes', 'billed', 'tags'},
        )
        self.assertEqual(entry['amount'], '150.00')

    def test_list_time_entries_sorted_newest_first(self):
        older = TimeEntry.objects.create(
            client=self.client_obj, date=date(2026, 7, 1), duration=Decimal('1.00'),
            hourly_rate=Decimal('50.00'), description="Older",
        )
        newer = TimeEntry.objects.create(
            client=self.client_obj, date=date(2026, 7, 2), duration=Decimal('1.00'),
            hourly_rate=Decimal('50.00'), description="Newer",
        )
        result = logic.list_time_entries()
        self.assertEqual([e['id'] for e in result], [newer.id, older.id])

    def test_list_time_entries_limit_restricts_result_count(self):
        for i in range(3):
            TimeEntry.objects.create(
                client=self.client_obj, date=date(2026, 7, 1 + i), duration=Decimal('1.00'),
                hourly_rate=Decimal('50.00'), description=f"Entry {i}",
            )
        result = logic.list_time_entries(limit=2)
        self.assertEqual(len(result), 2)

    def test_list_time_entries_zero_limit_rejected(self):
        with self.assertRaises(ValueError):
            logic.list_time_entries(limit=0)

    def test_list_time_entries_invalid_limit_rejected(self):
        with self.assertRaises(ValueError):
            logic.list_time_entries(limit="abc")

    def test_list_time_entries_filter_by_tag(self):
        tagged = TimeEntry.objects.create(
            client=self.client_obj, date=date(2026, 7, 1), duration=Decimal('1.00'),
            hourly_rate=Decimal('50.00'), description="Tagged",
        )
        tagged.tags.set([self.project_tag])
        TimeEntry.objects.create(
            client=self.client_obj, date=date(2026, 7, 2), duration=Decimal('1.00'),
            hourly_rate=Decimal('50.00'), description="Untagged",
        )
        result = logic.list_time_entries(tag=self.project_tag.name)
        self.assertEqual([e['id'] for e in result], [tagged.id])

    def test_list_time_entries_filter_by_tag_kind(self):
        tagged = TimeEntry.objects.create(
            client=self.client_obj, date=date(2026, 7, 1), duration=Decimal('1.00'),
            hourly_rate=Decimal('50.00'), description="Tagged",
        )
        tagged.tags.set([self.client_tag])
        result = logic.list_time_entries(tag_kind='kunde')
        self.assertEqual([e['id'] for e in result], [tagged.id])

    def test_list_time_entries_unknown_tag_filter_raises(self):
        with self.assertRaises(ValueError):
            logic.list_time_entries(tag="Nichtvorhanden")

    def test_list_time_entries_unknown_client_filter_raises(self):
        with self.assertRaises(ValueError):
            logic.list_time_entries(client="Nichtvorhanden")


class SetTimeEntryTagsTestCase(McpTestDataMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.entry = TimeEntry.objects.create(
            client=self.client_obj, date=date(2026, 7, 1), duration=Decimal('1.00'),
            hourly_rate=Decimal('50.00'), description="Beratung",
        )

    def test_sets_tags_by_name(self):
        result = logic.set_time_entry_tags(self.entry.id, [self.project_tag.name])
        self.assertEqual([t['id'] for t in result['tags']], [self.project_tag.pk])

    def test_replaces_existing_tags_not_additive(self):
        self.entry.tags.set([self.client_tag])
        result = logic.set_time_entry_tags(self.entry.id, [self.project_tag.pk])
        self.assertEqual([t['id'] for t in result['tags']], [self.project_tag.pk])

    def test_empty_list_clears_tags(self):
        self.entry.tags.set([self.project_tag])
        result = logic.set_time_entry_tags(self.entry.id, [])
        self.assertEqual(result['tags'], [])

    def test_unknown_entry_rejected(self):
        with self.assertRaises(ValueError):
            logic.set_time_entry_tags(999999, [self.project_tag.name])

    def test_unknown_tag_rejected(self):
        with self.assertRaises(ValueError):
            logic.set_time_entry_tags(self.entry.id, ["Nichtvorhanden"])


class RecurringSeriesTestCase(McpTestDataMixin, TestCase):
    def test_create_generates_bookings(self):
        result = logic.create_recurring_series(
            description="Miete", amount=-950, interval="monthly", start_date="2026-01-01",
            category="Miete", end_date="2026-03-01",
        )
        self.assertEqual(result['generated_bookings'], 3)
        self.assertEqual(result['booking_count'], 3)
        self.assertEqual(Booking.objects.filter(series_id=result['id']).count(), 3)

    def test_create_without_generation(self):
        result = logic.create_recurring_series(
            description="Miete", amount=-950, interval="monthly", start_date="2026-01-01",
            category="Miete", end_date="2026-03-01", generate_bookings=False,
        )
        self.assertNotIn('generated_bookings', result)
        self.assertEqual(Booking.objects.filter(series_id=result['id']).count(), 0)

    def test_invalid_interval_rejected(self):
        with self.assertRaises(ValueError):
            logic.create_recurring_series(
                description="x", amount=10, interval="daily", start_date="2026-01-01", category="Miete",
            )

    def test_end_before_start_rejected(self):
        with self.assertRaises(ValueError):
            logic.create_recurring_series(
                description="x", amount=10, interval="monthly", start_date="2026-02-01",
                category="Miete", end_date="2026-01-01",
            )

    def test_zero_amount_rejected(self):
        with self.assertRaises(ValueError):
            logic.create_recurring_series(
                description="x", amount=0, interval="monthly", start_date="2026-01-01", category="Miete",
            )

    def test_unknown_category_rejected(self):
        with self.assertRaises(ValueError):
            logic.create_recurring_series(
                description="x", amount=10, interval="monthly", start_date="2026-01-01", category="Unbekannt",
            )

    def test_list_recurring_series(self):
        RecurringSeries.objects.create(
            description="Serie1", amount=Decimal('-10'), interval='monthly',
            start_date=date(2026, 1, 1), category=self.expense_category,
        )
        self.assertEqual(len(logic.list_recurring_series()), 1)

    def test_list_recurring_series_includes_booking_count(self):
        series = RecurringSeries.objects.create(
            description="Serie1", amount=Decimal('-10'), interval='monthly',
            start_date=date(2026, 1, 1), category=self.expense_category,
        )
        Booking.objects.create(
            date=date(2026, 1, 1), description="Serie1", amount=Decimal('-10'),
            category=self.expense_category, series=series,
        )
        result = logic.list_recurring_series()
        self.assertEqual(result[0]['booking_count'], 1)

    def test_list_recurring_series_filters_by_category(self):
        RecurringSeries.objects.create(
            description="Miete", amount=Decimal('-10'), interval='monthly',
            start_date=date(2026, 1, 1), category=self.expense_category,
        )
        RecurringSeries.objects.create(
            description="Gehalt", amount=Decimal('10'), interval='monthly',
            start_date=date(2026, 1, 1), category=self.income_category,
        )
        result = logic.list_recurring_series(category="Gehalt")
        self.assertEqual([r['description'] for r in result], ["Gehalt"])

    def test_list_recurring_series_filters_by_interval(self):
        RecurringSeries.objects.create(
            description="Miete", amount=Decimal('-10'), interval='monthly',
            start_date=date(2026, 1, 1), category=self.expense_category,
        )
        RecurringSeries.objects.create(
            description="Versicherung", amount=Decimal('-100'), interval='yearly',
            start_date=date(2026, 1, 1), category=self.expense_category,
        )
        result = logic.list_recurring_series(interval="yearly")
        self.assertEqual([r['description'] for r in result], ["Versicherung"])

    def test_list_recurring_series_invalid_interval_rejected(self):
        with self.assertRaises(ValueError):
            logic.list_recurring_series(interval="daily")

    def test_list_recurring_series_respects_limit_and_order(self):
        RecurringSeries.objects.create(
            description="Aelter", amount=Decimal('-10'), interval='monthly',
            start_date=date(2026, 1, 1), category=self.expense_category,
        )
        RecurringSeries.objects.create(
            description="Neuer", amount=Decimal('-10'), interval='monthly',
            start_date=date(2026, 1, 1), category=self.expense_category,
        )
        result = logic.list_recurring_series(limit=1)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['description'], "Neuer")

    def test_extend_creates_missing_bookings(self):
        series = RecurringSeries.objects.create(
            description="Miete", amount=Decimal('-100'), interval='monthly',
            start_date=date(2026, 1, 1), end_date=date(2026, 3, 1),
            category=self.expense_category,
        )
        create_series_bookings(series)
        self.assertEqual(series.bookings.count(), 3)

        result = logic.extend_recurring_series(series.id, "2026-06-01")
        self.assertEqual(result['end_date'], "2026-06-01")
        self.assertEqual(result['generated_bookings'], 3)
        self.assertFalse(result['capped_to_max_end_date'])

        series.refresh_from_db()
        self.assertEqual(series.end_date, date(2026, 6, 1))
        self.assertEqual(series.bookings.count(), 6)

    def test_extend_rejects_shortening(self):
        series = RecurringSeries.objects.create(
            description="Miete", amount=Decimal('-100'), interval='monthly',
            start_date=date(2026, 1, 1), end_date=date(2026, 6, 1),
            category=self.expense_category,
        )
        with self.assertRaises(ValueError):
            logic.extend_recurring_series(series.id, "2026-03-01")

    def test_extend_rejects_archived_series(self):
        series = RecurringSeries.objects.create(
            description="Miete", amount=Decimal('-100'), interval='monthly',
            start_date=date(2026, 1, 1), end_date=date(2026, 3, 1),
            category=self.expense_category, archived=True,
        )
        with self.assertRaises(ValueError):
            logic.extend_recurring_series(series.id, "2026-09-01")

    def test_extend_caps_at_ten_years(self):
        series = RecurringSeries.objects.create(
            description="Miete", amount=Decimal('-100'), interval='yearly',
            start_date=date(2026, 1, 1), end_date=date(2027, 1, 1),
            category=self.expense_category,
        )
        result = logic.extend_recurring_series(series.id, "2060-01-01")
        self.assertTrue(result['capped_to_max_end_date'])

        series.refresh_from_db()
        self.assertEqual(series.end_date, date(2026, 1, 1) + timedelta(days=3650))

    def test_extend_unknown_series_rejected(self):
        with self.assertRaises(ValueError):
            logic.extend_recurring_series(999999, "2026-09-01")


@override_settings(MEDIA_ROOT=TEMP_MEDIA_ROOT)
class SeriesAttachmentTestCase(McpTestDataMixin, TestCase):
    PDF_BYTES = (
        b'%PDF-1.4\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<< /Type /Catalog >>\nendobj\n'
        b'trailer\n<< /Root 1 0 R >>\n%%EOF'
    )

    def setUp(self):
        super().setUp()
        self.series = RecurringSeries.objects.create(
            description="Miete", amount=Decimal('-950'), interval='monthly',
            start_date=date(2026, 1, 1), category=self.expense_category,
        )

    def tearDown(self):
        for attachment in Attachment.objects.all():
            if attachment.file and os.path.isfile(attachment.file.path):
                os.remove(attachment.file.path)
        Attachment.objects.all().delete()

    def test_list_series_attachments(self):
        handle_upload(SimpleUploadedFile("vertrag.pdf", self.PDF_BYTES), self.series)

        result = logic.list_series_attachments(self.series.id)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['filename'], "vertrag.pdf")
        self.assertIn('url', result[0])

    def test_list_series_attachments_empty(self):
        self.assertEqual(logic.list_series_attachments(self.series.id), [])

    def test_list_series_attachments_unknown_series_rejected(self):
        with self.assertRaises(ValueError):
            logic.list_series_attachments(999999)


@override_settings(MEDIA_ROOT=TEMP_MEDIA_ROOT)
class BookingAttachmentTestCase(McpTestDataMixin, TestCase):
    # Minimal but valid PDF header/trailer, so python-magic detects it as
    # application/pdf without needing a real invoice file on disk.
    PDF_BYTES = (
        b'%PDF-1.4\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<< /Type /Catalog >>\nendobj\n'
        b'trailer\n<< /Root 1 0 R >>\n%%EOF'
    )

    def setUp(self):
        super().setUp()
        self.booking = Booking.objects.create(
            date=date(2026, 8, 1), description="Miete August", amount=Decimal('-950'),
            status='planned', category=self.expense_category,
        )

    def tearDown(self):
        for attachment in Attachment.objects.all():
            if attachment.file and os.path.isfile(attachment.file.path):
                os.remove(attachment.file.path)
        Attachment.objects.all().delete()

    @staticmethod
    def _b64(data):
        return base64.b64encode(data).decode('ascii')

    def test_add_attachment_happy_path(self):
        result = logic.add_booking_attachment(
            self.booking.id, "rechnung.pdf", self._b64(self.PDF_BYTES)
        )
        self.assertEqual(result['filename'], "rechnung.pdf")
        self.assertEqual(result['mime_type'], "application/pdf")
        self.assertIn('attachment_id', result)
        self.assertIn('file_size_display', result)
        self.assertTrue(Attachment.objects.filter(pk=result['attachment_id']).exists())

    def test_add_attachment_invalid_base64_rejected(self):
        with self.assertRaises(ValueError):
            logic.add_booking_attachment(self.booking.id, "rechnung.pdf", "not-valid-base64!!")

    def test_add_attachment_unknown_booking_rejected(self):
        with self.assertRaises(ValueError):
            logic.add_booking_attachment(999999, "rechnung.pdf", self._b64(self.PDF_BYTES))

    def test_add_attachment_too_large_rejected(self):
        # Exceeds MCP_MAX_ATTACHMENT_SIZE_MB (2 MB) though well under the
        # server-wide MAX_UPLOAD_SIZE_MB (10 MB) - the MCP-specific cap must
        # reject it before handle_upload even runs.
        big = b'%PDF-1.4\n' + b'x' * (3 * 1024 * 1024)
        with self.assertRaises(ValueError) as ctx:
            logic.add_booking_attachment(self.booking.id, "big.pdf", self._b64(big))
        self.assertIn("groß", str(ctx.exception))

    def test_add_attachment_disallowed_type_rejected(self):
        exe_bytes = b'MZ' + b'\x00' * 98  # PE header -> application/x-dosexec
        with self.assertRaises(ValueError):
            logic.add_booking_attachment(self.booking.id, "virus.exe", self._b64(exe_bytes))

    def test_list_booking_attachments(self):
        logic.add_booking_attachment(self.booking.id, "rechnung.pdf", self._b64(self.PDF_BYTES))
        result = logic.list_booking_attachments(self.booking.id)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['filename'], "rechnung.pdf")
        self.assertIn('url', result[0])

    def test_list_booking_attachments_unknown_booking_rejected(self):
        with self.assertRaises(ValueError):
            logic.list_booking_attachments(999999)

    def test_delete_booking_attachment(self):
        result = logic.add_booking_attachment(
            self.booking.id, "rechnung.pdf", self._b64(self.PDF_BYTES)
        )
        delete_result = logic.delete_booking_attachment(result['attachment_id'])
        self.assertTrue(delete_result['success'])
        self.assertFalse(Attachment.objects.filter(pk=result['attachment_id']).exists())

    def test_delete_booking_attachment_not_found_rejected(self):
        with self.assertRaises(ValueError):
            logic.delete_booking_attachment(999999)

    def test_attachment_count_surfaced_in_list_planned_bookings(self):
        logic.add_booking_attachment(self.booking.id, "rechnung.pdf", self._b64(self.PDF_BYTES))
        result = logic.list_planned_bookings()
        item = next(b for b in result if b['id'] == self.booking.id)
        self.assertEqual(item['attachment_count'], 1)

    def test_attachment_count_zero_when_no_attachment(self):
        result = logic.list_planned_bookings()
        item = next(b for b in result if b['id'] == self.booking.id)
        self.assertEqual(item['attachment_count'], 0)


@override_settings(MEDIA_ROOT=TEMP_MEDIA_ROOT)
class ExpenseClaimTestCase(TestCase):
    PDF_BYTES = BookingAttachmentTestCase.PDF_BYTES
    # 1x1 PNG
    PNG_BYTES = base64.b64decode(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=='
    )

    def tearDown(self):
        for attachment in Attachment.objects.all():
            if attachment.file and os.path.isfile(attachment.file.path):
                os.remove(attachment.file.path)
        Attachment.objects.all().delete()

    @staticmethod
    def _b64(data):
        return base64.b64encode(data).decode('ascii')

    def _create(self, **overrides):
        kwargs = dict(
            date='2026-12-12', amount=82.14, description='Tankstelle Landshut',
            filename='tankbeleg.png', content_base64=self._b64(self.PNG_BYTES),
            notes='48,3 l Super E10',
        )
        kwargs.update(overrides)
        return logic.create_expense_claim(**kwargs)

    def test_creates_pending_claim_with_receipt(self):
        result = self._create()
        claim = ExpenseClaim.objects.get(pk=result['id'])
        self.assertEqual(claim.status, ExpenseClaim.STATUS_PENDING)
        self.assertEqual(claim.amount, Decimal('82.14'))
        self.assertEqual(claim.date, date(2026, 12, 12))
        self.assertEqual(claim.notes, '48,3 l Super E10')
        self.assertEqual(result['attachment_count'], 1)
        attachment = Attachment.objects.get()
        self.assertEqual(attachment.content_object, claim)
        self.assertEqual(attachment.mime_type, 'image/png')

    def test_pdf_receipt_accepted(self):
        result = self._create(filename='beleg.pdf', content_base64=self._b64(self.PDF_BYTES))
        self.assertEqual(result['attachment_count'], 1)

    def test_receipt_larger_than_booking_attachment_cap_accepted(self):
        big = self.PDF_BYTES + b'x' * (3 * 1024 * 1024)
        result = self._create(filename='scan.pdf', content_base64=self._b64(big))
        self.assertEqual(result['attachment_count'], 1)

    def test_receipt_over_upload_limit_rejected(self):
        with override_settings(MAX_UPLOAD_SIZE_MB=1):
            big = self.PDF_BYTES + b'x' * (2 * 1024 * 1024)
            with self.assertRaises(ValueError):
                self._create(filename='scan.pdf', content_base64=self._b64(big))
        self.assertFalse(ExpenseClaim.objects.exists())

    def test_disallowed_type_rejected_and_nothing_saved(self):
        with self.assertRaises(ValueError):
            self._create(filename='notiz.txt', content_base64=self._b64(b'nur text'))
        self.assertFalse(ExpenseClaim.objects.exists())
        self.assertFalse(Attachment.objects.exists())

    def test_invalid_base64_rejected(self):
        with self.assertRaises(ValueError):
            self._create(content_base64='kein base64!!')
        self.assertFalse(ExpenseClaim.objects.exists())

    def test_non_positive_amount_rejected(self):
        for amount in (0, -5):
            with self.assertRaises(ValueError):
                self._create(amount=amount)
        self.assertFalse(ExpenseClaim.objects.exists())

    def test_empty_description_and_bad_date_rejected(self):
        with self.assertRaises(ValueError):
            self._create(description='  ')
        with self.assertRaises(ValueError):
            self._create(date='12.12.2026')
        self.assertFalse(ExpenseClaim.objects.exists())

    def test_same_receipt_twice_rejected(self):
        first = self._create()
        with self.assertRaises(ValueError) as ctx:
            self._create()
        self.assertIn(str(first['id']), str(ctx.exception))
        self.assertEqual(ExpenseClaim.objects.count(), 1)

    def test_same_date_and_amount_with_other_receipt_allowed(self):
        self._create()
        self._create(filename='beleg.pdf', content_base64=self._b64(self.PDF_BYTES))
        self.assertEqual(ExpenseClaim.objects.count(), 2)

    def test_add_attachment_to_pending_claim(self):
        claim = self._create()
        result = logic.add_expense_claim_attachment(
            claim['id'], 'rueckseite.pdf', self._b64(self.PDF_BYTES)
        )
        self.assertEqual(result['filename'], 'rueckseite.pdf')
        self.assertEqual(logic.list_expense_claims()[0]['attachment_count'], 2)

    def test_add_attachment_to_submitted_claim_rejected(self):
        claim = self._create()
        ExpenseClaim.objects.filter(pk=claim['id']).update(status=ExpenseClaim.STATUS_SUBMITTED)
        with self.assertRaises(ValueError):
            logic.add_expense_claim_attachment(claim['id'], 'x.pdf', self._b64(self.PDF_BYTES))

    def test_add_attachment_unknown_claim_rejected(self):
        with self.assertRaises(ValueError):
            logic.add_expense_claim_attachment(999999, 'x.pdf', self._b64(self.PDF_BYTES))

    def test_list_expense_claims_filters(self):
        self._create()
        self._create(date='2026-11-02', amount=40, filename='b.pdf',
                     content_base64=self._b64(self.PDF_BYTES))
        ExpenseClaim.objects.filter(date=date(2026, 11, 2)).update(
            status=ExpenseClaim.STATUS_REIMBURSED
        )
        self.assertEqual(len(logic.list_expense_claims()), 2)
        pending = logic.list_expense_claims(status='pending')
        self.assertEqual([c['date'] for c in pending], ['2026-12-12'])
        self.assertEqual(len(logic.list_expense_claims(date_from='2026-12-01')), 1)
        self.assertEqual(len(logic.list_expense_claims(limit=1)), 1)
        with self.assertRaises(ValueError):
            logic.list_expense_claims(status='bezahlt')

    def test_tool_annotations(self):
        tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
        self.assertFalse(tools['create_expense_claim'].annotations.readOnlyHint)
        self.assertFalse(tools['create_expense_claim'].annotations.destructiveHint)
        self.assertFalse(tools['add_expense_claim_attachment'].annotations.readOnlyHint)
        self.assertTrue(tools['list_expense_claims'].annotations.readOnlyHint)


class ServerToolRegistrationTestCase(SimpleTestCase):
    def test_all_tools_registered(self):
        tools = asyncio.run(mcp.list_tools())
        names = {t.name for t in tools}
        expected = {
            'create_booking', 'list_planned_bookings', 'list_due_bookings', 'list_categories',
            'list_tags', 'set_booking_tags', 'set_time_entry_tags',
            'list_clients', 'list_time_entries', 'create_time_entry', 'update_time_entry',
            'list_recurring_series', 'create_recurring_series', 'extend_recurring_series',
            'add_booking_attachment', 'list_booking_attachments', 'delete_booking_attachment',
            'list_series_attachments',
            'create_expense_claim', 'add_expense_claim_attachment', 'list_expense_claims',
        }
        self.assertEqual(names, expected)


async def _ping(request):
    return PlainTextResponse("ok")


def _auth_test_client():
    app = Starlette(routes=[Route("/ping", _ping)])
    return TestClient(OAuthBearerMiddleware(app))


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


RESOURCE_METADATA = "https://mp.angerlabs.de/.well-known/oauth-protected-resource/mcp"


# TransactionTestCase: the Starlette TestClient runs the app in another thread,
# which must see the committed token rows.
@override_settings(MCP_REQUIRE_HTTPS=False, MCP_ACCESS_TOKEN="static-token")
class OAuthBearerMiddlewareTestCase(TransactionTestCase):
    def test_missing_token_is_401_with_resource_metadata(self):
        response = _auth_test_client().get("/ping")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(
            response.headers["www-authenticate"], f'Bearer resource_metadata="{RESOURCE_METADATA}"',
        )

    def test_unknown_token_is_invalid_token(self):
        response = _auth_test_client().get("/ping", headers=_bearer("nope"))
        self.assertEqual(response.status_code, 401)
        self.assertEqual(
            response.headers["www-authenticate"],
            f'Bearer resource_metadata="{RESOURCE_METADATA}", error="invalid_token"',
        )

    def test_expired_token_rejected(self):
        token = create_access_token(expires_in=-60)
        response = _auth_test_client().get("/ping", headers=_bearer(token))
        self.assertEqual(response.status_code, 401)
        self.assertIn('error="invalid_token"', response.headers["www-authenticate"])

    def test_wrong_scope_rejected(self):
        token = create_access_token(scope="read")
        response = _auth_test_client().get("/ping", headers=_bearer(token))
        self.assertEqual(response.status_code, 401)
        self.assertIn('error="invalid_token"', response.headers["www-authenticate"])

    def test_inactive_user_rejected(self):
        token = create_access_token(is_active=False)
        response = _auth_test_client().get("/ping", headers=_bearer(token))
        self.assertEqual(response.status_code, 401)

    def test_valid_token_accepted(self):
        token = create_access_token()
        response = _auth_test_client().get("/ping", headers=_bearer(token))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, "ok")

    def test_query_string_token_not_accepted(self):
        token = create_access_token()
        for value in (token, "static-token"):
            response = _auth_test_client().get(f"/ping?token={value}")
            self.assertEqual(response.status_code, 401)

    def test_static_token_not_accepted_for_mcp(self):
        response = _auth_test_client().get("/ping", headers=_bearer("static-token"))
        self.assertEqual(response.status_code, 401)

    def test_no_store_header_present_on_success(self):
        token = create_access_token()
        response = _auth_test_client().get("/ping", headers=_bearer(token))
        self.assertEqual(response.headers.get("cache-control"), "no-store")

    def test_no_store_header_present_on_rejection(self):
        response = _auth_test_client().get("/ping")
        self.assertEqual(response.headers.get("cache-control"), "no-store")

    @override_settings(MCP_ACCESS_TOKEN="")
    def test_works_without_static_token_configured(self):
        token = create_access_token()
        response = _auth_test_client().get("/ping", headers=_bearer(token))
        self.assertEqual(response.status_code, 200)


@override_settings(MCP_REQUIRE_HTTPS=True)
class OAuthBearerMiddlewareHttpsTestCase(TransactionTestCase):
    def test_plain_http_rejected_when_https_required(self):
        token = create_access_token()
        response = _auth_test_client().get("/ping", headers=_bearer(token))
        self.assertEqual(response.status_code, 403)

    def test_forwarded_https_header_accepted(self):
        token = create_access_token()
        response = _auth_test_client().get(
            "/ping", headers={**_bearer(token), "X-Forwarded-Proto": "https"},
        )
        self.assertEqual(response.status_code, 200)


MCP_HEADERS = {
    "Authorization": "Bearer test-access-token",
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}
INIT_REQUEST = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}


@override_settings(MCP_REQUIRE_HTTPS=False)
class SharedAsgiAppTestCase(TransactionTestCase):
    """config.asgi.application: /mcp -> MCP app, everything else -> Django."""

    def setUp(self):
        create_access_token()

    def _client(self, **kwargs):
        from config.asgi import ProtocolRouter, django_asgi_app
        from mcp_server.app import build_mcp_asgi_app

        # FastMCP's session manager can only run() once per instance, so give
        # every test client its own.
        mcp._session_manager = None
        application = ProtocolRouter(django_asgi_app, build_mcp_asgi_app())
        return TestClient(application, base_url="http://localhost", **kwargs)

    def test_django_path_routed_to_django(self):
        with self._client() as client:
            self.assertEqual(client.get("/accounts/login/").status_code, 200)

    def test_mcp_without_token_is_401(self):
        with self._client() as client:
            for path in ("/mcp", "/mcp/"):
                response = client.post(path, json=INIT_REQUEST, follow_redirects=False)
                self.assertEqual(response.status_code, 401)

    def test_initialize_and_tools_list_without_redirect(self):
        with self._client() as client:
            for path in ("/mcp", "/mcp/"):
                response = client.post(
                    path, json=INIT_REQUEST, headers=MCP_HEADERS, follow_redirects=False,
                )
                self.assertEqual(response.status_code, 200, path)
                self.assertEqual(response.json()["result"]["serverInfo"]["name"], "MoneyPlan")

                response = client.post(
                    path, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                    headers=MCP_HEADERS, follow_redirects=False,
                )
                self.assertEqual(response.status_code, 200, path)
                names = {t["name"] for t in response.json()["result"]["tools"]}
                self.assertIn("create_booking", names)

    def test_unknown_host_rejected_by_dns_rebinding_protection(self):
        with self._client() as client:
            response = client.post(
                "/mcp", json=INIT_REQUEST, headers={**MCP_HEADERS, "Host": "evil.example.com"},
            )
            self.assertEqual(response.status_code, 421)

    def test_production_host_accepted(self):
        with self._client() as client:
            response = client.post(
                "/mcp", json=INIT_REQUEST, headers={**MCP_HEADERS, "Host": "mp.angerlabs.de"},
            )
            self.assertEqual(response.status_code, 200)

    @override_settings(MCP_REQUIRE_HTTPS=True)
    def test_plain_http_is_403_when_https_required(self):
        with self._client() as client:
            response = client.post("/mcp", json=INIT_REQUEST, headers=MCP_HEADERS)
            self.assertEqual(response.status_code, 403)
