variable "region" {
  description = "AWS region for every resource."
  type        = string
  default     = "ap-southeast-2"
}

variable "data_bucket" {
  description = "Globally unique name of the S3 bucket this stack creates for Mint data."
  type        = string
}

variable "image_tag" {
  description = "Image tag in the ECR repository, as printed by scripts/deploy.sh."
  type        = string
}

variable "notify_domain" {
  description = "Domain verified in SES and used as the sender domain."
  type        = string
}

variable "hosted_zone_name" {
  description = "Route 53 public hosted zone that holds the DKIM records for notify_domain."
  type        = string
}

variable "report_email" {
  description = "Recipient of the daily report (verified as an SES identity while in the sandbox)."
  type        = string
}

variable "alert_email" {
  description = "Recipient of operational alerts (SNS email subscription)."
  type        = string
}

variable "github_repo" {
  description = "GitHub repository (owner/name) the run reads config and holdings from."
  type        = string
}

variable "github_ref" {
  description = "Branch or ref of github_repo to read."
  type        = string
}

variable "schedule_enabled" {
  description = "Whether the daily schedule is enabled. Leave false until a one-off run succeeds."
  type        = bool
  default     = false
}
