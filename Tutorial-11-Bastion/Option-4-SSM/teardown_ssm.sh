#!/usr/bin/env bash
# Remove everything setup_ssm.sh created (the EC2 instances themselves are
# handled by ../provision_bastion.py --destroy).
set -uo pipefail

REGION=ap-south-1
ACCOUNT=654654241553
ROLE=june2026-bastion-ssm-role
PROFILE=june2026-bastion-ssm-profile
BUCKET=june2026-bastion-ssm-${ACCOUNT}

# Portable read loop -- macOS ships bash 3.2, which has no `mapfile`.
INSTANCES=()
while IFS= read -r _id; do
  [ -n "$_id" ] && INSTANCES+=("$_id")
done < <(aws ec2 describe-instances --region "$REGION" \
  --filters "Name=tag:Project,Values=june2026-bastion" \
    "Name=tag:Name,Values=june2026-bastion-private1,june2026-bastion-private2" \
    "Name=instance-state-name,Values=running" \
  --query 'Reservations[].Instances[].InstanceId' --output text | tr '\t' '\n')

echo "detach instance profiles"
for id in ${INSTANCES[@]+"${INSTANCES[@]}"}; do
  assoc=$(aws ec2 describe-iam-instance-profile-associations --region "$REGION" \
    --filters "Name=instance-id,Values=$id" \
    --query 'IamInstanceProfileAssociations[0].AssociationId' --output text 2>/dev/null)
  [ "$assoc" != "None" ] && [ -n "$assoc" ] && \
    aws ec2 disassociate-iam-instance-profile --region "$REGION" --association-id "$assoc" \
    && echo "  detached $id"
done

echo "empty + delete bucket"
aws s3 rm "s3://${BUCKET}" --recursive 2>/dev/null
aws s3api delete-bucket --bucket "$BUCKET" --region "$REGION" 2>/dev/null && echo "  bucket gone"

echo "instance profile"
aws iam remove-role-from-instance-profile --instance-profile-name "$PROFILE" --role-name "$ROLE" 2>/dev/null
aws iam delete-instance-profile --instance-profile-name "$PROFILE" 2>/dev/null && echo "  profile gone"

echo "role policies + role"
aws iam delete-role-policy --role-name "$ROLE" --policy-name ssm-s3-transfer 2>/dev/null
aws iam detach-role-policy --role-name "$ROLE" \
  --policy-arn arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore 2>/dev/null
aws iam delete-role --role-name "$ROLE" 2>/dev/null && echo "  role gone"
echo "done."
