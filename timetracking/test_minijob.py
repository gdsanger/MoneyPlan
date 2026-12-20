"""Tests für den Minijob-Zeitnachweis."""
from datetime import date, time
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from timetracking.models import MinijobShift, MinijobSettings, MinijobBalanceAdjustment
from timetracking.services import get_minijob_month, get_minijob_balance, format_signed_hours


class MinijobTests(TestCase):
    def setUp(self):
        User.objects.create_user('u', password='p')
        self.client.login(username='u', password='p')

    def shift(self, d, start, end, pause=0):
        return MinijobShift.objects.create(date=d, start_time=start, end_time=end, break_minutes=pause)

    def test_defaults_and_limit_hours(self):
        s = MinijobSettings.get()
        self.assertEqual(s.hourly_rate, 25)
        self.assertEqual(s.limit_hours, Decimal('12.00'))

    def test_shift_duration_with_break_and_midnight(self):
        self.assertEqual(self.shift(date(2026, 11, 2), time(9), time(13, 30), 30).minutes, 240)
        self.assertEqual(self.shift(date(2026, 11, 3), time(22), time(2)).minutes, 240)

    def test_month_within_limit(self):
        self.shift(date(2026, 11, 2), time(9), time(15))  # 6h
        d = get_minijob_month(2026, 11)
        self.assertEqual(d['total_hours'], Decimal('6.00'))
        self.assertEqual(d['over_hours'], Decimal('0.00'))
        self.assertEqual(d['covered_amount'], Decimal('150.00'))

    def test_month_over_limit(self):
        self.shift(date(2026, 11, 2), time(8), time(16))   # 8h
        self.shift(date(2026, 11, 9), time(8), time(16))   # 8h
        self.shift(date(2026, 12, 1), time(8), time(16))   # anderer Monat
        d = get_minijob_month(2026, 11)
        self.assertEqual(d['total_hours'], Decimal('16.00'))
        self.assertEqual(d['over_hours'], Decimal('4.00'))
        self.assertEqual(d['over_amount'], Decimal('100.00'))
        self.assertEqual(d['covered_amount'], Decimal('300.00'))

    def test_views(self):
        r = self.client.post(reverse('timetracking:minijob_create'), {
            'date': '2026-11-05', 'start_time': '09:00', 'end_time': '12:00',
            'break_minutes': 0, 'notes': 'Test'})
        self.assertEqual(r.status_code, 302)
        r = self.client.get(reverse('timetracking:minijob'), {'month': '2026-11'})
        self.assertContains(r, '3h 00min')
        r = self.client.get(reverse('timetracking:minijob_export'), {'month': '2026-11'})
        self.assertContains(r, '05.11.2026')
        self.assertEqual(self.client.get(reverse('timetracking:minijob_settings')).status_code, 200)
        s = MinijobShift.objects.get()
        self.assertEqual(self.client.get(reverse('timetracking:minijob_edit', args=[s.pk])).status_code, 200)
        self.client.post(reverse('timetracking:minijob_delete', args=[s.pk]))
        self.assertEqual(MinijobShift.objects.count(), 0)


class MinijobPrintNameTests(TestCase):
    def setUp(self):
        User.objects.create_user('u', password='p')
        self.client.login(username='u', password='p')

    def test_name_in_settings_print_and_csv(self):
        r = self.client.post(reverse('timetracking:minijob_settings'), {
            'full_name': 'Max Mustermann', 'employer': 'Firma X',
            'hourly_rate': '25.00', 'monthly_limit': '300.00'})
        self.assertEqual(r.status_code, 302)
        r = self.client.get(reverse('timetracking:minijob'), {'month': '2026-11'})
        self.assertContains(r, 'Max Mustermann')
        self.assertContains(r, 'mobile-quick-actions')  # Element existiert, wird im Druck ausgeblendet
        self.assertContains(r, '.mobile-quick-actions')  # ... per Print-CSS
        r = self.client.get(reverse('timetracking:minijob_export'), {'month': '2026-11'})
        self.assertContains(r, 'Max Mustermann')


class MinijobPrintHidesInvoiceTests(TestCase):
    def test_overage_card_not_printed(self):
        User.objects.create_user('u', password='p')
        self.client.login(username='u', password='p')
        r = self.client.get(reverse('timetracking:minijob'), {'month': '2026-11'})
        self.assertContains(r, '<div class="col-md-4 no-print"><div class="card')
        self.assertContains(r, 'Rechnung Gewerbe')  # am Bildschirm weiterhin sichtbar


class MinijobBalanceTests(TestCase):
    """Arbeitszeitkonto: Saldovortrag von Plus-/Minusstunden in den Folgemonat."""

    def setUp(self):
        User.objects.create_user('u', password='p')
        self.client.login(username='u', password='p')
        s = MinijobSettings.get()  # Soll 12 h
        s.account_start = date(2027, 1, 15)  # wird auf Monatsersten normalisiert
        s.opening_balance = Decimal('2.00')
        s.save()

    def shift(self, d, start, end):
        return MinijobShift.objects.create(date=d, start_time=start, end_time=end)

    def test_inactive_without_start(self):
        s = MinijobSettings.get()
        s.account_start = None
        s.save()
        self.assertIsNone(get_minijob_balance(2027, 1))
        self.assertIsNone(get_minijob_month(2027, 1)['balance'])

    def test_month_before_start(self):
        self.assertEqual(MinijobSettings.get().account_start, date(2027, 1, 1))
        self.assertIsNone(get_minijob_balance(2026, 12))

    def test_carry_forward_example(self):
        self.shift(date(2027, 1, 4), time(8), time(16))    # 8h
        self.shift(date(2027, 1, 11), time(8), time(15))   # 7h -> 15h
        self.shift(date(2027, 2, 1), time(8), time(16))    # 8h
        MinijobBalanceAdjustment.objects.create(month=date(2027, 3, 20), hours=Decimal('-1'), note='fakturiert')

        jan = get_minijob_balance(2027, 1)
        self.assertEqual(jan['carry_in'], Decimal('2.00'))
        self.assertEqual(jan['worked'], Decimal('15.00'))
        self.assertEqual(jan['balance_out'], Decimal('5.00'))
        feb = get_minijob_balance(2027, 2)
        self.assertEqual(feb['carry_in'], Decimal('5.00'))
        self.assertEqual(feb['balance_out'], Decimal('1.00'))
        mar = get_minijob_balance(2027, 3)
        self.assertEqual(mar['adjustments'], Decimal('-1.00'))
        self.assertEqual(len(mar['adjustment_list']), 1)
        self.assertEqual(mar['balance_out'], Decimal('-12.00'))

    def test_change_in_past_month_updates_following(self):
        s = self.shift(date(2027, 1, 4), time(8), time(16))  # 8h
        self.assertEqual(get_minijob_balance(2027, 3)['balance_out'], Decimal('-26.00'))
        s.end_time = time(18)  # 10h
        s.save()
        self.assertEqual(get_minijob_balance(2027, 3)['balance_out'], Decimal('-24.00'))

    def test_signed_hours_format(self):
        self.assertEqual(format_signed_hours(Decimal('3.25')), '+3h 15min')
        self.assertEqual(format_signed_hours(Decimal('-1.5')), '−1h 30min')
        self.assertEqual(format_signed_hours(Decimal('0')), '0h 00min')

    def test_views_page_csv_and_adjustments(self):
        self.shift(date(2027, 1, 4), time(8), time(23))  # 15h
        r = self.client.get(reverse('timetracking:minijob'), {'month': '2027-01'})
        self.assertContains(r, 'Saldo neu')
        self.assertContains(r, '+5h 00min')
        self.assertNotContains(r, 'Rechnung Gewerbe')

        r = self.client.get(reverse('timetracking:minijob_adjustment_create'), {'month': '2027-01'})
        self.assertEqual(r.status_code, 200)
        r = self.client.post(reverse('timetracking:minijob_adjustment_create'),
                             {'month': '2027-01', 'hours': '-3', 'note': 'per Rechnung'})
        self.assertRedirects(r, reverse('timetracking:minijob') + '?month=2027-01', fetch_redirect_response=False)
        adj = MinijobBalanceAdjustment.objects.get()
        self.assertEqual(adj.month, date(2027, 1, 1))

        r = self.client.get(reverse('timetracking:minijob_export'), {'month': '2027-01'})
        content = r.content.decode('utf-8')
        self.assertIn('Saldo neu;2,00', content)
        self.assertIn('Vortrag Vormonat;2,00', content)
        self.assertIn('per Rechnung', content)

        r = self.client.post(reverse('timetracking:minijob_adjustment_delete', args=[adj.pk]))
        self.assertRedirects(r, reverse('timetracking:minijob') + '?month=2027-01', fetch_redirect_response=False)
        self.assertEqual(MinijobBalanceAdjustment.objects.count(), 0)

    def test_adjustment_views_require_login(self):
        self.client.logout()
        r = self.client.get(reverse('timetracking:minijob_adjustment_create'))
        self.assertEqual(r.status_code, 302)
        self.assertIn('login', r['Location'])

    def test_settings_form_accepts_month(self):
        r = self.client.post(reverse('timetracking:minijob_settings'), {
            'hourly_rate': '25.00', 'monthly_limit': '300.00',
            'account_start': '2027-04', 'opening_balance': '-1.5'})
        self.assertEqual(r.status_code, 302)
        s = MinijobSettings.get()
        self.assertEqual(s.account_start, date(2027, 4, 1))
        self.assertEqual(s.opening_balance, Decimal('-1.50'))
