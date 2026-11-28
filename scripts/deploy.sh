#!/usr/bin/env bash
# Build the linux/amd64 image, tag it with the short commit hash, push to ECR.
#   scripts/deploy.sh [--allow-dirty]
# Needs AWS credentials in the environment and `terraform apply` already run
# (the ECR repository comes from its outputs).
set -euo pipefail

cd "$(dirname "$0")/.."

allow_dirty=0
[[ "${1:-}" == "--allow-dirty" ]] && allow_dirty=1

if [[ $allow_dirty -eq 0 && -n "$(git status --porcelain)" ]]; then
  echo "Working tree is dirty; commit or pass --allow-dirty." >&2
  exit 1
fi

tag="$(git rev-parse --short HEAD)"
repo_url="$(terraform -chdir=infra output -raw ecr_repository_url)"
region="${AWS_REGION:-ap-southeast-2}"

aws ecr get-login-password --region "$region" \
  | docker login --username AWS --password-stdin "${repo_url%%/*}"

docker build --platform linux/amd64 -t "mint:${tag}" -t "${repo_url}:${tag}" .
docker push "${repo_url}:${tag}"

echo
echo "Pushed ${repo_url}:${tag}"
echo "Set image_tag = \"${tag}\" in infra/terraform.tfvars and run terraform apply."
