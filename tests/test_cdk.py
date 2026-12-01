import pytest

cdk = pytest.importorskip("aws_cdk")
from aws_cdk.assertions import Match, Template  # noqa: E402

from infra.stack import Crawl2RagStack  # noqa: E402


@pytest.fixture(scope="module")
def template():
    # Skip asset bundling (pip) so the test runs offline.
    app = cdk.App(context={"aws:cdk:bundling-stacks": []})
    return Template.from_stack(Crawl2RagStack(app, "Test"))


def test_bucket_versioned_and_private(template):
    template.has_resource_properties("AWS::S3::Bucket", {
        "VersioningConfiguration": {"Status": "Enabled"},
        "PublicAccessBlockConfiguration": {"BlockPublicAcls": True, "BlockPublicPolicy": True,
                                           "IgnorePublicAcls": True, "RestrictPublicBuckets": True},
    })


def test_core_resources(template):
    template.resource_count_is("AWS::Scheduler::Schedule", 1)
    template.resource_count_is("AWS::Lambda::Url", 0)  # public Function URLs are not used
    template.has_resource_properties("AWS::ApiGatewayV2::Route", {"RouteKey": "POST /firecrawl"})
    template.has_resource_properties("AWS::ApiGatewayV2::Stage", {
        "DefaultRouteSettings": {"ThrottlingBurstLimit": 50, "ThrottlingRateLimit": 20}})
    template.resource_count_is("AWS::SecretsManager::Secret", 1)
    template.resource_count_is("AWS::SNS::Topic", 1)
    template.resource_count_is("AWS::ECS::TaskDefinition", 0)  # Fargate is opt-in
    template.has_resource_properties("AWS::SQS::Queue", {"RedrivePolicy": Match.object_like({"maxReceiveCount": 3})})
    template.has_resource_properties("AWS::Lambda::EventSourceMapping", {
        "FunctionResponseTypes": ["ReportBatchItemFailures"]})
    template.has_resource_properties("AWS::Lambda::EventSourceMapping", {"MaximumBatchingWindowInSeconds": 300})


def test_kb_ids_are_parameters(template):
    params = template.to_json()["Parameters"]
    assert params["KnowledgeBaseId"]["Default"] == "NONE"
    assert params["DataSourceId"]["Default"] == "NONE"


def test_fargate_optional():
    app = cdk.App(context={"aws:cdk:bundling-stacks": [], "enable_fargate": "true"})
    template = Template.from_stack(Crawl2RagStack(app, "WithFargate"))
    template.resource_count_is("AWS::ECS::TaskDefinition", 1)
    template.resource_count_is("AWS::EC2::NatGateway", 0)


def test_no_public_lambda_permission(template):
    for perm in template.find_resources("AWS::Lambda::Permission").values():
        assert perm["Properties"]["Principal"] != "*"


def test_process_can_move_kb_to_archive(template):
    import json
    policies = json.dumps(template.find_resources("AWS::IAM::Policy"))
    assert "archive/*" in policies and "s3:DeleteObject*" in policies


def test_fargate_extraction_flag():
    import json

    app = cdk.App(context={"aws:cdk:bundling-stacks": [], "enable_fargate": "true",
                           "extract_model_id": "us.amazon.nova-lite-v1:0"})
    template = Template.from_stack(Crawl2RagStack(app, "WithExtract"))
    body = json.dumps(template.to_json())
    assert "EXTRACT_MODEL_ID" in body and "us.amazon.nova-lite-v1:0" in body
    assert "foundation-model/amazon.nova-lite-v1:0" in body and "bedrock:InvokeModel" in body
    plain = Template.from_stack(Crawl2RagStack(cdk.App(context={"aws:cdk:bundling-stacks": [], "enable_fargate": "true"}), "NoExtract"))
    assert "EXTRACT_MODEL_ID" not in json.dumps(plain.to_json())
