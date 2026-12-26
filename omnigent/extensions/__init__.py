"""Public API for installed Omnigent extensions."""

from omnigent.extensions.api import (
    BUILTIN_AUTOMATION_TEMPLATE_IDS,
    EXTENSION_API_VERSION,
    AutomationTemplateContribution,
    CommandContribution,
    ExtensionEntrypoints,
    ExtensionManifest,
    ExtensionPermission,
    ExtensionPluginState,
    PageContribution,
    PrimaryNavigationContribution,
)
from omnigent.extensions.conformance import (
    ProjectEntryPointCheck,
    check_extension_package,
    check_extension_project,
)
from omnigent.extensions.registry import (
    ENTRY_POINT_GROUP,
    SUPPORTED_EXTENSION_API_VERSIONS,
    ExtensionValidationError,
    extension_manifest,
    extension_manifests,
    plugin_state,
    validate_manifest,
)

__all__ = [
    "BUILTIN_AUTOMATION_TEMPLATE_IDS",
    "ENTRY_POINT_GROUP",
    "EXTENSION_API_VERSION",
    "SUPPORTED_EXTENSION_API_VERSIONS",
    "AutomationTemplateContribution",
    "CommandContribution",
    "ExtensionEntrypoints",
    "ExtensionManifest",
    "ExtensionPermission",
    "ExtensionPluginState",
    "ExtensionValidationError",
    "PageContribution",
    "PrimaryNavigationContribution",
    "ProjectEntryPointCheck",
    "check_extension_package",
    "check_extension_project",
    "extension_manifest",
    "extension_manifests",
    "plugin_state",
    "validate_manifest",
]
