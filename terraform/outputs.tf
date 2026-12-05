output "lambda_function_name" {
  description = "Name of the deployed Lambda function"
  value       = aws_lambda_function.merch_bot.function_name
}

output "lambda_function_arn" {
  description = "ARN of the deployed Lambda function"
  value       = aws_lambda_function.merch_bot.arn
}

output "sns_topic_arn" {
  description = "ARN of the SNS topic used for availability alerts"
  value       = aws_sns_topic.alerts.arn
}

output "scheduler_arn" {
  description = "ARN of the EventBridge Scheduler schedule"
  value       = aws_scheduler_schedule.hourly_check.arn
}

output "schedule_expression" {
  description = "Configured cron expression for the schedule"
  value       = aws_scheduler_schedule.hourly_check.schedule_expression
}

output "schedule_timezone" {
  description = "Configured IANA timezone for the schedule"
  value       = aws_scheduler_schedule.hourly_check.schedule_expression_timezone
}

output "notification_emails" {
  description = "Email addresses configured for SNS notifications"
  value       = var.notification_emails
}

output "lambda_errors_alarm_arn" {
  description = "ARN of the CloudWatch Metric Alarm monitoring Lambda errors"
  value       = aws_cloudwatch_metric_alarm.lambda_errors.arn
}
