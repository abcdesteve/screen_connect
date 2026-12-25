"""Main Fluent UI package: window + share controller + pages."""
from __future__ import annotations

from .main_window import MainWindow
from .pages import ConnPage, SettingsPage, StatsPage
from .share_controller import ShareController

__all__ = [
    "MainWindow", "ConnPage", "StatsPage", "SettingsPage", "ShareController",
]