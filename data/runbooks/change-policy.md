# Production change policy

- Every production change during an incident needs an approval from the on-call engineer.
- Agents may propose changes and run read-only checks on their own. They may not change production without a recorded approval.
- Prefer the smallest reversible change. Rollback beats a forward fix in the first 30 minutes.
- Every incident gets a blameless postmortem within 2 business days. Learnings are reviewed by a human before they become team knowledge.
