#!/usr/bin/env bash
# Enable SSM on the two private instances so Option 4 (aws_ssm) can reach them.
# Idempotent-ish: safe to re-run. Tear down with teardown_ssm.sh.
set -euo pipefail

REGION=ap-south-1
ACCOUNT=654654241553
ROLE=june2026-bastion-ssm-role
PROFILE=june2026-bastion-ssm-profile
BUCKET=june2026-bastion-ssm-${ACCOUNT}

# Discover the private instances BY TAG so this survives rebuilds (IDs change).
# Portable read loop -- macOS ships bash 3.2, which has no `mapfile`.
INSTANCES=()
while IFS= read -r _id; do
  [ -n "$_id" ] && INSTANCES+=("$_id")
done < <(aws ec2 describe-instances --region "$REGION" \
  --filters "Name=tag:Project,Values=june2026-bastion" \
    "Name=tag:Name,Values=june2026-bastion-private1,june2026-bastion-private2" \
    "Name=instance-state-name,Values=running" \
  --query 'Reservations[].Instances[].InstanceId' --output text | tr '\t' '\n')
if [ "${#INSTANCES[@]}" -eq 0 ]; then
  echo "No running private instances found. Recreate the lab first:"
  echo "  python3 ../provision_bastion.py"
  exit 1
fi
echo "Target instances: ${INSTANCES[*]}"

echo "1/5  IAM role + trust policy"
aws iam create-role --role-name "$ROLE" \
  --assume-role-policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"ec2.amazonaws.com"},"Action":"sts:AssumeRole"}]}' \
  --tags Key=Project,Value=june2026-bastion 2>/dev/null || echo "   role exists"

echo "2/5  attach SSM core + S3 access"
aws iam attach-role-policy --role-name "$ROLE" \
  --policy-arn arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore
aws iam put-role-policy --role-name "$ROLE" --policy-name ssm-s3-transfer \
  --policy-document "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Action\":[\"s3:GetObject\",\"s3:PutObject\",\"s3:DeleteObject\",\"s3:ListBucket\",\"s3:GetBucketLocation\"],\"Resource\":[\"arn:aws:s3:::${BUCKET}\",\"arn:aws:s3:::${BUCKET}/*\"]}]}"

echo "3/5  instance profile"
aws iam create-instance-profile --instance-profile-name "$PROFILE" 2>/dev/null || echo "   profile exists"
aws iam add-role-to-instance-profile --instance-profile-name "$PROFILE" --role-name "$ROLE" 2>/dev/null || echo "   role already in profile"
sleep 8   # let the instance profile propagate

echo "4/5  S3 transfer bucket ($BUCKET)"
aws s3api create-bucket --bucket "$BUCKET" --region "$REGION" \
  --create-bucket-configuration LocationConstraint="$REGION" 2>/dev/null || echo "   bucket exists"

echo "5/5  attach profile to instances"
for id in "${INSTANCES[@]}"; do
  aws ec2 associate-iam-instance-profile --region "$REGION" \
    --instance-id "$id" --iam-instance-profile Name="$PROFILE" 2>/dev/null \
    && echo "   attached to $id" || echo "   $id already has a profile"
done

echo
echo "Done. Wait ~1-3 min, then check registration:"
echo "  aws ssm describe-instance-information --region $REGION \\"
echo "    --query 'InstanceInformationList[].{Id:InstanceId,Ping:PingStatus}' --output table"
