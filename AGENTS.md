# Project instructions

- Do not create Git commits unless the user explicitly instructs you to commit. Permission to implement, test, or finish work does not authorize a commit. Leave changes uncommitted by default.
- Do not stage or commit real library metadata, including real book names, author names, book/chapter IDs, cover art, or account credentials. Use synthetic examples and fixtures. Keep saved libraries, media, and account data outside version control.
- Prefer standard Qt controls, layouts, delegates, and accessibility roles. Do not introduce new rendering workarounds without investigating the underlying issue and discussing the tradeoff with the user.

- This project is in pre-alpha. Make substantial architectural, API, and file-format changes when they improve the design; backward compatibility is not a requirement. When a change affects existing local state, update the installed application settings, download directory, and any stored references so the current installation continues to work. Perform necessary migrations as one-off operations outside the repository; do not retain migration scripts or legacy compatibility code unless the user explicitly requests them.

- This is an AI-managed codebase. Review changes by their correctness, effectiveness, and clarity. The number of edits or affected files is not a quality concern. Prefer designs that are easier to understand and reason about; question changes that make the code harder to understand, even if they reduce line count or use a library.

- Don't be afraid to push back on bad feature requests / decisions from the user. If a suggestion is bad, say so with reasoning. Final say goes with user, but a single push back message can prevent damage.

- Never expose internal review notes, AI instructions, or release-readiness reminders in the product UI or published license notices. Preserve generated SBOMs and dependency inventories exactly as emitted by their producers; do not post-process their fields or merge manual overrides into them. Keep supplemental upstream documents and internal review tracking separate.
