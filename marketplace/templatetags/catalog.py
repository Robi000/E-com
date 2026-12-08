from django import template
from django.utils.translation import get_language

register = template.Library()


@register.filter
def catalog_name(entry):
    return entry.name_for(get_language()) if entry else ""
