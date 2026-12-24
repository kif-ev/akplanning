from django.apps import AppConfig


class AkpreferenceConfig(AppConfig):
    """
    App configuration (specifies name of the app and registers system checks)
    """

    name = "AKPreference"

    def ready(self):
        # Register system checks (e.g., for the base URL used for absolute links)
        import AKPreference.checks  # noqa: F401  # pylint: disable=import-outside-toplevel,unused-import
