# Contributing to Vapula

Vapula is developed in this repository. Use an issue to describe a bug or
proposed change before a large pull request. Keep pull requests focused, explain
the behavior they change, and include a way to reproduce or verify the result.
Do not put access tokens, passwords, private host configuration, or customer
data in an issue, pull request, test fixture, or screenshot.

For controller changes, run the relevant tests from `controller/` with the
dependencies in `ci-requirements.txt` and `vapula-requirements.txt`. The CI
suite uses pytest with four workers. For UI changes, run `npm ci` and
`npm run build` from `controller/vapula-ui/`. Document any integration check
that needs a Gitea account, Docker, a Beads server, or a model endpoint; those
services are not available to every contributor or every CI run.

Do not use a production Gitea repository for a worker smoke test. A direct job
can create a branch and pull request. Review the resulting diff and the
controller's verification output before merging it.

By submitting a contribution, you agree to license it under the project's
[MIT license](LICENSE). Preserve the notices in
[`controller/vapula-ui/THIRD_PARTY_NOTICES.md`](controller/vapula-ui/THIRD_PARTY_NOTICES.md)
when changing copied or adapted code and assets.
