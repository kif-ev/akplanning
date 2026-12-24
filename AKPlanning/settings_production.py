"""
This is the settings file used in production.
First, it imports all default settings, then overrides respective ones.
Secrets are stored in and imported from an additional file, not set under version control.
"""

import AKPlanning.settings_secrets as secrets
# noinspection PyUnresolvedReferences
from AKPlanning.settings import *

### SECURITY ###

DEBUG = False

ALLOWED_HOSTS = secrets.HOSTS

SECRET_KEY = secrets.SECRET_KEY

# Base URL used for absolute links shown to users (see settings.py)
BASE_URL = getattr(secrets, "BASE_URL", None)

SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True

### DATABASE ###

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.mysql',
        'HOST': getattr(secrets, "DB_HOST", "localhost"),
        'NAME': secrets.DB_NAME,
        'USER': secrets.DB_USER,
        'PASSWORD': secrets.DB_PASSWORD,
        'OPTIONS': {
            'init_command': "SET sql_mode='STRICT_TRANS_TABLES'"
        }
    }
}

### PROTOCOL MIGRATION ###
PROTOCOL_MIGRATION_WIKI_CREDENTIALS = getattr(secrets, "PROTOCOL_MIGRATION_WIKI_CREDENTIALS", {})

### EMAILS ###
SEND_MAILS = True
MAILERS = {
    'default': {
        'BACKEND': 'django.core.mail.backends.smtp.EmailBackend',
        'OPTIONS': {
            'host': 'localhost',
        },
    },
}

# TODO: caching

### LOCAL OVERRIDES ###
# Include local settings (again) so they take precedence over the production defaults defined above
include(optional("settings/*.py"))
