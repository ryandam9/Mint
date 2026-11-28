locals {
  account_id  = data.aws_caller_identity.current.account_id
  timezone    = "Asia/Kolkata"
  task_family = "mint"
}
