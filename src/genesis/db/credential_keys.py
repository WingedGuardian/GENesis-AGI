"""Indexed reference classification for committed credential reads."""

# Match str.strip(), including older keys saved before canonical writes.
_SQL_WHITESPACE = "char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288)"
_PROJECT_KEY = f"lower(trim(project_type, {_SQL_WHITESPACE}))"
_DOMAIN_KEY = f"lower(trim(domain, {_SQL_WHITESPACE}))"

CREDENTIAL_WHERE = f"{_PROJECT_KEY} = 'reference' AND {_DOMAIN_KEY} = ?"
CREDENTIAL_LOOKUP_INDEX = (
    f"CREATE INDEX IF NOT EXISTS idx_knowledge_units_credential_key "
    f"ON knowledge_units({_PROJECT_KEY}, {_DOMAIN_KEY}, id)"
)
