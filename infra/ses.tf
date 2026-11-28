# Domain identity with Easy DKIM: a From address on a domain you control
# aligns with the DKIM signature and avoids spam folders.
resource "aws_sesv2_email_identity" "sender" {
  email_identity = var.notify_domain

  dkim_signing_attributes {
    next_signing_key_length = "RSA_2048_BIT"
  }
}

data "aws_route53_zone" "notify" {
  name         = var.hosted_zone_name
  private_zone = false
}

# Three, always: SES rotates through them.
resource "aws_route53_record" "dkim" {
  count = 3

  zone_id = data.aws_route53_zone.notify.zone_id
  name    = "${aws_sesv2_email_identity.sender.dkim_signing_attributes[0].tokens[count.index]}._domainkey.${var.notify_domain}"
  type    = "CNAME"
  ttl     = 600
  records = ["${aws_sesv2_email_identity.sender.dkim_signing_attributes[0].tokens[count.index]}.dkim.amazonses.com"]
}

# Recipient identity: required while the account is in the SES sandbox. AWS
# emails a confirmation link on first apply.
resource "aws_sesv2_email_identity" "recipient" {
  email_identity = var.report_email
}
