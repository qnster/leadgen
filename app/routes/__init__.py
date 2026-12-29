"""Адреса платформы по разделам. Порядок важен: точные адреса стоят раньше /leads/{cid}."""
from . import backup, devices, infra, leads, lists, mailing, notes, office, public, service, team

ALL = (public, service, lists, team, leads, notes, office, backup, devices, infra, mailing)
