"""App configuration for CDN app."""
from django.apps import AppConfig


def register_gdpr_provider() -> bool:
    """Register this app's GDPR provider once. True when it registered now.

    ``ready()`` runs again whenever the app registry is re-populated (a test
    harness, a management command that resets apps), and the core registry
    refuses a second provider for a section. Our own provider already in
    place is that same registration and is left alone; a *different*
    provider holding the section is a real conflict and still raises.
    """
    from stapel_core.gdpr import gdpr_registry

    from .gdpr import CDNGDPRProvider

    provider = CDNGDPRProvider()
    for existing in gdpr_registry.providers:
        if existing.section == provider.section and isinstance(existing, CDNGDPRProvider):
            return False
    gdpr_registry.register(provider)
    return True


class CdnConfig(AppConfig):
    """CDN app configuration."""
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'stapel_cdn'
    label = 'cdn'
    verbose_name = 'CDN'

    def ready(self):
        """Wire up the app's registries and checks.

        No decoder registration happens here any more. It used to import
        ``pillow_heif`` to teach Pillow about HEIF and swallow the ImportError
        when the package was absent — which is precisely how a deployment came
        to advertise .heic in ALLOWED_IMAGE_EXTENSIONS and refuse it on upload.
        The image path decodes with libvips now, which needs no registration and
        whose absence is reported by checks.E001 instead of being passed over.
        """
        register_gdpr_provider()

        # A process that ran libvips and then forks (Celery prefork, gunicorn
        # --preload) can hand its children a dead libvips thread pool; the
        # hook makes such a fork wait and say so (forksafety.py).
        from . import forksafety

        forksafety.install()

        # Action subscriptions (in-process in a monolith, bus consumer in
        # microservices — same code, transport chosen by STAPEL_COMM).
        from . import actions  # noqa: F401

        # The erasure protocol, implemented once in stapel-core:
        # gdpr.erasure.requested -> erase -> gdpr.section.erased with a
        # deterministic receipt inside the erase's transaction, the
        # gdpr.owner.probe answer from the same subscriber, and the
        # deprecated user.deleted account path. No protocol code here.
        from stapel_core.gdpr import register_gdpr_owner

        from .erasure import OWNER, SUBJECT_TYPES, erase

        register_gdpr_owner(OWNER, SUBJECT_TYPES, erase)

        # After the owner: files go after the commit of the request, or when a
        # holder releases them; the receipt follows then.
        from django.db.models.signals import post_delete

        from stapel_core.comm import subscribe_action
        from stapel_core.gdpr import ERASURE_REQUESTED

        from . import marks
        from .erasure import media_models

        subscribe_action(ERASURE_REQUESTED, marks.note_open_request)
        subscribe_action("user.deleted", marks.note_open_request)
        for media_model in media_models():
            post_delete.connect(
                marks.forget_marks, sender=media_model,
                dispatch_uid=f"stapel_cdn.forget_marks:{media_model._meta.label}",
            )

        from . import service_imports
        from .models import Image

        post_delete.connect(
            service_imports.forget, sender=Image, dispatch_uid="stapel_cdn.imported_for"
        )

        # Whether this process sees the storage the files are served from.
        from django.db.models.signals import post_save

        from . import storage_identity

        for media_model in media_models():
            post_save.connect(
                storage_identity.after_upload, sender=media_model,
                dispatch_uid=f"stapel_cdn.storage_identity:{media_model._meta.label}",
            )
        try:
            from celery.signals import worker_ready
        except ImportError:
            pass
        else:
            worker_ready.connect(
                storage_identity.on_worker_ready, dispatch_uid="stapel_cdn.storage_identity"
            )

        # A user deleted outside the GDPR protocol (admin, shell, queryset
        # delete): media rows survive ownerless (SET_NULL), so their private
        # fields and file names go first. Connected per user class (the model and its
        # proxies, which send their own class), never sender=None: a global
        # pre_delete receiver would turn off fast deletes for every model.
        from django.apps import apps as django_apps
        from django.contrib.auth import get_user_model
        from django.db.models.signals import pre_delete

        from .erasure import clear_private_fields_on_user_delete

        user_model = get_user_model()._meta.concrete_model
        for model in django_apps.get_models():
            if model._meta.concrete_model is user_model:
                pre_delete.connect(
                    clear_private_fields_on_user_delete,
                    sender=model,
                    dispatch_uid=f"stapel_cdn.clear_private_fields:{model._meta.label}",
                )

        # comm Function providers (cdn.media_exists, cdn.describe,
        # cdn.describe_many, cdn.ownership, cdn.import_from_url, cdn.refs_sync).
        # Idempotent even if ready() runs more than once: the module import
        # is cached and re-registering the same handler object is a no-op.
        from . import functions  # noqa: F401

        # The ref-sync consumer: on an in-process bus no consume_cdn_events
        # process can run, so the same function subscribes in-process (inert
        # on a broker). Without it a claimed photo stays unclaimed and is
        # swept.
        from .intake import ensure_in_process_consumer

        ensure_in_process_consumer()

        # Submodule system checks (tag "stapel_cdn"): images/video/recordings
        # binary probes (cdn-modularity.md §2.2/§3) — catches "enabled but
        # missing binary" at manage.py check / boot-smoke time.
        from . import checks as _checks  # noqa: F401
