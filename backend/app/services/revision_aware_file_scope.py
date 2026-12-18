"""Revision-aware identities for trusted file discovery scopes.

This service does not authorize users, read source files,
persist snapshots, or activate discovery history.
"""

import hashlib
import json

from dataclasses import dataclass, field

from app.services.discovery_scope_verification import (
    FileScopeBinding,
)
from app.services.file_source_registration import (
    build_registered_file_binding,
)
from app.services.verified_file_reading import (
    VerifiedFileContent,
)


class RevisionAwareScopeError(ValueError):
    """A trusted revision-aware scope could not be established."""


@dataclass(frozen=True)
class RevisionAwareFileScope:
    scope_id: str
    registration_revision: int
    binding: FileScopeBinding = field(repr=False)


def build_revision_aware_file_scope(
    source,
    registration,
    captured: VerifiedFileContent,
) -> RevisionAwareFileScope:
    """Derive a stable identity from trusted registration evidence.

    Callers must authorize access and load current registration
    records under the appropriate transaction controls.
    """

    try:
        if not isinstance(captured, VerifiedFileContent):
            raise ValueError

        binding = build_registered_file_binding(
            source,
            registration,
        )

        revision = registration.registration_revision

        if type(revision) is not int or revision < 1:
            raise ValueError

        if captured.source_type != binding.source_type:
            raise ValueError

        if captured.file_name != binding.registered_file_name:
            raise ValueError

        path = captured.evidence.resolved_path

        if (
            not path.is_absolute()
            or path.name != binding.registered_file_name
            or path.parent.name != str(binding.project_id)
        ):
            raise ValueError

        # Reconstruct the original scope identity without
        # reopening the captured source file.

        original_payload = {
            "version": 1,
            "project_id": str(binding.project_id),
            "data_source_id": str(binding.data_source_id),
            "source_type": binding.source_type,
            "registered_file_name": binding.registered_file_name,
            "approved_root": str(path.parent),
        }

        original_encoded = json.dumps(
            original_payload,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

        expected_scope = (
            "file:v1:"
            + hashlib.sha256(original_encoded).hexdigest()
        )

        if captured.evidence.scope_id != expected_scope:
            raise ValueError

        payload = {
            "version": 2,
            "base_scope_id": expected_scope,
            "registration_revision": revision,
        }

        encoded = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

        scope_id = (
            "file:v2:"
            + hashlib.sha256(encoded).hexdigest()
        )

        return RevisionAwareFileScope(
            scope_id=scope_id,
            registration_revision=revision,
            binding=binding,
        )

    except (
        ValueError,
        TypeError,
        AttributeError,
        OverflowError,
    ):
        raise RevisionAwareScopeError(
            "Trusted file scope could not be established."
        ) from None
