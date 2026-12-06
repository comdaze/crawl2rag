"""crawl2rag stack.

EventBridge Scheduler -> scheduler Lambda -> SQS (sites, DLQ) -> submit Lambda
  -> Firecrawl crawl (webhook) -> API Gateway HTTP API -> webhook Lambda -> S3 raw/
  -> or ECS RunTask (Crawl4AI on Fargate, optional) -> S3 raw/
S3 raw/*.md event -> process Lambda -> DynamoDB versions + S3 kb/ + SNS
  -> SQS (ingest, debounced) -> ingest Lambda -> bedrock-agent StartIngestionJob

The knowledge base and its S3 data source are NOT created here (PoC). Point a
Bedrock KB S3 data source at this bucket with inclusion prefix `kb/`, then pass
KnowledgeBaseId and DataSourceId as stack parameters.
"""

from __future__ import annotations
import json

from aws_cdk import (
    CfnOutput,
    CfnParameter,
    Duration,
    RemovalPolicy,
    SecretValue,
    Stack,
    TimeZone,
)
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_integrations as apigw_integrations
from aws_cdk import aws_codebuild as codebuild
from aws_cdk import aws_dynamodb as ddb
from aws_cdk import aws_ecr as ecr
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_ecs as ecs
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_lambda_event_sources as sources
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_s3_notifications as s3n
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_scheduler_targets as targets
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sqs as sqs
from constructs import Construct

from infra.bundling import ROOT, lambda_code

TASK_ROOT = "/var/task"


class Crawl2RagStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        ctx = self.node.try_get_context
        sites_file = ctx("sites_config") or "config/sites.example.yaml"
        schema_file = ctx("metadata_schema") or "config/metadata_schema.example.json"
        enable_fargate = str(ctx("enable_fargate") or "false").lower() == "true"

        kb_id = CfnParameter(self, "KnowledgeBaseId", default="NONE",
                             description="Existing Bedrock knowledge base ID (NONE = skip ingestion)")
        ds_id = CfnParameter(self, "DataSourceId", default="NONE",
                             description="S3 data source ID of that knowledge base (inclusion prefix kb/)")

        # ---- storage -------------------------------------------------------------
        bucket = s3.Bucket(
            self, "Bucket",
            versioned=True,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            object_ownership=s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
            removal_policy=RemovalPolicy.RETAIN,
            lifecycle_rules=[
                s3.LifecycleRule(id="raw-history", prefix="raw/",
                                 noncurrent_version_expiration=Duration.days(365)),
                s3.LifecycleRule(abort_incomplete_multipart_upload_after=Duration.days(7)),
                # CodeBuild source zips for the collector image (scripts/build_collector_image.py).
                s3.LifecycleRule(id="build-sources", prefix="build/", expiration=Duration.days(1),
                                 noncurrent_version_expiration=Duration.days(1)),
            ],
        )
        table = ddb.TableV2(
            self, "Versions",
            partition_key=ddb.Attribute(name="doc_key", type=ddb.AttributeType.STRING),
            sort_key=ddb.Attribute(name="version", type=ddb.AttributeType.NUMBER),
            billing=ddb.Billing.on_demand(),
            point_in_time_recovery_specification=ddb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True),
            removal_policy=RemovalPolicy.RETAIN,
            global_secondary_indexes=[ddb.GlobalSecondaryIndexPropsV2(
                index_name="by_hash",
                partition_key=ddb.Attribute(name="content_hash", type=ddb.AttributeType.STRING),
                projection_type=ddb.ProjectionType.ALL,
            )],
        )
        # Append-only lifecycle log, one item per created / updated / reappeared / withdrawn event,
        # written by process in the same transaction as the versions change (crawl2rag.versioning).
        change_log = ddb.TableV2(
            self, "ChangeLog",
            partition_key=ddb.Attribute(name="day", type=ddb.AttributeType.STRING),
            sort_key=ddb.Attribute(name="sk", type=ddb.AttributeType.STRING),
            billing=ddb.Billing.on_demand(),
            point_in_time_recovery_specification=ddb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True),
            removal_policy=RemovalPolicy.RETAIN,
        )
        topic = sns.Topic(self, "Changes", display_name="crawl2rag document changes", enforce_ssl=True)

        # Placeholder only. Set the real values after deploy:
        #   aws secretsmanager put-secret-value --secret-id <arn> \
        #     --secret-string '{"api_key":"fc-...","webhook_secret":"..."}'
        secret = secretsmanager.Secret(
            self, "FirecrawlSecret",
            description="Firecrawl API key and webhook signing secret (JSON: api_key, webhook_secret)",
            secret_object_value={
                "api_key": SecretValue.unsafe_plain_text("REPLACE_ME"),
                "webhook_secret": SecretValue.unsafe_plain_text("REPLACE_ME"),
            },
        )

        # ---- queues --------------------------------------------------------------
        site_dlq = sqs.Queue(self, "SiteDLQ", retention_period=Duration.days(14), enforce_ssl=True)
        site_queue = sqs.Queue(
            self, "SiteQueue", visibility_timeout=Duration.minutes(12), enforce_ssl=True,
            dead_letter_queue=sqs.DeadLetterQueue(queue=site_dlq, max_receive_count=3),
        )
        ingest_dlq = sqs.Queue(self, "IngestDLQ", retention_period=Duration.days(14), enforce_ssl=True)
        ingest_queue = sqs.Queue(
            self, "IngestQueue", visibility_timeout=Duration.minutes(15), enforce_ssl=True,
            # ~5 hours of retries while an earlier ingestion job is still running.
            dead_letter_queue=sqs.DeadLetterQueue(queue=ingest_dlq, max_receive_count=20),
        )
        process_dlq = sqs.Queue(self, "ProcessDLQ", retention_period=Duration.days(14), enforce_ssl=True)

        # ---- Lambdas -------------------------------------------------------------
        code = lambda_code(sites_file, schema_file)
        common_env = {
            "SITES_CONFIG": f"{TASK_ROOT}/config/sites.yaml",
            "METADATA_SCHEMA": f"{TASK_ROOT}/config/metadata_schema.json",
            "BUCKET_NAME": bucket.bucket_name,
            "LOG_LEVEL": "INFO",
        }

        def fn(name: str, handler: str, timeout: int, env: dict[str, str], **extra) -> lambda_.Function:
            log_group = logs.LogGroup(self, f"{name}Logs", retention=logs.RetentionDays.ONE_MONTH,
                                      removal_policy=RemovalPolicy.DESTROY)
            return lambda_.Function(
                self, name,
                runtime=lambda_.Runtime.PYTHON_3_12,
                architecture=lambda_.Architecture.ARM_64,
                handler=f"crawl2rag.handlers.{handler}.handler",
                code=code,
                timeout=Duration.seconds(timeout),
                memory_size=512,
                environment={**common_env, **env},
                log_group=log_group,
                **extra,
            )

        scheduler_fn = fn("SchedulerFn", "scheduler", 60, {"SITE_QUEUE_URL": site_queue.queue_url})
        site_queue.grant_send_messages(scheduler_fn)

        webhook_fn = fn("WebhookFn", "webhook", 30, {"FIRECRAWL_SECRET_ARN": secret.secret_arn})
        secret.grant_read(webhook_fn)
        bucket.grant_put(webhook_fn, "raw/*")
        bucket.grant_read(webhook_fn, "raw/*")  # HeadObject for the change-tracking skip
        # Public HTTPS endpoint for Firecrawl callbacks. An HTTP API is used instead of a
        # Lambda Function URL: the Lambda permission is scoped to this API (not Principal *),
        # which accounts that auto-remove public Lambda policies accept. The handler
        # still rejects any request without a valid X-Firecrawl-Signature.
        webhook_api = apigw.HttpApi(self, "WebhookApi", description="crawl2rag Firecrawl webhook")
        webhook_api.add_routes(
            path="/firecrawl", methods=[apigw.HttpMethod.POST],
            integration=apigw_integrations.HttpLambdaIntegration("WebhookIntegration", webhook_fn),
        )
        stage = webhook_api.default_stage.node.default_child
        stage.default_route_settings = apigw.CfnStage.RouteSettingsProperty(
            throttling_burst_limit=50, throttling_rate_limit=20)
        # Access log of the public endpoint: who called, and what API Gateway answered.
        access_logs = logs.LogGroup(self, "WebhookApiAccessLogs", retention=logs.RetentionDays.ONE_MONTH,
                                    removal_policy=RemovalPolicy.DESTROY)
        stage.access_log_settings = apigw.CfnStage.AccessLogSettingsProperty(
            destination_arn=access_logs.log_group_arn,
            format=json.dumps({
                "requestId": "$context.requestId", "ip": "$context.identity.sourceIp",
                "requestTime": "$context.requestTime", "method": "$context.httpMethod",
                "routeKey": "$context.routeKey", "status": "$context.status",
                "protocol": "$context.protocol", "responseLength": "$context.responseLength",
                "userAgent": "$context.identity.userAgent",
                "integrationStatus": "$context.integrationStatus",
                "integrationError": "$context.integrationErrorMessage",
            }),
        )
        webhook_endpoint = f"{webhook_api.api_endpoint}/firecrawl"

        submit_fn = fn("SubmitFn", "submit", 120, {
            "FIRECRAWL_SECRET_ARN": secret.secret_arn,
            "WEBHOOK_URL": webhook_endpoint,
            "FIRECRAWL_EXTRACT": "true",
        })
        secret.grant_read(submit_fn)
        bucket.grant_put(submit_fn, "raw/*")  # single-page scrapes write directly
        bucket.grant_read(submit_fn, "raw/*")  # HeadObject for the change-tracking skip
        submit_fn.add_event_source(sources.SqsEventSource(
            site_queue, batch_size=5, report_batch_item_failures=True, max_concurrency=5))

        process_fn = fn("ProcessFn", "process", 120, {
            "TABLE_NAME": table.table_name,
            "CHANGES_TABLE": change_log.table_name,
            "TOPIC_ARN": topic.topic_arn,
            "INGEST_QUEUE_URL": ingest_queue.queue_url,
        }, dead_letter_queue=process_dlq, retry_attempts=2)
        bucket.grant_read(process_fn, "raw/*")
        bucket.grant_read_write(process_fn, "kb/*")  # includes DeleteObject: archive moves
        bucket.grant_read_write(process_fn, "archive/*")
        table.grant_read_write_data(process_fn)
        change_log.grant(process_fn, "dynamodb:PutItem")  # append only
        topic.grant_publish(process_fn)
        ingest_queue.grant_send_messages(process_fn)
        bucket.add_event_notification(
            s3.EventType.OBJECT_CREATED, s3n.LambdaDestination(process_fn),
            s3.NotificationKeyFilter(prefix="raw/", suffix=".md"),
        )

        ingest_fn = fn("IngestFn", "ingest", 60, {
            "KB_ID": kb_id.value_as_string, "DATA_SOURCE_ID": ds_id.value_as_string})
        ingest_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["bedrock:StartIngestionJob", "bedrock:ListIngestionJobs"],
            resources=[f"arn:{self.partition}:bedrock:{self.region}:{self.account}:knowledge-base/"
                       f"{kb_id.value_as_string}"],
        ))
        ingest_fn.add_event_source(sources.SqsEventSource(
            ingest_queue, batch_size=1000, max_batching_window=Duration.minutes(5), max_concurrency=2))

        # ---- schedule ------------------------------------------------------------
        scheduler.Schedule(
            self, "DailySchedule",
            description="crawl2rag: queue sites that are due today",
            enabled=str(ctx("schedule_enabled") or "true").lower() == "true",
            schedule=scheduler.ScheduleExpression.cron(
                minute="0", hour="2", time_zone=TimeZone.of(ctx("schedule_timezone") or "Asia/Shanghai")),
            target=targets.LambdaInvoke(scheduler_fn, retry_attempts=2),
        )

        # ---- optional Crawl4AI collector on Fargate ------------------------------
        if enable_fargate:
            self._fargate(bucket, submit_fn, sites_file, schema_file)

        CfnOutput(self, "BucketName", value=bucket.bucket_name)
        CfnOutput(self, "TableName", value=table.table_name)
        CfnOutput(self, "ChangesTableName", value=change_log.table_name)
        CfnOutput(self, "WebhookUrl", value=webhook_endpoint)
        CfnOutput(self, "FirecrawlSecretArn", value=secret.secret_arn)
        CfnOutput(self, "TopicArn", value=topic.topic_arn)
        CfnOutput(self, "SiteDLQUrl", value=site_dlq.queue_url)
        CfnOutput(self, "SchedulerFunctionName", value=scheduler_fn.function_name)

    def _fargate(self, bucket: s3.Bucket, submit_fn: lambda_.Function, sites_file: str, schema_file: str) -> None:
        vpc_id = self.node.try_get_context("vpc_id")
        vpc = (ec2.Vpc.from_lookup(self, "Vpc", vpc_id=vpc_id) if vpc_id else ec2.Vpc(
            self, "Vpc", max_azs=2, nat_gateways=0,
            subnet_configuration=[ec2.SubnetConfiguration(name="public", subnet_type=ec2.SubnetType.PUBLIC)],
        ))
        cluster = ecs.Cluster(self, "Cluster", vpc=vpc, container_insights_v2=ecs.ContainerInsights.ENABLED)
        image = self._collector_image(bucket, sites_file, schema_file)
        task = ecs.FargateTaskDefinition(
            self, "Crawl4aiTask", cpu=2048, memory_limit_mib=4096,
            runtime_platform=ecs.RuntimePlatform(cpu_architecture=ecs.CpuArchitecture.ARM64,
                                                 operating_system_family=ecs.OperatingSystemFamily.LINUX),
        )
        container = task.add_container(
            "crawler",
            container_name="crawler",
            image=image,
            environment={
                "SITES_CONFIG": "/app/config/sites.yaml",
                "METADATA_SCHEMA": "/app/config/metadata_schema.json",
                "BUCKET_NAME": bucket.bucket_name,
            },
            logging=ecs.LogDriver.aws_logs(stream_prefix="crawl4ai", log_group=logs.LogGroup(
                self, "Crawl4aiLogs", retention=logs.RetentionDays.ONE_MONTH, removal_policy=RemovalPolicy.DESTROY)),
        )
        bucket.grant_put(task.task_role, "raw/*")
        # Optional LLM metadata extraction for Crawl4AI pages (crawl2rag.extract).
        # Example: -c extract_model_id=us.amazon.nova-lite-v1:0 (US cross-Region inference profile).
        extract_model_id = self.node.try_get_context("extract_model_id")
        if extract_model_id:
            container.add_environment("EXTRACT_MODEL_ID", extract_model_id)
            base_model = extract_model_id.split(".", 1)[1] if extract_model_id.split(".", 1)[0] in (
                "us", "eu", "apac", "global", "au", "jp", "ca") else extract_model_id
            resources = [f"arn:{self.partition}:bedrock:*::foundation-model/{base_model}"]
            if base_model != extract_model_id:  # inference profile: allow the profile and its routed model
                resources.append(f"arn:{self.partition}:bedrock:{self.region}:{self.account}:inference-profile/{extract_model_id}")
            task.task_role.add_to_principal_policy(iam.PolicyStatement(actions=["bedrock:InvokeModel"], resources=resources))
        security_group = ec2.SecurityGroup(self, "CrawlerSg", vpc=vpc, allow_all_outbound=True,
                                           description="crawl4ai task: egress only")
        subnets = vpc.select_subnets(subnet_type=ec2.SubnetType.PUBLIC)
        submit_fn.add_environment("ECS_CLUSTER_ARN", cluster.cluster_arn)
        submit_fn.add_environment("ECS_TASK_DEFINITION_ARN", task.task_definition_arn)
        submit_fn.add_environment("ECS_CONTAINER_NAME", container.container_name)
        submit_fn.add_environment("ECS_SUBNET_IDS", ",".join(subnets.subnet_ids))
        submit_fn.add_environment("ECS_SECURITY_GROUP_IDS", security_group.security_group_id)
        submit_fn.add_environment("ECS_ASSIGN_PUBLIC_IP", "ENABLED")
        task.grant_run(submit_fn)
        # RunTask is called with tags (site_id), which needs ecs:TagResource on the new task.
        submit_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["ecs:TagResource"],
            resources=[f"arn:{self.partition}:ecs:{self.region}:{self.account}:task/{cluster.cluster_name}/*"],
            conditions={"StringEquals": {"ecs:CreateAction": "RunTask"}},
        ))

    def _collector_image(self, bucket: s3.Bucket, sites_file: str, schema_file: str) -> ecs.ContainerImage:
        """Crawl4AI image source.

        collector_image=asset (default): CDK builds the image locally at deploy (needs Docker).
        collector_image=ecr: the task uses <repo>:<collector_image_tag> from a private ECR repo,
        built by a CodeBuild project on ARM (scripts/build_collector_image.py). No local Docker.
        The ECR repo and CodeBuild project only exist in ecr mode.
        """
        mode = self.node.try_get_context("collector_image") or "asset"
        if mode == "asset":
            return ecs.ContainerImage.from_asset(
                str(ROOT), file="docker/crawl4ai.Dockerfile",
                build_args={"SITES_FILE": sites_file, "SCHEMA_FILE": schema_file},
                exclude=[".venv", ".git", "cdk.out", "tests", ".env", "*.xlsx"],
            )
        if mode != "ecr":
            raise ValueError(f"collector_image must be 'asset' or 'ecr', not {mode!r}")

        repo = ecr.Repository(
            self, "CollectorRepo",
            image_scan_on_push=True,
            removal_policy=RemovalPolicy.DESTROY, empty_on_delete=True,  # images are rebuildable
            lifecycle_rules=[ecr.LifecycleRule(description="keep the last 3 images", max_image_count=3)],
        )
        build_logs = logs.LogGroup(self, "CollectorBuildLogs", retention=logs.RetentionDays.ONE_WEEK,
                                   removal_policy=RemovalPolicy.DESTROY)
        project = codebuild.Project(
            self, "CollectorImageBuild",
            description="crawl2rag: build the Crawl4AI collector image (arm64) and push it to ECR",
            source=codebuild.Source.s3(bucket=bucket, path="build/source.zip"),
            environment=codebuild.BuildEnvironment(
                build_image=codebuild.LinuxArmBuildImage.AMAZON_LINUX_2023_STANDARD_3_0,
                compute_type=codebuild.ComputeType.SMALL,  # lowest ARM tier
                privileged=True,  # docker build
            ),
            environment_variables={
                "REPO_URI": codebuild.BuildEnvironmentVariable(value=repo.repository_uri),
                "IMAGE_TAG": codebuild.BuildEnvironmentVariable(value="latest"),
                "SITES_FILE": codebuild.BuildEnvironmentVariable(value=sites_file),
                "SCHEMA_FILE": codebuild.BuildEnvironmentVariable(value=schema_file),
            },
            build_spec=codebuild.BuildSpec.from_object({
                "version": "0.2",
                "phases": {
                    "pre_build": {"commands": [
                        'aws ecr get-login-password --region "$AWS_DEFAULT_REGION"'
                        ' | docker login --username AWS --password-stdin "${REPO_URI%%/*}"',
                    ]},
                    "build": {"commands": [
                        'docker build --platform linux/arm64 -f docker/crawl4ai.Dockerfile'
                        ' --build-arg SITES_FILE="$SITES_FILE" --build-arg SCHEMA_FILE="$SCHEMA_FILE"'
                        ' -t "$REPO_URI:$IMAGE_TAG" -t "$REPO_URI:build-$CODEBUILD_BUILD_NUMBER" .',
                    ]},
                    "post_build": {"commands": ['docker push --all-tags "$REPO_URI"']},
                },
            }),
            timeout=Duration.minutes(30),
            logging=codebuild.LoggingOptions(cloud_watch=codebuild.CloudWatchLoggingOptions(log_group=build_logs)),
        )
        repo.grant_pull_push(project)
        CfnOutput(self, "CollectorRepoUri", value=repo.repository_uri)
        CfnOutput(self, "CollectorBuildProject", value=project.project_name)
        return ecs.ContainerImage.from_ecr_repository(repo, tag=self.node.try_get_context("collector_image_tag") or "latest")
