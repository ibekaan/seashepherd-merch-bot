variable "aws_profile" {
  description = "AWS CLI profile used for deployment"
  type        = string
  default     = "ibekaan-private-1-Admin"
}

variable "aws_region" {
  description = "AWS region for all resources"
  type        = string
  default     = "eu-central-1"
}

variable "project_name" {
  description = "Base name for resources and tags"
  type        = string
  default     = "seashepherd-merch-bot"
}

variable "product_url" {
  description = "Human-readable Sea Shepherd product page URL included in alert notifications"
  type        = string
  default     = "https://shop.sea-shepherd.de/products/unisex-softshelljacke-arctic-white?variant=40966407979191"
}

variable "product_js_url" {
  description = "Shopify JSON/JS product endpoint queried by the Lambda function"
  type        = string
  default     = "https://shop.sea-shepherd.de/products/unisex-softshelljacke-arctic-white.js"
}

variable "target_variant_id" {
  description = "Shopify variant ID to monitor"
  type        = string
  default     = "40966407979191"
}

variable "target_size" {
  description = "Fallback size label to match if variant lookup requires option matching"
  type        = string
  default     = "M"
}

variable "notification_emails" {
  description = "List of email addresses subscribed to the SNS alert topic"
  type        = list(string)
  default     = ["dinah.bekaan@gmail.com", "ibekaan95@gmail.com"]
}

variable "schedule_expression" {
  description = "EventBridge Scheduler cron expression (hourly on the hour from 06:00 through 22:00)"
  type        = string
  default     = "cron(0 6-22 * * ? *)"
}

variable "schedule_timezone" {
  description = "IANA timezone for EventBridge Scheduler (handles CET/CEST automatically)"
  type        = string
  default     = "Europe/Berlin"
}

variable "log_retention_days" {
  description = "CloudWatch log retention period in days"
  type        = number
  default     = 14
}
