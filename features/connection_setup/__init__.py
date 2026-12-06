"""features/connection_setup。详见 contract.py。"""

from features.connection_setup.contract import (
    KIND,
    SOURCES,
    SourceSpec,
    UnknownSource,
    WrongKind,
    check_connection,
    create_source_credential,
    delete_source_credential,
    list_source_credentials,
    list_source_specs,
    rotate_secret_value,
    set_default_source_credential,
    source_spec,
    update_source_credential,
)

__all__ = [
    "KIND",
    "SOURCES",
    "SourceSpec",
    "UnknownSource",
    "WrongKind",
    "check_connection",
    "create_source_credential",
    "delete_source_credential",
    "list_source_credentials",
    "list_source_specs",
    "rotate_secret_value",
    "set_default_source_credential",
    "source_spec",
    "update_source_credential",
]
