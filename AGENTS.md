# Agent Zero / Genesis

This file tracks agent operating procedures for this repository.

## Available Tools

- `edit` - Exact string replacement in files
- `glob` - File pattern matching
- `grep` - Content search with regex
- `read` - Read file or directory
- `write` - Write new file

## Conventions

- **Never generate URLs** unless confident they help the user
- **Prefer editing** existing files over creating new ones
- **Minimize output tokens** - keep responses concise
- **No comments** in code unless explicitly requested
- **Follow existing code styles** and patterns

## Testing

Run project tests with: `pytest` from the repo root. Check `pyproject.toml` for test configuration.

## Common Commands

- `git status` - Check repo state
- `git log --oneline -5` - Recent commits