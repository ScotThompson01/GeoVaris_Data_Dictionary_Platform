"""Regression tests for strict Excel header XML structures."""

import pytest

from xml.etree import ElementTree as ET

from app.services.excel_header_verification import (
    ExcelHeaderVerificationError,
    verify_excel_metadata,
)

from test_excel_header_verification import (
    capture,
    _members,
    _pack,
    _edit,
    _header_cell,
    _add_shared_strings,
    _set_scalar_header,
    _tag,
    SHEET_NS,
    SHEET1,
    SHARED_STRINGS,
)


def _element(parent, name, text=None):
    child = ET.SubElement(
        parent,
        _tag(SHEET_NS, name),
    )

    child.text = text

    return child


def _plain(container, value="account_id"):
    _element(container, "t", value)


def _rich(container):
    for value in ("account", "_id"):
        run = _element(container, "r")
        _element(run, "t", value)


def _formatted_rich(container):
    run = _element(container, "r")
    properties = _element(run, "rPr")

    _element(properties, "b")
    _element(properties, "i")

    font = _element(properties, "rFont")
    font.set("val", "Calibri")

    size = _element(properties, "sz")
    size.set("val", "11")

    _element(run, "t", "account")

    second = _element(container, "r")
    _element(second, "t", "_id")


def _duplicate_plain(container):
    _element(container, "t", "account")
    _element(container, "t", "_id")


def _mixed_plain_rich(container):
    _element(container, "t", "account")

    run = _element(container, "r")
    _element(run, "t", "_id")


def _mixed_rich_plain(container):
    run = _element(container, "r")
    _element(run, "t", "account")

    _element(container, "t", "_id")


def _duplicate_run_text(container):
    run = _element(container, "r")

    _element(run, "t", "account")
    _element(run, "t", "_id")


def _missing_run_text(container):
    run = _element(container, "r")

    _element(run, "rPr")


def _empty_run(container):
    _element(container, "r")


def _nested_plain_text(container):
    text = _element(container, "t", "account")

    _element(text, "t", "_id")


def _unknown_wrapper(container):
    wrapper = _element(container, "unexpected")

    _element(wrapper, "t", "account_id")


def _unknown_run_child(container):
    run = _element(container, "r")

    _element(run, "unexpected")
    _element(run, "t", "account_id")


def _duplicate_run_properties(container):
    run = _element(container, "r")

    _element(run, "rPr")
    _element(run, "rPr")
    _element(run, "t", "account_id")


def _late_run_properties(container):
    run = _element(container, "r")

    _element(run, "t", "account_id")
    _element(run, "rPr")


def _unknown_formatting(container):
    run = _element(container, "r")
    properties = _element(run, "rPr")

    _element(properties, "unexpected")
    _element(run, "t", "account_id")


def _nested_formatting(container):
    run = _element(container, "r")
    properties = _element(run, "rPr")
    bold = _element(properties, "b")

    _element(bold, "unexpected")
    _element(run, "t", "account_id")


def _text_inside_properties(container):
    run = _element(container, "r")
    properties = _element(run, "rPr")

    _element(properties, "t", "hidden")
    _element(run, "t", "account_id")


def _phonetic_annotation(container):
    _element(container, "t", "account_id")

    phonetic = _element(container, "rPh")
    _element(phonetic, "t", "annotation")


def _foreign_namespace(container):
    ET.SubElement(
        container,
        "{urn:synthetic:foreign}t",
    ).text = "account_id"


def _empty_container(container):
    pass


def _build_header(source_kind, builder):
    members = _members()

    if source_kind == "inline":

        def change(root):
            cell = _header_cell(root)

            for child in list(cell):
                cell.remove(child)

            cell.set("t", "inlineStr")

            inline = _element(cell, "is")

            builder(inline)

        _edit(
            members,
            SHEET1,
            change,
        )

    elif source_kind == "shared":

        _add_shared_strings(
            members,
            ["placeholder"],
        )

        _set_scalar_header(
            members,
            "s",
            "0",
        )

        def change(root):
            item = root[0]
            item.clear()

            builder(item)

        _edit(
            members,
            SHARED_STRINGS,
            change,
        )

    else:
        raise AssertionError(
            "Unexpected synthetic source kind."
        )

    return _pack(members)


@pytest.mark.parametrize(
    "source_kind",
    ["inline", "shared"],
)
@pytest.mark.parametrize(
    "builder",
    [
        _plain,
        _rich,
        _formatted_rich,
    ],
)
def test_supported_text_structures(
    capture,
    source_kind,
    builder,
):
    captured = capture(
        _build_header(
            source_kind,
            builder,
        )
    )

    evidence = verify_excel_metadata(
        captured
    )

    assert evidence.objects[0].field_names == (
        "account_id",
        "customer_name",
    )


@pytest.mark.parametrize(
    "source_kind",
    ["inline", "shared"],
)
@pytest.mark.parametrize(
    "builder",
    [
        _duplicate_plain,
        _mixed_plain_rich,
        _mixed_rich_plain,
        _duplicate_run_text,
        _missing_run_text,
        _empty_run,
        _nested_plain_text,
        _unknown_wrapper,
        _unknown_run_child,
        _duplicate_run_properties,
        _late_run_properties,
        _unknown_formatting,
        _nested_formatting,
        _text_inside_properties,
        _phonetic_annotation,
        _foreign_namespace,
        _empty_container,
    ],
)
def test_ambiguous_text_structures_rejected(
    capture,
    source_kind,
    builder,
):
    captured = capture(
        _build_header(
            source_kind,
            builder,
        )
    )

    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(captured)


@pytest.mark.parametrize(
    "cell_type",
    ["str", "s"],
)
def test_scalar_nested_elements_rejected(
    capture,
    cell_type,
):
    members = _members()

    if cell_type == "s":
        _add_shared_strings(
            members,
            ["account_id"],
        )

    value = (
        "0"
        if cell_type == "s"
        else "account_id"
    )

    _set_scalar_header(
        members,
        cell_type,
        value,
    )

    def change(root):
        cell = _header_cell(root)

        scalar = cell.find(
            _tag(SHEET_NS, "v")
        )

        _element(
            scalar,
            "unexpected",
        )

    _edit(
        members,
        SHEET1,
        change,
    )

    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(
            capture(_pack(members))
        )


@pytest.mark.parametrize(
    "source_kind",
    ["inline", "shared"],
)
def test_structure_error_is_sanitized(
    capture,
    source_kind,
):
    private_value = (
        "SYNTHETIC_PRIVATE_HEADER_VALUE"
    )

    def malformed(container):
        _element(
            container,
            "t",
            private_value,
        )

        _element(
            container,
            "t",
            "duplicate",
        )

    captured = capture(
        _build_header(
            source_kind,
            malformed,
        )
    )

    with pytest.raises(
        ExcelHeaderVerificationError
    ) as exc:
        verify_excel_metadata(captured)

    assert private_value not in str(
        exc.value
    )

    assert str(
        captured.evidence.resolved_path
    ) not in str(exc.value)


@pytest.mark.parametrize(
    "source_kind",
    ["inline", "shared"],
)
def test_rejected_structure_source_unchanged(
    capture,
    source_kind,
):
    content = _build_header(
        source_kind,
        _duplicate_plain,
    )

    captured = capture(content)

    source = captured.evidence.resolved_path

    before = source.stat()

    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(captured)

    after = source.stat()

    assert source.read_bytes() == content
    assert before.st_size == after.st_size
    assert before.st_mtime_ns == after.st_mtime_ns
    assert before.st_ctime_ns == after.st_ctime_ns


@pytest.mark.parametrize(
    "source_kind",
    ["inline", "shared"],
)
def test_rejected_structure_not_extracted(
    capture,
    source_kind,
):
    captured = capture(
        _build_header(
            source_kind,
            _duplicate_plain,
        )
    )

    root = captured.evidence.resolved_path.parent

    before = sorted(
        str(path.relative_to(root))
        for path in root.rglob("*")
    )

    with pytest.raises(
        ExcelHeaderVerificationError
    ):
        verify_excel_metadata(captured)

    after = sorted(
        str(path.relative_to(root))
        for path in root.rglob("*")
    )

    assert before == after
