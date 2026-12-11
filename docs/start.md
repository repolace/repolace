# Getting started

From a GitHub issue to your first pull request in four steps.

## 1. Install the GitHub App

repolace is in early access (<a href="/waitlist">join the waitlist</a>). Install the repolace GitHub App and choose which repositories it can see. Then sign in with GitHub: they appear under **Repositories**. If you were already signed in, sign in again so your access is read afresh.

## 2. Pick an issue

Open a repository, choose an open issue and the branch the fix should target. You need push access to start a task.

## 3. Watch it run

The task page follows the task through its stages. It shows the test results before the change and after each attempt, the change itself, and what the task cost.

## 4. Review the pull request

If the agent finishes and the tests show no sign of harm, repolace opens a pull request that says what was verified and what was not. repolace never merges it. Your reviewers and branch protection decide.

<p class="callout"><strong>Python only for now.</strong> Code search currently understands Python repositories.</p>

## How your code is handled

- Tests run in a rootless container with no network, on a copy of the code without its Git history.
- The issue and the parts of your code the agent reads are sent to the AI model provider.
- Model calls are metered, and each task has a fixed budget.
- Treat the pull request like any outside contribution: read it before merging, including build files.
