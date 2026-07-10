#!/usr/bin/env python3
"""
One shot: build the lab + enable SSM + wait for the agents to register.

Steps folded into this file:
  1. run ../provision_bastion.py            (VPC, bastion, 2 private instances)
  2. create IAM role + instance profile + S3 bucket, attach profile BY TAG
  3. poll until both private instances register in SSM

Then just run:   cd Option-4-SSM && ansible-playbook playbook.yaml

Idempotent: safe to re-run (reuses the IAM role / profile / bucket if present).
"""

import os
import subprocess
import sys
import time

import boto3
import botocore

REGION   = "ap-south-1"
ACCOUNT  = boto3.client("sts").get_caller_identity()["Account"]
ROLE     = "june2026-bastion-ssm-role"
PROFILE  = "june2026-bastion-ssm-profile"
BUCKET   = f"june2026-bastion-ssm-{ACCOUNT}"
PROJECT  = "june2026-bastion"
HERE     = os.path.dirname(os.path.abspath(__file__))
PROVISION = os.path.join(HERE, "..", "provision_bastion.py")

iam = boto3.client("iam", region_name=REGION)
s3  = boto3.client("s3", region_name=REGION)
ec2 = boto3.client("ec2", region_name=REGION)
ssm = boto3.client("ssm", region_name=REGION)


def _ignore(fn, *codes, **kw):
    """Call a boto3 fn, swallowing the given ClientError codes (idempotency)."""
    try:
        return fn(**kw)
    except botocore.exceptions.ClientError as e:
        if e.response["Error"]["Code"] not in codes:
            raise
        return None


# ---------------------------------------------------------------- step 1
def provision():
    print("STEP 1/3  provisioning the lab (../provision_bastion.py) ...\n")
    r = subprocess.run([sys.executable, PROVISION])
    if r.returncode != 0:
        sys.exit("provision_bastion.py failed")
    print("\nSTEP 1/3  done.\n")


# ---------------------------------------------------------------- step 2
def enable_ssm():
    print("STEP 2/3  enabling SSM (IAM role, profile, bucket, attach by tag) ...")

    _ignore(iam.create_role, "EntityAlreadyExists",
            RoleName=ROLE,
            AssumeRolePolicyDocument='{"Version":"2012-10-17","Statement":'
            '[{"Effect":"Allow","Principal":{"Service":"ec2.amazonaws.com"},'
            '"Action":"sts:AssumeRole"}]}',
            Tags=[{"Key": "Project", "Value": PROJECT}])

    iam.attach_role_policy(
        RoleName=ROLE,
        PolicyArn="arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore")

    iam.put_role_policy(
        RoleName=ROLE, PolicyName="ssm-s3-transfer",
        PolicyDocument='{"Version":"2012-10-17","Statement":[{"Effect":"Allow",'
        '"Action":["s3:GetObject","s3:PutObject","s3:DeleteObject",'
        '"s3:ListBucket","s3:GetBucketLocation"],"Resource":'
        f'["arn:aws:s3:::{BUCKET}","arn:aws:s3:::{BUCKET}/*"]}}]}}')

    _ignore(iam.create_instance_profile, "EntityAlreadyExists",
            InstanceProfileName=PROFILE)
    _ignore(iam.add_role_to_instance_profile, "LimitExceeded",
            InstanceProfileName=PROFILE, RoleName=ROLE)

    _ignore(s3.create_bucket, "BucketAlreadyOwnedByYou", "BucketAlreadyExists",
            Bucket=BUCKET,
            CreateBucketConfiguration={"LocationConstraint": REGION})

    print("  waiting 10s for the instance profile to propagate ...")
    time.sleep(10)

    ids = private_instance_ids()
    if not ids:
        sys.exit("No running private instances found after provisioning.")
    print(f"  target instances: {ids}")

    for iid in ids:
        # skip if it already has a profile associated
        assoc = ec2.describe_iam_instance_profile_associations(
            Filters=[{"Name": "instance-id", "Values": [iid]}]
        )["IamInstanceProfileAssociations"]
        if any(a["State"] in ("associating", "associated") for a in assoc):
            print(f"    {iid} already has a profile")
            continue
        ec2.associate_iam_instance_profile(
            InstanceId=iid, IamInstanceProfile={"Name": PROFILE})
        print(f"    attached profile to {iid}")
    print("STEP 2/3  done.\n")
    return ids


def private_instance_ids():
    r = ec2.describe_instances(Filters=[
        {"Name": "tag:Project", "Values": [PROJECT]},
        {"Name": "tag:Name", "Values":
            ["june2026-bastion-private1", "june2026-bastion-private2"]},
        {"Name": "instance-state-name", "Values": ["running"]},
    ])
    return sorted(i["InstanceId"]
                  for res in r["Reservations"] for i in res["Instances"])


def _online(ids):
    info = ssm.describe_instance_information(
        Filters=[{"Key": "InstanceIds", "Values": ids}]
    )["InstanceInformationList"]
    return {i["InstanceId"] for i in info if i["PingStatus"] == "Online"}


def _poll(ids, want, seconds, label):
    deadline = time.time() + seconds
    while time.time() < deadline:
        online = _online(ids)
        print(f"    [{label}] {len(online)}/{len(want)} online: "
              f"{sorted(online) or '-'}")
        if want <= online:
            return True
        time.sleep(15)
    return False


# ---------------------------------------------------------------- step 3
def wait_for_ssm(ids):
    """
    The SSM agent boots BEFORE the IAM profile is attached, so it starts with no
    credentials and backs off. Attaching the profile isn't enough on its own --
    the agent needs to restart to pick up the creds. A plain EC2 reboot does
    that with no SSH, staying true to Option 4's "no SSH" promise.
    """
    want = set(ids)
    print(f"STEP 3/3  waiting for {len(ids)} instance(s) to register in SSM ...")
    if _poll(ids, want, 90, "initial"):
        print("STEP 3/3  done. All instances Online in SSM.\n")
        return True

    stalled = sorted(want - _online(ids))
    print(f"  not registered yet -> rebooting to restart the agent: {stalled}")
    ec2.reboot_instances(InstanceIds=stalled)
    time.sleep(30)

    if _poll(ids, want, 210, "post-reboot"):
        print("STEP 3/3  done. All instances Online in SSM.\n")
        return True
    print("STEP 3/3  TIMEOUT — check the SSM agent / IAM profile and re-run.\n")
    return False


if __name__ == "__main__":
    provision()
    ids = enable_ssm()
    ok = wait_for_ssm(ids)
    print("=" * 60)
    if ok:
        print("READY. Now run the Option 4 playbook over SSM (no SSH):")
        print("  cd Option-4-SSM && ansible-playbook playbook.yaml")
    else:
        print("Instances not yet registered — give it another minute, then:")
        print("  aws ssm describe-instance-information --region", REGION,
              "--query 'InstanceInformationList[].{Id:InstanceId,Ping:PingStatus}'"
              " --output table")
    print("=" * 60)
    sys.exit(0 if ok else 1)
