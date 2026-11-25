from cc_switch.settings import *  # noqa: F403

INSTALLED_APPS = ["django.contrib.contenttypes", "bridge.apps.BridgeConfig"]
MIDDLEWARE = []
ROOT_URLCONF = "bridge.tests.mcp_settings"
urlpatterns = []
