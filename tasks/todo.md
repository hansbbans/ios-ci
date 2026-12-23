# Shared iOS workflows

- [x] Share lane selection, runner safety, simulator ownership and release checks.
- [x] Connect the actions to reusable validation and TestFlight workflows.
- [x] Document caller setup and add public repository checks.
- [x] Review the changes and run all local checks.

## Review

All three workflows passed actionlint. The six test suites passed five consecutive runs. Local fixtures exercised both caller secret mappings, package-free validation, signing cleanup and receipt verification. The Apple tools and network responses were simulated. Live workflows require a published v1 ref and a configured caller.
