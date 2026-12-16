"""Read-only dashboard page (unchanged; see `dashboard/app.py`)."""

from patchpilot.web.ui import context, page_observability

page_observability(context(), "Experiment history")
