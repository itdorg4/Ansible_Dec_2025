#!/usr/bin/env python3
"""
Provision a bastion + private-host lab on EC2 with boto3.

Builds, in one VPC:
  - Internet Gateway + public subnet (10.0.0.0/24)
  - NAT Gateway + private subnet (10.0.1.0/24)
  - Route tables (public -> IGW, private -> NAT)
  - Two security groups:
      * bastion  : SSH from YOUR IP only
      * private  : SSH from the bastion SG only
  - 1 bastion instance in the public subnet (auto public IP)
  - 2 private instances in the private subnet (fixed 10.0.1.11 / 10.0.1.12)

Matches the Ansible inventory in this tutorial (hosts.yml).

Usage:
    pip install boto3 requests
    aws configure                 # or export AWS_PROFILE / keys
    python3 provision_bastion.py            # create everything
    python3 provision_bastion.py --destroy  # tear it all down

Everything is tagged Project=<PROJECT> so --destroy can find and delete it.
Re-running create is safe-ish: it looks up existing resources by tag first.
"""

import argparse
import os
import sys
import time

import boto3
import botocore
import requests

# --------------------------------------------------------------------------
# Config -- tweak these to taste
# --------------------------------------------------------------------------
REGION            = os.environ.get("AWS_REGION", "ap-south-1")
PROJECT           = "june2026-bastion"          # tag used for lookup/teardown
VPC_CIDR          = "10.0.0.0/16"
PUBLIC_SUBNET_CIDR  = "10.0.0.0/24"
PRIVATE_SUBNET_CIDR = "10.0.1.0/24"
INSTANCE_TYPE     = "t3.micro"
KEY_NAME          = "june2026"                  # -> saves june2026.pem locally
KEY_FILE          = os.path.expanduser("~/Downloads/june2026.pem")
SSH_USER          = "ubuntu"
PRIVATE_IPS       = ["10.0.1.11", "10.0.1.12"]  # fixed IPs for private hosts

# Ubuntu 22.04 LTS AMI, resolved per-region from Canonical's public SSM param.
UBUNTU_SSM_PARAM = (
    "/aws/service/canonical/ubuntu/server/22.04/stable/"
    "current/amd64/hvm/ebs-gp2/ami-id"
)

ec2 = boto3.client("ec2", region_name=REGION)
ec2r = boto3.resource("ec2", region_name=REGION)
ssm = boto3.client("ssm", region_name=REGION)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def tag_spec(resource_type, name):
    """Build a TagSpecification stamping Project + Name."""
    return [{
        "ResourceType": resource_type,
        "Tags": [
            {"Key": "Project", "Value": PROJECT},
            {"Key": "Name", "Value": name},
        ],
    }]


def project_filter(extra=None):
    f = [{"Name": "tag:Project", "Values": [PROJECT]}]
    if extra:
        f.extend(extra)
    return f


def my_ip_cidr():
    """Your current public IP as a /32 CIDR, for the bastion SSH rule."""
    ip = requests.get("https://checkip.amazonaws.com", timeout=10).text.strip()
    print(f"  your public IP detected as {ip}")
    return f"{ip}/32"


def latest_ubuntu_ami():
    ami = ssm.get_parameter(Name=UBUNTU_SSM_PARAM)["Parameter"]["Value"]
    print(f"  using Ubuntu 22.04 AMI {ami}")
    return ami


def find_one(collection):
    items = list(collection)
    return items[0] if items else None


# --------------------------------------------------------------------------
# Create
# --------------------------------------------------------------------------
def ensure_vpc():
    existing = find_one(ec2r.vpcs.filter(Filters=project_filter()))
    if existing:
        print(f"  VPC exists: {existing.id}")
        return existing.id
    vpc = ec2.create_vpc(
        CidrBlock=VPC_CIDR,
        TagSpecifications=tag_spec("vpc", f"{PROJECT}-vpc"),
    )["Vpc"]
    vpc_id = vpc["VpcId"]
    ec2.get_waiter("vpc_available").wait(VpcIds=[vpc_id])
    # DNS support so instances get hostnames / can use the NAT
    ec2.modify_vpc_attribute(VpcId=vpc_id, EnableDnsSupport={"Value": True})
    ec2.modify_vpc_attribute(VpcId=vpc_id, EnableDnsHostnames={"Value": True})
    print(f"  VPC created: {vpc_id}")
    return vpc_id


def ensure_igw(vpc_id):
    existing = find_one(
        ec2r.internet_gateways.filter(Filters=project_filter())
    )
    if existing:
        print(f"  IGW exists: {existing.id}")
        return existing.id
    igw = ec2.create_internet_gateway(
        TagSpecifications=tag_spec("internet-gateway", f"{PROJECT}-igw")
    )["InternetGateway"]
    igw_id = igw["InternetGatewayId"]
    ec2.attach_internet_gateway(InternetGatewayId=igw_id, VpcId=vpc_id)
    print(f"  IGW created + attached: {igw_id}")
    return igw_id


def ensure_subnet(vpc_id, cidr, name, public):
    existing = find_one(ec2r.subnets.filter(
        Filters=project_filter([{"Name": "cidr-block", "Values": [cidr]}])
    ))
    if existing:
        print(f"  subnet exists: {existing.id} ({cidr})")
        return existing.id
    subnet = ec2.create_subnet(
        VpcId=vpc_id,
        CidrBlock=cidr,
        TagSpecifications=tag_spec("subnet", name),
    )["Subnet"]
    subnet_id = subnet["SubnetId"]
    ec2.get_waiter("subnet_available").wait(SubnetIds=[subnet_id])
    if public:
        ec2.modify_subnet_attribute(
            SubnetId=subnet_id, MapPublicIpOnLaunch={"Value": True}
        )
    print(f"  subnet created: {subnet_id} ({cidr}, {'public' if public else 'private'})")
    return subnet_id


def ensure_nat_gateway(public_subnet_id):
    existing = find_one(iter(
        ng for ng in ec2.describe_nat_gateways(
            Filters=project_filter([
                {"Name": "state", "Values": ["pending", "available"]}
            ])
        )["NatGateways"]
    ))
    if existing:
        print(f"  NAT gateway exists: {existing['NatGatewayId']}")
        return existing["NatGatewayId"]

    eip = ec2.allocate_address(
        Domain="vpc",
        TagSpecifications=tag_spec("elastic-ip", f"{PROJECT}-nat-eip"),
    )
    nat = ec2.create_nat_gateway(
        SubnetId=public_subnet_id,
        AllocationId=eip["AllocationId"],
        TagSpecifications=tag_spec("natgateway", f"{PROJECT}-nat"),
    )["NatGateway"]
    nat_id = nat["NatGatewayId"]
    print(f"  NAT gateway creating: {nat_id} (waiting, ~1-2 min)...")
    ec2.get_waiter("nat_gateway_available").wait(NatGatewayIds=[nat_id])
    print(f"  NAT gateway available: {nat_id}")
    return nat_id


def ensure_route_table(vpc_id, name, route, associate_subnet):
    """route = ('igw', igw_id) or ('nat', nat_id) or None."""
    existing = find_one(ec2r.route_tables.filter(
        Filters=project_filter([{"Name": "tag:Name", "Values": [name]}])
    ))
    if existing:
        rt_id = existing.id
        print(f"  route table exists: {rt_id} ({name})")
    else:
        rt = ec2.create_route_table(
            VpcId=vpc_id,
            TagSpecifications=tag_spec("route-table", name),
        )["RouteTable"]
        rt_id = rt["RouteTableId"]
        print(f"  route table created: {rt_id} ({name})")

    if route:
        kind, target = route
        kwargs = {"RouteTableId": rt_id, "DestinationCidrBlock": "0.0.0.0/0"}
        if kind == "igw":
            kwargs["GatewayId"] = target
        else:
            kwargs["NatGatewayId"] = target
        try:
            ec2.create_route(**kwargs)
        except botocore.exceptions.ClientError as e:
            if "RouteAlreadyExists" not in str(e):
                raise
    # associate
    assoc = ec2.describe_route_tables(RouteTableIds=[rt_id])["RouteTables"][0]
    already = any(a.get("SubnetId") == associate_subnet
                  for a in assoc["Associations"])
    if not already:
        ec2.associate_route_table(RouteTableId=rt_id, SubnetId=associate_subnet)
    return rt_id


def ensure_security_group(vpc_id, name, description):
    existing = find_one(ec2r.security_groups.filter(
        Filters=project_filter([{"Name": "group-name", "Values": [name]}])
    ))
    if existing:
        print(f"  security group exists: {existing.id} ({name})")
        return existing.id
    sg = ec2.create_security_group(
        GroupName=name,
        Description=description,
        VpcId=vpc_id,
        TagSpecifications=tag_spec("security-group", name),
    )
    sg_id = sg["GroupId"]
    print(f"  security group created: {sg_id} ({name})")
    return sg_id


def authorize(sg_id, ip_permissions):
    try:
        ec2.authorize_security_group_ingress(
            GroupId=sg_id, IpPermissions=ip_permissions
        )
    except botocore.exceptions.ClientError as e:
        if "InvalidPermission.Duplicate" not in str(e):
            raise


def ensure_key_pair():
    try:
        ec2.describe_key_pairs(KeyNames=[KEY_NAME])
        print(f"  key pair exists in AWS: {KEY_NAME}")
        if not os.path.exists(KEY_FILE):
            print(f"  WARNING: {KEY_FILE} not found locally. If you lost it, "
                  f"delete the key pair in AWS and re-run to regenerate.")
        return
    except botocore.exceptions.ClientError as e:
        if "InvalidKeyPair.NotFound" not in str(e):
            raise
    key = ec2.create_key_pair(KeyName=KEY_NAME)
    os.makedirs(os.path.dirname(KEY_FILE), exist_ok=True)
    with open(KEY_FILE, "w") as fh:
        fh.write(key["KeyMaterial"])
    os.chmod(KEY_FILE, 0o400)
    print(f"  key pair created + saved: {KEY_FILE}")


def run_instance(name, subnet_id, sg_id, ami, public, private_ip=None):
    existing = find_one(ec2r.instances.filter(Filters=project_filter([
        {"Name": "tag:Name", "Values": [name]},
        {"Name": "instance-state-name",
         "Values": ["pending", "running", "stopping", "stopped"]},
    ])))
    if existing:
        print(f"  instance exists: {existing.id} ({name})")
        return existing.id

    net = {
        "DeviceIndex": 0,
        "SubnetId": subnet_id,
        "Groups": [sg_id],
        "AssociatePublicIpAddress": public,
    }
    if private_ip:
        net["PrivateIpAddress"] = private_ip

    inst = ec2.run_instances(
        ImageId=ami,
        InstanceType=INSTANCE_TYPE,
        KeyName=KEY_NAME,
        MinCount=1, MaxCount=1,
        NetworkInterfaces=[net],
        TagSpecifications=tag_spec("instance", name),
    )["Instances"][0]
    print(f"  instance launching: {inst['InstanceId']} ({name})")
    return inst["InstanceId"]


def create():
    print("Resolving AMI + your IP...")
    ami = latest_ubuntu_ami()
    my_cidr = my_ip_cidr()

    print("\nNetwork...")
    vpc_id = ensure_vpc()
    igw_id = ensure_igw(vpc_id)
    pub_subnet = ensure_subnet(vpc_id, PUBLIC_SUBNET_CIDR, f"{PROJECT}-public", public=True)
    priv_subnet = ensure_subnet(vpc_id, PRIVATE_SUBNET_CIDR, f"{PROJECT}-private", public=False)
    nat_id = ensure_nat_gateway(pub_subnet)

    print("\nRouting...")
    ensure_route_table(vpc_id, f"{PROJECT}-public-rt", ("igw", igw_id), pub_subnet)
    ensure_route_table(vpc_id, f"{PROJECT}-private-rt", ("nat", nat_id), priv_subnet)

    print("\nSecurity groups...")
    bastion_sg = ensure_security_group(vpc_id, f"{PROJECT}-bastion-sg", "SSH from my IP")
    private_sg = ensure_security_group(vpc_id, f"{PROJECT}-private-sg", "SSH from bastion")
    authorize(bastion_sg, [{
        "IpProtocol": "tcp", "FromPort": 22, "ToPort": 22,
        "IpRanges": [{"CidrIp": my_cidr, "Description": "my ip ssh"}],
    }])
    authorize(private_sg, [{
        "IpProtocol": "tcp", "FromPort": 22, "ToPort": 22,
        "UserIdGroupPairs": [{"GroupId": bastion_sg, "Description": "ssh from bastion"}],
    }])

    print("\nKey pair...")
    ensure_key_pair()

    print("\nInstances...")
    bastion_id = run_instance(f"{PROJECT}-bastion", pub_subnet, bastion_sg, ami, public=True)
    priv_ids = [
        run_instance(f"{PROJECT}-private{i+1}", priv_subnet, private_sg, ami,
                     public=False, private_ip=ip)
        for i, ip in enumerate(PRIVATE_IPS)
    ]

    print("\nWaiting for instances to run...")
    ec2.get_waiter("instance_running").wait(InstanceIds=[bastion_id, *priv_ids])

    bastion = ec2r.Instance(bastion_id)
    bastion.reload()
    bastion_ip = bastion.public_ip_address

    print("\n" + "=" * 60)
    print("DONE. Update this tutorial's hosts.yml with:")
    print("=" * 60)
    print(f"  Bastion public IP : {bastion_ip}")
    print(f"  Private host IPs  : {', '.join(PRIVATE_IPS)}")
    print(f"  SSH user          : {SSH_USER}")
    print(f"  Key file          : {KEY_FILE}")
    print()
    print("  ansible_ssh_common_args: "
          f"'-o StrictHostKeyChecking=no -J {SSH_USER}@{bastion_ip}'")
    print()
    print(f"  Test: ssh -i {KEY_FILE} -J {SSH_USER}@{bastion_ip} "
          f"{SSH_USER}@{PRIVATE_IPS[0]}")
    print("=" * 60)


# --------------------------------------------------------------------------
# Destroy
# --------------------------------------------------------------------------
def destroy():
    print(f"Tearing down everything tagged Project={PROJECT} in {REGION}...")

    # 1. Terminate instances
    insts = list(ec2r.instances.filter(Filters=project_filter([
        {"Name": "instance-state-name",
         "Values": ["pending", "running", "stopping", "stopped"]}
    ])))
    if insts:
        ids = [i.id for i in insts]
        print(f"  terminating instances: {ids}")
        ec2.terminate_instances(InstanceIds=ids)
        ec2.get_waiter("instance_terminated").wait(InstanceIds=ids)

    # 2. NAT gateways (+ release their EIPs)
    nats = ec2.describe_nat_gateways(Filters=project_filter([
        {"Name": "state", "Values": ["pending", "available"]}
    ]))["NatGateways"]
    for nat in nats:
        print(f"  deleting NAT gateway: {nat['NatGatewayId']}")
        ec2.delete_nat_gateway(NatGatewayId=nat["NatGatewayId"])
    for nat in nats:
        _wait_nat_deleted(nat["NatGatewayId"])

    for addr in ec2.describe_addresses(Filters=project_filter())["Addresses"]:
        print(f"  releasing EIP: {addr.get('PublicIp')}")
        ec2.release_address(AllocationId=addr["AllocationId"])

    vpc = find_one(ec2r.vpcs.filter(Filters=project_filter()))
    if not vpc:
        print("  no VPC found; done.")
        return

    # 3. Route tables (disassociate non-main, then delete)
    for rt in ec2r.route_tables.filter(Filters=project_filter()):
        for assoc in rt.associations:
            if not assoc.main:
                ec2.disassociate_route_table(AssociationId=assoc.id)
        try:
            ec2.delete_route_table(RouteTableId=rt.id)
            print(f"  deleted route table: {rt.id}")
        except botocore.exceptions.ClientError as e:
            print(f"  skip route table {rt.id}: {e}")

    # 4. Security groups (non-default)
    for sg in ec2r.security_groups.filter(Filters=project_filter()):
        try:
            ec2.delete_security_group(GroupId=sg.id)
            print(f"  deleted security group: {sg.id}")
        except botocore.exceptions.ClientError as e:
            print(f"  skip sg {sg.id}: {e}")

    # 5. Subnets
    for sn in ec2r.subnets.filter(Filters=project_filter()):
        ec2.delete_subnet(SubnetId=sn.id)
        print(f"  deleted subnet: {sn.id}")

    # 6. Detach + delete IGW
    for igw in ec2r.internet_gateways.filter(Filters=project_filter()):
        ec2.detach_internet_gateway(InternetGatewayId=igw.id, VpcId=vpc.id)
        ec2.delete_internet_gateway(InternetGatewayId=igw.id)
        print(f"  deleted IGW: {igw.id}")

    # 7. VPC
    ec2.delete_vpc(VpcId=vpc.id)
    print(f"  deleted VPC: {vpc.id}")
    print("Teardown complete. (Key pair left intact.)")


def _wait_nat_deleted(nat_id):
    print(f"  waiting for NAT {nat_id} to delete...")
    for _ in range(40):
        state = ec2.describe_nat_gateways(
            NatGatewayIds=[nat_id]
        )["NatGateways"][0]["State"]
        if state == "deleted":
            return
        time.sleep(15)
    print(f"  WARNING: NAT {nat_id} still deleting; VPC delete may fail, re-run.")


# --------------------------------------------------------------------------
if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Bastion lab provisioner")
    ap.add_argument("--destroy", action="store_true", help="tear everything down")
    args = ap.parse_args()
    try:
        destroy() if args.destroy else create()
    except botocore.exceptions.NoCredentialsError:
        sys.exit("No AWS credentials. Run `aws configure` or set AWS_PROFILE.")
