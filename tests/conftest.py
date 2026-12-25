"""Shared test setup."""

import sysconfig

# Loaded lazily, by a name built from sys.platform: do it before a test fakes that.
sysconfig.get_config_vars()
