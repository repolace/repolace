"""The observability host stack, checked against its synthesized template. No AWS credentials, nothing deployed."""

import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("aws_cdk", reason="aws-cdk-lib is installed from infra/aws/requirements.txt")

import aws_cdk as cdk
from aws_cdk.assertions import Template

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from stacks.obs_stack import OBS_ENV_SECRET, RepolaceObsStack

APP_SG = "sg-0123456789abcdef0"
CONTEXT = {
    "obs_account": "123456789012",
    "obs_ami_id": "ami-0123456789abcdef0",
    "obs_bootstrap_ref": "a" * 40,
    "obs_vpc_id": "vpc-0123456789abcdef0",
    "obs_subnet_id": "subnet-0123456789abcdef0",
    "obs_zone": "us-east-1a",
    "obs_app_security_group_id": APP_SG,
}


def stack(**context) -> RepolaceObsStack:
    return RepolaceObsStack(cdk.App(context={**CONTEXT, **context}), "TestObsStack")


@pytest.fixture(scope="module")
def template() -> Template:
    return Template.from_stack(stack())


def only(template: Template, kind: str) -> dict:
    (resource,) = template.find_resources(kind).values()
    return resource["Properties"]


def test_only_the_app_host_can_reach_it_and_only_on_two_ports(template):
    assert not only(template, "AWS::EC2::SecurityGroup").get("SecurityGroupIngress")
    rules = [r["Properties"] for r in template.find_resources("AWS::EC2::SecurityGroupIngress").values()]
    assert sorted((r["FromPort"], r["ToPort"]) for r in rules) == [(3201, 3201), (4318, 4318)]
    for rule in rules:
        assert rule["SourceSecurityGroupId"] == APP_SG
        assert "CidrIp" not in rule and "CidrIpv6" not in rule


def test_it_changes_nothing_of_the_app_stacks_network(template):
    for kind in ("AWS::EC2::VPC", "AWS::EC2::Subnet", "AWS::EC2::SecurityGroupEgress"):
        assert not template.find_resources(kind), kind


def test_the_account_is_named_so_another_accounts_credentials_are_refused():
    assert (stack().account, stack().region) == ("123456789012", "us-east-1")
    assert stack().termination_protection


@pytest.mark.parametrize("key", CONTEXT)
@pytest.mark.parametrize("value", ["", "main"])
def test_every_required_key_is_checked(key, value):
    with pytest.raises(ValueError, match=key):
        stack(**{key: value})


def test_the_host_is_small_pinned_and_has_no_key_pair(template):
    host = only(template, "AWS::EC2::Instance")
    assert (host["ImageId"], host["InstanceType"]) == (CONTEXT["obs_ami_id"], "t4g.medium")
    assert "KeyName" not in host
    assert host["MetadataOptions"] == {"HttpTokens": "required", "HttpPutResponseHopLimit": 1, "HttpEndpoint": "enabled"}
    assert host["BlockDeviceMappings"][0]["Ebs"]["Encrypted"] is True
    volume = only(template, "AWS::EC2::Volume")
    assert volume["Encrypted"] is True and volume["Size"] == 30


def test_the_role_reads_one_secret_and_nothing_else(template):
    (statement,) = only(template, "AWS::IAM::Policy")["PolicyDocument"]["Statement"]
    assert statement["Action"] == "secretsmanager:GetSecretValue"
    assert json.dumps(statement["Resource"]).count("secret:") == 1 and f"{OBS_ENV_SECRET}-??????" in json.dumps(statement["Resource"])


def test_user_data_fetches_the_bootstrap_at_the_commit(template):
    user_data = json.dumps(only(template, "AWS::EC2::Instance")["UserData"])
    assert f"/{'a' * 40}/infra/aws/bootstrap-obs.sh" in user_data
    assert "TOKEN" not in user_data and "PASSWORD" not in user_data


def test_no_em_dash(template):
    assert "—" not in json.dumps(template.to_json())
