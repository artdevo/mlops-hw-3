import pytest
from pydantic import ValidationError

from app.tools.schemas import TOOL_ARGS


def test_model_cannot_pass_foreign_tenant():
    with pytest.raises(ValidationError):
        TOOL_ARGS["get_account"](tenant_id="borealis")


def test_ticket_id_format_is_validated():
    TOOL_ARGS["get_ticket"](ticket_id="T100")
    with pytest.raises(ValidationError):
        TOOL_ARGS["get_ticket"](ticket_id="T100; DROP TABLE tickets")


def test_unknown_service_rejected():
    with pytest.raises(ValidationError):
        TOOL_ARGS["get_service_status"](service_id="http://evil")
