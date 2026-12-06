import json
import pathlib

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


def test_collector_image_from_ecr_needs_no_docker():
    import json

    app = cdk.App(context={"aws:cdk:bundling-stacks": [], "enable_fargate": "true", "collector_image": "ecr"})
    template = Template.from_stack(Crawl2RagStack(app, "WithEcr"))
    app.synth()
    manifest = json.loads((pathlib.Path(app.outdir) / "WithEcr.assets.json").read_text())
    assert manifest.get("dockerImages", {}) == {}  # no local image build
    template.has_resource_properties("AWS::ECR::Repository", {
        "ImageScanningConfiguration": {"ScanOnPush": True},
        "LifecyclePolicy": Match.object_like({"LifecyclePolicyText": Match.string_like_regexp('"countNumber":3')}),
    })
    template.has_resource_properties("AWS::CodeBuild::Project", {"Environment": Match.object_like({
        "Type": "ARM_CONTAINER", "ComputeType": "BUILD_GENERAL1_SMALL", "PrivilegedMode": True})})
    template.has_resource_properties("AWS::S3::Bucket", {"LifecycleConfiguration": {"Rules": Match.array_with([
        Match.object_like({"Id": "build-sources", "Prefix": "build/", "ExpirationInDays": 1})])}})
    task = next(iter(template.find_resources("AWS::ECS::TaskDefinition").values()))
    assert "CollectorRepo" in json.dumps(task["Properties"]["ContainerDefinitions"][0]["Image"])


def test_no_ecr_resources_by_default(template):
    template.resource_count_is("AWS::ECR::Repository", 0)
    template.resource_count_is("AWS::CodeBuild::Project", 0)


def test_submit_can_tag_tasks_it_runs():
    import json

    app = cdk.App(context={"aws:cdk:bundling-stacks": [], "enable_fargate": "true", "collector_image": "ecr"})
    body = json.dumps(Template.from_stack(Crawl2RagStack(app, "TagRun")).find_resources("AWS::IAM::Policy"))
    assert '"ecs:TagResource"' in body and '"ecs:CreateAction": "RunTask"' in body


def test_raw_writers_can_check_existing_pages(template):
    # The change-tracking skip calls HeadObject on raw/; without s3:GetObject it gets 403, not 404.
    import json

    for logical_id, res in template.find_resources("AWS::IAM::Policy").items():
        if logical_id.startswith(("SubmitFn", "WebhookFn")):
            stmts = json.dumps(res["Properties"]["PolicyDocument"]["Statement"])
            assert "s3:GetObject*" in stmts and "/raw/*" in stmts, logical_id


def test_webhook_stage_has_access_logs(template):
    template.has_resource_properties("AWS::ApiGatewayV2::Stage", {
        "AccessLogSettings": Match.object_like({"DestinationArn": Match.any_value(),
                                                "Format": Match.string_like_regexp("sourceIp")}),
    })


def test_change_log_table_is_append_only_for_process(template):
    template.has_resource_properties("AWS::DynamoDB::GlobalTable", {
        "KeySchema": [{"AttributeName": "day", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
    })
    template.has_resource_properties("AWS::Lambda::Function", {
        "Handler": "crawl2rag.handlers.process.handler",
        "Environment": {"Variables": Match.object_like({"CHANGES_TABLE": Match.any_value()})},
    })
    policies = json.dumps(template.find_resources("AWS::IAM::Policy"))
    assert '"dynamodb:PutItem"' in policies
    template.has_output("ChangesTableName", {})
