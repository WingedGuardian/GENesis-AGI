"""Git environment variable helpers shared across scripts.

Variables that make git (or gh) act on a repository other than the intended one.
These should be scrubbed from the environment when running git commands outside
of a hook context, to prevent ambient variables from pointing git at a different
repository or index than the one the caller named.

The hook launcher (`.claude/hooks/genesis-hook`) removes these before running
a hook. When these scripts are run directly from a shell, they must scrub their
own environment.
"""

#: Variables that make git (or gh) act on a repository other than ``repo_root``.
#: Wider than worktree_lifecycle.py's `_GIT_LOCATION_VARS`, which `_merge_verdict`
#: uses: there, a variable left in place can only make git fail (a keep), never
#: prove an ancestry that is not there. This set is the parity set shared by
#: ``review_state.GIT_ENV_UNSET`` and ``review_scope._GIT_ENV_UNSET`` — all three
#: copies must stay in sync.
GIT_ENV_UNSET = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
    "GIT_EXTERNAL_DIFF",
    "GIT_DIFF_OPTS",
)


def scrub_git_env(env: dict | None = None) -> dict:
    """Return a copy of *env* with git location variables removed.

    If *env* is None, uses ``os.environ``.  The result can be passed as the
    ``env`` argument to ``subprocess.run`` et al.
    """
    if env is None:
        import os as _os

        env = _os.environ
    return {k: v for k, v in env.items() if k not in GIT_ENV_UNSET}
