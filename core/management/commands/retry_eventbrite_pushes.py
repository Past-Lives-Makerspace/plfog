"""Re-push classes whose Eventbrite listing push is pending or failed (#652).

Wired into ``run_scheduled_tasks`` every ~15 minutes. Self-gating: a no-op when Eventbrite sync
is off, so it is safe on every tick. Each row goes back through
:meth:`ClassOffering.sync_eventbrite_listing`, which lists, updates or ends it as the class now
stands. Bounded per run so a single tick stays cheap.

First, whatever the sync switch says, it resends the finish registering email to Eventbrite
buyers whose send failed: that email needs no Eventbrite call, and nothing else retries it.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandError

_MAX_PER_RUN = 200
#: Ends a line for a class whose push raised.
_ERROR_MARK = " ERROR"


class Command(BaseCommand):
    help = "Re-push classes whose Eventbrite listing push is pending or failed."

    def handle(self, *args: Any, **options: Any) -> None:
        from classes.eventbrite_finish import resend_unsent_finish_emails
        from classes.models import ClassOffering
        from core.integrations.eventbrite import EventbriteClient

        resent = resend_unsent_finish_emails(_MAX_PER_RUN)
        self.stdout.write(f"Resent the finish registering email to {resent.tried} Eventbrite ticket(s).")
        if resent.capped:
            self.stdout.write(
                self.style.WARNING(f"Stopped resending to {resent.capped} ticket(s) after repeated failed sends.")
            )
        if not EventbriteClient.from_settings().enabled:
            self.stdout.write("Eventbrite sync is off, nothing to retry.")
            return
        changed = unchanged = 0
        errors: list[str] = []
        for offering in ClassOffering.objects.needs_eventbrite_push()[:_MAX_PER_RUN]:
            line, moved = self._retry(offering)
            self.stdout.write(line)
            if line.endswith(_ERROR_MARK):
                errors.append(str(offering.pk))
            elif moved:
                changed += 1
            else:
                unchanged += 1
        pushed = changed + unchanged + len(errors)
        summary = f"Retried the Eventbrite push for {pushed} class(es): {changed} changed, {unchanged} unchanged."
        self.stdout.write(self.style.WARNING(summary) if unchanged else self.style.SUCCESS(summary))
        if errors:
            raise CommandError(f"{len(errors)} Eventbrite push(es) raised: class {', '.join(errors)}.")

    @staticmethod
    def _retry(offering: Any) -> tuple[str, bool]:
        """Push one class and say what it did: its state and note before and after, as the database holds them.

        A retry that changed nothing says UNCHANGED (Glen's runs 742 and 755 sat pending a day behind a log
        that only counted them, 2026-12-11); a push whose result the instance holds but the database does
        not says NOT SAVED; an error is logged and the run goes on to the next class.
        """
        from classes.models import ClassOffering

        def stored() -> tuple[str, str]:
            return (
                ClassOffering.objects.filter(pk=offering.pk)
                .values_list(  # type: ignore[return-value]
                    "eventbrite_sync_state", "eventbrite_sync_error"
                )
                .get()
            )

        before = stored()
        head = f"  class {offering.pk} ({offering.title[:40]}): {before[0]} ({before[1][:80]})"
        try:
            offering.sync_eventbrite_listing()
        except Exception as error:  # noqa: BLE001  # one class's failure never stops the rest; the job fails at the end
            return f"{head} -> {type(error).__name__}: {str(error)[:200]}{_ERROR_MARK}", False
        after = stored()
        line = f"{head} -> {after[0]} ({after[1][:80]})"
        held = (offering.eventbrite_sync_state, offering.eventbrite_sync_error)
        if held != after:
            line += f" NOT SAVED: the push left it {held[0]} ({held[1][:80]})"
        if after == before:
            line += " UNCHANGED"
        return line, after != before
