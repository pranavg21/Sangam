"""Small presentation-only helpers. Monetary arithmetic stays in integer paise."""

from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from django import template
from django.conf import settings
from django.utils.html import format_html
from django.utils.safestring import mark_safe

register = template.Library()


@lru_cache(maxsize=160)
def load_icon(name):
    if not name or not name.replace("-", "").isalnum():
        return ""
    path = Path(settings.BASE_DIR) / "static" / "icons" / (name + ".svg")
    doc = path.read_text()
    return doc[doc.index("<svg") :].replace('stroke-width="2"', 'stroke-width="1.8"')


@register.simple_tag
def icon(name, size=18):
    svg = (
        load_icon(name)
        .replace('width="24"', f'aria-hidden="true" width="{int(size)}"')
        .replace('height="24"', f'height="{int(size)}"')
    )
    return mark_safe(svg)


@register.simple_tag(takes_context=True)
def operation(context):
    return format_html(
        '<input type="hidden" name="operation" value="{}"><input type="hidden" name="acting_as" value="{}">',
        uuid4(),
        context["request"].actor.pk,
    )


@register.simple_tag(takes_context=True)
def params(context, **changes):
    current = context["request"].GET.copy()
    for k, v in changes.items():
        if v == "" or v is None:
            current.pop(k, None)
        else:
            current[k] = str(v)
    return "?" + current.urlencode()


@register.filter
def grouping(value):
    if value is None or value == "":
        return "—"
    s = str(abs(int(value)))
    blocks = [s[-3:]]
    s = s[:-3]
    while s:
        blocks.insert(0, s[-2:])
        s = s[:-2]
    return ("−" if int(value) < 0 else "") + ",".join(blocks)


@register.filter
def inr(value):
    if value is None or value == "":
        return "—"
    amount = int(value)
    rupees, paise = divmod(abs(amount), 100)
    return ("−" if amount < 0 else "") + "₹" + grouping(rupees) + (f".{paise:02}" if paise else "")


@register.filter
def rupees(value):
    if value is None or value == "":
        return ""
    amount = int(value)
    units, paise = divmod(abs(amount), 100)
    return ("-" if amount < 0 else "") + f"{units}.{paise:02}"


@register.filter
def label(value):
    return str(value).replace("_", " ").capitalize()


@register.filter
def choice_of(choices, key):
    return choices.get(key, str(key).replace("_", " ").capitalize())


@register.filter
def excerpt(value):
    return str(value)[:12]


@register.filter
def mask_id(value):
    return str(value).split("-")[0].upper()


@register.filter
def item(mapping, key):
    return mapping.get(key)


@register.filter
def eqstr(left, right):
    return str(left) == str(right)


@register.filter
def truefalse(value):
    return "Yes" if value else "No"


@register.filter
def initials(value):
    return "".join(word[0].upper() for word in str(value).split()[:2])
