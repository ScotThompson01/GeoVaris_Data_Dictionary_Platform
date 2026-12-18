"""XML preflight verification for captured Excel workbooks.

Internal security foundation only.

Uses Python's event-based Expat parser to inspect XML
without constructing complete document trees.

DTD declarations, custom entities, external relationships,
and excessive XML structure are rejected.

Successful verification does not establish worksheet
completeness or authorize historical snapshot creation.
"""

from dataclasses import dataclass
from xml.parsers import expat
from zipfile import ZipFile

from app.services.verified_file_reading import (
    VerifiedFileContent,
)
from app.services.excel_archive_safety import (
    ExcelArchiveLimits,
    ExcelArchiveSafetyError,
    verify_excel_archive,
)


DEFAULT_MAX_XML_DEPTH = 64
DEFAULT_MAX_XML_ELEMENTS = 8_000_000
DEFAULT_MAX_XML_ATTRIBUTES = 64

XML_READ_CHUNK_BYTES = 64 * 1024

RELATIONSHIP_NAMESPACE = (
    "http://schemas.openxmlformats.org/"
    "package/2006/relationships"
)

RELATIONSHIP_ELEMENT = (
    RELATIONSHIP_NAMESPACE + "}Relationship"
)


class ExcelXMLSecurityError(ValueError):
    """Excel XML security could not be verified."""


@dataclass(frozen=True)
class ExcelXMLLimits:
    """Server-controlled XML resource limits."""

    max_depth: int = DEFAULT_MAX_XML_DEPTH

    max_elements: int = DEFAULT_MAX_XML_ELEMENTS

    max_attributes: int = DEFAULT_MAX_XML_ATTRIBUTES

    def __post_init__(self) -> None:
        for value in (
            self.max_depth,
            self.max_elements,
            self.max_attributes,
        ):
            if type(value) is not int or value < 1:
                raise ExcelXMLSecurityError(
                    "Invalid Excel XML resource limit."
                )


@dataclass(frozen=True)
class ExcelXMLSecurityEvidence:
    """Aggregate XML verification evidence."""

    xml_member_count: int
    element_count: int
    maximum_depth: int
    relationship_count: int


def _reject_dtd(*args):
    raise ExcelXMLSecurityError(
        "Excel XML document type declarations are unsupported."
    )


def _reject_entity(*args):
    raise ExcelXMLSecurityError(
        "Excel XML entity declarations are unsupported."
    )


def _reject_external_entity(*args):
    raise ExcelXMLSecurityError(
        "Excel XML external entities are unsupported."
    )


def _reject_external_relationship():
    raise ExcelXMLSecurityError(
        "External Excel relationships are unsupported."
    )


def _is_xml_member(name: str) -> bool:
    lowered = name.lower()

    return lowered.endswith(
        (".xml", ".rels", ".vml")
    )


def verify_excel_xml(
    captured: VerifiedFileContent,
    *,
    limits: ExcelXMLLimits = ExcelXMLLimits(),
    archive_limits: ExcelArchiveLimits = ExcelArchiveLimits(),
) -> ExcelXMLSecurityEvidence:
    """Verify archive safety and inspect its XML components."""

    if not isinstance(captured, VerifiedFileContent):
        raise ExcelXMLSecurityError(
            "Verified file content is required."
        )

    if captured.source_type != "excel":
        raise ExcelXMLSecurityError(
            "Excel content is required."
        )

    if not isinstance(limits, ExcelXMLLimits):
        raise ExcelXMLSecurityError(
            "Invalid Excel XML resource limits."
        )

    try:
        verify_excel_archive(
            captured,
            limits=archive_limits,
        )

        xml_member_count = 0
        element_count = 0
        maximum_depth = 0
        relationship_count = 0

        with captured.open_binary() as stream:
            with ZipFile(stream, mode="r") as archive:

                for member in archive.infolist():
                    if member.is_dir():
                        continue

                    if not _is_xml_member(
                        member.filename
                    ):
                        continue

                    xml_member_count += 1
                    depth = 0

                    is_relationship_file = (
                        member.filename.lower()
                        .endswith(".rels")
                    )

                    parser = expat.ParserCreate(
                        namespace_separator="}"
                    )

                    parser.SetParamEntityParsing(
                        expat.XML_PARAM_ENTITY_PARSING_NEVER
                    )

                    parser.StartDoctypeDeclHandler = (
                        _reject_dtd
                    )

                    parser.EntityDeclHandler = (
                        _reject_entity
                    )

                    parser.UnparsedEntityDeclHandler = (
                        _reject_entity
                    )

                    parser.ExternalEntityRefHandler = (
                        _reject_external_entity
                    )

                    parser.SkippedEntityHandler = (
                        _reject_entity
                    )

                    def start_element(
                        name,
                        attributes,
                    ):
                        nonlocal depth
                        nonlocal element_count
                        nonlocal maximum_depth
                        nonlocal relationship_count

                        depth += 1
                        element_count += 1

                        maximum_depth = max(
                            maximum_depth,
                            depth,
                        )

                        if depth > limits.max_depth:
                            raise ExcelXMLSecurityError(
                                "Excel XML exceeds the nesting limit."
                            )

                        if (
                            element_count
                            > limits.max_elements
                        ):
                            raise ExcelXMLSecurityError(
                                "Excel XML exceeds the element limit."
                            )

                        if (
                            len(attributes)
                            > limits.max_attributes
                        ):
                            raise ExcelXMLSecurityError(
                                "Excel XML exceeds the attribute limit."
                            )

                        if (
                            is_relationship_file
                            and depth == 1
                            and name != (
                                RELATIONSHIP_NAMESPACE
                                + "}Relationships"
                            )
                        ):
                            raise ExcelXMLSecurityError(
                                "Invalid Excel relationship document."
                            )

                        if (
                            is_relationship_file
                            and depth > 1
                            and (
                                depth != 2
                                or name != RELATIONSHIP_ELEMENT
                            )
                        ):
                            raise ExcelXMLSecurityError(
                                "Invalid Excel relationship structure."
                            )

                        if name == RELATIONSHIP_ELEMENT:
                            relationship_count += 1

                            mode = attributes.get(
                                "TargetMode",
                                "Internal",
                            )

                            if mode != "Internal":
                                _reject_external_relationship()

                            target = attributes.get(
                                "Target",
                                "",
                            )

                            if not target:
                                raise ExcelXMLSecurityError(
                                    "Invalid Excel relationship target."
                                )

                            if (
                                ":" in target
                                or "\\" in target
                                or target.startswith("//")
                                or any(
                                    ord(character) < 32
                                    or ord(character) == 127
                                    for character in target
                                )
                            ):
                                _reject_external_relationship()

                            relationship_type = (
                                attributes.get("Type", "")
                            )

                            if (
                                relationship_type.lower()
                                .endswith(
                                    (
                                        "/externallink",
                                        "/externallinkpath",
                                    )
                                )
                            ):
                                _reject_external_relationship()

                    def end_element(name):
                        nonlocal depth
                        depth -= 1

                    parser.StartElementHandler = (
                        start_element
                    )

                    parser.EndElementHandler = (
                        end_element
                    )

                    with archive.open(
                        member,
                        mode="r",
                    ) as reader:
                        while True:
                            chunk = reader.read(
                                XML_READ_CHUNK_BYTES
                            )

                            if not chunk:
                                break

                            parser.Parse(
                                chunk,
                                False,
                            )

                        parser.Parse(
                            b"",
                            True,
                        )

                    if depth != 0:
                        raise ExcelXMLSecurityError(
                            "Excel XML structure is incomplete."
                        )

        if xml_member_count == 0:
            raise ExcelXMLSecurityError(
                "Excel XML components are missing."
            )

        return ExcelXMLSecurityEvidence(
            xml_member_count=xml_member_count,
            element_count=element_count,
            maximum_depth=maximum_depth,
            relationship_count=relationship_count,
        )

    except ExcelXMLSecurityError:
        raise

    except ExcelArchiveSafetyError:
        raise ExcelXMLSecurityError(
            "Excel archive safety verification failed."
        ) from None

    except Exception:
        raise ExcelXMLSecurityError(
            "Excel XML could not be safely verified."
        ) from None
