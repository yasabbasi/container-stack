# A new project starts with no quota for Claude Opus, so every model call is refused until
# Google grants a request. These three limits are the ones the global endpoint checks. The
# values are small on purpose: two sessions at a time need far less.
resource "google_cloud_quotas_quota_preference" "claude_opus" {
  for_each = {
    requests = { quota_id = "GlobalOnlinePredictionRequestsPerMinutePerProjectPerBaseModel", value = 60 }
    input    = { quota_id = "GlobalOnlinePredictionInputTokensPerMinutePerBaseModel", value = 500000 }
    output   = { quota_id = "GlobalOnlinePredictionOutputTokensPerMinutePerBaseModel", value = 50000 }
  }

  parent        = "projects/${var.project_id}"
  name          = "claude-opus-${each.key}"
  service       = "aiplatform.googleapis.com"
  quota_id      = each.value.quota_id
  dimensions    = { base_model = "anthropic-claude-opus" }
  contact_email = var.contact_email
  justification = "One small VM runs coding-agent sessions on Claude Opus through the global endpoint: about 30 tasks a month, at most 2 at a time. A small starting quota is requested because this new project's default is 0."

  quota_config {
    preferred_value = each.value.value
  }
}
