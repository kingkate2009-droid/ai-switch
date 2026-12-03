"""Presence detection for desktop clients with user-confirmed import links.

This is deliberately not a BackendAdapter subclass: discovery must only
register the concrete products, never this shared mixin.
"""
import os
import platform
from pathlib import Path

from backends.base import detect_install, status_from_detect


class DesktopImportMixin:
    supports_provider_import = True

    @property
    def supports_byok(self):
        # BYOK here controls automatic config writes, not client API support.
        return False

    def should_sync(self, vendor, key):
        return False

    def get_status(self):
        if platform.system() == 'Darwin':
            paths = [root / f'{self.app_name}.app' for root in
                     (Path('/Applications'), Path.home() / 'Applications')]
            markers = (f'{self.app_name}.app/Contents/MacOS/{self.app_name}',)
        elif platform.system() == 'Windows':
            paths = [Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData/Local')
                     / 'Programs' / self.name / f'{self.app_name}.exe']
            markers = (f'{self.app_name}.exe',)
        else:
            paths = [Path('/opt') / self.app_name / self.name]
            markers = (f'/opt/{self.app_name}/{self.name}',)
        det = detect_install(app_paths=paths, process_markers=markers)
        det['version'] = ''  # A directory/product name is not a version.
        return status_from_detect(
            det, not_installed_message='Desktop app not detected; manual import available',
            message='User-confirmed provider import; no automatic config writes',
            provider_import=True,
        )
