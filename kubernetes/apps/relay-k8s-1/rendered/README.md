# Relay GitOps bundle

Installation: be2f52b7-b336-4aeb-b7ff-3cce49ecea96
Definition revision: 1
Approved inputDigest: acced153e1d83bc7ada6831a4d2a6f74194b7d077e2d38554076bcec4f4f79d9
Approved outputDigest: bcd9c383f1248e1209d7a6437ca0344a95c70330c62755c213628169e67141db
Rendered objects digest: 691e45a46a1b4e3017fbb387b0172b4357fedc3a6806290326d0bc81861785c5
Paused desired state: false
Pull Secret reference: none

These manifests are the validated, image-signature-checked approved bundle plus the explicit local pull-secret and D8 pause settings above. The approved digest is never rewritten to describe local settings. File names, ordering and content are deterministic. Reconcile this directory as a Kustomize root.

The tool creates the installation-key Secret and the short-lived enrollment Secret directly with the admin's named kubeconfig context, using stdin. Neither credential is in this directory or local state. Do not export them into Git. Reconcile promptly; if enrollment expires, rerun render with --refresh-enrollment before reconciling. After the agent enrolls, run `relay-connector cluster verify --apply --name <name>` to adopt the reconciled object UIDs, delete the enrollment Secret and report to the hub.

If a pull Secret is configured, an administrator or external secret controller must create that same name in the control namespace and EVERY slot (including s00) before workloads start. The tool references its name only and never reads, copies or owns the registry Secret. Registry signature artifacts must remain anonymously readable; a Pod pull Secret is not registry authentication for the installer.

Pause: rerun the same render command with --paused, commit and reconcile it, then run `relay-connector cluster pause --name <name> --delete-only`. That command requires the live pause flag and zero quotas, sweeps Pods by UID and waits for the current flag revision and no unsettled creates on the agent Lease. Flux suspension alone stops nothing. Render records desired state only; it does not claim the environment is paused.

Resume: rerun render without --paused, commit and reconcile it, then run `relay-connector cluster verify --apply --name <name>`. This restores approved quotas and paused=false. Removed agents are not restarted. Do not run imperative resume or --hard on a GitOps environment. Before uninstall, remove/suspend this GitOps source and separately remove the externally managed pull Secrets after workloads stop.

Check: repeat the same render command/settings with --check. It fetches the current approved revision from the authenticated M2 /bundle endpoint, validates it against the current cluster and rechecks every image signature, then compares every byte and directory entry; it makes no writes and never recollects a token; the hub must support the M2 endpoint.

Shrink: suspend reconciliation, then run `relay-connector cluster verify --name <name> --prune-slots`. Pruning confirms zero quota limits for PVCs and inventoried resources except Events (already allowed by the empty check and excluded from Kubernetes quotas) before the final emptiness check; an unconfirmed fence leaves the namespace intact. Rerender here, commit the additions and deletions, reconcile, then verify. Commit `.relay-render-inventory.json` too: it records generated file hashes so a later render can safely remove unchanged retired files. Modified retired files and unrelated files are refused; --check reports drift without writes. Older directories without an inventory need a same-bundle rerender before shrinking, or a fresh dedicated output directory.
