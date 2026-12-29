"""Compatibility shim keeping existing imports working until Step 1 decouples cross-view imports."""

from views.scheduler import get_current_amazon_week_info, render_scheduler_tab

__all__ = ["get_current_amazon_week_info", "render_scheduler_tab"]
