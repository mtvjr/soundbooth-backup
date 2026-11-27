# Project instructions

- Put temporary plans, notes, investigation records, and other long-lived work that should not be committed in the repository-root `local-work/` directory. This directory is ignored by Git; keep maintained project documentation outside it.

- Do not create Git commits unless the user explicitly instructs you to commit. Permission to implement, test, or finish work does not authorize a commit. Leave changes uncommitted by default.
- Do not stage or commit real library metadata, including real book names, author names, book/chapter IDs, cover art, or account credentials. Use synthetic examples and fixtures. Keep saved libraries, media, and account data outside version control.
- Prefer standard Qt controls, layouts, delegates, and accessibility roles. Do not introduce new rendering workarounds without investigating the underlying issue and discussing the tradeoff with the user.

- This project is in pre-alpha. Make substantial architectural, API, and file-format changes when they improve the design; backward compatibility is not a requirement. When a change affects existing local state, update the installed application settings, download directory, and any stored references so the current installation continues to work. Perform necessary migrations as one-off operations outside the repository; do not retain migration scripts or legacy compatibility code unless the user explicitly requests them.

- This is an AI-managed codebase. Review changes by their correctness, effectiveness, and clarity. The number of edits or affected files is not a quality concern. Prefer designs that are easier to understand and reason about; question changes that make the code harder to understand, even if they reduce line count or use a library.

- Never expose internal review notes, AI instructions, or release-readiness reminders in the product UI or published license notices. Preserve generated SBOMs and dependency inventories exactly as emitted by their producers; do not post-process their fields or merge manual overrides into them. Keep supplemental upstream documents and internal review tracking separate.

## Product judgment gate

- Before implementing a feature or design change, assess whether it serves the application's purpose and preserves usability, accessibility, privacy, security, data integrity, and maintainability. An explicit implementation request does not remove the obligation to exercise judgment.
- Push back when there is a concrete, material harm: disruptive or forced interactions, accessibility regressions, unnecessary exposure or loss of user data, misleading behavior, or complexity disproportionate to the benefit. Do not block routine implementation choices or subjective preferences without a substantive reason.
- When this gate applies, explain the harm plainly, recommend a better alternative, and stop before implementing or prototyping the disputed behavior. Do not combine the objection with implementation in the same turn. Continue only independent, undisputed work.
- Wait for the user to explicitly reaffirm the disputed request after hearing the objection. Earlier authorization, silence, elapsed time, or a generic instruction to continue is not reaffirmation. The user retains final authority within applicable safety constraints.
- A mitigation does not necessarily resolve the underlying objection. For example, slowing a forced flashing effect still leaves a disruptive interaction and an unrelated task users must perform to stop it. Reassess the feature itself rather than silently substituting a less harmful implementation.
- For substantial feature changes, the design and final review must assess whether the resulting behavior should exist and whether a simpler alternative better serves the user, alongside code correctness. Surface unresolved material objections before proceeding; do not turn this review into a ritual checklist for minor edits.
