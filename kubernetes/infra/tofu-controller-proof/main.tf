# The no-op proof module of the in-cluster applier (ADR 0052, docs/runbooks/tofu-controller.md).
#
# NO PROVIDER, NO RESOURCE, NO DATA SOURCE, NO MODULE CALL, NO VARIABLE, ON PURPOSE: `init` downloads
# nothing, so the runner needs no internet, and a plan can touch nothing outside its own state.
#
# One constant output, because a module with nothing at all plans as "No changes" at once and would never ask
# for an approval. With it, the first plan is "Changes to Outputs" ("without changing any real
# infrastructure"), which waits for the approval commit; once applied, every later plan is "No changes".
#
# Applied by Terraform object tofu-controller-proof/noop-proof only, never by hand: it has no backend block, the
# controller writes one (Kubernetes Secret, encrypted client-side through TF_ENCRYPTION).
terraform {
  # Client-side state and plan encryption needs OpenTofu 1.7 or later.
  required_version = ">= 1.7.0"
}

output "proof" {
  description = "A constant: applying it writes this module's state and nothing else."
  value       = "noop"
}
