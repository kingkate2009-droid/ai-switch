"""Cindy official provider/import v1 integration (Codex / Claude Code / Pi)."""
from backends.base import BackendAdapter
from backends._desktop_import import DesktopImportMixin


class CindyAdapter(DesktopImportMixin, BackendAdapter):
    name = 'cindy'
    display_name = 'Cindy'
    app_name = 'Cindy'
