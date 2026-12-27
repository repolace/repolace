"""The observability host: OpenTelemetry Collector, Tempo, Prometheus, Loki and Grafana on one small VM in the
app host's network. The files it runs are `infra/observability/`, the same ones a laptop uses.

Its own VM because the app host has 8 GiB and already runs the stores, torch and the sandboxes. In the app's VPC so
nothing it listens on is public: two ports, open to the app host's security group only. Both still ask for a token,
because a container on the app host leaves from the same address as the worker. Grafana is not among them: it is
reached with SSM port forwarding.

The app's network is given by id rather than by a reference to `RepolaceAppStack`, so deploying or deleting this
stack never changes that one.
"""

import re

from aws_cdk import ArnFormat, CfnOutput, Environment, RemovalPolicy, Size, Stack
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_iam as iam
from constructs import Construct

from stacks.site_stack import PinnedImage

OBS_ENV_SECRET = "repolace-obs-env"
OTLP_PORT = 4318
TRACE_READ_PORT = 3201
REGION = "us-east-1"

REQUIRED = {
    "obs_account": r"\d{12}",
    "obs_ami_id": r"ami-[0-9a-f]{8,17}",
    # A commit, never a branch: root runs what is fetched at it.
    "obs_bootstrap_ref": r"[0-9a-f]{40}",
    "obs_vpc_id": r"vpc-[0-9a-f]{8,17}",
    "obs_subnet_id": r"subnet-[0-9a-f]{8,17}",
    "obs_zone": rf"{REGION}[a-z]",
    "obs_app_security_group_id": r"sg-[0-9a-f]{8,17}",
}


class RepolaceObsStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        context = {key: str(scope.node.try_get_context(key) or "") for key in REQUIRED}
        for key, pattern in REQUIRED.items():
            if not re.fullmatch(pattern, context[key]):
                raise ValueError(f"context '{key}' is required and must match {pattern} (see infra/aws/README.md)")
        kwargs.setdefault("termination_protection", True)
        kwargs.setdefault("env", Environment(account=context["obs_account"], region=REGION))
        super().__init__(scope, construct_id, **kwargs)

        instance_type = str(self.node.try_get_context("obs_instance_type") or "t4g.medium")  # the services' limits add up to 2.8 GiB
        data_gib = int(self.node.try_get_context("obs_data_volume_gib") or 30)
        github_repo = str(self.node.try_get_context("github_repo") or "repolace/repolace")

        vpc = ec2.Vpc.from_vpc_attributes(
            self,
            "AppVpc",
            vpc_id=context["obs_vpc_id"],
            availability_zones=[context["obs_zone"]],
            public_subnet_ids=[context["obs_subnet_id"]],
        )
        app_sg = ec2.SecurityGroup.from_security_group_id(self, "AppHostSg", context["obs_app_security_group_id"], mutable=False)
        sg = ec2.SecurityGroup(
            self, "HostSg", vpc=vpc, description="Observability host: two ports, from the app host only", allow_all_outbound=True
        )
        sg.add_ingress_rule(app_sg, ec2.Port.tcp(OTLP_PORT), "Telemetry from the app host")
        sg.add_ingress_rule(app_sg, ec2.Port.tcp(TRACE_READ_PORT), "Trace reads from the app host")

        role = iam.Role(
            self,
            "HostRole",
            assumed_by=iam.ServicePrincipal("ec2.amazonaws.com"),
            description="Observability host: SSM and its one secret",
            managed_policies=[iam.ManagedPolicy.from_aws_managed_policy_name("AmazonSSMManagedInstanceCore")],
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="ReadTheObsSecret",
                actions=["secretsmanager:GetSecretValue"],
                # Exactly one secret: Secrets Manager appends a hyphen and six random characters to the name.
                resources=[
                    self.format_arn(
                        service="secretsmanager",
                        resource="secret",
                        resource_name=f"{OBS_ENV_SECRET}-??????",
                        arn_format=ArnFormat.COLON_RESOURCE_NAME,
                    )
                ],
            )
        )

        instance = ec2.Instance(
            self,
            "Host",
            vpc=vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC),
            instance_type=ec2.InstanceType(instance_type),
            machine_image=PinnedImage(context["obs_ami_id"]),
            security_group=sg,
            role=role,
            user_data=ec2.UserData.for_linux(),
            user_data_causes_replacement=False,
            associate_public_ip_address=True,  # outbound only: the VPC has no NAT
            block_devices=[
                ec2.BlockDevice(
                    device_name="/dev/xvda",
                    volume=ec2.BlockDeviceVolume.ebs(
                        20, volume_type=ec2.EbsDeviceVolumeType.GP3, encrypted=True, delete_on_termination=True
                    ),
                )
            ],
        )
        instance.instance.add_property_override(
            "MetadataOptions", {"HttpTokens": "required", "HttpPutResponseHopLimit": 1, "HttpEndpoint": "enabled"}
        )

        # Two weeks of telemetry, which nothing else depends on: no snapshots, and deleted with the stack.
        volume = ec2.Volume(
            self,
            "DataVolume",
            availability_zone=context["obs_zone"],
            size=Size.gibibytes(data_gib),
            volume_type=ec2.EbsDeviceVolumeType.GP3,
            encrypted=True,
            removal_policy=RemovalPolicy.DESTROY,
        )
        ec2.CfnVolumeAttachment(self, "DataAttachment", device="/dev/sdf", instance_id=instance.instance_id, volume_id=volume.volume_id)

        ref = context["obs_bootstrap_ref"]
        instance.user_data.add_commands(
            "set -euo pipefail",
            "mkdir -p /opt/repolace",
            "cat > /opt/repolace/host.env <<'HOSTENV'",
            f"AWS_REGION={self.region}",
            f"OBS_ENV_SECRET={OBS_ENV_SECRET}",
            f"DATA_VOLUME_ID={volume.volume_id}",
            f"BOOTSTRAP_REPO={github_repo}",
            f"BOOTSTRAP_REF={ref}",
            "HOSTENV",
            "chmod 0644 /opt/repolace/host.env",
            f"curl -fsSL -o /opt/repolace/bootstrap-obs.sh https://raw.githubusercontent.com/{github_repo}/{ref}/infra/aws/bootstrap-obs.sh",
            "chmod 0755 /opt/repolace/bootstrap-obs.sh",
            "/opt/repolace/bootstrap-obs.sh",
        )

        CfnOutput(self, "InstanceId", value=instance.instance_id)
        # What the app's secrets take. A replaced instance gets a new address, and they must follow it.
        CfnOutput(self, "OtlpEndpoint", value=f"http://{instance.instance_private_ip}:{OTLP_PORT}")
        CfnOutput(self, "TempoUrl", value=f"http://{instance.instance_private_ip}:{TRACE_READ_PORT}")
