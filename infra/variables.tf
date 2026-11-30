variable "region" {
  type    = string
  default = "ap-south-1" # Mumbai
}

variable "project" {
  type    = string
  default = "rushline"
}

variable "github_repo" {
  description = "owner/name allowed to deploy through GitHub OIDC"
  type        = string
  default     = "chinmai-sd-123/rushline"
}

variable "alert_email" {
  description = "Gets budget and SLO alarm emails"
  type        = string
}

variable "image_tag" {
  description = "Image tag to run; the deploy workflow passes the commit sha"
  type        = string
  default     = "latest"
}

variable "enable_dev_login" {
  description = "Demo only: lets anyone sign in as a seeded user. Payments are mock."
  type        = bool
  default     = false
}

variable "monthly_budget_usd" {
  type    = number
  default = 30
}
