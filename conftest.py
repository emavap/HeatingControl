"""Root pytest configuration.

tests_staging/ runs a real Home Assistant core (pytest-homeassistant-custom-component)
and needs its plugin and asyncio auto mode, so it is excluded from the default run:

  HEATING_STAGING=1 python3 -m pytest tests_staging -p pytest_homeassistant_custom_component --asyncio-mode=auto
"""
import os

collect_ignore_glob = [] if os.environ.get("HEATING_STAGING") else ["tests_staging/*"]
