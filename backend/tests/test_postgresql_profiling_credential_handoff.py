"""Security contract tests for protected PostgreSQL credential handoff.

All credentials in this module are synthetic test values.
No source database, network access, or persistent credential storage
is required.
"""

import importlib
import inspect
import logging
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pydantic import SecretStr


MODULE_NAME = (
    "app.services.postgresql_profiling_credential_handoff"
)

FUNCTION_NAME = "prepare_postgresql_profiling_credentials"

SYNTHETIC_PASSWORD = "synthetic-handoff-test-only"


@pytest.fixture
def handoff_module():
    return importlib.import_module(MODULE_NAME)


@pytest.fixture
def prepare(handoff_module):
    return getattr(handoff_module, FUNCTION_NAME)


@pytest.fixture
def arguments():
    return {
        "data_source_id": uuid4(),
        "snapshot": object(),
        "account_approval": object(),
        "username": "Synthetic_Profile_User",
        "password": SecretStr(SYNTHETIC_PASSWORD),
    }


@pytest.fixture
def validator(monkeypatch, handoff_module):
    mock = Mock(return_value=None)
    monkeypatch.setattr(
        handoff_module,
        "validate_postgresql_profiling_credentials",
        mock,
    )
    return mock


def test_handoff_interface_is_keyword_only(prepare):
    parameters = inspect.signature(prepare).parameters

    assert tuple(parameters) == (
        "data_source_id",
        "snapshot",
        "account_approval",
        "username",
        "password",
    )

    for parameter in parameters.values():
        assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
        assert parameter.default is inspect.Parameter.empty


def test_handoff_delegates_to_existing_validator(
    prepare, validator, arguments
):
    prepare(**arguments)

    validator.assert_called_once_with(**arguments)


def test_handoff_forwards_original_argument_objects(
    prepare, validator, arguments
):
    prepare(**arguments)

    assert validator.call_count == 1
    assert validator.call_args.args == ()

    forwarded = validator.call_args.kwargs

    assert set(forwarded) == set(arguments)

    for name, original in arguments.items():
        assert forwarded[name] is original


def test_handoff_returns_original_protected_password(
    prepare, validator, arguments
):
    result = prepare(**arguments)

    assert type(result) is SecretStr
    assert result is arguments["password"]


def test_handoff_does_not_return_validator_result(
    prepare, validator, arguments
):
    validator.return_value = object()

    result = prepare(**arguments)

    assert result is arguments["password"]
    assert result is not validator.return_value


@pytest.mark.parametrize(
    "value",
    [
        "ordinary-test-value",
        " leading",
        "trailing ",
        "  both  ",
        "   ",
        "case-SENSITIVE",
        "quotes-'\"-backslash-\\",
        "line\nbreak",
        "tab\tcharacter",
        "\u00e9\u4e2d",
        "\U0001f512",
        "e\u0301",
    ],
)
def test_handoff_preserves_password_without_normalization(
    prepare, validator, arguments, value
):
    password = SecretStr(value)
    arguments["password"] = password

    result = prepare(**arguments)

    assert result is password
    assert result.get_secret_value() == value
    assert validator.call_args.kwargs["password"] is password


def test_handoff_does_not_extract_plaintext(
    prepare, validator, arguments, monkeypatch
):
    extraction = Mock(
        side_effect=AssertionError(
            "Plaintext extraction is prohibited during handoff."
        )
    )

    monkeypatch.setattr(
        SecretStr,
        "get_secret_value",
        extraction,
    )

    result = prepare(**arguments)

    assert result is arguments["password"]
    extraction.assert_not_called()
    validator.assert_called_once_with(**arguments)


@pytest.mark.parametrize(
    "message",
    [
        "Execution disabled.",
        "Invalid source scope.",
        "Invalid connection revision.",
        "Invalid account approval.",
        "Username not approved.",
        "Invalid protected password.",
    ],
)
def test_handoff_propagates_authorization_denial(
    prepare, validator, arguments, message
):
    denial = ValueError(message)
    validator.side_effect = denial

    with pytest.raises(ValueError) as captured:
        prepare(**arguments)

    assert captured.value is denial
    validator.assert_called_once_with(**arguments)


def test_denied_handoff_does_not_extract_plaintext(
    prepare, validator, arguments, monkeypatch
):
    extraction = Mock(
        side_effect=AssertionError(
            "Denied credentials must not be extracted."
        )
    )

    monkeypatch.setattr(
        SecretStr,
        "get_secret_value",
        extraction,
    )

    validator.side_effect = ValueError("Authorization denied.")

    with pytest.raises(ValueError, match="Authorization denied"):
        prepare(**arguments)

    extraction.assert_not_called()
    validator.assert_called_once_with(**arguments)


def test_handoff_revalidates_on_every_invocation(
    prepare, validator, arguments
):
    first = prepare(**arguments)

    assert first is arguments["password"]

    validator.side_effect = ValueError("Authorization denied.")

    with pytest.raises(ValueError, match="Authorization denied"):
        prepare(**arguments)

    assert validator.call_count == 2


def test_successful_handoff_does_not_log_credentials(
    prepare, validator, arguments, caplog, capsys
):
    with caplog.at_level(logging.DEBUG):
        result = prepare(**arguments)

    output = capsys.readouterr()

    assert result is arguments["password"]
    assert SYNTHETIC_PASSWORD not in caplog.text
    assert SYNTHETIC_PASSWORD not in output.out
    assert SYNTHETIC_PASSWORD not in output.err
    assert SYNTHETIC_PASSWORD not in repr(result)
    assert SYNTHETIC_PASSWORD not in str(result)


def test_denied_handoff_does_not_log_credentials(
    prepare, validator, arguments, caplog, capsys
):
    validator.side_effect = ValueError("Authorization denied.")

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(ValueError) as captured:
            prepare(**arguments)

    output = capsys.readouterr()

    assert SYNTHETIC_PASSWORD not in str(captured.value)
    assert SYNTHETIC_PASSWORD not in repr(captured.value)
    assert SYNTHETIC_PASSWORD not in caplog.text
    assert SYNTHETIC_PASSWORD not in output.out
    assert SYNTHETIC_PASSWORD not in output.err


def test_real_validator_denies_disabled_execution(
    prepare, arguments, monkeypatch
):
    from app.core.config import settings

    monkeypatch.setattr(
        settings,
        "postgresql_profiling_execution_enabled",
        False,
    )

    with pytest.raises(ValueError):
        prepare(**arguments)


def test_real_validator_denies_invalid_inputs_when_enabled(
    prepare, arguments, monkeypatch
):
    from app.core.config import settings

    monkeypatch.setattr(
        settings,
        "postgresql_profiling_execution_enabled",
        True,
    )

    with pytest.raises(ValueError):
        prepare(**arguments)
