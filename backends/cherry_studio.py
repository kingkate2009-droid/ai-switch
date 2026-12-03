"""Cherry Studio official providers/api-keys v1 integration."""
from backends.base import BackendAdapter
from backends._desktop_import import DesktopImportMixin


class CherryStudioAdapter(DesktopImportMixin, BackendAdapter):
    name = 'cherry-studio'
    display_name = 'Cherry Studio'
    app_name = 'Cherry Studio'
