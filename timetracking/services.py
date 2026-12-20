"""Service functions for time tracking business logic."""
from datetime import date
from decimal import Decimal
from django.db.models import Sum, Count, Q
from .models import TimeEntry, Client


def get_unbilled_total() -> Decimal:
    """
    Sum of `amount` for all `billed=False` entries.

    Returns:
        Decimal: Total unbilled amount
    """
    unbilled = TimeEntry.objects.filter(billed=False)
    total = sum(entry.amount for entry in unbilled)
    return Decimal(str(total)) if total else Decimal('0.00')


def get_unbilled_entries():
    """
    All TimeEntry where billed=False, ordered by date.

    Returns:
        QuerySet: Unbilled time entries
    """
    return TimeEntry.objects.filter(billed=False).select_related('client')


def get_forecast_entry() -> dict | None:
    """
    Returns a virtual forecast entry for unbilled time entries.

    Rule:
    - Take all unbilled entries
    - Projected payment date = 15th of next month
    - Returns dict compatible with forecast display

    Returns None if no unbilled entries exist.
    """
    total = get_unbilled_total()
    if total == 0:
        return None

    today = date.today()
    # Payment always on 15th of next month
    if today.month == 12:
        payment_date = date(today.year + 1, 1, 15)
    else:
        payment_date = date(today.year, today.month + 1, 15)

    return {
        'date': payment_date,
        'description': 'Stundenabrechnung (offen)',
        'amount': total,
        'source': 'timetracking',   # identifies this as a virtual entry
    }


def get_monthly_summary(year: int, month: int) -> dict:
    """
    Get summary of time entries for a specific month.

    Args:
        year: Year
        month: Month (1-12)

    Returns:
        dict with keys:
            - total_hours: Decimal
            - total_amount: Decimal
            - billed_hours: Decimal
            - billed_amount: Decimal
            - unbilled_hours: Decimal
            - unbilled_amount: Decimal
            - entry_count: int
    """
    entries = TimeEntry.objects.filter(
        date__year=year,
        date__month=month
    )

    billed_entries = entries.filter(billed=True)
    unbilled_entries = entries.filter(billed=False)

    total_hours = sum(entry.duration for entry in entries) or Decimal('0.00')
    total_amount = sum(entry.amount for entry in entries) or Decimal('0.00')

    billed_hours = sum(entry.duration for entry in billed_entries) or Decimal('0.00')
    billed_amount = sum(entry.amount for entry in billed_entries) or Decimal('0.00')

    unbilled_hours = sum(entry.duration for entry in unbilled_entries) or Decimal('0.00')
    unbilled_amount = sum(entry.amount for entry in unbilled_entries) or Decimal('0.00')

    return {
        'total_hours': Decimal(str(total_hours)),
        'total_amount': Decimal(str(total_amount)),
        'billed_hours': Decimal(str(billed_hours)),
        'billed_amount': Decimal(str(billed_amount)),
        'unbilled_hours': Decimal(str(unbilled_hours)),
        'unbilled_amount': Decimal(str(unbilled_amount)),
        'entry_count': entries.count(),
    }


def get_client_summary() -> list[dict]:
    """
    Get summary of unbilled hours and amounts per client.

    Returns:
        list of dicts with keys:
            - client: Client instance
            - unbilled_hours: Decimal
            - unbilled_amount: Decimal
            - total_hours_all_time: Decimal
    """
    clients = Client.objects.all()
    result = []

    for client in clients:
        unbilled_entries = client.entries.filter(billed=False)
        all_entries = client.entries.all()

        unbilled_hours = sum(entry.duration for entry in unbilled_entries) or Decimal('0.00')
        unbilled_amount = sum(entry.amount for entry in unbilled_entries) or Decimal('0.00')
        total_hours = sum(entry.duration for entry in all_entries) or Decimal('0.00')

        result.append({
            'client': client,
            'unbilled_hours': Decimal(str(unbilled_hours)),
            'unbilled_amount': Decimal(str(unbilled_amount)),
            'total_hours_all_time': Decimal(str(total_hours)),
        })

    return result


def get_minijob_month(year: int, month: int) -> dict:
    """Monatsauswertung Minijob: Stunden, Pauschale, Überstunden (für Gewerbe-Rechnung)."""
    from .models import MinijobShift, MinijobSettings

    settings = MinijobSettings.get()
    shifts = list(MinijobShift.objects.filter(date__year=year, date__month=month).order_by('date', 'start_time'))
    total_minutes = sum(s.minutes for s in shifts)
    total_hours = (Decimal(total_minutes) / 60).quantize(Decimal('0.01'))
    limit_hours = settings.limit_hours
    over_hours = max(total_hours - limit_hours, Decimal('0.00'))
    covered_hours = min(total_hours, limit_hours)
    rate = settings.hourly_rate
    percent = int(min(total_hours / limit_hours * 100, 100)) if limit_hours else 0

    def fmt(minutes):
        h, m = divmod(int(minutes), 60)
        return f"{h}h {m:02d}min"

    return {
        'settings': settings,
        'shifts': shifts,
        'total_hours': total_hours,
        'total_display': fmt(total_minutes),
        'limit_hours': limit_hours,
        'remaining_hours': max(limit_hours - total_hours, Decimal('0.00')),
        'over_hours': over_hours,
        'over_amount': (over_hours * rate).quantize(Decimal('0.01')),
        'covered_amount': (covered_hours * rate).quantize(Decimal('0.01')),
        'percent': percent,
        'balance': get_minijob_balance(year, month),
    }


def _add_month(d: date) -> date:
    return date(d.year + 1, 1, 1) if d.month == 12 else date(d.year, d.month + 1, 1)


def get_minijob_balance(year: int, month: int) -> dict | None:
    """Arbeitszeitkonto Minijob: Saldovortrag bis einschließlich des angefragten Monats.

    Wird live berechnet (nicht gespeichert), damit Korrekturen an früheren Einsätzen
    automatisch alle Folgemonate richtigstellen. None, wenn kein Konto aktiv ist oder
    der Monat vor dem Startmonat liegt.
    """
    from .models import MinijobShift, MinijobSettings, MinijobBalanceAdjustment

    settings = MinijobSettings.get()
    start = settings.account_start
    target_month = date(year, month, 1)
    if not start or target_month < start.replace(day=1):
        return None
    start = start.replace(day=1)
    end = _add_month(target_month)

    minutes_by_month = {}
    for s in MinijobShift.objects.filter(date__gte=start, date__lt=end):
        key = s.date.replace(day=1)
        minutes_by_month[key] = minutes_by_month.get(key, 0) + s.minutes

    adjustments = list(MinijobBalanceAdjustment.objects.filter(month__gte=start, month__lt=end))
    adj_by_month = {}
    for a in adjustments:
        adj_by_month[a.month] = adj_by_month.get(a.month, Decimal('0.00')) + a.hours

    q = Decimal('0.01')
    target = settings.limit_hours
    balance = Decimal(settings.opening_balance).quantize(q)
    current = start
    while True:
        carry_in = balance
        worked = (Decimal(minutes_by_month.get(current, 0)) / 60).quantize(q)
        adj = adj_by_month.get(current, Decimal('0.00')).quantize(q)
        balance = (carry_in + worked - target + adj).quantize(q)
        if current == target_month:
            break
        current = _add_month(current)

    return {
        'carry_in': carry_in,
        'worked': worked,
        'target': target,
        'adjustments': adj,
        'adjustment_list': [a for a in adjustments if a.month == target_month],
        'balance_out': balance,
    }


def format_signed_hours(value) -> str:
    """Decimal-Stunden mit Vorzeichen: 3.25 → '+3h 15min', -1.5 → '−1h 30min', 0 → '0h 00min'."""
    value = Decimal(value or 0)
    total = int((abs(value) * 60).quantize(Decimal('1')))
    h, m = divmod(total, 60)
    if total == 0:
        return '0h 00min'
    sign = '+' if value > 0 else '−'
    return f"{sign}{h}h {m:02d}min"
