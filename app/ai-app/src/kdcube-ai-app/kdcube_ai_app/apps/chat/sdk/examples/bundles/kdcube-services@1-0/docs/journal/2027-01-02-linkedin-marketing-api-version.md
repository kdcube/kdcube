---
id: kdcube-services@1-0/journal/2027-01-02-linkedin-marketing-api-version
title: "Update the LinkedIn version in the SDK example"
summary: "The SDK example uses the same LinkedIn Marketing API version as the platform default."
status: active
---

# Update the LinkedIn version in the SDK example

The example descriptor sets `integrations.linkedin.api_version` to `202611`, matching the platform SDK default for versioned LinkedIn REST calls. Existing deployments with an explicit version must update that setting separately.

[LinkedIn Marketing API migration schedule](https://learn.microsoft.com/en-us/linkedin/marketing/integrations/migrations?view=li-lms-2026-11)
