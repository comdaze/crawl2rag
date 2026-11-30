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
    template.resource_count_is("AWS::Lambda::Url", 1)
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
