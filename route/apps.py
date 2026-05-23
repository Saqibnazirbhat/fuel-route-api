import os
import sys

from django.apps import AppConfig
from django.conf import settings


class RouteConfig(AppConfig):
    name = 'route'

    def ready(self):
        # Only load on the actual server / shell processes -- skip during
        # `migrate`, `check`, `geocode_fuel_stations` etc. so those commands
        # work even before the data file exists.
        argv = sys.argv
        skip_for = {'geocode_fuel_stations', 'makemigrations', 'migrate',
                    'collectstatic', 'shell_plus'}
        if any(cmd in argv for cmd in skip_for):
            return
        # Avoid double-loading in dev autoreloader's parent process.
        if os.environ.get('RUN_MAIN') == 'false':
            return

        from .services.fuel_data import load_index, set_index
        try:
            set_index(load_index(settings.GEOCODED_FUEL_PATH))
        except FileNotFoundError:
            # Don't crash startup for `manage.py check` etc. -- fail at request
            # time so the operator gets a clear message (rule 12 fail-loud).
            pass
