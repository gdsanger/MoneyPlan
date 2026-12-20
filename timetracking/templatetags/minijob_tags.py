"""Template-Filter für den Minijob-Zeitnachweis."""
from django import template

from timetracking.services import format_signed_hours

register = template.Library()


@register.filter
def signed_hours(value):
    """Stunden mit Vorzeichen, z. B. '+3h 15min' oder '−1h 30min'."""
    return format_signed_hours(value)
