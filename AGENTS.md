# Repository guidance

This public repository owns node provisioning playbooks. The cluster and application owners retain their separate desired-state, deployment and operating authority. The repository has no GitHub Actions workflows on its default branch and is outside private runner eligibility.

Confirm the requested outcome, exact inventory and environment, applicable authority and smallest meaningful verification before implementation. Discuss unresolved architecture or scope decisions with the owner. Implement and test within the agreed boundary on a working branch, then present the consolidated outcome and evidence for owner review. Reuse applicable evidence for unchanged inputs.

The designated owner personally reviews the exact final PR revision and applies every merge to `main`. Agents prepare branches and PRs and must never merge or commit directly to `main`, enable auto-merge or a merge queue, or bypass protections. A reviewed playbook or passing test does not authorise executing it against cluster nodes. Direct provisioning, configuration changes, reboots and destructive actions retain the owner's applicable execution authority.
