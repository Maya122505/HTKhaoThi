"""Resolve faculty scope for department-assigned and directly assigned records."""
from django.db.models import Q
from django.db.models.functions import Coalesce


def faculty_scope(prefix='', lookup='pk', value=None):
    return (Q(**{prefix + 'bo_mon__khoa__' + lookup: value}) |
            Q(**{prefix + 'bo_mon__isnull': True, prefix + 'khoa__' + lookup: value}))


def faculty_id_expression(prefix=''):
    return Coalesce(prefix + 'bo_mon__khoa_id', prefix + 'khoa_id')
