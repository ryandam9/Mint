resource "aws_ecr_repository" "mint" {
  name = "mint"

  # Tags are commit hashes, but mutability keeps a re-push of the same tag
  # (e.g. a dirty-tree redeploy) from failing.
  image_tag_mutability = "MUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }

  encryption_configuration {
    encryption_type = "AES256"
  }
}

resource "aws_ecr_lifecycle_policy" "mint" {
  repository = aws_ecr_repository.mint.name

  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the last 10 images"
      selection = {
        tagStatus   = "any"
        countType   = "imageCountMoreThan"
        countNumber = 10
      }
      action = { type = "expire" }
    }]
  })
}
