"""Holder models the harness self-tests write through.

``Note`` claims correctly. ``Sloppy`` stores the same ref in a plain column
the claim cannot see (what a hand-rolled module looks like), so nothing ever
claims it.
"""
from django.db import models

from stapel_core.django.cdn.fields import CdnRefField
from stapel_core.django.cdn.claims import CdnClaim


class Note(models.Model):
    cover = CdnRefField(max_length=128, blank=True, default="")

    cdn_claim = CdnClaim(service="notes", entity_type="note")


class Orphan(models.Model):
    """A second claim model, to name an unproven one."""

    cover = CdnRefField(max_length=128, blank=True, default="")

    cdn_claim = CdnClaim(service="notes", entity_type="orphan")


class Sloppy(models.Model):
    pointer = models.CharField(max_length=128, blank=True, default="")
