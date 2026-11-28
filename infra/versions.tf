terraform {
  required_version = ">= 1.10"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
    # Zips the check Lambda at plan time so its source stays a readable .py.
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.0"
    }
  }

  # Partial configuration: bucket and key come from backend.hcl (gitignored).
  #   terraform init -backend-config=backend.hcl
  # S3-native locking, no DynamoDB table.
  backend "s3" {}
}

provider "aws" {
  region = var.region

  default_tags {
    tags = {
      Project   = "mint"
      ManagedBy = "terraform"
    }
  }
}

# Resolved at plan time so the account ID is never written to the repository.
data "aws_caller_identity" "current" {}
