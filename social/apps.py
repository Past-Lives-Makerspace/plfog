from django.apps import AppConfig


class SocialConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "social"
    verbose_name = "Social Media"

    def ready(self) -> None:
        from social import signals  # noqa: F401  (connects the class-run receivers)
