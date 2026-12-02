import httpx
import pytest

import backend.pipeline as pipeline
import backend.prompts as prompts
from fakes import FakeClient, FakePhoenix, record
from backend.lark_base import ConfigError, FIELD_NLU_INGESTION, FIELD_STATUS
from backend.nlu_rules import (
    RULE_CSV_COLUMNS_V1,
    RULE_CSV_COLUMNS_V2,
    RuleMappingError,
    csv_to_rules,
)
from backend.phoenix_client import PhoenixApiError, PhoenixClient


V2_HEADER = ",".join(RULE_CSV_COLUMNS_V2)
V1_HEADER = ",".join(RULE_CSV_COLUMNS_V1)


def v2_row(rule_name="CLASS_A_PTP", condition="1"):
    return (
        f'{rule_name},default_placement,80,agent,"Opening",10,{condition},"Greeting",'
        'opening_greeting_intent,"The agent greets the client.",,"Good","Bad",'
        '"The greeting was missing","Improve the greeting"'
    )


def rpc_ptp_csv(condition="1"):
    return f"{V2_HEADER}\n{v2_row('CLASS_A_RIGHT_PARTY_CONTACT', condition)}\n{v2_row('CLASS_A_PTP', condition)}\n"


def test_csv_to_rules_maps_v2_and_ignores_intent_definition():
    rules = csv_to_rules(f"{V2_HEADER}\n{v2_row()}\n")

    assert rules == [{
        "rule_name": "CLASS_A_PTP",
        "placement_name": "default_placement",
        "speaker": "agent",
        "component": "Opening",
        "component_condition_id": 1,
        "checklist_name": "Greeting",
        "intent": "opening_greeting_intent",
        "entity": None,
        "fail_recommendation": "Improve the greeting",
        "component_score": 10.0,
        "special_condition": None,
        "passing_component_remarks": "Good",
        "failing_component_remarks": "Bad",
        "failing_intent_remarks": "The greeting was missing",
        "passing_score": 80.0,
    }]


def test_csv_to_rules_supports_v1_and_empty_optional_cells():
    row = 'CLASS_A_PTP,default_placement,80,agent,"Opening",,1,"Greeting",intent,,,,,'
    rules = csv_to_rules(f"{V1_HEADER}\n{row}\n")
    assert rules[0]["component_score"] is None
    assert rules[0]["passing_component_remarks"] is None
    assert rules[0]["passing_score"] == 80.0


@pytest.mark.parametrize(
    "csv_text, message",
    [
        ("wrong,header\nvalue\n", "header"),
        (f"{V2_HEADER}\n{v2_row(condition='1.5')}\n", "integer"),
        (f"{V2_HEADER}\n{v2_row(condition='nan')}\n", "finite"),
        (f"{V2_HEADER}\n{v2_row().replace('CLASS_A_PTP', '', 1)}\n", "Rule Name is required"),
        (f"{V2_HEADER}\n{v2_row()}\nextra\n", "columns"),
    ],
)
def test_csv_to_rules_rejects_malformed_rows(csv_text, message):
    with pytest.raises(RuleMappingError, match=message):
        csv_to_rules(csv_text)


def test_pipeline_rejects_unrequested_rule_names_before_uploading():
    csv_text = f"{V2_HEADER}\n{v2_row('CLASS_A_UNRELATED')}\n"
    client = FakeClient([record("r1")])

    report = pipeline.process_ticked_rows(client, RuleCsvLLM(csv_text))

    assert report.results[0].status == "Failed"
    assert "disposition mismatch" in report.results[0].detail
    assert client.uploads == {}
    assert client.records["r1"]["fields"][FIELD_STATUS] == "Failed"


def test_phoenix_configuration_must_be_complete(monkeypatch):
    monkeypatch.setenv("PHOENIX_API_BASE_URL", "https://phoenix.example")
    monkeypatch.delenv("PHOENIX_INGEST_API_KEY", raising=False)

    with pytest.raises(ConfigError, match="must be set together"):
        PhoenixClient.from_env()


def test_phoenix_client_sends_dedicated_bearer_key_and_payload():
    seen = {}

    def handler(request: httpx.Request):
        seen["url"] = str(request.url)
        seen["authorization"] = request.headers["authorization"]
        seen["json"] = request.read().decode()
        return httpx.Response(200, json={"replaced": [{"inserted": 1}]})

    client = PhoenixClient(
        "https://phoenix.example/",
        "secret-key",
        transport=httpx.MockTransport(handler),
    )
    result = client.replace_rules([{"rule_name": "RULE_A"}])

    assert result["replaced"][0]["inserted"] == 1
    assert seen["url"] == "https://phoenix.example/api/v3/rules/bulk_replace/"
    assert seen["authorization"] == "Bearer secret-key"
    assert '"rule_name":"RULE_A"' in seen["json"]


def test_phoenix_client_does_not_expose_key_in_api_error():
    def handler(request: httpx.Request):
        return httpx.Response(422, json={"detail": "bad rule"})

    client = PhoenixClient("https://phoenix.example", "secret-key", transport=httpx.MockTransport(handler))
    with pytest.raises(PhoenixApiError, match="bad rule") as error:
        client.replace_rules([])
    assert "secret-key" not in str(error.value)


class RuleCsvLLM:
    def __init__(self, csv_text):
        self.csv_text = csv_text

    def generate_csv(self, row_date, sub_campaign, files):
        return self.csv_text


def test_pipeline_ingests_generated_slices_after_attaching_them():
    csv_text = rpc_ptp_csv()
    client = FakeClient([record("r1")])
    phoenix = FakePhoenix(response={
        "replaced": [{"rule_name": "CLASS_A_PTP", "inserted": 1}],
    })

    report = pipeline.process_ticked_rows(client, RuleCsvLLM(csv_text), phoenix=phoenix)

    assert report.results[0].status == "Integrated"
    assert report.results[0].ingestion.startswith("Ingested 2 rule row")
    assert len(phoenix.calls) == 1
    assert {rule["rule_name"] for rule in phoenix.calls[0]} == {
        "CLASS_A_RIGHT_PARTY_CONTACT", "CLASS_A_PTP"
    }
    assert client.records["r1"]["fields"][FIELD_STATUS] == "Integrated"
    assert "Ingested 2 rule row" in client.records["r1"]["fields"][FIELD_NLU_INGESTION]


def test_ingestion_failure_keeps_generated_row_integrated():
    csv_text = rpc_ptp_csv()
    client = FakeClient([record("r1")])
    phoenix = FakePhoenix(error=RuntimeError("Phoenix unavailable"))

    report = pipeline.process_ticked_rows(client, RuleCsvLLM(csv_text), phoenix=phoenix)

    assert report.results[0].status == "Integrated"
    assert report.results[0].ingestion.startswith("Failed: RuntimeError")
    assert client.records["r1"]["fields"][FIELD_STATUS] == "Integrated"
    assert "Phoenix unavailable" in client.records["r1"]["fields"][FIELD_NLU_INGESTION]
    assert client.records["r1"]["fields"][pipeline.FIELD_OUTPUT] == [
        {"file_token": "up1"}, {"file_token": "up2"}
    ]


def test_mapping_failure_rejects_csv_before_uploading_or_ingesting():
    csv_text = rpc_ptp_csv(condition="not-an-integer")
    client = FakeClient([record("r1")])
    phoenix = FakePhoenix()

    report = pipeline.process_ticked_rows(client, RuleCsvLLM(csv_text), phoenix=phoenix)

    assert report.results[0].status == "Failed"
    assert "RuleMappingError" in report.results[0].detail
    assert phoenix.calls == []
    assert client.records["r1"]["fields"][FIELD_STATUS] == "Failed"
    assert pipeline.FIELD_OUTPUT not in client.records["r1"]["fields"]
