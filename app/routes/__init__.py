"""Адреса платформы по разделам. Порядок важен: точные адреса стоят раньше /leads/{cid}."""
from . import leads, lists, notes, office, public, service, team

ALL = (public, service, lists, team, leads, notes, office)
