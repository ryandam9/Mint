# Public subnets with an egress-only security group instead of private subnets
# behind NAT: the task needs outbound HTTPS only, and a NAT Gateway would cost
# far more than everything else here.

locals {
  vpc_cidr = "10.30.0.0/16"
}

resource "aws_vpc" "mint" {
  cidr_block           = local.vpc_cidr
  enable_dns_support   = true
  enable_dns_hostnames = true

  tags = { Name = "mint" }
}

data "aws_availability_zones" "available" {
  state = "available"
}

# Two AZs so a zonal capacity problem does not stop the daily run.
resource "aws_subnet" "public" {
  for_each = toset(["0", "1"])

  vpc_id                  = aws_vpc.mint.id
  cidr_block              = cidrsubnet(local.vpc_cidr, 8, tonumber(each.key))
  availability_zone       = data.aws_availability_zones.available.names[tonumber(each.key)]
  map_public_ip_on_launch = false # the schedule requests a public IP per task

  tags = { Name = "mint-public-${each.key}" }
}

resource "aws_internet_gateway" "mint" {
  vpc_id = aws_vpc.mint.id
  tags   = { Name = "mint" }
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.mint.id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.mint.id
  }

  tags = { Name = "mint-public" }
}

resource "aws_route_table_association" "public" {
  for_each = aws_subnet.public

  subnet_id      = each.value.id
  route_table_id = aws_route_table.public.id
}

# Free, and keeps S3 traffic off the public path.
resource "aws_vpc_endpoint" "s3" {
  vpc_id            = aws_vpc.mint.id
  service_name      = "com.amazonaws.${var.region}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = [aws_route_table.public.id]

  tags = { Name = "mint-s3" }
}

resource "aws_security_group" "task" {
  name        = "mint-task"
  description = "Outbound HTTPS only; the task listens on nothing"
  vpc_id      = aws_vpc.mint.id

  # Deliberately no ingress rule.
  egress {
    description = "HTTPS to NSE, GitHub, SES and AWS APIs"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = { Name = "mint-task" }
}
